from typing import Any

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from firebase_admin import auth
from firebase_admin import exceptions as firebase_exceptions


bearer_scheme = HTTPBearer(auto_error=False)


# ==================================================
# AUTHENTICATED USER
# ==================================================

def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(
        bearer_scheme
    )
) -> dict[str, Any]:

    # STEP 1: Check if a Bearer Token was provided.

    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"}
        )

    # STEP 2: Verify the token using Firebase.

    try:
        decoded_token = auth.verify_id_token(
            credentials.credentials,
            check_revoked=True
        )

    # Reject deactivated accounts.

    except auth.UserDisabledError:
        raise HTTPException(
            status_code=403,
            detail="This account has been deactivated."
        ) from None

    # Reject invalid, expired or revoked tokens.

    except (
        auth.InvalidIdTokenError,
        auth.ExpiredIdTokenError,
        auth.RevokedIdTokenError,
        firebase_exceptions.FirebaseError,
        ValueError
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired authentication token",
            headers={"WWW-Authenticate": "Bearer"}
        ) from None

    # STEP 3: Require a verified email for students.

    if (
        decoded_token.get("admin") is not True
        and decoded_token.get("email_verified") is not True
    ):
        raise HTTPException(
            status_code=403,
            detail="Please verify your email first"
        )

    # STEP 4: Return authenticated user information.

    return decoded_token


# ==================================================
# ADMIN AUTHORIZATION
# ==================================================

def require_admin(
    current_user: dict[str, Any] = Depends(get_current_user)
) -> dict[str, Any]:

    if (
    current_user.get("admin") is not True):
        raise HTTPException(
            status_code=403,
            detail="Admin access required"
        )

    return current_user


# ==================================================
# SUPER ADMIN AUTHORIZATION
# ==================================================

def require_super_admin(
    current_user: dict[str, Any] = Depends(require_admin)
) -> dict[str, Any]:

    if (current_user.get("super_admin")
    is not True):
        raise HTTPException(
            status_code=403,
            detail="Super Admin access required"
        )

    return current_user