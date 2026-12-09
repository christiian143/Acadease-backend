import logging
import hmac
import secrets
from datetime import date, datetime, time
from typing import Any, Literal
from zoneinfo import ZoneInfo

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
)
from firebase_admin import auth
from google.cloud import firestore
from pydantic import BaseModel, Field

from email_service import (
    get_assigned_window,
    send_appointment_email,
)
from firebase_config import db
from security import get_current_user, require_admin


# =====================================================
# CONFIGURATION
# =====================================================

logger = logging.getLogger(__name__)
router = APIRouter()

MANILA = ZoneInfo("Asia/Manila")
REFERENCE_PREFIX = "ACD-"
REFERENCE_DIGITS = 10
REFERENCE_RESERVATIONS_COLLECTION = "appointment_reference_reservations"
MAX_REFERENCE_ATTEMPTS = 12

DEFAULT_SETTINGS = {
    "operating_days": [
        False, True, True, True, True, True, False
    ],
    "opens": "08:00",
    "lunch_start": "12:00",
    "lunch_end": "13:00",
    "closes": "17:00",
    "slot_minutes": 60,
    "default_capacity": 5,
}

HOUR_FIELDS = (
    "opens",
    "lunch_start",
    "lunch_end",
    "closes",
)


# =====================================================
# REQUEST MODELS
# =====================================================

class Appointment(BaseModel):
    student_requestType: str = Field(min_length=1)
    student_requestTime: str
    student_requestDate: str
    remarks: str = Field(default="", max_length=500)
    purpose_of_request: str = Field(default="", max_length=500)
    additional_instructions: str = Field(default="", max_length=1000)
    attendee_type: Literal["student", "representative"] = "student"
    representative_name: str = Field(default="", max_length=150)


class AppointmentStatusUpdate(BaseModel):
    status: Literal["completed", "missed"]
    appointment_reference: str | None = Field(default=None, max_length=160)

class AppointmentCancellation(BaseModel):
    reason: str = ""


# =====================================================
# APPOINTMENT REFERENCE HELPERS
# =====================================================


def make_appointment_reference(appointment_id: str) -> str:
    return f"{REFERENCE_PREFIX}{appointment_id}"

# GENERATES REFERENCE ID
def generate_numeric_reference() -> str:

    number = secrets.randbelow(9_000_000_000) + 1_000_000_000
    return f"{REFERENCE_PREFIX}{number}"


class AppointmentReferenceCollision(Exception):
    """A generated numeric reference is already reserved."""


def reference_reservation_ref(reference: str):

    return db.collection(REFERENCE_RESERVATIONS_COLLECTION).document(reference)


def get_appointment_id_from_reference(reference_id: str) -> str:
    reference = reference_id.strip()

    if not reference.startswith(REFERENCE_PREFIX):
        raise HTTPException(
            status_code=400,
            detail="Invalid appointment reference format",
        )

    appointment_id = reference[len(REFERENCE_PREFIX):]

    if (
        not appointment_id
        or "/" in appointment_id
        or len(appointment_id) > 128
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid appointment reference ID",
        )

    return appointment_id


# =====================================================
# EXPIRATION HELPERS (PHILIPPINE TIME)
# =====================================================

def is_appointment_expired(appointment_data: dict[str, Any]) -> bool:

    try:
        scheduled_day = date.fromisoformat(
            appointment_data["student_requestDate"]
        )
    except (KeyError, ValueError, TypeError):
        logger.warning("Appointment has an invalid date; cannot expire it")
        return False

    return datetime.now(MANILA).date() > scheduled_day


def mark_expired_appointment_missed(appointment_ref) -> bool:

    transaction = db.transaction()

    @firestore.transactional
    def update_if_expired(tx):
        snapshot = appointment_ref.get(transaction=tx)
        if not snapshot.exists:
            return False
        data = snapshot.to_dict() or {}
        if data.get("status") != "confirmed" or not is_appointment_expired(data):
            return False
        tx.update(appointment_ref, {
            "status": "missed",
            "updated_by": "system_expiration",
            "updated_at": firestore.SERVER_TIMESTAMP,
            "missed_reason": "Appointment day ended without completion",
        })
        return True

    return update_if_expired(transaction)


def reconcile_expired_appointments(documents) -> list[dict[str, Any]]:

    results = []
    for doc in documents:
        data = doc.to_dict() or {}
        if data.get("status") == "confirmed" and is_appointment_expired(data):
            mark_expired_appointment_missed(doc.reference)
            # Read the final state, including concurrent admin updates.
            data = doc.reference.get().to_dict() or {}
        data["appointment_id"] = doc.id
        data.setdefault("appointment_reference", make_appointment_reference(doc.id))
        results.append(data)
    return results


# =====================================================
# FIRESTORE REFERENCES
# =====================================================

def office_settings_ref():
    return db.collection("office_settings").document("default")


def disabled_date_ref(selected_date: date):
    return db.collection("disabled_dates").document(
        selected_date.isoformat()
    )


def date_capacity_ref(selected_date: date):
    return db.collection("date_slot_settings").document(
        selected_date.isoformat()
    )


def date_office_hours_ref(selected_date: date):

    return db.collection("date_office_hours").document(
        selected_date.isoformat()
    )


def make_slot_id(selected_date: date, selected_time: time) -> str:
    return (
        f"{selected_date.isoformat()}_"
        f"{selected_time.strftime('%H-%M')}"
    )


def make_student_day_id(uid: str, selected_date: date) -> str:
    return f"{uid}_{selected_date.isoformat()}"


def normalize_request_type(request_type: str) -> str:
    return " ".join(request_type.strip().casefold().split())


# =====================================================
# OFFICE HOURS VALIDATION
# =====================================================

def parse_office_time(value: str) -> int:
    try:
        parsed = datetime.strptime(value, "%H:%M")
        return parsed.hour * 60 + parsed.minute

    except (ValueError, TypeError):
        raise HTTPException(
            status_code=503,
            detail="Office schedule configuration is invalid",
        ) from None


def validate_office_settings(
    saved: dict[str, Any]
) -> dict[str, Any]:

    settings = {
        **DEFAULT_SETTINGS,
        **saved,
    }

    days = settings.get("operating_days")

    if (
        not isinstance(days, list)
        or len(days) != 7
        or not all(isinstance(day, bool) for day in days)
        or not any(days)
    ):
        raise HTTPException(
            status_code=503,
            detail="Operating days configuration is invalid",
        )

    if settings.get("slot_minutes") != 60:
        raise HTTPException(
            status_code=503,
            detail="Appointment interval configuration is invalid",
        )

    opening = parse_office_time(settings["opens"])
    lunch_start = parse_office_time(settings["lunch_start"])
    lunch_end = parse_office_time(settings["lunch_end"])
    closing = parse_office_time(settings["closes"])

    if not (
        opening < lunch_start < lunch_end < closing
    ):
        raise HTTPException(
            status_code=503,
            detail="Office hours configuration is invalid",
        )

    if any(
        minute % 60 != 0
        for minute in (
            opening,
            lunch_start,
            lunch_end,
            closing,
        )
    ):
        raise HTTPException(
            status_code=503,
            detail="Office hours must use whole-hour intervals",
        )

    capacity = settings.get("default_capacity")

    if (
        not isinstance(capacity, int)
        or isinstance(capacity, bool)
        or capacity < 1
    ):
        raise HTTPException(
            status_code=503,
            detail="Default slot capacity is invalid",
        )

    return settings


def load_office_settings() -> dict[str, Any]:
    snapshot = office_settings_ref().get()

    return validate_office_settings(
        snapshot.to_dict() or {}
    )


# =====================================================
# DATE-SPECIFIC OFFICE HOURS
# =====================================================

def apply_date_office_hours(
    regular_settings: dict[str, Any],
    override_data: dict[str, Any],
) -> dict[str, Any]:


    settings = dict(regular_settings)

    if not override_data:
        return settings

    # A date without custom hours uses the
    # regular office schedule.
    #
    # A saved override must contain all four fields.
    # Reject incomplete data rather than silently
    # applying a schedule that might be incorrect.

    if not all(
        isinstance(override_data.get(field), str)
        for field in HOUR_FIELDS
    ):
        raise HTTPException(
            status_code=503,
            detail=(
                "Date-specific office hours "
                "configuration is invalid"
            ),
        )

    for field in HOUR_FIELDS:
        settings[field] = override_data[field]

    return validate_office_settings(settings)


def load_effective_office_settings(
    selected_date: date,
    regular_settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Read ONLY the override belonging to selected_date.

    Example:
      Nov 20: custom 09:00
      Nov 23: no override -> regular 08:00
    """

    if regular_settings is None:
        regular_settings = load_office_settings()

    snapshot = date_office_hours_ref(selected_date).get()

    override_data = snapshot.to_dict() or {}

    return apply_date_office_hours(
        regular_settings,
        override_data,
    )


# =====================================================
# SCHEDULE HELPERS
# =====================================================

def is_operating_day(
    selected_date: date,
    settings: dict[str, Any],
) -> bool:

    # Python: Monday=0, Sunday=6
    # Flutter: Sunday=0, Saturday=6

    index = (selected_date.weekday() + 1) % 7

    return settings["operating_days"][index]


def get_available_hours(
    settings: dict[str, Any]
) -> list[int]:

    opening = parse_office_time(settings["opens"])
    lunch_start = parse_office_time(settings["lunch_start"])
    lunch_end = parse_office_time(settings["lunch_end"])
    closing = parse_office_time(settings["closes"])

    available = []

    for minute in range(opening, closing, 60):
        slot_end = minute + 60

        if slot_end > closing:
            continue

        overlaps_lunch = (
            minute < lunch_end
            and slot_end > lunch_start
        )

        if overlaps_lunch:
            continue

        available.append(minute // 60)

    return available


def get_date_capacity(
    settings: dict[str, Any],
    capacity_data: dict[str, Any],
) -> int:

    capacity = capacity_data.get(
        "capacity",
        settings["default_capacity"],
    )

    if (
        not isinstance(capacity, int)
        or isinstance(capacity, bool)
        or capacity < 1
    ):
        raise HTTPException(
            status_code=503,
            detail="Date slot capacity is invalid",
        )

    return capacity


def validate_schedule(
    date_value: str,
    time_value: str,
    settings: dict[str, Any],
    disabled_data: dict[str, Any],
) -> tuple[date, time]:

    try:
        selected_date = date.fromisoformat(date_value)

    except (ValueError, TypeError):
        raise HTTPException(
            status_code=400,
            detail="Date must use YYYY-MM-DD format",
        ) from None

    try:
        selected_time = datetime.strptime(
            time_value.strip(),
            "%I:%M %p",
        ).time()

    except (ValueError, TypeError, AttributeError):
        raise HTTPException(
            status_code=400,
            detail="Time must use HH:MM AM/PM format",
        ) from None

    if not is_operating_day(selected_date, settings):
        raise HTTPException( status_code=409, detail="Registrar is closed on the selected day",)

    if (
        disabled_data.get("disabled") is True):
        raise HTTPException(
            status_code=409,
            detail="Appointments are unavailable on this date",
        )

    available_hours = get_available_hours(settings)

    if (
        selected_time.hour not in available_hours
        or selected_time.minute != 0
        or selected_time.second != 0
    ):
        raise HTTPException(
            status_code=409,
            detail="Selected appointment time is unavailable",
        )

    selected_datetime = datetime.combine(
        selected_date,
        selected_time,
        tzinfo=MANILA,
    )

    if selected_datetime <= datetime.now(MANILA):
        raise HTTPException(
            status_code=400,
            detail="Cannot book an appointment in the past",
        )

    return selected_date, selected_time


def validate_slot_counter(
    slot_data: dict[str, Any]
) -> int:

    booked_count = slot_data.get("booked_count", 0)

    if (
        not isinstance(booked_count, int)
        or isinstance(booked_count, bool)
        or booked_count < 0
    ):
        raise HTTPException(
            status_code=503,
            detail="Appointment slot data is invalid",
        )

    return booked_count


# =====================================================
# STUDENT ACCOUNT
# =====================================================

def get_student_account(uid: str) -> dict[str, Any]:

    students = (
        db.collection("students")
        .where("uid", "==", uid)
        .limit(1)
        .stream()
    )

    for student_doc in students:
        student_data = student_doc.to_dict() or {}

        if student_data.get("registration_status") != "active":
            raise HTTPException(
                status_code=403,
                detail="Student account is not active",
            )

        if student_data.get("student_id") != student_doc.id:
            raise HTTPException(
                status_code=403,
                detail="Student account information is inconsistent",
            )

        return student_data

    raise HTTPException(
        status_code=403,
        detail="Student account not found",
    )


# =====================================================
# EMAIL HELPERS
# =====================================================

def get_student_email(
    uid: str,
    student_data: dict[str, Any],
) -> str | None:

    for field_name in ("student_email", "email"):
        email = student_data.get(field_name)

        if isinstance(email, str) and email.strip():
            return email.strip()

    try:
        firebase_user = auth.get_user(uid)
        auth_email = firebase_user.email

        if isinstance(auth_email, str) and auth_email.strip():
            return auth_email.strip()

    except (
            Exception):
        logger.exception(
            "Failed to retrieve student email "
            "from Firebase Authentication"
        )

    logger.warning(
        "No email found for student UID %s",
        uid,
    )

    return None


def send_confirmation_safely(
    student_email: str,
    appointment_date: str,
    appointment_time: str,
    request_type: str,
    appointment_reference: str,
) -> None:

    try:
        result = send_appointment_email(
            student_email=student_email,
            appointment_date=appointment_date,
            appointment_time=appointment_time,
            request_type=request_type,
            appointment_reference=appointment_reference,
        )

        logger.info(
            "Gmail confirmation sent: %s",
            result,
        )

    except (
            Exception):
        logger.exception( "Failed to send appointment confirmation")

# =====================================================
# APPOINTMENT NOTIFICATIONS
# =====================================================

NOTIFICATIONS_COLLECTION = "notifications"


def create_appointment_notification(
    transaction,
    appointment_id: str,
    student_uid: str,
    notification_type: str,
    title: str,
    message: str,
):
    """
    Create one notification per appointment event.

    Called inside a Firestore transaction so that
    appointment changes and notifications are
    committed together.
    """

    notification_id = (
        f"{notification_type}_{appointment_id}"
    )

    notification_ref = (
        db.collection(NOTIFICATIONS_COLLECTION)
        .document(notification_id)
    )

    transaction.set(
        notification_ref,
        {
            "notification_id": notification_id,
            "type": notification_type,
            "title": title,
            "message": message,
            "recipient_type": "student",
            "recipient_uid": student_uid,
            "appointment_id": appointment_id,
            "announcement_id": None,
            "is_active": True,
            "created_at": firestore.SERVER_TIMESTAMP,
            "updated_at": firestore.SERVER_TIMESTAMP,
        },
    )

    # ==========================================
    # CREATE BOOKING CONFIRMATION NOTIFICATION
    # ==========================================




# =====================================================
# CREATE APPOINTMENT
# =====================================================

@router.post(
    "/appointments",
    status_code=201,
    tags=["Appointments"],
)
def create_appointment(
    data: Appointment,
    background_tasks: BackgroundTasks,
    user: dict[str, Any] = Depends(get_current_user),
):

    uid = user["uid"]

    if (
        user.get("admin") is True):
        raise HTTPException(status_code=403, detail="Student account required",)

    student_data = get_student_account(uid)

    request_type = data.student_requestType.strip()

    if not request_type:
        raise HTTPException(
            status_code=400,
            detail="Request type cannot be empty",
        )


    # Automatically assign the registrar window.
    # Students do not need to choose Window 3 or Window 4.

    if request_type.casefold() == "other registrar concerns":
        assigned_window = 3
        request_type = "Other Registrar Concerns"
    else:
        try:
            assigned_window = get_assigned_window(request_type)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Invalid registrar service. "
                    "Please select a service from the list."
                ),
            ) from None


    try:
        selected_date = date.fromisoformat(
            data.student_requestDate
        )

    except (ValueError, TypeError):
        raise HTTPException(
            status_code=400,
            detail="Date must use YYYY-MM-DD format",
        ) from None

    try:
        selected_time = datetime.strptime(
            data.student_requestTime.strip(),
            "%I:%M %p",
        ).time()

    except (ValueError, TypeError, AttributeError):
        raise HTTPException(
            status_code=400,
            detail="Time must use HH:MM AM/PM format",
        ) from None

    normalized_time = selected_time.strftime("%I:%M %p")
    normalized_type = normalize_request_type(request_type)
    student_remarks = data.remarks.strip()
    purpose_of_request = data.purpose_of_request.strip()
    additional_instructions = data.additional_instructions.strip()
    attendee_type = data.attendee_type
    representative_name = data.representative_name.strip()

    slot_id = make_slot_id(selected_date, selected_time)
    student_day_id = make_student_day_id(uid, selected_date)

    # Firestore references

    settings_ref = office_settings_ref()
    disabled_ref = disabled_date_ref(selected_date)
    capacity_ref = date_capacity_ref(selected_date)

    # This is the override for the requested date ONLY.
    hours_ref = date_office_hours_ref(selected_date)

    slot_ref = db.collection("appointment_slots").document(
        slot_id
    )

    student_day_ref = db.collection(
        "student_daily_bookings"
    ).document(student_day_id)

    appointment_ref = db.collection(
        "appointments"
    ).document()

    # Generated and reserved atomically in the booking transaction.
    # Existing appointments keep their original references.

    student_email = get_student_email(
        uid=uid,
        student_data=student_data,
    )

    appointment_data = {
        "student_email": student_email or "",
        "student_id": student_data["student_id"],
        "student_name": student_data["student_name"],
        "student_course": student_data["student_course"],
        "student_uid": uid,

        "student_requestType": request_type,
        "student_requestTime": normalized_time,
        "student_requestDate": selected_date.isoformat(),

        "remarks": student_remarks,
        "purpose_of_request": purpose_of_request,
        "additional_instructions": additional_instructions,
        "attendee_type": attendee_type,
        "representative_name": representative_name if attendee_type == "representative" else "",
        "id_expires_on": selected_date.isoformat(),
        "assigned_window": assigned_window,

        "slot_id": slot_id,
        "status": "confirmed",
        "created_at": firestore.SERVER_TIMESTAMP,
    }

    # =================================================
    # FIRESTORE TRANSACTION
    # =================================================

    @firestore.transactional
    def reserve_appointment(transaction, appointment_reference):

        # All reads happen before writes.

        settings_snapshot = settings_ref.get(
            transaction=transaction
        )

        disabled_snapshot = disabled_ref.get(
            transaction=transaction
        )

        capacity_snapshot = capacity_ref.get(
            transaction=transaction
        )

        hours_snapshot = hours_ref.get(
            transaction=transaction
        )

        slot_snapshot = slot_ref.get(
            transaction=transaction
        )

        daily_snapshot = student_day_ref.get(
            transaction=transaction
        )

        # A reference reservation is a unique document, so concurrent
        # bookings cannot commit the same random reference.
        # Prevents reuse.
        reservation_ref = reference_reservation_ref(appointment_reference)
        reservation_snapshot = reservation_ref.get(transaction=transaction)
        if reservation_snapshot.exists:
            raise AppointmentReferenceCollision()

        # CHECK 1: REGULAR SETTINGS

        regular_settings = validate_office_settings(
            settings_snapshot.to_dict() or {}
        )

        # CHECK 2: CUSTOM HOURS FOR THIS DATE

        effective_settings = apply_date_office_hours(
            regular_settings,
            hours_snapshot.to_dict() or {},
        )

        disabled_data = disabled_snapshot.to_dict() or {}
        capacity_data = capacity_snapshot.to_dict() or {}

        # CHECK 3: VALIDATE REQUESTED SLOT
        #
        # A custom 09:00 opening rejects an 08:00 booking.
        # Dates without overrides use the regular opening.

        validate_schedule(
            selected_date.isoformat(),
            normalized_time,
            effective_settings,
            disabled_data,
        )

        # CHECK 4: DATE CAPACITY

        capacity = get_date_capacity(
            effective_settings,
            capacity_data,
        )

        slot_data = slot_snapshot.to_dict() or {}

        booked_count = validate_slot_counter(slot_data)

        if booked_count >= capacity:
            raise HTTPException(
                status_code=409,
                detail="This appointment time slot is fully booked",
            )

        # CHECK 5: STUDENT'S EXISTING BOOKINGS

        daily_data = daily_snapshot.to_dict() or {}

        booked_times = daily_data.get("booked_times", [])
        booked_types = daily_data.get("booked_types", [])

        if (
            not isinstance(booked_times, list)
            or not isinstance(booked_types, list)
        ):
            raise HTTPException(
                status_code=409,
                detail="Student booking data is invalid",
            )

        if normalized_time in booked_times:
            raise HTTPException(
                status_code=409,
                detail="You already have an appointment at this hour",
            )

        if normalized_type in booked_types:
            raise HTTPException(
                status_code=409,
                detail="You already requested this service today",
            )

        # CHECK 6: UPDATE SLOT COUNTER

        transaction.set(
            slot_ref,
            {
                "date": selected_date.isoformat(),
                "time": normalized_time,
                "booked_count": booked_count + 1,
                "capacity": capacity,
            },
        )

        # CHECK 7: UPDATE STUDENT DAILY BOOKINGS

        transaction.set(
            student_day_ref,
            {
                "student_uid": uid,
                "date": selected_date.isoformat(),
                "booked_times": booked_times + [normalized_time],
                "booked_types": booked_types + [normalized_type],
            },
        )

        # CHECK 8: RESERVE REFERENCE AND CREATE APPOINTMENT

        transaction.set(
            reservation_ref,
            {
                "appointment_id": appointment_ref.id,
                "created_at": firestore.SERVER_TIMESTAMP,
            },
        )

        transaction.set(
            appointment_ref,
            {**appointment_data, "appointment_reference": appointment_reference},
        )


        # ==========================================
        # CREATE BOOKING CONFIRMATION NOTIFICATION
        # ==========================================

        create_appointment_notification(
            transaction=transaction,
            appointment_id=appointment_ref.id,
            student_uid=uid,
            notification_type="appointment_confirmed",
            title="Appointment Confirmed",
            message=(
                f"Your appointment for {request_type} "
                f"on {selected_date.isoformat()} "
                f"at {normalized_time} has been confirmed."
            ),
        )


    # Only retry genuine random-reference collisions, never booking
    # validation errors or unrelated Firestore failures.
    for _attempt in range(MAX_REFERENCE_ATTEMPTS):
        appointment_reference = generate_numeric_reference()
        try:
            reserve_appointment(db.transaction(), appointment_reference)
            break
        except AppointmentReferenceCollision:
            continue
    else:
        raise HTTPException(
            status_code=503,
            detail="Unable to generate a unique appointment ID. Please try again.",
        )

    logger.info(
        "Appointment %s saved with reference %s",
        appointment_ref.id,
        appointment_reference,
    )

    # Gmail confirmation

    if student_email:
        background_tasks.add_task(
            send_confirmation_safely,
            student_email,
            selected_date.isoformat(),
            normalized_time,
            request_type,
            appointment_reference,
        )
    else:
        logger.warning(
            "Confirmation email skipped for appointment %s",
            appointment_ref.id,
        )

    return {
        "message": "Appointment confirmed successfully",
        "appointment_id": appointment_ref.id,
        "appointment_reference": appointment_reference,
        "assigned_window": assigned_window,
        "student_requestType": request_type,
        "student_requestDate": selected_date.isoformat(),
        "student_requestTime": normalized_time,
        "status": "confirmed",
        "slot_id": slot_id,
    }


# =====================================================
# STUDENT APPOINTMENT HISTORY
# =====================================================

@router.get(
    "/appointments/my",
    tags=["Appointments"],
)
def get_my_appointments(
    user: dict[str, Any] = Depends(get_current_user),
):

    if (
        user.get("admin") is True):
        raise HTTPException(
            status_code=403,
            detail="Student account required",
        )

    get_student_account(user["uid"])

    docs = (
        db.collection("appointments")
        .where("student_uid", "==", user["uid"])
        .stream()
    )

    return {"appointments": reconcile_expired_appointments(docs)}


# =====================================================
# STUDENT APPOINTMENT AVAILABILITY
# =====================================================

@router.get(
    "/appointments/availability",
    tags=["Appointments"],
)
def get_appointment_availability(
    appointment_date: date = Query(...),
    user: dict[str, Any] = Depends(get_current_user),
):

    if (
        user.get("admin") is not True):
        get_student_account(user["uid"])

    now = datetime.now(MANILA)
    today = now.date()

    if appointment_date < today:
        raise HTTPException(
            status_code=400,
            detail="Cannot check past appointment dates",
        )

    # Read the regular office settings.
    regular_settings = load_office_settings()

    # CHECK 1: OPERATING DAY

    if not is_operating_day(
        appointment_date,
        regular_settings,
    ):
        return {
            "date": appointment_date.isoformat(),
            "disabled": True,
            "slots": [],
            "message": "Registrar is closed on this day",
        }

    # CHECK 2: DISABLED DATE

    disabled_snapshot = disabled_date_ref(
        appointment_date
    ).get()

    disabled_data = disabled_snapshot.to_dict() or {}

    if (
        disabled_data.get("disabled") is True):
        return {
            "date": appointment_date.isoformat(),
            "disabled": True,
            "reason": disabled_data.get(
                "reason",
                "Office Closure",
            ),
            "notes": disabled_data.get("notes", ""),
            "slots": [],
            "message": (
                "Appointments are unavailable on this date"
            ),
        }

    # CHECK 3: DATE-SPECIFIC HOURS


    settings = load_effective_office_settings(
        appointment_date,
        regular_settings,
    )

    # CHECK 4: DATE CAPACITY

    capacity_snapshot = date_capacity_ref(
        appointment_date
    ).get()

    capacity_data = capacity_snapshot.to_dict() or {}

    capacity = get_date_capacity(
        settings,
        capacity_data,
    )

    # CHECK 5: STUDENT'S BOOKED TIMES

    booked_times_by_student = []

    if (
        user.get("admin") is not True):
        student_day_id = make_student_day_id(
            user["uid"],
            appointment_date,
        )

        student_day_doc = (
            db.collection("student_daily_bookings")
            .document(student_day_id)
            .get()
        )

        if student_day_doc.exists:
            student_day_data = (
                student_day_doc.to_dict() or {}
            )

            booked_times_by_student = student_day_data.get(
                "booked_times",
                [],
            )

            if not isinstance(booked_times_by_student, list):
                raise HTTPException(
                    status_code=503,
                    detail="Student booking data is invalid",
                )

    # CHECK 6: BUILD TIME SLOTS

    slots = []

    available_hours = get_available_hours(settings)

    for hour in available_hours:
        selected_time = time(hour=hour)

        formatted_time = selected_time.strftime(
            "%I:%M %p"
        )

        slot_id = make_slot_id(
            appointment_date,
            selected_time,
        )

        slot_doc = (
            db.collection("appointment_slots")
            .document(slot_id)
            .get()
        )

        slot_data = slot_doc.to_dict() or {}

        booked_count = validate_slot_counter(slot_data)

        remaining = max(
            0,
            capacity - booked_count,
        )

        slot_datetime = datetime.combine(
            appointment_date,
            selected_time,
            tzinfo=MANILA,
        )

        already_booked = (
            formatted_time in booked_times_by_student
        )

        is_available = (
            remaining > 0
            and slot_datetime > now
            and not already_booked
        )

        slots.append(
            {
                "time": formatted_time,
                "capacity": capacity,
                "booked": booked_count,
                "remaining": remaining,
                "already_booked": already_booked,
                "available": is_available,
            }
        )

    return {
        "date": appointment_date.isoformat(),
        "disabled": False,
        "slots": slots,
    }


# =====================================================
# ADMIN: VIEW ALL APPOINTMENTS
# =====================================================

@router.get(
    "/appointments",
    tags=["Appointments"],
)
def get_appointments(
    _admin: dict[str, Any] = Depends(require_admin),
):

    docs = db.collection("appointments").stream()

    return {"appointments": reconcile_expired_appointments(docs)}


@router.post(
    "/admin/appointments/reconcile-expired",
    tags=["Admin - Appointments"],
)
def reconcile_expired_appointments_endpoint(
    _admin: dict[str, Any] = Depends(require_admin),
):
    """Run from an authenticated admin request or an external scheduler."""
    docs = db.collection("appointments").where("status", "==", "confirmed").stream()
    checked = 0
    updated = 0
    for doc in docs:
        checked += 1
        if mark_expired_appointment_missed(doc.reference):
            updated += 1
    return {"message": "Expiration reconciliation finished", "checked": checked, "marked_missed": updated}


# =====================================================
# ADMIN: SEARCH APPOINTMENT BY REFERENCE
# =====================================================

@router.get(
    "/admin/appointments/by-reference/{reference_id}",
    tags=["Admin - Appointments"],
)
def get_appointment_by_reference(
    reference_id: str,
    _admin: dict[str, Any] = Depends(require_admin),
):

    reference = reference_id.strip()
    legacy_appointment_id = get_appointment_id_from_reference(reference)

    # New 10-digit references are resolved through the unique index.
    # Old ACD-{Firestore document ID} references remain supported.
    if (
        len(reference) == len(REFERENCE_PREFIX) + REFERENCE_DIGITS
        and reference.startswith(REFERENCE_PREFIX)
        and reference[len(REFERENCE_PREFIX):].isascii()
        and reference[len(REFERENCE_PREFIX):].isdigit()
    ):
        reservation = reference_reservation_ref(reference).get()
        if reservation.exists:
            appointment_id = (reservation.to_dict() or {}).get("appointment_id")
            if not isinstance(appointment_id, str) or not appointment_id:
                raise HTTPException(status_code=404, detail="Appointment reference not found")
        else:

            appointment_id = legacy_appointment_id
    else:
        appointment_id = legacy_appointment_id

    appointment_doc = (
        db.collection("appointments")
        .document(appointment_id)
        .get()
    )

    if not appointment_doc.exists:
        raise HTTPException(
            status_code=404,
            detail="Appointment reference not found",
        )

    appointment_data = appointment_doc.to_dict() or {}
    expected_reference = appointment_data.get("appointment_reference") or make_appointment_reference(appointment_doc.id)
    if not hmac.compare_digest(reference, expected_reference):
        raise HTTPException(status_code=404, detail="Appointment reference not found")
    if appointment_data.get("status") == "confirmed" and is_appointment_expired(appointment_data):
        mark_expired_appointment_missed(appointment_doc.reference)
        appointment_data = appointment_doc.reference.get().to_dict() or {}

    appointment_data["appointment_id"] = appointment_doc.id

    appointment_data.setdefault(
        "appointment_reference",
        make_appointment_reference(appointment_doc.id),
    )

    return {
        "message": "Appointment found successfully",
        "appointment": appointment_data,
    }


# =====================================================
# ADMIN: UPDATE APPOINTMENT STATUS
# =====================================================

@router.patch(
    "/admin/appointments/{appointment_id}/status",
    tags=["Admin - Appointments"],
)
def update_appointment_status(
    appointment_id: str,
    data: AppointmentStatusUpdate,
    admin: dict[str, Any] = Depends(require_admin),
):

    new_status = data.status

    # The emailed appointment reference is required for completion.
    # The "missed" workflow remains unchanged.
    supplied_reference = (data.appointment_reference or "").strip()
    if new_status == "completed" and not supplied_reference:
        raise HTTPException(
            status_code=400,
            detail="Appointment ID is required to complete this appointment",
        )

    appointment_ref = (
        db.collection("appointments")
        .document(appointment_id)
    )

    db_transaction = db.transaction()

    @firestore.transactional
    def change_status(transaction):

        appointment_doc = appointment_ref.get(
            transaction=transaction
        )

        if not appointment_doc.exists:
            raise HTTPException(
                status_code=404,
                detail="Appointment not found",
            )

        appointment_data = appointment_doc.to_dict() or {}

        current_status = appointment_data.get("status")

        if new_status == "completed":
            expected_reference = appointment_data.get(
                "appointment_reference"
            ) or make_appointment_reference(appointment_doc.id)

            # Verify the ID against THIS selected appointment.
            if not hmac.compare_digest(
                supplied_reference.encode("utf-8"),
                expected_reference.encode("utf-8"),
            ):
                raise HTTPException(
                    status_code=400,
                    detail="Incorrect Appointment ID for this appointment",
                )

        # Do not accept an emailed reference after its appointment day.
        # The history read / reconciliation endpoint will set status to missed.
        if is_appointment_expired(appointment_data):
            raise HTTPException(
                status_code=409,
                detail="Appointment ID has expired. This appointment is missed.",
            )

        if current_status != "confirmed":
            raise HTTPException(
                status_code=409,
                detail=(
                    "Only confirmed appointments "
                    "can be updated"
                ),
            )

        try:
            appointment_date = date.fromisoformat(
                appointment_data["student_requestDate"]
            )

            appointment_time = datetime.strptime(
                appointment_data["student_requestTime"],
                "%I:%M %p",
            ).time()

            appointment_datetime = datetime.combine(
                appointment_date,
                appointment_time,
                tzinfo=MANILA,
            )

        except (KeyError, ValueError, TypeError):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Appointment has invalid "
                    "schedule information"
                ),
            ) from None

        if appointment_datetime > datetime.now(MANILA):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Cannot finalize an appointment "
                    "before its scheduled time"
                ),
            )

        transaction.update(
            appointment_ref,
            {
                "status": new_status,
                "updated_by": admin["uid"],
                "updated_at": firestore.SERVER_TIMESTAMP,
            },
        )

        return current_status

    previous_status = change_status(db_transaction)

    return {
        "message": "Appointment status updated successfully",
        "appointment_id": appointment_id,
        "previous_status": previous_status,
        "new_status": new_status,
    }



# =====================================================
# STUDENT: CANCEL APPOINTMENT
# =====================================================

@router.patch(
    "/appointments/{appointment_id}/cancel",
    tags=["Appointments"],
)
def cancel_appointment(
    appointment_id: str,
    data: AppointmentCancellation,
    user: dict[str, Any] = Depends(get_current_user),
):
    if (
        user.get("admin") is True):
        raise HTTPException(
            status_code=403,
            detail="Student account required",
        )

    uid = user["uid"]
    get_student_account(uid)

    appointment_ref = db.collection("appointments").document(
        appointment_id
    )

    @firestore.transactional
    def cancel_in_transaction(transaction):
        # Read appointment first.
        appointment_snapshot = appointment_ref.get(
            transaction=transaction
        )

        if not appointment_snapshot.exists:
            raise HTTPException(
                status_code=404,
                detail="Appointment not found",
            )

        appointment = appointment_snapshot.to_dict() or {}

        # Only the appointment owner may cancel it.
        if appointment.get("student_uid") != uid:
            raise HTTPException(
                status_code=403,
                detail="You cannot cancel this appointment",
            )

        # Prevent double cancellation or cancellation
        # of completed/missed appointments.
        if appointment.get("status") != "confirmed":
            raise HTTPException(
                status_code=409,
                detail="Only confirmed appointments can be cancelled",
            )

        try:
            selected_date = date.fromisoformat(
                appointment["student_requestDate"]
            )
            selected_time = datetime.strptime(
                appointment["student_requestTime"],
                "%I:%M %p",
            ).time()
        except (KeyError, ValueError, TypeError, AttributeError):
            raise HTTPException(
                status_code=409,
                detail="Appointment schedule is invalid",
            ) from None

        scheduled_at = datetime.combine(
            selected_date,
            selected_time,
            tzinfo=MANILA,
        )

        if scheduled_at <= datetime.now(MANILA):
            raise HTTPException(
                status_code=409,
                detail="Past or started appointments cannot be cancelled",
            )

        expected_slot_id = make_slot_id(
            selected_date,
            selected_time,
        )

        if appointment.get("slot_id") != expected_slot_id:
            raise HTTPException(
                status_code=409,
                detail="Appointment slot information is inconsistent",
            )

        slot_ref = db.collection("appointment_slots").document(
            expected_slot_id
        )

        daily_ref = db.collection(
            "student_daily_bookings"
        ).document(make_student_day_id(uid, selected_date))

        # All Firestore reads must happen before writes.
        slot_snapshot = slot_ref.get(transaction=transaction)
        daily_snapshot = daily_ref.get(transaction=transaction)

        if not slot_snapshot.exists or not daily_snapshot.exists:
            raise HTTPException(
                status_code=409,
                detail="Booking records are incomplete",
            )

        slot_data = slot_snapshot.to_dict() or {}
        daily_data = daily_snapshot.to_dict() or {}

        booked_count = validate_slot_counter(slot_data)

        if booked_count == 0:
            raise HTTPException(
                status_code=409,
                detail="Slot counter is inconsistent",
            )

        booked_times = daily_data.get("booked_times")
        booked_types = daily_data.get("booked_types")

        if not isinstance(booked_times, list) or not isinstance(booked_types, list):
            raise HTTPException(
                status_code=409,
                detail="Student booking records are invalid",
            )

        appointment_time = appointment["student_requestTime"]
        request_type = normalize_request_type(
            appointment["student_requestType"]
        )

        if appointment_time not in booked_times or request_type not in booked_types:
            raise HTTPException(
                status_code=409,
                detail="Appointment booking records are inconsistent",
            )

        updated_times = booked_times.copy()
        updated_types = booked_types.copy()

        updated_times.remove(appointment_time)
        updated_types.remove(request_type)

        # Apply all changes atomically.
        transaction.update(
            appointment_ref,
            {
                "status": "cancelled",
                "cancellation_reason": data.reason.strip(),
                "cancelled_by": uid,
                "cancelled_at": firestore.SERVER_TIMESTAMP,
                "updated_at": firestore.SERVER_TIMESTAMP,
            },
        )

        transaction.update(
            slot_ref,
            {"booked_count": booked_count - 1},
        )

        transaction.update(
            daily_ref,
            {
                "booked_times": updated_times,
                "booked_types": updated_types,
            },
        )
        # ==========================================
        # CREATE CANCELLATION NOTIFICATION
        # ==========================================

        create_appointment_notification(
            transaction=transaction,
            appointment_id=appointment_id,
            student_uid=uid,
            notification_type="appointment_cancelled",
            title="Appointment Cancelled",
            message=(
                f"Your appointment for "
                f"{appointment['student_requestType']} "
                f"on {selected_date.isoformat()} "
                f"at {appointment_time} "
                f"has been successfully cancelled."
            ),
        )
        return appointment.get("appointment_reference")

    reference = cancel_in_transaction(db.transaction())

    return {
        "message": "Appointment cancelled successfully",
        "appointment_id": appointment_id,
        "appointment_reference": reference,
        "status": "cancelled",
    }

