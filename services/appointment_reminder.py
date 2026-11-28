
import hashlib
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from firebase_admin import messaging
from google.cloud import firestore

from firebase_config import db

logger = logging.getLogger("acadease.reminders")

MANILA = ZoneInfo("Asia/Manila")

REMINDER_HOURS = (24, 1)

# Allow a reminder to be sent up to 10 minutes late.
GRACE_MINUTES = 10


def get_appointment_datetime(data):
    """Convert stored date and time to Philippine time."""
    try:
        date_text = data["student_requestDate"]
        time_text = data["student_requestTime"]

        return datetime.strptime(
            f"{date_text} {time_text}",
            "%Y-%m-%d %I:%M %p"
        ).replace(tzinfo=MANILA)

    except (KeyError, ValueError, TypeError):
        return None


def get_student_tokens(uid):
    """Get registered web push tokens for one student."""
    devices = (
        db.collection("fcm_tokens")
        .document(uid)
        .collection("devices")
        .stream()
    )

    tokens = []

    for document in devices:
        data = document.to_dict() or {}

        if (
            data.get("uid") == uid
            and data.get("enabled") is True
            and data.get("platform") == "web"
        ):
            token = data.get("token")

            if isinstance(token, str) and token.strip():
                tokens.append(token)

    return list(dict.fromkeys(tokens))


def reminder_document_id(
    appointment_id,
    scheduled_datetime,
    hours
):
    """Unique reminder ID for an appointment schedule."""
    schedule_key = scheduled_datetime.isoformat()

    digest = hashlib.sha256(
        schedule_key.encode("utf-8")
    ).hexdigest()[:20]

    return f"{appointment_id}_{hours}h_{digest}"


@firestore.transactional
def claim_reminder(
    transaction,
    appointment_ref,
    reminder_ref,
    expected_datetime
):
    """
    Atomically reserve a reminder before sending.

    A claim expires after five minutes if the process
    stops before completing the send.
    """
    appointment = appointment_ref.get(
        transaction=transaction
    )

    reminder = reminder_ref.get(
        transaction=transaction
    )

    if not appointment.exists:
        return False

    data = appointment.to_dict() or {}

    if data.get("status") != "confirmed":
        return False

    if get_appointment_datetime(data) != expected_datetime:
        return False

    now = datetime.now(MANILA)

    if reminder.exists:
        existing = reminder.to_dict() or {}

        if existing.get("status") in (
            "sent",
            "attempted"
        ):
            return False

        lease_until = existing.get("lease_until")

        if (
            isinstance(lease_until, datetime)
            and lease_until > now
        ):
            return False

    transaction.set(
        reminder_ref,
        {
            "appointment_id": appointment_ref.id,
            "status": "processing",
            "scheduled_for": expected_datetime,
            "lease_until": now + timedelta(minutes=5),
            "updated_at": firestore.SERVER_TIMESTAMP,
        },
        merge=True
    )

    return True


def process_reminder(
    appointment_ref,
    appointment_data,
    scheduled_datetime,
    hours
):
    appointment_id = appointment_ref.id

    reminder_id = reminder_document_id(
        appointment_id,
        scheduled_datetime,
        hours
    )

    reminder_ref = (
        db.collection("appointment_reminders")
        .document(reminder_id)
    )

    claimed = claim_reminder(
        db.transaction(),
        appointment_ref,
        reminder_ref,
        scheduled_datetime
    )

    if not claimed:
        return

    # Check again before sending.
    latest = appointment_ref.get().to_dict() or {}

    if (
        latest.get("status") != "confirmed"
        or get_appointment_datetime(latest) != scheduled_datetime
    ):
        reminder_ref.update({
            "status": "skipped",
            "updated_at": firestore.SERVER_TIMESTAMP,
        })
        return

    uid = latest.get("student_uid")

    if not isinstance(uid, str) or not uid:
        reminder_ref.update({
            "status": "skipped",
            "updated_at": firestore.SERVER_TIMESTAMP,
        })
        return

    tokens = get_student_tokens(uid)

    if not tokens:
        reminder_ref.update({
            "status": "no_devices",
            "updated_at": firestore.SERVER_TIMESTAMP,
        })
        return

    request_type = latest.get(
        "student_requestType",
        "Registrar Service"
    )

    appointment_date = latest["student_requestDate"]
    appointment_time = latest["student_requestTime"]

    title = (
        "Appointment Reminder - Tomorrow"
        if hours == 24
        else "Appointment Reminder - 1 Hour"
    )

    body = (
        f"{request_type} on "
        f"{appointment_date} at {appointment_time}"
    )

    successful = 0

    try:
        for start in range(0, len(tokens), 500):
            batch = tokens[start:start + 500]

            message = messaging.MulticastMessage(
                tokens=batch,
                notification=messaging.Notification(
                    title=title,
                    body=body[:200],
                ),
                data={
                    "type": "appointment_reminder",
                    "appointment_id": appointment_id,
                    "reminder_hours": str(hours),
                },
            )

            result = messaging.send_each_for_multicast(
                message
            )

            successful += result.success_count

            for response in result.responses:
                if not response.success:
                    logger.warning(
                        "Appointment reminder delivery failed: %s",
                        response.exception
                    )

        # Mark attempted to avoid duplicate pushes.
        reminder_ref.update({
            "status": (
                "sent" if successful > 0 else "attempted"
            ),
            "successful_devices": successful,
            "attempted_at": firestore.SERVER_TIMESTAMP,
            "updated_at": firestore.SERVER_TIMESTAMP,
        })

        logger.info(
            "Appointment %s: %sh reminder accepted by "
            "FCM for %s device(s).",
            appointment_id,
            hours,
            successful
        )

    except (
            Exception):
        logger.exception(
            "Reminder sending failed for appointment %s",
            appointment_id
        )

        # A failure may occur after FCM accepted a message.
        # Mark attempted rather than automatically retrying
        # and risking duplicate notifications.
        reminder_ref.update({
            "status": "attempted",
            "updated_at": firestore.SERVER_TIMESTAMP,
        })


def check_appointment_reminders():
    """Check all confirmed appointments for due reminders."""
    now = datetime.now(MANILA)

    try:
        appointments = (
            db.collection("appointments")
            .where("status", "==", "confirmed")
            .stream()
        )

        for appointment in appointments:
            data = appointment.to_dict() or {}

            scheduled_datetime = get_appointment_datetime(
                data
            )

            if scheduled_datetime is None:
                continue

            for hours in REMINDER_HOURS:
                reminder_time = (
                    scheduled_datetime
                    - timedelta(hours=hours)
                )

                delay = now - reminder_time

                # Never send early or excessively late.
                if not (
                    timedelta(0)
                    <= delay
                    <= timedelta(minutes=GRACE_MINUTES)
                ):
                    continue

                process_reminder(
                    appointment.reference,
                    data,
                    scheduled_datetime,
                    hours
                )

    except (
            Exception):
        logger.exception(
            "Appointment reminder check failed"
        )
