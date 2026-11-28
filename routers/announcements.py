
import logging
from datetime import datetime, date
from zoneinfo import ZoneInfo

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    BackgroundTasks,
)
from pydantic import BaseModel, Field
from google.cloud import firestore

from firebase_config import db
from security import get_current_user, require_admin
from services.fcm_sender import send_announcement_push


# ==========================================
# ROUTER CONFIGURATION
# ==========================================

router = APIRouter(
    prefix="/announcements",
    tags=["Announcements"]
)

logger = logging.getLogger("acadease.announcements")

manila_timezone = ZoneInfo("Asia/Manila")

COLLECTION_NAME = "announcements"

VALID_CATEGORIES = {
    "Academic Announcement",
    "Registrar Advisory",
    "Maintenance",
    "Holiday",
    "General",
}


# ==========================================
# REQUEST MODELS
# ==========================================

class AnnouncementRequest(BaseModel):
    title: str = Field(min_length=1, max_length=150)
    content: str = Field(min_length=1, max_length=2000)
    category: str = "General"
    is_published: bool = False
    expiration_date: date | None = None


class EditAnnouncementRequest(BaseModel):
    title: str | None = Field(
        default=None,
        min_length=1,
        max_length=150
    )
    content: str | None = Field(
        default=None,
        min_length=1,
        max_length=2000
    )
    category: str | None = None
    is_published: bool | None = None
    expiration_date: date | None = None


class PublishRequest(BaseModel):
    is_published: bool


# ==========================================
# HELPERS
# ==========================================

def validate_category(category: str):
    if category not in VALID_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail="Invalid announcement category"
        )


def serialize_announcement(doc):
    data = doc.to_dict() or {}
    data["announcement_id"] = doc.id

    for field in ("created_at", "updated_at"):
        value = data.get(field)

        if isinstance(value, datetime):
            data[field] = value.isoformat()

    expiration = data.get("expiration_date")

    if isinstance(expiration, datetime):
        data["expiration_date"] = (
            expiration.date().isoformat()
        )
    elif isinstance(expiration, date):
        data["expiration_date"] = expiration.isoformat()

    data.setdefault("category", "General")
    data.setdefault("is_published", False)

    return data


def is_visible_to_students(data):
    if not data.get("is_published", False):
        return False

    expiration = data.get("expiration_date")

    if expiration:
        try:
            if isinstance(expiration, datetime):
                expiration = expiration.date()
            elif isinstance(expiration, str):
                expiration = date.fromisoformat(expiration)

            if expiration < datetime.now(
                manila_timezone
            ).date():
                return False

        except (ValueError, TypeError):
            return False

    return True


def get_announcement_reference(announcement_id):
    reference = (
        db.collection(COLLECTION_NAME)
        .document(announcement_id)
    )

    if not reference.get().exists:
        raise HTTPException(
            status_code=404,
            detail="Announcement not found"
        )

    return reference


def queue_announcement_push(
    background_tasks,
    announcement_id,
    title
):
    background_tasks.add_task(
        send_announcement_push,
        announcement_id,
        title
    )

    logger.info(
        "Queued FCM push for announcement %s",
        announcement_id
    )


# ==========================================
# ATOMIC ANNOUNCEMENT UPDATE
# ==========================================

@firestore.transactional
def update_announcement_transaction(
    transaction,
    announcement_ref,
    updates
):
    snapshot = announcement_ref.get(
        transaction=transaction
    )

    if not snapshot.exists:
        raise HTTPException(
            status_code=404,
            detail="Announcement not found"
        )

    previous = snapshot.to_dict() or {}

    was_published = previous.get(
        "is_published",
        False
    )

    will_be_published = updates.get(
        "is_published",
        was_published
    )

    merged = {
        **previous,
        **updates
    }

    should_notify = (
        not was_published
        and will_be_published is True
        and not previous.get(
            "push_notification_queued",
            False
        )
        and is_visible_to_students(merged)
    )

    updated_fields = updates.copy()

    if should_notify:
        updated_fields["push_notification_queued"] = True
        updated_fields["push_notification_queued_at"] = (
            firestore.SERVER_TIMESTAMP
        )

    transaction.update(
        announcement_ref,
        updated_fields
    )

    return {
        "should_notify": should_notify,
        "title": merged.get(
            "title",
            "New Announcement"
        ),
    }


# ==========================================
# ADMIN: CREATE ANNOUNCEMENT
# ==========================================

@router.post("", status_code=201)
def create_announcement(
    data: AnnouncementRequest,
    background_tasks: BackgroundTasks,
    admin: dict = Depends(require_admin)
):
    title = data.title.strip()
    content = data.content.strip()

    if not title or not content:
        raise HTTPException(
            status_code=400,
            detail="Title and content cannot be blank"
        )

    validate_category(data.category)

    announcement_ref = (
        db.collection(COLLECTION_NAME)
        .document()
    )

    announcement_data = {
        "announcement_id": announcement_ref.id,
        "title": title,
        "content": content,
        "category": data.category,
        "is_published": data.is_published,
        "expiration_date": (
            data.expiration_date.isoformat()
            if data.expiration_date
            else None
        ),
        "created_by": admin["uid"],
        "created_at": firestore.SERVER_TIMESTAMP,
        "updated_at": firestore.SERVER_TIMESTAMP,
    }

    should_notify = (
        data.is_published
        and is_visible_to_students(
            announcement_data
        )
    )

    announcement_data[
        "push_notification_queued"
    ] = should_notify

    if should_notify:
        announcement_data[
            "push_notification_queued_at"
        ] = firestore.SERVER_TIMESTAMP

    announcement_ref.set(
        announcement_data
    )

    if should_notify:
        queue_announcement_push(
            background_tasks,
            announcement_ref.id,
            title
        )

    return {
        "message": "Announcement created successfully",
        "announcement_id": announcement_ref.id,
    }


# ==========================================
# STUDENTS: VIEW PUBLISHED ANNOUNCEMENTS
# ==========================================

@router.get("")
def get_announcements(
    current_user: dict = Depends(get_current_user)
):
    docs = (
        db.collection(COLLECTION_NAME)
        .order_by(
            "created_at",
            direction=firestore.Query.DESCENDING
        )
        .stream()
    )

    announcements = []

    for doc in docs:
        data = doc.to_dict() or {}

        if is_visible_to_students(data):
            announcements.append(
                serialize_announcement(doc)
            )

    return {
        "announcements": announcements
    }


# ==========================================
# ADMIN: VIEW ALL ANNOUNCEMENTS
# ==========================================

@router.get("/admin")
def get_admin_announcements(
    admin: dict = Depends(require_admin)
):
    docs = (
        db.collection(COLLECTION_NAME)
        .order_by(
            "created_at",
            direction=firestore.Query.DESCENDING
        )
        .stream()
    )

    announcements = [
        serialize_announcement(doc)
        for doc in docs
    ]

    return {
        "announcements": announcements
    }


# ==========================================
# ADMIN: EDIT ANNOUNCEMENT
# ==========================================

@router.patch("/{announcement_id}")
def edit_announcement(
    announcement_id: str,
    data: EditAnnouncementRequest,
    background_tasks: BackgroundTasks,
    admin: dict = Depends(require_admin)
):
    announcement_ref = get_announcement_reference(
        announcement_id
    )

    updates = data.model_dump(
        exclude_unset=True
    )

    if not updates:
        raise HTTPException(
            status_code=400,
            detail="Provide at least one field to update"
        )

    # Validate title and content.
    for field_name in ("title", "content"):
        if field_name in updates:
            value = updates[field_name]

            if value is None or not value.strip():
                raise HTTPException(
                    status_code=400,
                    detail=f"{field_name} cannot be blank"
                )

            updates[field_name] = value.strip()

    # Validate category.
    if "category" in updates:
        category = updates["category"]

        if category is None:
            raise HTTPException(
                status_code=400,
                detail="Category cannot be null"
            )

        validate_category(category)

    # Validate publishing status.
    if "is_published" in updates:
        if updates["is_published"] is None:
            raise HTTPException(
                status_code=400,
                detail="Publishing status cannot be null"
            )


    if "expiration_date" in updates:
        expiration = updates["expiration_date"]

        updates["expiration_date"] = (
            expiration.isoformat()
            if expiration
            else None
        )

    updates["updated_at"] = (
        firestore.SERVER_TIMESTAMP
    )
    updates["updated_by"] = admin["uid"]

    transaction = db.transaction()

    result = update_announcement_transaction(
        transaction,
        announcement_ref,
        updates
    )

    if result["should_notify"]:
        queue_announcement_push(
            background_tasks,
            announcement_id,
            result["title"]
        )

    return {
        "message": "Announcement updated successfully",
        "announcement_id": announcement_id,
    }


# ==========================================
# ADMIN: PUBLISH OR UNPUBLISH
# ==========================================

@router.patch("/{announcement_id}/publish")
def publish_announcement(
    announcement_id: str,
    data: PublishRequest,
    background_tasks: BackgroundTasks,
    admin: dict = Depends(require_admin)
):
    announcement_ref = get_announcement_reference(
        announcement_id
    )

    updates = {
        "is_published": data.is_published,
        "updated_at": firestore.SERVER_TIMESTAMP,
        "updated_by": admin["uid"],
    }

    transaction = db.transaction()

    result = update_announcement_transaction(
        transaction,
        announcement_ref,
        updates
    )

    if result["should_notify"]:
        queue_announcement_push(
            background_tasks,
            announcement_id,
            result["title"]
        )

    return {
        "message": (
            "Announcement published successfully"
            if data.is_published
            else "Announcement unpublished successfully"
        ),
        "announcement_id": announcement_id,
        "is_published": data.is_published,
    }


# ==========================================
# ADMIN: DELETE ANNOUNCEMENT
# ==========================================

@router.delete("/{announcement_id}")
def delete_announcement(
    announcement_id: str,

):
    announcement_ref = get_announcement_reference(
        announcement_id
    )

    announcement_ref.delete()

    return {
        "message": "Announcement deleted successfully",
        "announcement_id": announcement_id,
    }
