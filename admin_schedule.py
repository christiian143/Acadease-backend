
import logging
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from firebase_admin import auth
from google.api_core.exceptions import GoogleAPICallError
from google.cloud import firestore
from pydantic import BaseModel, Field

from email_service import send_cancellation_email
from firebase_config import db
from security import require_admin


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin/schedule",
    tags=["Admin - Schedule Manager"]
)

MANILA = ZoneInfo("Asia/Manila")

DEFAULT_SETTINGS = {
    "operating_days": [
        False, True, True, True, True, True, False
    ],
    "opens": "08:00",
    "lunch_start": "12:00",
    "lunch_end": "13:00",
    "closes": "17:00",
    "slot_minutes": 60,
    "default_capacity": 5
}

HOUR_FIELDS = (
    "opens",
    "lunch_start",
    "lunch_end",
    "closes"
)


# =====================================================
# MODELS
# =====================================================

class OfficeSettings(BaseModel):
    operating_days: list[bool]
    opens: str
    lunch_start: str
    lunch_end: str
    closes: str
    slot_minutes: int = 60


class DateCapacity(BaseModel):
    capacity: int = Field(ge=1, le=500)


class DateAvailability(BaseModel):
    disabled: bool
    reason: str = ""
    notes: str = ""
    confirm_cancellations: bool = False


class DateOfficeHours(BaseModel):
    opens: str | None = None
    lunch_start: str | None = None
    lunch_end: str | None = None
    closes: str | None = None
    reset: bool = False


# =====================================================
# GENERAL HELPERS
# =====================================================

def validate_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail="Invalid date. Use YYYY-MM-DD."
        ) from exc


def check_future_date(selected: date) -> None:
    if selected < datetime.now(MANILA).date():
        raise HTTPException(
            status_code=400,
            detail="Past dates cannot be modified."
        )


def parse_minutes(value: str) -> int:
    try:
        parsed = datetime.strptime(value, "%H:%M")
        return parsed.hour * 60 + parsed.minute
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=400,
            detail="Time must use HH:MM format."
        ) from exc


def validate_hours(hours: dict[str, str]) -> None:
    values = [
        parse_minutes(hours[field])
        for field in HOUR_FIELDS
    ]

    opening, lunch_start, lunch_end, closing = values

    if not (
        opening < lunch_start < lunch_end < closing
    ):
        raise HTTPException(
            status_code=400,
            detail="Office hours and lunch times are invalid."
        )

    if any(value % 60 != 0 for value in values):
        raise HTTPException(
            status_code=400,
            detail="Use whole-hour times such as 09:00."
        )


def get_settings() -> dict[str, Any]:
    snapshot = (
        db.collection("office_settings")
        .document("default")
        .get()
    )

    return {
        **DEFAULT_SETTINGS,
        **(snapshot.to_dict() or {})
    }


def is_operating_day(
    selected: date,
    settings: dict[str, Any]
) -> bool:
    index = (selected.weekday() + 1) % 7
    return settings["operating_days"][index]


def date_document(date_string: str):
    return db.collection("disabled_dates").document(
        date_string
    )


def date_hours_document(date_string: str):
    return db.collection("date_office_hours").document(
        date_string
    )


def get_date_hours(date_string: str) -> dict[str, str] | None:
    snapshot = date_hours_document(date_string).get()

    if not snapshot.exists:
        return None

    data = snapshot.to_dict() or {}

    if not all(
        isinstance(data.get(field), str)
        for field in HOUR_FIELDS
    ):
        return None

    return {
        field: data[field]
        for field in HOUR_FIELDS
    }


def effective_hours(
    selected: date,
    settings: dict[str, Any]
) -> dict[str, str]:
    hours = {
        field: settings[field]
        for field in HOUR_FIELDS
    }

    override = get_date_hours(selected.isoformat())

    if override:
        hours.update(override)

    return hours


def appointment_time_minutes(
    time_string: str
) -> int:
    try:
        parsed = datetime.strptime(
            time_string,
            "%I:%M %p"
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail="Appointment contains invalid time data."
        ) from exc

    return parsed.hour * 60 + parsed.minute


def time_fits_hours(
    time_string: str,
    hours: dict[str, str]
) -> bool:
    minute = appointment_time_minutes(time_string)

    opening = parse_minutes(hours["opens"])
    lunch_start = parse_minutes(hours["lunch_start"])
    lunch_end = parse_minutes(hours["lunch_end"])
    closing = parse_minutes(hours["closes"])

    overlaps_lunch = (
        minute < lunch_end
        and minute + 60 > lunch_start
    )

    return (
        opening <= minute
        and minute + 60 <= closing
        and not overlaps_lunch
    )


def confirmed_appointment_docs(selected: date):
    documents = (
        db.collection("appointments")
        .where(
            "student_requestDate",
            "==",
            selected.isoformat()
        )
        .stream()
    )

    return [
        document
        for document in documents
        if (document.to_dict() or {}).get("status")
        == "confirmed"
    ]


def confirmed_appointments_on(
    selected: date
) -> list[dict[str, Any]]:
    return [
        document.to_dict() or {}
        for document in confirmed_appointment_docs(selected)
    ]


def normalize_request_type(value: str) -> str:
    return " ".join(
        value.strip().casefold().split()
    )


def required_string(
    data: dict[str, Any],
    field: str
) -> str:
    value = data.get(field)

    if not isinstance(value, str) or not value.strip():
        raise HTTPException(
            status_code=409,
            detail=f"Appointment field '{field}' is invalid."
        )

    return value.strip()


def make_slot_id(
    date_string: str,
    time_string: str
) -> str:
    try:
        parsed = datetime.strptime(
            time_string,
            "%I:%M %p"
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail="Appointment has invalid time data."
        ) from exc

    return (
        f"{date_string}_"
        f"{parsed.strftime('%H-%M')}"
    )


# =====================================================
# STUDENT EMAIL LOOKUP
# =====================================================

def get_student_email(
    appointment: dict[str, Any]
) -> str:
    for field in ("student_email", "email"):
        value = appointment.get(field)

        if isinstance(value, str) and "@" in value:
            return value.strip()

    uid = appointment.get("student_uid")

    if not isinstance(uid, str) or not uid:
        return ""

    try:
        students = (
            db.collection("students")
            .where("uid", "==", uid)
            .limit(1)
            .stream()
        )

        for student in students:
            data = student.to_dict() or {}

            for field in ("student_email", "email"):
                value = data.get(field)

                if isinstance(value, str) and "@" in value:
                    return value.strip()

    except (GoogleAPICallError, ValueError, TypeError):
        logger.exception(
            "Could not retrieve student email from Firestore."
        )

    try:
        user = auth.get_user(uid)

        if user.email:
            return user.email.strip()

    except (auth.FirebaseAuthError, ValueError):
        logger.exception(
            "Could not retrieve Firebase Auth email."
        )

    return ""


# =====================================================
# CANCELLATION EMAIL
# =====================================================

def process_cancellation_email(
    appointment_id: str
) -> bool:
    appointment_ref = (
        db.collection("appointments")
        .document(appointment_id)
    )

    claim_transaction = db.transaction()

    @firestore.transactional
    def claim_email(txn):
        snapshot = appointment_ref.get(
            transaction=txn
        )

        if not snapshot.exists:
            return None

        appointment = snapshot.to_dict() or {}

        if appointment.get("status") != "cancelled":
            return None

        if appointment.get(
            "cancellation_email_status"
        ) not in ("pending", "failed"):
            return None

        txn.update(
            appointment_ref,
            {
                "cancellation_email_status": "sending",
                "cancellation_email_started_at":
                    firestore.SERVER_TIMESTAMP
            }
        )

        return appointment

    appointment = claim_email(claim_transaction)

    if appointment is None:
        return False

    recipient = get_student_email(appointment)

    if not recipient:
        appointment_ref.update({
            "cancellation_email_status": "failed",
            "cancellation_email_error":
                "No student email address found."
        })
        return False

    reference = appointment.get(
        "appointment_reference"
    )

    if not isinstance(reference, str) or not reference:
        reference = f"ACD-{appointment_id}"

    name = appointment.get("student_name")

    if not isinstance(name, str) or not name:
        name = "Student"

    reason = appointment.get(
        "cancellation_reason"
    )

    if not isinstance(reason, str) or not reason:
        reason = "Office Closure"

    notes = appointment.get("cancellation_notes")

    if not isinstance(notes, str):
        notes = ""

    try:
        result = send_cancellation_email(
            student_email=recipient,
            appointment_date=required_string(
                appointment,
                "student_requestDate"
            ),
            appointment_time=required_string(
                appointment,
                "student_requestTime"
            ),
            request_type=required_string(
                appointment,
                "student_requestType"
            ),
            appointment_reference=reference,
            reason=reason,
            notes=notes,
            student_name=name
        )

        appointment_ref.update({
            "cancellation_email_status": "sent",
            "cancellation_email_sent_at":
                firestore.SERVER_TIMESTAMP,
            "cancellation_email_error": ""
        })

        logger.info(
            "Cancellation email sent for %s: %s",
            appointment_id,
            result
        )

        return True

    except Exception as exc:
        logger.exception(
            "Cancellation email requires review: %s",
            appointment_id
        )

        appointment_ref.update({
            "cancellation_email_status": "needs_review",
            "cancellation_email_error": str(exc)[:300]
        })

        return False


# =====================================================
# CANCEL APPOINTMENT AND RELEASE BOOKING
# =====================================================

def cancel_one_appointment(
    appointment_id: str,
    reason: str,
    notes: str,
    admin_uid: str
) -> bool:
    appointment_ref = (
        db.collection("appointments")
        .document(appointment_id)
    )

    cancellation_transaction = db.transaction()

    @firestore.transactional
    def apply_cancellation(txn):
        snapshot = appointment_ref.get(
            transaction=txn
        )

        if not snapshot.exists:
            return False

        appointment = snapshot.to_dict() or {}

        if appointment.get("status") != "confirmed":
            return False

        date_string = required_string(
            appointment, "student_requestDate"
        )
        time_string = required_string(
            appointment, "student_requestTime"
        )
        uid = required_string(
            appointment, "student_uid"
        )
        request_type = required_string(
            appointment, "student_requestType"
        )

        slot_id = appointment.get("slot_id")

        if not isinstance(slot_id, str) or not slot_id:
            slot_id = make_slot_id(
                date_string,
                time_string
            )

        slot_ref = (
            db.collection("appointment_slots")
            .document(slot_id)
        )

        daily_ref = (
            db.collection("student_daily_bookings")
            .document(f"{uid}_{date_string}")
        )

        slot_snapshot = slot_ref.get(
            transaction=txn
        )
        daily_snapshot = daily_ref.get(
            transaction=txn
        )

        slot_data = slot_snapshot.to_dict() or {}
        daily_data = daily_snapshot.to_dict() or {}

        count = slot_data.get("booked_count", 0)
        times = daily_data.get("booked_times", [])
        types = daily_data.get("booked_types", [])

        if (
            not slot_snapshot.exists
            or type(count) is not int
            or count < 1
        ):
            raise HTTPException(
                status_code=409,
                detail="Slot counter is inconsistent."
            )

        if (
            not daily_snapshot.exists
            or not isinstance(times, list)
            or not isinstance(types, list)
        ):
            raise HTTPException(
                status_code=409,
                detail="Student daily booking data is invalid."
            )

        normalized_type = normalize_request_type(
            request_type
        )

        if (
            time_string not in times
            or normalized_type not in types
        ):
            raise HTTPException(
                status_code=409,
                detail="Student booking restrictions are inconsistent."
            )

        new_times = times.copy()
        new_types = types.copy()

        new_times.remove(time_string)
        new_types.remove(normalized_type)

        txn.update(
            appointment_ref,
            {
                "status": "cancelled",
                "cancellation_reason": reason,
                "cancellation_notes": notes,
                "cancelled_by": admin_uid,
                "cancelled_at":
                    firestore.SERVER_TIMESTAMP,
                "updated_at":
                    firestore.SERVER_TIMESTAMP,
                "cancellation_email_status": "pending",
                "cancellation_email_error": ""
            }
        )

        txn.update(
            slot_ref,
            {"booked_count": count - 1}
        )

        txn.update(
            daily_ref,
            {
                "booked_times": new_times,
                "booked_types": new_types
            }
        )

        return True

    return apply_cancellation(
        cancellation_transaction
    )


# =====================================================
# GET WEEKLY OFFICE SETTINGS
# =====================================================

@router.get("/settings")
def read_office_settings(
    _admin=Depends(require_admin)
):
    return get_settings()


# =====================================================
# SAVE WEEKLY OFFICE SETTINGS
# =====================================================

@router.put("/settings")
def save_office_settings(
    data: OfficeSettings,
    _admin=Depends(require_admin)
):
    if (
        len(data.operating_days) != 7
        or not all(
            isinstance(day, bool)
            for day in data.operating_days
        )
    ):
        raise HTTPException(
            status_code=400,
            detail="Exactly 7 valid operating days are required."
        )

    if not any(data.operating_days):
        raise HTTPException(
            status_code=400,
            detail="Select at least one operating day."
        )

    if data.slot_minutes != 60:
        raise HTTPException(
            status_code=400,
            detail="Appointment slots must be 60 minutes."
        )

    new_hours = {
        field: getattr(data, field)
        for field in HOUR_FIELDS
    }

    validate_hours(new_hours)

    existing = get_settings()
    now = datetime.now(MANILA)

    for document in db.collection("appointments").stream():
        appointment = document.to_dict() or {}

        if appointment.get("status") != "confirmed":
            continue

        date_value = appointment.get(
            "student_requestDate"
        )
        time_value = appointment.get(
            "student_requestTime"
        )

        if (
            not isinstance(date_value, str)
            or not isinstance(time_value, str)
        ):
            continue

        try:
            booked_date = date.fromisoformat(
                date_value
            )
            booked_time = datetime.strptime(
                time_value, "%I:%M %p"
            ).time()
        except ValueError:
            continue

        booked_at = datetime.combine(
            booked_date,
            booked_time,
            tzinfo=MANILA
        )

        if booked_at <= now:
            continue

        day_index = (
            booked_date.weekday() + 1
        ) % 7

        # Dates with special hours keep their override.
        actual_hours = (
            get_date_hours(date_value)
            or new_hours
        )

        if (
            not data.operating_days[day_index]
            or not time_fits_hours(
                time_value,
                actual_hours
            )
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "These changes conflict with future "
                    "confirmed appointments."
                )
            )

    updated = {
        **existing,
        "operating_days": data.operating_days,
        **new_hours,
        "slot_minutes": 60
    }

    db.collection("office_settings").document(
        "default"
    ).set(updated)

    return {
        "message": "Office hours saved successfully.",
        **updated
    }


# =====================================================
# GET DATE SETTINGS
# =====================================================

@router.get("/dates")
def read_date_settings(
    _admin=Depends(require_admin)
):
    dates: dict[str, dict[str, Any]] = {}

    for document in db.collection(
        "disabled_dates"
    ).stream():
        data = document.to_dict() or {}

        dates[document.id] = {
            "disabled": data.get("disabled", False),
            "reason": data.get("reason", ""),
            "notes": data.get("notes", "")
        }

    for document in db.collection(
        "date_slot_settings"
    ).stream():
        data = document.to_dict() or {}

        dates.setdefault(document.id, {})

        capacity = data.get("capacity")

        if type(capacity) is int and capacity > 0:
            dates[document.id]["capacity"] = capacity

    # NEW: Include individual date office hours.
    for document in db.collection(
        "date_office_hours"
    ).stream():
        data = document.to_dict() or {}

        if all(
            isinstance(data.get(field), str)
            for field in HOUR_FIELDS
        ):
            dates.setdefault(document.id, {})

            dates[document.id]["office_hours"] = {
                field: data[field]
                for field in HOUR_FIELDS
            }

    return {"dates": dates}


# =====================================================
# NEW: SAVE DATE-SPECIFIC OFFICE HOURS
# =====================================================

@router.put("/dates/{date_string}/hours")
def save_date_office_hours(
    date_string: str,
    data: DateOfficeHours,
    _admin=Depends(require_admin)
):
    selected = validate_date(date_string)
    check_future_date(selected)

    settings = get_settings()

    if not is_operating_day(selected, settings):
        raise HTTPException(
            status_code=409,
            detail=(
                "This date is not a regular operating day."
            )
        )

    disabled_data = (
        date_document(date_string).get().to_dict()
        or {}
    )

    if (
        disabled_data.get("disabled") is True):
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot edit office hours on a disabled date."
            )
        )

    if (
        disabled_data.get(
        "cancellation_processing"
    ) is True):
        raise HTTPException(
            status_code=409,
            detail="Date closure is being processed."
        )

    if data.reset:
        proposed_hours = {
            field: settings[field]
            for field in HOUR_FIELDS
        }
    else:
        proposed_hours = {}

        for field in HOUR_FIELDS:
            value = getattr(data, field)

            if not isinstance(value, str):
                raise HTTPException(
                    status_code=400,
                    detail=f"Please provide {field}."
                )

            proposed_hours[field] = value.strip()

    validate_hours(proposed_hours)

    # Check existing confirmed appointments before
    # changing or resetting this date's hours.
    for document in confirmed_appointment_docs(selected):
        appointment = document.to_dict() or {}

        time_value = appointment.get(
            "student_requestTime"
        )

        if not isinstance(time_value, str):
            raise HTTPException(
                status_code=409,
                detail=(
                    "A confirmed appointment has "
                    "invalid time information."
                )
            )

        if not time_fits_hours(
            time_value,
            proposed_hours
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Cannot change these office hours "
                    "because an existing confirmed "
                    f"appointment is booked at {time_value}."
                )
            )

    hours_ref = date_hours_document(date_string)

    if data.reset:
        hours_ref.delete()

        return {
            "message": "Regular office hours restored.",
            "date": date_string,
            "reset": True,
            "office_hours": None,
            "effective_hours": proposed_hours
        }

    hours_ref.set({
        **proposed_hours,
        "updated_at": firestore.SERVER_TIMESTAMP
    })

    return {
        "message": "Date-specific office hours saved.",
        "date": date_string,
        "reset": False,
        "office_hours": proposed_hours,
        "effective_hours": proposed_hours
    }


# =====================================================
# SAVE DATE CAPACITY
# =====================================================

@router.put("/dates/{date_string}/capacity")
def save_date_capacity(
    date_string: str,
    data: DateCapacity,
    _admin=Depends(require_admin)
):
    selected = validate_date(date_string)
    check_future_date(selected)

    confirmed = confirmed_appointments_on(selected)

    bookings_per_time: dict[str, int] = {}

    for appointment in confirmed:
        time_value = appointment.get(
            "student_requestTime"
        )

        if not isinstance(time_value, str):
            continue

        bookings_per_time[time_value] = (
            bookings_per_time.get(time_value, 0) + 1
        )

    largest_count = max(
        bookings_per_time.values(),
        default=0
    )

    if data.capacity < largest_count:
        raise HTTPException(
            status_code=409,
            detail=(
                "Capacity cannot be lower than "
                "existing confirmed bookings."
            )
        )

    db.collection("date_slot_settings").document(
        date_string
    ).set(
        {"capacity": data.capacity},
        merge=True
    )

    return {
        "message": "Date capacity saved.",
        "date": date_string,
        "capacity": data.capacity
    }


# =====================================================
# CHECK AFFECTED APPOINTMENTS
# =====================================================

@router.get(
    "/dates/{date_string}/affected-appointments"
)
def check_affected_appointments(
    date_string: str,
    _admin=Depends(require_admin)
):
    selected = validate_date(date_string)
    check_future_date(selected)

    count = len(
        confirmed_appointment_docs(selected)
    )

    return {
        "date": date_string,
        "affected_count": count,
        "requires_confirmation": count > 0,
        "message": (
            f"{count} confirmed appointment(s) "
            "will be cancelled if this date is disabled."
        )
    }


# =====================================================
# TRANSACTIONAL DATE CLOSURE LOCK
# =====================================================

def begin_date_closure(
    date_string: str,
    reason: str,
    notes: str
) -> None:
    document_ref = date_document(date_string)

    closure_transaction = db.transaction()

    @firestore.transactional
    def acquire_closure(txn):
        snapshot = document_ref.get(
            transaction=txn
        )

        current = snapshot.to_dict() or {}

        if (
            current.get(
            "cancellation_processing"
        ) is True):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Another cancellation operation "
                    "is processing this date."
                )
            )

        if (
            current.get(
            "cancellation_incomplete"
        ) is True):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Previous cancellations are incomplete. "
                    "Resolve them before continuing."
                )
            )

        txn.set(
            document_ref,
            {
                "disabled": True,
                "reason": reason,
                "notes": notes,
                "cancellation_processing": True,
                "cancellation_incomplete": False,
                "cancellation_errors": [],
                "updated_at":
                    firestore.SERVER_TIMESTAMP
            },
            merge=True
        )

    acquire_closure(closure_transaction)


# =====================================================
# ENABLE / DISABLE DATE
# =====================================================

@router.put("/dates/{date_string}/availability")
def update_date_availability(
    date_string: str,
    data: DateAvailability,
    admin: dict[str, Any] = Depends(require_admin)
):
    selected = validate_date(date_string)
    check_future_date(selected)

    settings = get_settings()

    if (
        data.disabled
        and not is_operating_day(
            selected,
            settings
        )
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "This date is already closed "
                "by the regular office schedule."
            )
        )

    reason = data.reason.strip()
    notes = data.notes.strip()

    if data.disabled and not reason:
        raise HTTPException(
            status_code=400,
            detail="Please provide a closure reason."
        )

    date_ref = date_document(date_string)

    # =================================================
    # ENABLE DATE
    # =================================================

    if not data.disabled:
        enable_transaction = db.transaction()

        @firestore.transactional
        def enable_date(txn):
            snapshot = date_ref.get(
                transaction=txn
            )

            current = snapshot.to_dict() or {}

            if (
                current.get(
                    "cancellation_processing"
                ) is True
                or current.get(
                    "cancellation_incomplete"
                ) is True
            ):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "This date cannot be reopened "
                        "until cancellation processing "
                        "is complete."
                    )
                )

            txn.set(
                date_ref,
                {
                    "disabled": False,
                    "reason": "",
                    "notes": "",
                    "updated_at":
                        firestore.SERVER_TIMESTAMP
                },
                merge=True
            )

        enable_date(enable_transaction)

        return {
            "message": "Date enabled successfully.",
            "date": date_string,
            "disabled": False,
            "cancelled_appointments": 0,
            "emails_sent": 0,
            "emails_failed": 0
        }

    # =================================================
    # CHECK CONFIRMED APPOINTMENTS
    # =================================================

    confirmed_docs = confirmed_appointment_docs(
        selected
    )

    affected_count = len(confirmed_docs)

    if (
        affected_count > 0
        and not data.confirm_cancellations
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "CONFIRM_CANCELLATIONS",
                "message": (
                    "This date has confirmed appointments. "
                    "Confirm to cancel affected bookings."
                ),
                "affected_count": affected_count,
                "date": date_string
            }
        )

    # =================================================
    # DISABLE DATE
    # =================================================

    begin_date_closure(
        date_string,
        reason,
        notes
    )

    cancelled_count = 0
    emails_sent = 0
    emails_failed = 0

    cancellation_errors: list[str] = []

    # Query again after blocking new bookings.
    confirmed_docs = confirmed_appointment_docs(
        selected
    )

    for document in confirmed_docs:
        try:
            cancelled = cancel_one_appointment(
                appointment_id=document.id,
                reason=reason,
                notes=notes,
                admin_uid=admin["uid"]
            )

            if cancelled:
                cancelled_count += 1

        except (
            HTTPException,
            GoogleAPICallError,
            ValueError,
            RuntimeError
        ):
            logger.exception(
                "Unable to cancel appointment %s",
                document.id
            )

            cancellation_errors.append(
                document.id
            )

    # =================================================
    # HANDLE INCOMPLETE CANCELLATIONS
    # =================================================

    if cancellation_errors:
        date_ref.set(
            {
                "cancellation_processing": False,
                "cancellation_incomplete": True,
                "cancellation_errors":
                    cancellation_errors,
                "updated_at":
                    firestore.SERVER_TIMESTAMP
            },
            merge=True
        )

        raise HTTPException(
            status_code=409,
            detail={
                "code": "CANCELLATION_INCOMPLETE",
                "message": (
                    "Date is disabled, but some "
                    "appointments could not be cancelled."
                ),
                "cancelled_count": cancelled_count,
                "failed_appointment_ids":
                    cancellation_errors
            }
        )

    # =================================================
    # SEND CANCELLATION EMAILS
    # =================================================

    appointment_docs = (
        db.collection("appointments")
        .where(
            "student_requestDate",
            "==",
            date_string
        )
        .stream()
    )

    for document in appointment_docs:
        appointment = document.to_dict() or {}

        if appointment.get("status") != "cancelled":
            continue

        email_status = appointment.get(
            "cancellation_email_status"
        )

        if email_status not in ("pending", "failed"):
            continue

        success = process_cancellation_email(
            document.id
        )

        if success:
            emails_sent += 1
        else:
            emails_failed += 1

    # =================================================
    # FINISH CLOSURE
    # =================================================

    date_ref.set(
        {
            "cancellation_processing": False,
            "cancellation_incomplete": False,
            "cancellation_errors": [],
            "last_cancellation_count":
                cancelled_count,
            "updated_at":
                firestore.SERVER_TIMESTAMP
        },
        merge=True
    )

    return {
        "message": "Date disabled successfully.",
        "date": date_string,
        "disabled": True,
        "cancelled_appointments": cancelled_count,
        "emails_sent": emails_sent,
        "emails_failed": emails_failed,
        "notification_status": (
            "completed"
            if emails_failed == 0
            else "some_notifications_failed"
        )
    }
