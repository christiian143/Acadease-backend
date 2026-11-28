
from firebase_admin import auth
from firebase_config import db

admin_email = input("Enter admin email: ").strip()

try:
    # Find the Firebase Authentication account
    user = auth.get_user_by_email(admin_email)

    # Give the account administrator permissions
    claims = user.custom_claims or {}
    claims["admin"] = True

    auth.set_custom_user_claims(user.uid, claims)

    print("Admin role assigned successfully!")
    print("Admin UID:", user.uid)

except auth.UserNotFoundError:
    print("Error: Admin account not found in Firebase Authentication.")
