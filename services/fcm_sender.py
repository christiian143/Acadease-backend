
import logging

from firebase_admin import messaging
from firebase_config import db

logger = logging.getLogger("acadease.fcm_sender")

# Use your actual deployed HTTPS URL when hosting Acadease.
APP_URL = "http://localhost:8080/"


def send_announcement_push(announcement_id: str, title: str):
    """
    Send a new-announcement push to registered student devices.

    Returns the number of messages accepted by FCM.
    """

    tokens = []
    token_documents = []

    # Read registered users from fcm_tokens.
    users = db.collection("fcm_tokens").list_documents()

    for user_ref in users:
        uid = user_ref.id

        # Verify this UID belongs to a student.
        student_docs = (
            db.collection("students")
            .where("uid", "==", uid)
            .limit(1)
            .stream()
        )

        if not any(True for _ in student_docs):
            continue

        # Read the student's registered devices.
        devices = user_ref.collection("devices").stream()

        for document in devices:
            data = document.to_dict() or {}

            if data.get("uid") != uid:
                continue

            if (
                data.get("enabled") is not True):
                continue

            if data.get("platform") != "web":
                continue

            token = data.get("token")

            if not isinstance(token, str) or not token.strip():
                continue

            tokens.append(token)
            token_documents.append(document.reference)

    if not tokens:
        logger.info("No registered student FCM devices found.")
        return 0

    successful = 0

    # Firebase allows up to 500 tokens per multicast request.
    for start in range(0, len(tokens), 500):
        batch_tokens = tokens[start:start + 500]
        batch_documents = token_documents[start:start + 500]

        message = messaging.MulticastMessage(
            tokens=batch_tokens,
            notification=messaging.Notification(
                title="New Acadease Announcement",
                body=title[:150],
            ),
            data={
                "type": "announcement",
                "announcement_id": announcement_id,
            },
        )

        try:
            result = messaging.send_each_for_multicast(message)
            successful += result.success_count

            for index, response in enumerate(result.responses):
                if response.success:
                    continue

                logger.warning(
                    "FCM delivery failed: %s",
                    response.exception,
                )

                error_code = getattr(
                    response.exception,
                    "code",
                    None,
                )

                if error_code in (
                    "registration-token-not-registered",
                    "invalid-registration-token",
                ):
                    batch_documents[index].delete()

        except (
                Exception):
            logger.exception(
                "FCM multicast request failed."
            )

    logger.info(
        "Announcement %s: %s/%s messages accepted by FCM.",
        announcement_id,
        successful,
        len(tokens),
    )

    return successful
