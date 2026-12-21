import os
from typing import Optional
from app.helper.gmail import gmail_helper

FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:3000")


def _get_base_template(content_html: str, title: str) -> str:
    """Wrap content in a professional, responsive email layout."""
    return f"""
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <style>
            body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; line-height: 1.6; color: #333; margin: 0; padding: 0; background-color: #f9f9f9; }}
            .container {{ max-width: 600px; margin: 20px auto; background: #ffffff; border-radius: 8px; overflow: hidden; box-shadow: 0 4px 10px rgba(0,0,0,0.05); }}
            .header {{ background-color: #000000; color: #ffffff; padding: 30px; text-align: center; }}
            .header h1 {{ margin: 0; font-size: 24px; font-weight: 600; letter-spacing: 1px; }}
            .content {{ padding: 30px; }}
            .footer {{ background-color: #f1f1f1; color: #777; padding: 20px; text-align: center; font-size: 12px; }}
            .info-card {{ background-color: #f8faff; border-left: 4px solid #000; padding: 15px 20px; margin: 20px 0; border-radius: 4px; }}
            .info-row {{ margin-bottom: 10px; }}
            .info-label {{ font-weight: bold; color: #555; width: 130px; display: inline-block; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="header">
                <h1>FairPAY</h1>
            </div>
            <div class="content">
                <h2 style="margin-top: 0; color: #000;">{title}</h2>
                {content_html}
            </div>
            <div class="footer">
                <p>&copy; FairPAY Tech Works. All rights reserved.</p>
                <p>This is an automated notification. Please do not reply directly to this email.</p>
            </div>
        </div>
    </body>
    </html>
    """


def send_job_application_confirmation_email(
    candidate_name: str,
    candidate_email: str,
    job_title: str,
    location: Optional[str] = None,
    employment_type: Optional[str] = None,
    application_id: Optional[str] = None,
) -> bool:
    """Send a confirmation email to the candidate after they apply for a job."""
    if not candidate_email:
        return False

    location_row = (
        f'<div class="info-row"><span class="info-label">Location:</span> {location}</div>'
        if location else ""
    )
    type_row = (
        f'<div class="info-row"><span class="info-label">Employment Type:</span> {employment_type}</div>'
        if employment_type else ""
    )
    ref_row = (
        f'<div class="info-row"><span class="info-label">Reference ID:</span> {application_id}</div>'
        if application_id else ""
    )

    content = f"""
    <p>Hi {candidate_name},</p>
    <p>Thank you for applying for the <strong>{job_title}</strong> position at FairPAY Tech Works. We have received your application and our hiring team will review it shortly.</p>
    <div class="info-card">
        <div class="info-row"><span class="info-label">Position:</span> {job_title}</div>
        {location_row}
        {type_row}
        {ref_row}
    </div>
    <p>If your profile matches our requirements, we will reach out to you with the next steps.</p>
    <p>Best regards,<br/>FairPAY Hiring Team</p>
    """

    subject = f"Application Received: {job_title} - FairPAY"
    html_body = _get_base_template(content, "Application Confirmation")
    return gmail_helper.send_email(to_email=candidate_email, subject=subject, body=html_body, is_html=True)
