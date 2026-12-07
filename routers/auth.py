import logging
import os

import requests

from dotenv import load_dotenv
from fastapi import APIRouter, HTTPException, Header
from firebase_admin import auth
from firebase_admin import exceptions as firebase_exceptions
from firebase_config import db
from google.api_core.exceptions import Conflict
from google.cloud import firestore
from pydantic import BaseModel, EmailStr, Field

from services.activity_logger import log_admin_activity

from fastapi import Depends
from security import require_admin, get_current_user
from datetime import datetime, timezone


# ================= CONFIGURATION =================

load_dotenv()

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/auth",
    tags=["Authentication"]
)


# ================= REQUEST MODELS =================

class StudentRegistration(BaseModel):
    student_id: str = Field(pattern=r"^\d{2}-\d{5}$")
    first_name: str = Field(min_length=1)
    middle_name: str = ""
    last_name: str = Field(min_length=1)
    student_course: str = Field(min_length=1)
    student_year: str = Field(
        pattern=r"^(1st|2nd|3rd|4th) Year$"
    )
    email: EmailStr
    password: str = Field(min_length=8)


class StudentLogin(BaseModel):
    student_id: str
    password: str


class AdminLogin(BaseModel):
    email: EmailStr
    password: str


class ResendVerificationRequest(BaseModel):
    student_id: str
    password: str


class ForgotPasswordRequest(BaseModel):
    email: EmailStr

class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1)
    new_password: str = Field(min_length=8)


class UpdateAvatarRequest(BaseModel):
    avatar_id: str = Field(pattern=r"^((male|female)_0[1-5])?$")


# ================= HELPERS =================

def normalize_text(value: str) -> str:
    return " ".join(value.strip().split()).casefold()


def normalize_name(value: str) -> str:
    return normalize_text(value).replace(".", "")


def build_full_name(
    first_name: str,
    middle_name: str,
    last_name: str
) -> str:

    parts = [
        first_name.strip(),
        middle_name.strip(),
        last_name.strip()
    ]

    return " ".join(
        part for part in parts if part
    )


def get_firebase_api_key() -> str:

    api_key = os.getenv("FIREBASE_WEB_API_KEY")

    if not api_key:
        raise HTTPException(
            status_code=500,
            detail="Firebase API key is not configured"
        )

    return api_key


# ================= FIREBASE PASSWORD LOGIN =================

def firebase_password_login(
    email: str,
    password: str
) -> dict:

    api_key = get_firebase_api_key()

    url = (
        "https://identitytoolkit.googleapis.com/v1/"
        f"accounts:signInWithPassword?key={api_key}"
    )

    try:
        response = requests.post(
            url,
            json={
                "email": email,
                "password": password,
                "returnSecureToken": True
            },
            timeout=10
        )

    except requests.RequestException:
        logger.exception(
            "Firebase authentication request failed"
        )

        raise HTTPException(
            status_code=503,
            detail="Authentication service unavailable"
        ) from None

    if response.status_code != 200:

        if response.status_code == 400:
            raise HTTPException(
                status_code=401,
                detail="Invalid credentials"
            )

        raise HTTPException(
            status_code=503,
            detail="Authentication service unavailable"
        )

    return response.json()


# ================= EMAIL VERIFICATION HELPER =================

def send_firebase_verification_email(
    id_token: str
) -> None:

    api_key = get_firebase_api_key()

    url = (
        "https://identitytoolkit.googleapis.com/v1/"
        f"accounts:sendOobCode?key={api_key}"
    )

    try:
        response = requests.post(
            url,
            json={
                "requestType": "VERIFY_EMAIL",
                "idToken": id_token
            },
            timeout=15
        )

    except requests.RequestException:
        logger.exception(
            "Firebase verification request failed"
        )

        raise HTTPException(
            status_code=503,
            detail="Verification email service unavailable"
        ) from None

    if response.status_code != 200:

        logger.error(
            "Firebase verification request failed. "
            "HTTP status: %s",
            response.status_code
        )

        raise HTTPException(
            status_code=503,
            detail=(
                "Could not send verification email. "
                "Please try again later."
            )
        )


# ================= PASSWORD RESET HELPER =================

def send_firebase_password_reset_email(
    email: str
) -> None:

    api_key = get_firebase_api_key()

    url = (
        "https://identitytoolkit.googleapis.com/v1/"
        f"accounts:sendOobCode?key={api_key}"
    )

    try:
        response = requests.post(
            url,
            json={
                "requestType": "PASSWORD_RESET",
                "email": email
            },
            timeout=15
        )

    except requests.RequestException:
        logger.exception(
            "Firebase password reset request failed"
        )

        raise HTTPException(
            status_code=503,
            detail="Password reset service unavailable"
        ) from None

    if response.status_code != 200:

        error_code = ""

        if "application/json" in response.headers.get(
            "content-type", ""
        ):
            try:
                error_code = (
                    response.json()
                    .get("error", {})
                    .get("message", "")
                )
            except ValueError:
                pass

        if error_code == "EMAIL_NOT_FOUND":
            return

        logger.error(
            "Firebase password reset request failed. "
            "HTTP status: %s",
            response.status_code
        )

        raise HTTPException(
            status_code=503,
            detail=(
                "Password reset service is temporarily "
                "unavailable. Please try again later."
            )
        )


# ================= REGISTRATION CLEANUP =================

def remove_registration_reservation(
    student_ref
) -> None:

    try:
        student_ref.delete()

    except (
            Exception):
        logger.exception(
            "Failed to clean up registration reservation"
        )


# ================= STUDENT LOGIN HELPER =================

def get_student_for_login(
    student_id: str,
    password: str
):

    invalid_credentials = HTTPException(
        status_code=401,
        detail="Invalid Student ID or password"
    )

    student_doc = (
        db.collection("students")
        .document(student_id.strip())
        .get()
    )

    if not student_doc.exists:
        raise invalid_credentials

    student = student_doc.to_dict() or {}

    if student.get("registration_status") not in (
        "active",
        "pending_verification"
    ):
        raise invalid_credentials

    email = student.get("email")
    uid = student.get("uid")

    if not isinstance(email, str) or not email:
        raise invalid_credentials

    if not isinstance(uid, str) or not uid:
        raise invalid_credentials

    try:
        result = firebase_password_login(
            email=email,
            password=password
        )

    except HTTPException as exc:
        if exc.status_code == 401:
            raise invalid_credentials from None
        raise

    if result.get("localId") != uid:
        raise invalid_credentials

    return student_doc, student, uid, result


# ================= STUDENT REGISTRATION =================

@router.post("/register", status_code=201)
def register_student(data: StudentRegistration):

    student_id = data.student_id
    email = str(data.email).strip().lower()

    # STEP 1: CHECK OFFICIAL STUDENT RECORDS

    registered_doc = (
        db.collection("registered_students")
        .document(student_id)
        .get()
    )

    if not registered_doc.exists:
        raise HTTPException(
            status_code=403,
            detail="Student information could not be verified"
        )

    registered = registered_doc.to_dict() or {}

    registered_first_name = registered.get(
        "first_name", ""
    )

    registered_middle_name = registered.get(
        "middle_name", ""
    )

    registered_last_name = registered.get(
        "last_name", ""
    )

    registered_course = registered.get(
        "student_course", ""
    )

    registered_year = registered.get(
        "student_year", ""
    )

    registered_email = registered.get(
        "student_email", ""
    )

    # STEP 2: CHECK OFFICIAL RECORD FIELD TYPES

    if not all(
        isinstance(value, str)
        for value in (
            registered_first_name,
            registered_middle_name,
            registered_last_name,
            registered_course,
            registered_year,
            registered_email
        )
    ):
        raise HTTPException(
            status_code=403,
            detail="Student information could not be verified"
        )

    # STEP 3: VERIFY STUDENT INFORMATION

    first_name_matches = (
        bool(normalize_name(data.first_name))
        and normalize_name(data.first_name)
        == normalize_name(registered_first_name)
    )

    last_name_matches = (
        bool(normalize_name(data.last_name))
        and normalize_name(data.last_name)
        == normalize_name(registered_last_name)
    )

    # Middle name is optional and is not used
    # for identity matching.

    course_matches = (
        normalize_text(data.student_course)
        == normalize_text(registered_course)
    )

    year_matches = (
        normalize_text(data.student_year)
        == normalize_text(registered_year)
    )

    email_matches = (
        email == registered_email.strip().lower()
    )

    if not (
        first_name_matches
        and last_name_matches
        and course_matches
        and year_matches
        and email_matches
    ):
        raise HTTPException(
            status_code=403,
            detail="Student information could not be verified"
        )

    # STEP 4: BUILD OFFICIAL FULL NAME

    official_full_name = build_full_name(
        registered_first_name,
        registered_middle_name,
        registered_last_name
    )

    # STEP 5: RESERVE STUDENT ID

    student_ref = (
        db.collection("students")
        .document(student_id)
    )

    try:
        student_ref.create({
            "student_id": student_id,
            "registration_status": "creating",
            "created_at": firestore.SERVER_TIMESTAMP
        })

    except Conflict:
        raise HTTPException(
            status_code=409,
            detail=(
                "Student ID already has an account "
                "or pending registration"
            )
        ) from None

    except Exception:
        logger.exception(
            "Failed to reserve Student ID"
        )

        raise HTTPException(
            status_code=503,
            detail="Could not reserve Student ID"
        ) from None

    # STEP 6: CREATE FIREBASE AUTH ACCOUNT

    try:
        user = auth.create_user(
            email=email,
            password=data.password,
            display_name=official_full_name,
            email_verified=False
        )

    except auth.EmailAlreadyExistsError:

        remove_registration_reservation(student_ref)

        raise HTTPException(
            status_code=409,
            detail="Email address is already registered"
        ) from None

    except firebase_exceptions.FirebaseError:

        remove_registration_reservation(student_ref)

        logger.exception(
            "Firebase account creation failed"
        )

        raise HTTPException(
            status_code=503,
            detail="Unable to create student account"
        ) from None

    # STEP 7: SAVE STUDENT PROFILE TO FIRESTORE

    try:
        student_ref.update({
            "uid": user.uid,

            # SEPARATE NAME FIELDS
            "first_name": registered_first_name,
            "middle_name": registered_middle_name,
            "last_name": registered_last_name,

            # FULL NAME FOR DASHBOARD
            "student_name": official_full_name,

            # COURSE AND YEAR LEVEL FOR DASHBOARD
            "student_course": registered_course,
            "student_year": registered_year,

            "email": email,
            "avatar_id": "",
            "registration_status": "pending_verification",
            "updated_at": firestore.SERVER_TIMESTAMP
        })

    except Exception:

        logger.exception(
            "Failed to save pending student account"
        )

        raise HTTPException(
            status_code=503,
            detail=(
                "Account created, but student profile "
                "could not be completed. "
                "Contact the administrator."
            )
        ) from None

    # STEP 8: SIGN IN NEWLY CREATED STUDENT

    try:
        login_result = firebase_password_login(
            email=email,
            password=data.password
        )

        if login_result.get("localId") != user.uid:
            raise HTTPException(
                status_code=503,
                detail="Account identity verification failed"
            )

        # STEP 9: SEND VERIFICATION EMAIL

        send_firebase_verification_email(
            id_token=login_result["idToken"]
        )

    except HTTPException:

        logger.warning(
            "Registration created but verification "
            "email could not be delivered"
        )

        raise HTTPException(
            status_code=503,
            detail=(
                "Account created, but verification email "
                "could not be sent. Use resend-verification "
                "to try again."
            )
        ) from None

    # STEP 10: RETURN REGISTRATION RESULT

    return {
        "message": (
            "Account created successfully. "
            "Please check your email and verify "
            "your account before logging in."
        ),
        "student_id": student_id,
        "student_name": official_full_name,
        "first_name": registered_first_name,
        "middle_name": registered_middle_name,
        "last_name": registered_last_name,
        "student_course": registered_course,
        "student_year": registered_year,
        "uid": user.uid,
        "registration_status": "pending_verification"
    }


# ================= RESEND VERIFICATION =================

@router.post("/resend-verification")
def resend_verification(
    data: ResendVerificationRequest
):

    student_doc, student, uid, result = (
        get_student_for_login(
            student_id=data.student_id,
            password=data.password
        )
    )

    try:
        firebase_user = auth.get_user(uid)

    except firebase_exceptions.FirebaseError:

        logger.exception(
            "Failed to retrieve Firebase user"
        )

        raise HTTPException(
            status_code=503,
            detail="Unable to check account status"
        ) from None

    if firebase_user.email_verified:
        return {
            "message": "Email is already verified"
        }

    send_firebase_verification_email(
        id_token=result["idToken"]
    )

    return {
        "message": (
            "Verification email requested successfully. "
            "Please check your inbox and spam folder."
        )
    }


# ================= FORGOT PASSWORD =================

@router.post("/forgot-password")
def forgot_password(
    data: ForgotPasswordRequest
):

    email = str(data.email).strip().lower()

    send_firebase_password_reset_email(
        email=email
    )

    return {
        "message": (
            "If an account exists for this email, "
            "a password reset link will be sent. "
            "Please check your inbox and spam folder."
        )
    }


# ================= STUDENT LOGIN =================

@router.post("/login")
def login_student(data: StudentLogin):

    student_id = data.student_id.strip()

    if not student_id or not data.password:
        raise HTTPException(
            status_code=400,
            detail="Student ID and password are required"
        )

    student_doc, student, uid, result = (
        get_student_for_login(
            student_id=student_id,
            password=data.password
        )
    )

    # STEP 1: CHECK EMAIL VERIFICATION

    try:
        firebase_user = auth.get_user(uid)

    except firebase_exceptions.FirebaseError:

        logger.exception(
            "Failed to retrieve Firebase user"
        )

        raise HTTPException(
            status_code=503,
            detail="Unable to verify account status"
        ) from None

    if not firebase_user.email_verified:
        raise HTTPException(
            status_code=403,
            detail=(
                "Please verify your registered "
                "email before logging in"
            )
        )

    # STEP 2: ACTIVATE VERIFIED STUDENT

    if student.get(
        "registration_status"
    ) == "pending_verification":

        try:
            student_doc.reference.update({
                "registration_status": "active",
                "verified_at": firestore.SERVER_TIMESTAMP
            })

        except Exception:

            logger.exception(
                "Failed to activate verified student"
            )

            raise HTTPException(
                status_code=503,
                detail="Could not activate student account"
            ) from None

    # STEP 3: RETURN AUTHENTICATION TOKENS
    # AND STUDENT INFORMATION FOR DASHBOARD

    return {
        "message": "Login successful",

        # STUDENT INFORMATION
        "student_id": student_id,
        "student_name": student.get("student_name"),
        "first_name": student.get("first_name"),
        "middle_name": student.get("middle_name"),
        "last_name": student.get("last_name"),

        # NEW: INCLUDE COURSE IN LOGIN RESPONSE
        "student_course": student.get("student_course"),

        # YEAR LEVEL
        "student_year": student.get("student_year"),

        "email": student.get("email"),
        "avatar_id": student.get("avatar_id", ""),

        # AUTHENTICATION
        "uid": uid,
        "id_token": result["idToken"],
        "refresh_token": result["refreshToken"],
        "expires_in": result["expiresIn"]
    }


# ================= ADMIN LOGIN =================

@router.post("/admin/login")
def login_admin(data: AdminLogin):

    # STEP 1: AUTHENTICATE ADMINISTRATOR

    try:
        result = firebase_password_login(
            email=str(data.email),
            password=data.password
        )

    except HTTPException as exc:

        if exc.status_code == 401:
            raise HTTPException(
                status_code=401,
                detail="Invalid email or password"
            ) from None

        raise

    # STEP 2: VERIFY FIREBASE ID TOKEN

    try:
        decoded_token = auth.verify_id_token(
            result["idToken"],
            check_revoked=True
        )

    except auth.UserDisabledError:
        raise HTTPException(
            status_code=403,
            detail="This administrator account has been deactivated."
        ) from None

    except (
        auth.InvalidIdTokenError,
        auth.ExpiredIdTokenError,
        auth.RevokedIdTokenError
    ):
        raise HTTPException(
            status_code=401,
            detail="Authentication failed"
        ) from None

    # STEP 3: CHECK ADMIN PRIVILEGES

    if (
        decoded_token.get("admin") is not True):
        raise HTTPException(
            status_code=403,
            detail="Admin access required"
        )

    # STEP 4: IDENTIFY ADMINISTRATOR ROLE

    uid = decoded_token["uid"]

    admin_email = decoded_token.get(
        "email", str(data.email)
    )

    is_super_admin = (
        decoded_token.get("super_admin") is True
    )

    # STEP 5: RECORD SUCCESSFUL ADMIN LOGIN

    try:
        log_admin_activity(
            admin_uid=uid,
            admin_email=admin_email,
            action="LOGIN",
            description="Administrator logged in successfully",
            is_super_admin=is_super_admin
        )

    except Exception:
        logger.exception("Failed to record admin login")

        raise HTTPException(
            status_code=503,
            detail="Unable to record login. Please try again."
        ) from None

    # STEP 6: RETURN ADMIN TOKENS AND PERMISSIONS

    return {
        "message": "Admin login successful",
        "uid": uid,
        "email": admin_email,
        "role": "admin",
        "super_admin": is_super_admin,
        "id_token": result["idToken"],
        "refresh_token": result["refreshToken"],
        "expires_in": result["expiresIn"]
    }


# ================= ADMIN LOGIN ACTIVITY =================

@router.post("/admin/log-login")
def record_admin_login(
    current_user: dict = Depends(require_admin)
):

    uid = current_user["uid"]
    email = current_user.get("email", "")
    is_super_admin = (
        current_user.get("super_admin") is True
    )

    # Use Firebase's verified authentication time.
    auth_time = int(current_user["auth_time"])

    # Prevent duplicate records for the same login session.
    document_id = f"login_{uid}_{auth_time}"

    activity_ref = (
        db.collection("admin_activity_logs")
        .document(document_id)
    )

    try:
        activity_ref.create({
            "admin_uid": uid,
            "admin_email": email,
            "admin_role": (
                "super_admin"
                if is_super_admin
                else "admin"
            ),
            "action": "LOGIN",
            "description": "Administrator logged in successfully",
            "target_id": None,
            "timestamp": firestore.SERVER_TIMESTAMP,
            "login_at": datetime.fromtimestamp(
                auth_time,
                tz=timezone.utc
            )
        })

    except Conflict:
        return {
            "message": "Login already recorded"
        }

    except Exception:
        logger.exception("Failed to record admin login")

        raise HTTPException(
            status_code=503,
            detail="Unable to record login activity"
        ) from None

    return {
        "message": "Admin login recorded successfully",
        "super_admin": is_super_admin
    }


# ================= RESTORE LOGIN SESSION =================




@router.get("/session")
def restore_session(
    user: dict = Depends(get_current_user)
):
    uid = user["uid"]

    # Check the Firebase admin custom claim.
    firebase_user = auth.get_user(uid)

    if firebase_user.custom_claims and (
            firebase_user.custom_claims.get("admin") is True
    ):
        return {
            "role": "admin",
            "uid": uid,
            "email": firebase_user.email,
            "super_admin": (
                    firebase_user.custom_claims.get(
                        "super_admin"
                    ) is True
            )
        }

    # Find the student account belonging to this UID.
    student_docs = list(
        db.collection("students")
        .where("uid", "==", uid)
        .limit(1)
        .stream()
    )

    if not student_docs:
        raise HTTPException(
            status_code=403,
            detail="Student account not found"
        )

    student = student_docs[0].to_dict() or {}

    if student.get("registration_status") != "active":
        raise HTTPException(
            status_code=403,
            detail="Student account is not active"
        )

    if not firebase_user.email_verified:
        raise HTTPException(
            status_code=403,
            detail="Email verification required"
        )

    return {
        "role": "student",
        "uid": uid,
        "student_id": student.get("student_id"),
        "student_name": student.get("student_name"),
        "student_course": student.get("student_course"),
        "student_year": student.get("student_year"),
        "avatar_id": student.get("avatar_id", "")
    }





# ================= CHANGE PASSWORD =================

@router.post("/change-password")
def change_password(
    data: ChangePasswordRequest,
    authorization: str | None = Header(default=None)
):
    # STEP 1: REQUIRE A FIREBASE BEARER TOKEN

    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="Authentication required"
        )

    id_token = authorization[7:].strip()

    if not id_token:
        raise HTTPException(
            status_code=401,
            detail="Invalid authentication token"
        )

    # STEP 2: VERIFY THE AUTHENTICATED USER

    try:
        decoded_token = auth.verify_id_token(
            id_token,
            check_revoked=True
        )
    except Exception:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired authentication token"
        ) from None

    uid = decoded_token["uid"]

    # STEP 3: RETRIEVE THE FIREBASE ACCOUNT

    try:
        firebase_user = auth.get_user(uid)
    except firebase_exceptions.FirebaseError:
        logger.exception("Failed to retrieve account")

        raise HTTPException(
            status_code=503,
            detail="Unable to retrieve account"
        ) from None

    email = firebase_user.email

    if not email:
        raise HTTPException(
            status_code=400,
            detail="Account has no registered email"
        )

    # STEP 4: VERIFY THE CURRENT PASSWORD

    try:
        login_result = firebase_password_login(
            email=email,
            password=data.current_password
        )
    except HTTPException as exc:
        if exc.status_code == 401:
            raise HTTPException(
                status_code=401,
                detail="Current password is incorrect"
            ) from None
        raise

    if login_result.get("localId") != uid:
        raise HTTPException(
            status_code=401,
            detail="Account verification failed"
        )

    # STEP 5: VALIDATE THE NEW PASSWORD

    if data.current_password == data.new_password:
        raise HTTPException(
            status_code=400,
            detail="New password must be different"
        )

    # STEP 6: UPDATE FIREBASE AUTHENTICATION

    try:
        auth.update_user(
            uid,
            password=data.new_password
        )
    except (ValueError, firebase_exceptions.FirebaseError):
        logger.exception("Failed to update password")

        raise HTTPException(
            status_code=503,
            detail="Unable to update password"
        ) from None

    # STEP 7: RETURN SUCCESS

    return {
        "message": (
            "Password updated successfully. "
            "Please sign in again."
        )
    }


# ================= UPDATE STUDENT AVATAR =================

@router.patch("/avatar")
def update_student_avatar(
    data: UpdateAvatarRequest,
    user: dict = Depends(get_current_user)
):
    uid = user["uid"]

    if (
        user.get("admin") is True):
        raise HTTPException(status_code=403, detail="Student access required")

    if (
        user.get("email_verified") is not True):
        raise HTTPException(status_code=403, detail="Email verification required")

    try:
        student_docs = list(
            db.collection("students")
            .where("uid", "==", uid)
            .limit(1)
            .stream()
        )

        if not student_docs:
            raise HTTPException(status_code=403, detail="Student account not found")

        student_doc = student_docs[0]
        student = student_doc.to_dict() or {}

        if student.get("registration_status") != "active":
            raise HTTPException(status_code=403, detail="Student account is not active")

        student_doc.reference.update({
            "avatar_id": data.avatar_id,
            "updated_at": firestore.SERVER_TIMESTAMP
        })

    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to update student avatar")
        raise HTTPException(status_code=503, detail="Unable to update avatar") from None

    return {
        "message": (
            "Avatar removed successfully"
            if data.avatar_id == ""
            else "Avatar updated successfully"
        ),
        "avatar_id": data.avatar_id
    }

