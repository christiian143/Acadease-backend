
import base64
import html
from email.message import EmailMessage

from gmail_service import get_gmail_service


# =====================================================
# REGISTRAR WINDOW ASSIGNMENTS
# =====================================================

# These names match the Flutter Services screen.
#
# Window 3 assignments are provisional.
# Confirm them with the Registrar's Office.

SERVICE_WINDOWS = {
    # WINDOW 1
    "Good Moral Certificate": 1,

    # WINDOW 2
    "Certificate of Enrollment": 2,
    "Diploma": 2,
    "Statement of Grades (SOG)": 2,
    "Certificate of Graduation": 2,

    # WINDOW 3 -
    "Registration Form": 3,
    "Request for Student Records": 3,
    "Other Registrar Concerns": 3,

    # WINDOW 4
    "Transcript of Records (TOR)": 4,
    "Certified True Copy of Documents": 4
}


# Legacy names for existing appointments.
# These preserve compatibility with older records.

LEGACY_SERVICE_WINDOWS = {
    "general": 1,
    "good moral": 1,
    "certificate of enrollment": 2,
    "diploma": 2,
    "sog": 2,
    "certificate of graduation": 2,
    "others - window 3": 3,
    "certified true copy": 4,
    "tor": 4,
    "others - window 4": 4,
}


def normalize_service(service: str) -> str:
    """
    Normalizes service names for matching.
    """

    if not isinstance(service, str):
        raise ValueError("Service name must be a string.")

    return " ".join(service.strip().casefold().split())


def get_assigned_window(service: str) -> int:
    """
    Returns the assigned registrar window.

    Supports:
    - All nine current Flutter services
    - Legacy service names from older appointments

    Raises ValueError for unknown services.
    """

    normalized = normalize_service(service)

    if not normalized:
        raise ValueError("Please select a registrar service.")

    for service_name, window in SERVICE_WINDOWS.items():
        if normalize_service(service_name) == normalized:
            return window

    if normalized in LEGACY_SERVICE_WINDOWS:
        return LEGACY_SERVICE_WINDOWS[normalized]

    raise ValueError(
        f"Unknown or unsupported registrar service: {service}"
    )


# =====================================================
# GMAIL EMAIL HELPER
# =====================================================

def send_email(
    student_email: str,
    subject: str,
    email_html: str
):
    """
    Sends an HTML email using the existing Gmail API.
    """

    service = get_gmail_service()

    message = EmailMessage()

    message["To"] = student_email
    message["Subject"] = subject

    message.set_content(
        "Please open this email in an HTML-compatible "
        "email application."
    )

    message.add_alternative(
        email_html,
        subtype="html"
    )

    encoded_message = base64.urlsafe_b64encode(
        message.as_bytes()
    ).decode("utf-8")

    return service.users().messages().send(
        userId="me",
        body={
            "raw": encoded_message
        }
    ).execute()


# =====================================================
# SHARED EMAIL DESIGN
# =====================================================

def build_email_template(
    title: str,
    body_html: str,
    title_color: str = "#194AAB"
) -> str:
    """
    Creates the common Acadease email layout.

    Used by confirmation and cancellation emails.
    """

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="UTF-8">
        <meta name="viewport"
              content="width=device-width, initial-scale=1">
    </head>

    <body style="
        margin: 0;
        padding: 24px 12px;
        background-color: #eef3fb;
        font-family: Arial, sans-serif;
        color: #192B4A;
    ">

        <div style="
            max-width: 560px;
            margin: auto;
            background-color: #ffffff;
            border-radius: 12px;
            overflow: hidden;
        ">

            <!-- HEADER -->

            <div style="
                background-color: #194AAB;
                padding: 28px;
                text-align: center;
                color: white;
            ">

                <h1 style="
                    margin: 0;
                    font-size: 30px;
                ">
                    ACADEASE
                </h1>

                <p style="
                    margin-bottom: 0;
                    font-size: 13px;
                    color: #dbeafe;
                ">
                    Student Appointment
                </p>

            </div>

            <!-- BODY -->

            <div style="padding: 28px;">

                <h2 style="
                    color: {title_color};
                    margin-top: 0;
                ">
                    {title}
                </h2>

                {body_html}

                <!-- FOOTER -->

                <hr style="
                    border: none;
                    border-top: 1px solid #e2e8f0;
                    margin-top: 28px;
                ">

                <p style="
                    text-align: center;
                    color: #94a3b8;
                    font-size: 12px;
                    line-height: 1.6;
                ">
                    This is an automated notification
                    from Acadease.
                </p>

            </div>

        </div>

    </body>
    </html>
    """


# =====================================================
# APPOINTMENT DETAILS TABLE
# =====================================================

def build_appointment_details(
    appointment_date: str,
    appointment_time: str,
    request_type: str,
    status: str
) -> str:
    #GENERATES APPOINTMENT DETAILS

    safe_date = html.escape(str(appointment_date))
    safe_time = html.escape(str(appointment_time))
    safe_service = html.escape(str(request_type))
    safe_status = html.escape(str(status))

    status_color = (
        "#15803d"
        if status.casefold() == "confirmed"
        else "#b91c1c"
    )

    return f"""
    <h3 style="color: #192B4A;">
        Appointment Details
    </h3>

    <table style="
        width: 100%;
        background-color: #f1f5fb;
        border-radius: 8px;
        padding: 16px;
        border-spacing: 0;
    ">

        <tr>
            <td style="padding: 10px;">
                Service
            </td>

            <td style="
                padding: 10px;
                font-weight: bold;
            ">
                {safe_service}
            </td>
        </tr>

        <tr>
            <td style="padding: 10px;">
                Date
            </td>

            <td style="
                padding: 10px;
                font-weight: bold;
            ">
                {safe_date}
            </td>
        </tr>

        <tr>
            <td style="padding: 10px;">
                Time
            </td>

            <td style="
                padding: 10px;
                font-weight: bold;
            ">
                {safe_time}
            </td>
        </tr>

        <tr>
            <td style="padding: 10px;">
                Status
            </td>

            <td style="
                padding: 10px;
                font-weight: bold;
                color: {status_color};
            ">
                {safe_status}
            </td>
        </tr>

    </table>
    """


# =====================================================
# APPOINTMENT REFERENCE DISPLAY
# =====================================================

def build_reference_section(
    appointment_reference: str,
    cancelled: bool = False
) -> str:


    safe_reference = html.escape(
        str(appointment_reference)
    )

    reminder = (
        "This reference belongs to a cancelled appointment "
        "and can no longer be used."
        if cancelled
        else
        "Please present this reference ID to the "
        "registrar staff upon arrival."
    )

    return f"""
    <div style="
        background-color: #f1f5fb;
        padding: 20px;
        border-radius: 8px;
        text-align: center;
        margin: 24px 0;
    ">

        <p style="
            color: #64748b;
            font-size: 13px;
            font-weight: bold;
            margin: 0 0 10px;
        ">
            YOUR APPOINTMENT REFERENCE ID
        </p>

        <h2 style="
            color: #194AAB;
            font-size: 25px;
            letter-spacing: 1px;
            margin: 0;
            overflow-wrap: anywhere;
        ">
            {safe_reference}
        </h2>

        <p style="
            color: #64748b;
            font-size: 12px;
            margin-top: 12px;
            line-height: 1.6;
        ">
            {reminder}
        </p>

    </div>
    """


# =====================================================
# APPOINTMENT CONFIRMATION EMAIL
# =====================================================

def send_appointment_email(
    student_email: str,
    appointment_date: str,
    appointment_time: str,
    request_type: str,
    appointment_reference: str
):
    """
    Sends the confirmation email after a booking.

    The assigned registrar window is determined
    from the selected service.
    """

    window = get_assigned_window(request_type)

    reference_section = build_reference_section(
        appointment_reference=appointment_reference
    )

    details_section = build_appointment_details(
        appointment_date=appointment_date,
        appointment_time=appointment_time,
        request_type=request_type,
        status="Confirmed"
    )

    window_section = f"""
    <div style="
        background-color: #e8f0ff;
        text-align: center;
        padding: 24px;
        margin-top: 24px;
        border-radius: 8px;
    ">

        <p style="
            color: #194AAB;
            font-weight: bold;
            margin: 0;
        ">
            YOUR DESIGNATED WINDOW
        </p>

        <h1 style="
            font-size: 34px;
            color: #194AAB;
            margin: 14px 0;
        ">
            WINDOW {window}
        </h1>

        <p style="
            font-size: 14px;
            color: #475569;
            line-height: 1.6;
        ">
            Please proceed to Window {window}
            at the Registrar's Office
            for your appointment.
        </p>

    </div>
    """

    body_html = f"""
        <p>Hello, Student!</p>

        <p style="line-height: 1.7;">
            Your appointment with the Registrar's Office
            has been successfully scheduled.
        </p>

        {reference_section}

        {details_section}

        {window_section}

        <p style="
            margin-top: 24px;
            line-height: 1.7;
        ">
            Please arrive on time and bring
            any required documents.
        </p>

        <p style="line-height: 1.7;">
            Keep your appointment reference ID
            for verification at the registrar's office.
        </p>

        <p style="line-height: 1.7;">
            Your appointment reference is subject
            to the appointment expiration rules.
        </p>

        <p>
            Thank you for using Acadease!
        </p>
    """

    email_html = build_email_template(
        title="Appointment Confirmed!",
        body_html=body_html
    )

    return send_email(
        student_email=student_email,
        subject=(
            "Acadease Appointment Confirmed - "
            f"{appointment_reference}"
        ),
        email_html=email_html
    )


# =====================================================
# APPOINTMENT CANCELLATION EMAIL
# =====================================================

def send_cancellation_email(
    student_email: str,
    appointment_date: str,
    appointment_time: str,
    request_type: str,
    appointment_reference: str,
    reason: str,
    notes: str = "",
    student_name: str = "Student"
):
    """
    Sends a cancellation email when an appointment
    is cancelled, including when the admin closes
    a day containing existing appointments.

    Uses the existing Gmail API connection.
    """

    safe_name = html.escape(
        str(student_name or "Student")
    )

    safe_reason = html.escape(
        str(reason).strip() or "Registrar Office Closure"
    )

    safe_notes = html.escape(
        str(notes or "").strip()
    ).replace("\n", "<br>")

    reference_section = build_reference_section(
        appointment_reference=appointment_reference,
        cancelled=True
    )

    details_section = build_appointment_details(
        appointment_date=appointment_date,
        appointment_time=appointment_time,
        request_type=request_type,
        status="Cancelled"
    )

    notes_section = ""

    if safe_notes:
        notes_section = f"""
        <div style="
            background-color: #f8fafc;
            padding: 16px;
            border-radius: 8px;
            margin-top: 16px;
            border: 1px solid #e2e8f0;
        ">

            <p style="
                margin: 0 0 8px;
                font-weight: bold;
                color: #334155;
            ">
                Additional Information
            </p>

            <p style="
                margin: 0;
                color: #475569;
                line-height: 1.6;
            ">
                {safe_notes}
            </p>

        </div>
        """

    reason_section = f"""
    <div style="
        background-color: #fff1f2;
        border-left: 4px solid #dc2626;
        padding: 18px;
        margin-top: 24px;
        border-radius: 6px;
    ">

        <p style="
            color: #991b1b;
            font-weight: bold;
            margin: 0 0 10px;
        ">
            Reason for Cancellation
        </p>

        <p style="
            color: #7f1d1d;
            margin: 0;
            line-height: 1.6;
        ">
            {safe_reason}
        </p>

    </div>
    """

    rebooking_section = """
    <div style="
        background-color: #e8f0ff;
        padding: 22px;
        margin-top: 24px;
        border-radius: 8px;
    ">

        <h3 style="
            color: #194AAB;
            margin-top: 0;
        ">
            Please Schedule a New Appointment
        </h3>

        <p style="
            color: #334155;
            line-height: 1.7;
        ">
            Please log in to your
            <strong>Acadease</strong> account
            and select another available
            appointment date and time.
        </p>

        <p style="
            color: #334155;
            line-height: 1.7;
            margin-bottom: 0;
        ">
            Your previous appointment has been
            cancelled, so you will need to submit
            a new appointment request.
        </p>

    </div>
    """

    body_html = f"""
        <p>Hello, {safe_name}!</p>

        <p style="line-height: 1.7;">
            We regret to inform you that your
            scheduled appointment with the
            Registrar's Office has been
            <strong>cancelled</strong>.
        </p>

        {reference_section}

        {details_section}

        {reason_section}

        {notes_section}

        {rebooking_section}

        <p style="
            margin-top: 24px;
            line-height: 1.7;
        ">
            We sincerely apologize for any
            inconvenience this cancellation may cause.
        </p>

        <p style="line-height: 1.7;">
            Thank you for your understanding
            and cooperation.
        </p>

        <p style="line-height: 1.7;">
            Best regards,<br>
            <strong>Registrar's Office</strong><br>
            Acadease Appointment System
        </p>
    """

    email_html = build_email_template(
        title="Appointment Cancelled",
        body_html=body_html,
        title_color="#b91c1c"
    )

    return send_email(
        student_email=student_email,
        subject=(
            "Acadease Appointment Cancelled - "
            f"{appointment_reference}"
        ),
        email_html=email_html
    )


# =====================================================
# OPTIONAL VERIFICATION EMAIL
# =====================================================

def send_verification_email(
    student_email: str,
    student_name: str,
    verification_link: str
):
    """
    Sends an account verification email.
    """

    safe_name = html.escape(
        str(student_name)
    )

    safe_link = html.escape(
        str(verification_link),
        quote=True
    )

    body_html = f"""
        <p>Hello {safe_name},</p>

        <p style="line-height: 1.7;">
            Please verify your registered
            email address.
        </p>

        <div style="
            margin: 24px 0;
            text-align: center;
        ">

            <a href="{safe_link}" style="
                display: inline-block;
                padding: 14px 24px;
                background-color: #194AAB;
                color: white;
                text-decoration: none;
                border-radius: 8px;
                font-weight: bold;
            ">
                Verify Email Address
            </a>

        </div>

        <p style="line-height: 1.7;">
            If you did not register,
            please ignore this email.
        </p>
    """

    email_html = build_email_template(
        title="Welcome to Acadease!",
        body_html=body_html
    )

    return send_email(
        student_email=student_email,
        subject="Verify Your Acadease Account",
        email_html=email_html
    )
