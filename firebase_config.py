import firebase_admin
from firebase_admin import credentials, firestore
from pathlib import Path

key_path = Path(__file__).parent / "serviceAccountKey.json"

cred = credentials.Certificate(str(key_path))

firebase_admin.initialize_app(cred)

db = firestore.client()

print("Firebase initialized successfully!")

try:
    collections = list(db.collections())
    print("Firestore connection successful!")
except Exception as e:
    print("Firestore connection failed:", e)