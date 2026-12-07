from firebase_admin import auth
from firebase_config import db


admin_email = input("Enter Super Admin email: ").strip()

try:
    # STEP 1: Find the Firebase Authentication account.

    user = auth.get_user_by_email(admin_email)

    # STEP 2: Check if the account is already an admin.

    claims = user.custom_claims or {}

    if (
        claims.get("admin") is not True):
        print("Error: This account is not an administrator.")

    elif user.disabled:
        print("Error: This administrator account is disabled.")

    else:
        # STEP 3: Confirm the role assignment.

        print("Selected account:", user.email)

        confirm = input(
            "Grant Super Admin privileges? (yes/no): "
        ).strip().lower()

        if confirm == "yes":

            # STEP 4: Assign Super Admin permissions.

            claims["admin"] = True
            claims["super_admin"] = True

            auth.set_custom_user_claims(user.uid, claims)

            print("Super Admin role assigned successfully!")
            print("Admin UID:", user.uid)

        else:
            print("Operation cancelled.")

except auth.UserNotFoundError:
    print("Error: Account not found in Firebase Authentication.")