import logging

from firebase_admin import firestore
from firebase_config import db


logger = logging.getLogger("acadease.activity")


# ==================================================
# ADMIN ACTIVITY LOGGER
# ==================================================

def log_admin_activity(
    admin_uid: str,
    admin_email: str,
    action: str,
    description: str,
    target_id: str | None = None,
    is_super_admin: bool = False
) -> str:

    activity_data = {
        "admin_uid": admin_uid,
        "admin_email": admin_email,
        "admin_role": (
            "super_admin" if is_super_admin else "admin"
        ),
        "action": action,
        "description": description,
        "target_id": target_id,
        "timestamp": firestore.SERVER_TIMESTAMP
    }

    # Save the activity to Cloud Firestore.

    doc_ref = db.collection("admin_activity_logs").document()

    try:
        doc_ref.set(activity_data)

        logger.info(
            "Admin activity recorded: %s | %s",
            admin_uid,
            action
        )

        return doc_ref.id

    except Exception:
        logger.exception("Failed to record admin activity")
        raise