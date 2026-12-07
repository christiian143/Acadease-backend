import logging

from firebase_admin import messaging
from firebase_config import db

logger = logging.getLogger("acadease.fcm_sender")

# ==========================================
# DEPLOYED FRONTEND URL
# ==========================================

APP_URL = "https://acadease-4964a.web.app/"


# ==========================================
# SEND ANNOUNCEMENT PUSH NOTIFICATION
# ==========================================

def send_announcement_push(
    announcement_id: str,
    title: str
):
    logger.info(
        "FCM: Starting announcement push for %s",
        announcement_id,
    )

    tokens = []
    token_documents = []

    scanned_users = 0
    scanned_devices = 0
    skipped_users = 0
    skipped_devices = 0

    # ==========================================
    # READ REGISTERED STUDENT DEVICES
    # ==========================================

    try:
        users = db.collection(
            "fcm_tokens"
        ).list_documents()

        for user_ref in users:
            scanned_users += 1

            uid = user_ref.id

            # Verify that the account belongs to a student.

            student_docs = (
                db.collection("students")
                .where("uid", "==", uid)
                .limit(1)
                .stream()
            )

            if not any(True for _ in student_docs):
                skipped_users += 1

                logger.info(
                    "FCM: Skipped non-student account."
                )

                continue

            # Read registered devices.

            devices = (
                user_ref.collection("devices").stream()
            )

            for document in devices:
                scanned_devices += 1

                data = document.to_dict() or {}

                if data.get("uid") != uid:
                    skipped_devices += 1

                    logger.warning(
                        "FCM: Device UID mismatch."
                    )

                    continue

                if (
                    data.get("enabled") is not True):
                    skipped_devices += 1

                    logger.info(
                        "FCM: Device is disabled."
                    )

                    continue

                if data.get("platform") != "web":
                    skipped_devices += 1

                    logger.info(
                        "FCM: Device platform is not web."
                    )

                    continue

                token = data.get("token")

                if (
                    not isinstance(token, str)
                    or not token.strip()
                ):
                    skipped_devices += 1

                    logger.warning(
                        "FCM: Device token is missing or invalid."
                    )

                    continue

                tokens.append(token.strip())

                token_documents.append(
                    document.reference
                )

    except (
            Exception):
        logger.exception(
            "FCM: Failed to read registered devices "
            "from Firestore."
        )

        return 0

    # ==========================================
    # REGISTRATION SUMMARY
    # ==========================================

    logger.info(
        "FCM: Users scanned=%s, "
        "devices scanned=%s, "
        "skipped users=%s, "
        "skipped devices=%s, "
        "valid tokens=%s",
        scanned_users,
        scanned_devices,
        skipped_users,
        skipped_devices,
        len(tokens),
    )

    if not tokens:
        logger.warning(
            "FCM: No registered student devices found."
        )

        return 0

    successful = 0
    failed = 0

    # ==========================================
    # SEND NOTIFICATIONS IN BATCHES
    # ==========================================

    for start in range(0, len(tokens), 500):

        batch_tokens = tokens[start:start + 500]

        batch_documents = token_documents[
            start:start + 500
        ]

        try:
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

                webpush=messaging.WebpushConfig(
                    notification=(
                        messaging.WebpushNotification(
                            icon=(
                                f"{APP_URL}"
                                "icons/Acadease-192.png"
                            ),
                        )
                    ),

                    fcm_options=(
                        messaging.WebpushFCMOptions(
                            link=APP_URL,
                        )
                    ),
                ),
            )

            logger.info(
                "FCM: Sending notification to %s devices.",
                len(batch_tokens),
            )

            result = messaging.send_each_for_multicast(
                message
            )

            successful += result.success_count
            failed += result.failure_count

            logger.info(
                "FCM: Batch accepted=%s, failed=%s",
                result.success_count,
                result.failure_count,
            )

            # ==========================================
            # HANDLE FAILED REGISTRATION TOKENS
            # ==========================================

            for index, response in enumerate(
                result.responses
            ):
                if response.success:
                    continue

                error = response.exception

                error_code = getattr(
                    error,
                    "code",
                    None,
                )

                logger.warning(
                    "FCM: Delivery failed. "
                    "Error type=%s, code=%s",
                    type(error).__name__,
                    error_code,
                )

                # Remove tokens confirmed to be unregistered.

                if isinstance(
                    error,
                    messaging.UnregisteredError,
                ):
                    try:
                        batch_documents[index].delete()

                        logger.info(
                            "FCM: Removed unregistered token."
                        )

                    except (
                            Exception):
                        logger.exception(
                            "FCM: Failed to remove "
                            "unregistered token."
                        )

        except (
                Exception):
            failed += len(batch_tokens)

            logger.exception(
                "FCM: Multicast request failed."
            )

    # ==========================================
    # FINAL DELIVERY SUMMARY
    # ==========================================

    logger.info(
        "FCM: Announcement %s completed. "
        "Accepted=%s, failed=%s, total=%s",
        announcement_id,
        successful,
        failed,
        len(tokens),
    )

    return successful