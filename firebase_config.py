import os
import json
import firebase_admin

from firebase_admin import credentials, firestore
from pathlib import Path


# ================= FIREBASE CREDENTIALS =================

firebase_credentials = os.getenv("FIREBASE_CREDENTIALS")

if firebase_credentials:
    # CLOUD DEPLOYMENT (RENDER)
    credential_data = json.loads(firebase_credentials)
    cred = credentials.Certificate(credential_data)

else:
    # LOCAL DEVELOPMENT
    key_path = Path(__file__).parent / "serviceAccountKey.json"
    cred = credentials.Certificate(str(key_path))


# ================= INITIALIZE FIREBASE =================

if not firebase_admin._apps:
    firebase_admin.initialize_app(cred)

db = firestore.client()

print("Firebase initialized successfully!")