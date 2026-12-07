import logging

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from firebase_admin import auth
from firebase_admin import exceptions as firebase_exceptions
from google.cloud import firestore

from firebase_config import db
from security import require_super_admin
from services.activity_logger import log_admin_activity


logger = logging.getLogger("acadease.admin_management")


router = APIRouter(
    prefix="/admin",
    tags=["Admin Management"],
    dependencies=[Depends(require_super_admin)]
)


# ==================================================
# TIMESTAMP CONVERSION
# ==================================================

def convert_timestamp(timestamp):

    if timestamp is None:
        return None

    return datetime.fromtimestamp(
        timestamp / 1000,
        tz=timezone.utc
    ).isoformat()


# ==================================================
# GET ALL ADMIN ACCOUNTS
# ==================================================

@router.get("/accounts")
def get_admin_accounts():

    accounts = []

    try:
        for user in auth.list_users().iterate_all():

            claims = user.custom_claims or {}

            # Exclude student accounts.
            if (
                claims.get("admin") is not True):
                continue

            is_super_admin = (
                claims.get("super_admin") is True
            )

            accounts.append({
                "uid": user.uid,
                "email": user.email,
                "display_name": user.display_name,
                "role": (
                    "super_admin"
                    if is_super_admin
                    else "admin"
                ),
                "disabled": user.disabled,
                "status": (
                    "deactivated"
                    if user.disabled
                    else "active"
                ),
                "created_at": convert_timestamp(
                    user.user_metadata.creation_timestamp
                ),
                "last_login": convert_timestamp(
                    user.user_metadata.last_sign_in_timestamp
                )
            })

        accounts.sort(
            key=lambda account: (
                account["role"] != "super_admin",
                account["email"] or ""
            )
        )

        return {
            "total": len(accounts),
            "active": sum(
                not account["disabled"]
                for account in accounts
            ),
            "deactivated": sum(
                account["disabled"]
                for account in accounts
            ),
            "accounts": accounts
        }

    except firebase_exceptions.FirebaseError:
        logger.exception("Failed to retrieve admin accounts")

        raise HTTPException(
            status_code=503,
            detail="Unable to retrieve administrator accounts"
        ) from None


# ==================================================
# GET ADMIN ACTIVITY LOGS
# ==================================================

@router.get("/activity-logs")
def get_activity_logs(
    limit: int = Query(default=100, ge=1, le=500)
):

    try:
        documents = (
            db.collection("admin_activity_logs")
            .order_by(
                "timestamp",
                direction=firestore.Query.DESCENDING
            )
            .limit(limit)
            .stream()
        )

        activities = []

        for document in documents:

            data = document.to_dict() or {}

            activities.append({
                **data,
                "id": document.id
            })

        return {
            "total": len(activities),
            "activities": activities
        }

    except Exception:
        logger.exception("Failed to retrieve activity logs")

        raise HTTPException(
            status_code=503,
            detail="Unable to retrieve activity logs"
        ) from None


# ==================================================
# VALIDATE TARGET ADMIN ACCOUNT
# ==================================================

def get_manageable_admin(
    uid: str,
    current_user: dict
):

    # Prevent self-deactivation.
    if uid == current_user["uid"]:
        raise HTTPException(
            status_code=403,
            detail="You cannot modify your own account"
        )

    try:
        target_user = auth.get_user(uid)

    except auth.UserNotFoundError:
        raise HTTPException(
            status_code=404,
            detail="Administrator account not found"
        ) from None

    except firebase_exceptions.FirebaseError:
        raise HTTPException(
            status_code=503,
            detail="Unable to retrieve administrator account"
        ) from None

    claims = target_user.custom_claims or {}

    # Prevent modifying student accounts.
    if (
        claims.get("admin") is not True):
        raise HTTPException(
            status_code=403,
            detail="Target account is not an administrator"
        )

    # Protect all Super Admin accounts.
    if (
        claims.get("super_admin") is True):
        raise HTTPException(
            status_code=403,
            detail="Super Admin accounts cannot be modified"
        )

    return target_user


# ==================================================
# DEACTIVATE ADMIN ACCOUNT
# ==================================================

@router.patch("/accounts/{uid}/deactivate")
def deactivate_admin(
    uid: str,
    current_user: dict = Depends(require_super_admin)
):

    target_user = get_manageable_admin(
        uid,
        current_user
    )

    try:
        # Disable Firebase Authentication access.
        auth.update_user(
            uid,
            disabled=True
        )

        # Revoke existing refresh tokens.
        auth.revoke_refresh_tokens(uid)

    except firebase_exceptions.FirebaseError:
        logger.exception("Admin deactivation failed")

        raise HTTPException(
            status_code=503,
            detail="Unable to complete account deactivation. "
                   "Refresh account status and retry."
        ) from None

    # Record the administrative action.
    try:
        log_admin_activity(
            admin_uid=current_user["uid"],
            admin_email=current_user.get("email", ""),
            action="DEACTIVATE_ADMIN",
            description=(
                f"Deactivated administrator: "
                f"{target_user.email}"
            ),
            target_id=uid,
            is_super_admin=True
        )

    except (
            Exception):
        logger.exception(
            "Account disabled but activity logging failed"
        )

        return {
            "message": "Administrator account deactivated",
            "uid": uid,
            "disabled": True,
            "audit_logged": False
        }

    return {
        "message": "Administrator account deactivated",
        "uid": uid,
        "disabled": True,
        "audit_logged": True
    }


# ==================================================
# REACTIVATE ADMIN ACCOUNT
# ==================================================

@router.patch("/accounts/{uid}/reactivate")
def reactivate_admin(
    uid: str,
    current_user: dict = Depends(require_super_admin)
):

    target_user = get_manageable_admin(
        uid,
        current_user
    )

    try:
        # Restore Firebase Authentication access.
        auth.update_user(
            uid,
            disabled=False
        )

    except firebase_exceptions.FirebaseError:
        logger.exception("Admin reactivation failed")

        raise HTTPException(
            status_code=503,
            detail="Unable to reactivate administrator"
        ) from None

    # Record the administrative action.
    try:
        log_admin_activity(
            admin_uid=current_user["uid"],
            admin_email=current_user.get("email", ""),
            action="REACTIVATE_ADMIN",
            description=(
                f"Reactivated administrator: "
                f"{target_user.email}"
            ),
            target_id=uid,
            is_super_admin=True
        )

    except (
            Exception):
        logger.exception(
            "Account enabled but activity logging failed"
        )

        return {
            "message": "Administrator account reactivated",
            "uid": uid,
            "disabled": False,
            "audit_logged": False
        }

    return {
        "message": "Administrator account reactivated",
        "uid": uid,
        "disabled": False,
        "audit_logged": True
    }