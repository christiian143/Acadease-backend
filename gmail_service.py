import base64
import os
import json
from email.message import EmailMessage

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = [
    "https://www.googleapis.com/auth/gmail.send"
]

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CREDENTIALS_FILE = os.path.join(BASE_DIR, "credentials.json")
TOKEN_FILE = os.path.join(BASE_DIR, "token.json")


def get_gmail_service():
    creds = None

    # ================= RENDER ENVIRONMENT =================

    gmail_token = os.getenv("GMAIL_TOKEN_JSON")

    if gmail_token:
        creds = Credentials.from_authorized_user_info(
            json.loads(gmail_token),
            SCOPES
        )

        if creds.expired and creds.refresh_token:
            creds.refresh(Request())

        if not creds.valid:
            raise RuntimeError(
                "Gmail credentials are invalid or expired."
            )

        return build("gmail", "v1", credentials=creds)

    # Prevent interactive authentication on Render
    if os.getenv("RENDER") == "true":
        raise RuntimeError(
            "GMAIL_TOKEN_JSON is missing."
        )

    # ================= LOCAL ENVIRONMENT =================

    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(
            TOKEN_FILE, SCOPES
        )

    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())

    if not creds or not creds.valid:
        flow = InstalledAppFlow.from_client_secrets_file(
            CREDENTIALS_FILE, SCOPES
        )

        creds = flow.run_local_server(port=0)

    with open(TOKEN_FILE, "w") as token:
        token.write(creds.to_json())

    return build("gmail", "v1", credentials=creds)


# ================= SEND EMAIL =================

def send_gmail(to_email, subject, message):
    service = get_gmail_service()

    email = EmailMessage()
    email["To"] = to_email
    email["Subject"] = subject
    email.set_content(message)

    encoded_message = base64.urlsafe_b64encode(
        email.as_bytes()
    ).decode()

    result = service.users().messages().send(
        userId="me",
        body={"raw": encoded_message}
    ).execute()

    return result