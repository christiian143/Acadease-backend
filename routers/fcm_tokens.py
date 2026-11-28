
import hashlib
import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from firebase_admin import firestore

from security import get_current_user

router = APIRouter(
    prefix="/fcm",
    tags=["FCM Notifications"]
)

logger = logging.getLogger("acadease.fcm")


# ================= FIRESTORE =================

db = firestore.client()


# ================= REQUEST MODEL =================

class FCMTokenRequest(BaseModel):
    token: str = Field(min_length=1)


# ================= REGISTER DEVICE =================

@router.post("/register")
def register_fcm_token(
    data: FCMTokenRequest,
    user: dict = Depends(get_current_user)
):
    uid = user["uid"]

    token = data.token.strip()

    if not token:
        raise HTTPException(
            status_code=400,
            detail="FCM token cannot be empty"
        )

    # Use a hash as the Firestore document ID
    # instead of exposing the raw FCM token in its path.
    token_id = hashlib.sha256(
        token.encode("utf-8")
    ).hexdigest()

    # Each student can have multiple devices.
    device_ref = (
        db.collection("fcm_tokens")
        .document(uid)
        .collection("devices")
        .document(token_id)
    )

    device_ref.set({
        "token": token,
        "uid": uid,
        "platform": "web",
        "enabled": True,
        "updated_at": firestore.SERVER_TIMESTAMP
    }, merge=True)

    logger.info(
        "FCM device registered for user %s",
        uid
    )

    return {
        "message": "FCM device registered successfully"
    }


# ================= UNREGISTER DEVICE =================

@router.delete("/unregister")
def unregister_fcm_token(
    data: FCMTokenRequest,
    user: dict = Depends(get_current_user)
):
    uid = user["uid"]

    token_id = hashlib.sha256(
        data.token.strip().encode("utf-8")
    ).hexdigest()

    device_ref = (
        db.collection("fcm_tokens")
        .document(uid)
        .collection("devices")
        .document(token_id)
    )

    device_ref.delete()

    return {
        "message": "FCM device unregistered successfully"
    }
