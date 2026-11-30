from contextlib import asynccontextmanager
from apscheduler.schedulers.background import BackgroundScheduler
from services.appointment_reminder import check_appointment_reminders

from fastapi import FastAPI, Depends, Request
from fastapi.middleware.cors import CORSMiddleware

from routers import appointments, auth, disabled_dates, announcements, fcm_tokens, admin_management
from security import get_current_user, require_admin

from admin_dashboard import router as admin_dashboard_router
from admin_schedule import router as admin_schedule_router

import logging
import time
import uuid
import os


# ================= LOGGING CONFIGURATION =================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)

logger = logging.getLogger("acadease")


# ================= APPOINTMENT REMINDER SCHEDULER =================

scheduler = BackgroundScheduler(
    timezone="Asia/Manila"
)

scheduler.add_job(
    check_appointment_reminders,
    trigger="interval",
    minutes=1,
    id="appointment_reminders",
    replace_existing=True,
    max_instances=1,
    coalesce=True,
)


@asynccontextmanager
async def lifespan(app: FastAPI):

    scheduler.start()
    logger.info("Appointment reminder scheduler started.")

    try:
        yield

    finally:
        scheduler.shutdown(wait=False)
        logger.info("Appointment reminder scheduler stopped.")


# ================= FASTAPI APPLICATION =================

app = FastAPI(
    title="Acadease API",
    lifespan=lifespan,
)


# ================= CORS CONFIGURATION =================

# Local development origins
allowed_origins = [
    "http://localhost:8080",
    "http://127.0.0.1:8080",
    "http://192.168.1.7:8080",
    "http://192.168.1.3:8080",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://192.168.100.172:8080",
    "http://0.0.0.0:8080",
    "http://10.161.102.201:8080"
]

# Production frontend origins from environment variables.
# Supports multiple frontend URLs separated by commas.

frontend_urls = os.getenv("FRONTEND_URL", "")

for url in frontend_urls.split(","):
    url = url.strip().rstrip("/")

    if url and url not in allowed_origins:
        allowed_origins.append(url)


# Allows the Flutter Web frontend to communicate
# with the FastAPI backend locally and online.

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_origin_regex=r"^http://(localhost|127\.0\.0\.1):[0-9]+$",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ================= API ROUTERS =================

# Student appointment requests
app.include_router(appointments.router)

# Login and authentication
app.include_router(auth.router)

# Disabled appointment dates
app.include_router(disabled_dates.router)

# Announcements
app.include_router(announcements.router)

# Admin dashboard
app.include_router(admin_dashboard_router)

# Admin schedule management
app.include_router(admin_schedule_router)

# Firebase Cloud Messaging tokens
app.include_router(fcm_tokens.router)

# Super Admin account management and activity logs
app.include_router(admin_management.router)


# ================= REQUEST LOGGING =================

@app.middleware("http")
async def log_requests(request: Request, call_next):

    request_id = uuid.uuid4().hex[:8]
    start_time = time.perf_counter()

    logger.info(
        "Request started | ID=%s | Method=%s | Path=%s",
        request_id,
        request.method,
        request.url.path
    )

    try:
        response = await call_next(request)

    except Exception:
        logger.exception(
            "Request failed | ID=%s",
            request_id
        )
        raise

    duration = (time.perf_counter() - start_time) * 1000

    logger.info(
        "Request completed | ID=%s | Status=%s | Duration=%.2fms",
        request_id,
        response.status_code,
        duration
    )

    response.headers["X-Request-ID"] = request_id

    return response


# ================= HOME ENDPOINT =================

@app.get("/")
def home():

    return {
        "message": "Welcome to Acadease API"
    }


# ================= SERVER HEALTH CHECK =================

# Used by the Flutter loading screen to determine
# whether the Acadease backend is online and responding.
#
# This endpoint does not require authentication
# and does not perform any Firestore operations.

@app.get("/health", tags=["System"])
def health_check():

    return {
        "status": "ok",
        "service": "Acadease API"
    }


# ================= ADMIN TEST =================

@app.get("/admin/test", tags=["Admin"])
def test_admin_access(
    admin: dict = Depends(require_admin)
):

    return {
        "message": "Admin access granted",
        "uid": admin["uid"]
    }


# ================= AUTHENTICATION TEST =================

@app.get("/auth/me", tags=["Authentication"])
def test_authentication(
    user: dict = Depends(get_current_user)
):

    return {
        "message": "Authentication successful",
        "uid": user["uid"]
    }