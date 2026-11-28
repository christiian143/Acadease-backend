
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends

from firebase_config import db
from security import require_admin


# ================= CONFIGURATION =================

router = APIRouter()

manila_timezone = ZoneInfo("Asia/Manila")


# ================= HELPER FUNCTIONS =================

def parse_appointment_datetime(
    appointment_date: Any,
    appointment_time: Any
) -> datetime | None:
    """
    Convert Firestore appointment date and time
    into a Python datetime object.
    """


    if not isinstance(appointment_date, str):
        return None

    if not isinstance(appointment_time, str):
        return None

    try:
        selected_date = date.fromisoformat(
            appointment_date
        )

        selected_time = datetime.strptime(
            appointment_time,
            "%I:%M %p"
        ).time()

        return datetime.combine(
            selected_date,
            selected_time,
            tzinfo=manila_timezone
        )

    except ValueError:
        return None


def get_text(
    data: dict[str, Any],
    field: str
) -> str:


    value = data.get(field)

    if isinstance(value, str):
        return value

    return ""


# ================= ADMIN DASHBOARD API =================

@router.get(
    "/admin/dashboard/stats",
    tags=["Admin - Dashboard"]
)
def get_dashboard_stats(
    _admin: dict[str, Any] = Depends(require_admin)
):

    # STEP 1: GET CURRENT DATE AND TIME

    now = datetime.now(manila_timezone)
    today = now.date()

    # STEP 2: INITIALIZE STATISTICS

    today_count = 0
    upcoming_count = 0

    status_counts = {
        "confirmed": 0,
        "completed": 0,
        "missed": 0,
        "pending": 0,
        "cancelled": 0
    }

    # STEP 3: PREPARE NEXT 7 DAYS

    bookings_by_date = {
        (today + timedelta(days=i)).isoformat(): 0
        for i in range(7)
    }

    next_appointments = []

    # STEP 4: RETRIEVE FIRESTORE APPOINTMENTS

    appointments = db.collection(
        "appointments"
    ).stream()

    for doc in appointments:

        data = doc.to_dict() or {}

        # STEP 5: GET APPOINTMENT FIELDS

        status = get_text(
            data,
            "status"
        )

        appointment_date = get_text(
            data,
            "student_requestDate"
        )

        appointment_time = get_text(
            data,
            "student_requestTime"
        )

        student_name = get_text(
            data,
            "student_name"
        )

        request_type = get_text(
            data,
            "student_requestType"
        )

        # STEP 6: COUNT APPOINTMENT STATUS

        if status in status_counts:
            status_counts[status] += 1

        # STEP 7: VALIDATE DATE AND TIME

        scheduled = parse_appointment_datetime(
            appointment_date,
            appointment_time
        )

        if scheduled is None:
            continue

        # STEP 8: COUNT TODAY'S APPOINTMENTS

        if scheduled.date() == today:
            today_count += 1

        # STEP 9: COUNT UPCOMING APPOINTMENTS

        if (
            scheduled > now
            and status == "confirmed"
        ):

            upcoming_count += 1

            next_appointments.append({
                "appointment_id": doc.id,
                "student_name": student_name,
                "service": request_type,
                "date": appointment_date,
                "time": appointment_time
            })

        # STEP 10: COUNT BOOKINGS FOR NEXT 7 DAYS

        if (
            appointment_date in bookings_by_date
            and status == "confirmed"
        ):

            bookings_by_date[appointment_date] += 1

    # STEP 11: SORT UPCOMING APPOINTMENTS

    next_appointments.sort(
        key=lambda item: (
            item["date"],
            datetime.strptime(
                item["time"],
                "%I:%M %p"
            ).time()
        )
    )

    # STEP 12: COUNT ACTIVE SCHEDULE CLOSURES

    active_closures = 0

    disabled_dates = db.collection(
        "disabled_dates"
    ).stream()

    for doc in disabled_dates:

        closure_data = doc.to_dict() or {}

        disabled = closure_data.get(
            "disabled",
            False
        )

        if (
            disabled is True
            and doc.id >= today.isoformat()
        ):
            active_closures += 1

    # STEP 13: RETURN DASHBOARD DATA

    return {
        "today_appointments": today_count,

        "upcoming_appointments": upcoming_count,

        "awaiting_confirmation": status_counts[
            "pending"
        ],

        "active_closures": active_closures,

        "bookings_next_7_days": [
            {
                "date": day,
                "count": count
            }
            for day, count in bookings_by_date.items()
        ],

        "appointment_status": status_counts,

        "next_appointments": next_appointments[:5]
    }
