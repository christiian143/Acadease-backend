
from datetime import date, datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from google.cloud import firestore

from firebase_config import db
from security import require_admin, get_current_user


router = APIRouter(
    prefix="/admin/disabled-dates",
    tags=["Admin - Disabled Dates"]
)

manila_timezone = ZoneInfo("Asia/Manila")


# REQUEST MODEL
class DisabledDateRequest(BaseModel):
    appointment_date: date
    reason: str = Field(min_length=1, max_length=300)
    notes: str = Field(default="", max_length=1000)


# ADMIN: DISABLE APPOINTMENT DATE
@router.post("")
def disable_date(
    data: DisabledDateRequest,
    admin: dict = Depends(require_admin)
):

    today = datetime.now(manila_timezone).date()

    if data.appointment_date < today:
        raise HTTPException(
            status_code=400,
            detail="Cannot disable a past date"
        )

    if not data.reason.strip():
        raise HTTPException(
            status_code=400,
            detail="Reason cannot be blank"
        )

    date_string = data.appointment_date.isoformat()

    ref = (
        db.collection("disabled_dates")
        .document(date_string)
    )

    transaction = db.transaction()

    @firestore.transactional
    def save_disabled_date(tx):

        tx.set(
            ref,
            {
                "date": date_string,
                "reason": data.reason.strip(),
                "notes": data.notes.strip(),
                "disabled": True,
                "disabled_by": admin["uid"],
                "updated_at": firestore.SERVER_TIMESTAMP
            }
        )

    save_disabled_date(transaction)

    return {
        "message": "Appointment date disabled successfully",
        "date": date_string
    }


# STUDENTS AND ADMINS: VIEW DISABLED DATES
@router.get("")
def get_disabled_dates(
    current_user: dict = Depends(get_current_user)
):
    docs = (
        db.collection("disabled_dates")
        .where("disabled", "==", True)
        .stream()
    )

    disabled_dates = []

    for doc in docs:
        data = doc.to_dict()

        disabled_dates.append({
            "date": data.get("date", doc.id),
            "reason": data.get("reason", ""),
            "notes": data.get("notes", ""),
            "disabled": True
        })

    disabled_dates.sort(key=lambda item: item["date"])

    return {
        "disabled_dates": disabled_dates
    }


# ADMIN: ENABLE DATE AGAIN
@router.delete("/{appointment_date}")
def enable_date(
    appointment_date: date,
    admin: dict = Depends(require_admin)
):

    date_string = appointment_date.isoformat()

    ref = (
        db.collection("disabled_dates")
        .document(date_string)
    )

    transaction = db.transaction()

    @firestore.transactional
    def remove_disabled_date(tx):

        snapshot = ref.get(transaction=tx)

        if (
            not snapshot.exists
            or not (snapshot.to_dict() or {}).get("disabled")
        ):
            raise HTTPException(
                status_code=404,
                detail="Disabled date not found"
            )

        tx.delete(ref)

    remove_disabled_date(transaction)

    return {
        "message": "Appointment date enabled successfully",
        "date": date_string
    }
