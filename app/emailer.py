"""
Outbound email via Postmark.
Handles all emails Dresscode sends: formatted CVs, errors, limit warnings.
"""

import base64
import logging
from app.config import get_settings

logger = logging.getLogger(__name__)


def _postmark_client():
    from postmarker.core import PostmarkClient
    settings = get_settings()
    return PostmarkClient(server_token=settings.postmark_server_token)


def send_formatted_cv(
    to_email: str,
    candidate_name: str,
    docx_bytes: bytes,
    original_filename: str,
    usage_note: str = "",
    from_address: str | None = None,
    reply_subject: str | None = None,
    reply_message_id: str | None = None,
    trial_cta: str = "",
    signature: str = "",
) -> bool:
    """
    Email the formatted CV back to the consultant.

    Args:
        to_email: Consultant's email address
        candidate_name: Used in subject line
        docx_bytes: The formatted DOCX file as bytes
        original_filename: Original filename, used to name the attachment
        usage_note: Optional usage summary (e.g. "This is CV 47/50 included in
            your package this month.") shown above the signature.
        signature: Optional replacement for the default "— Dresscode" sign-off.
            Pilot accounts sign from George personally — they get a call from
            him on day 15, so the emails shouldn't come from a brand.

    Returns:
        True if sent successfully
    """
    settings = get_settings()

    # Use the filename worker.py computed from the org's style_guide filename_format
    attachment_name = original_filename

    # Reply from the address the sender originally wrote to (e.g. trial@/hyperion@),
    # falling back to the default. Thread as a reply when we have the original Message-ID.
    sender = from_address or settings.dresscode_from_email
    subject = (
        f"Re: {reply_subject}" if reply_subject
        else f"Your formatted CV is ready — {candidate_name or 'Candidate'}"
    )

    body_text = (
        f"Hi,\n\n"
        f"Your formatted CV for {candidate_name or 'the candidate'} is attached.\n\n"
        + (f"{usage_note}\n\n" if usage_note else "")
        + (f"{trial_cta}\n\n" if trial_cta else "")
        + (signature if signature else
           f"— Dresscode\n{settings.dresscode_support_email}")
    )

    try:
        import requests as _requests
        content_b64 = base64.b64encode(docx_bytes).decode("utf-8")
        payload = {
            "From": f"Dresscode <{sender}>",
            "To": to_email,
            "Subject": subject,
            "TextBody": body_text,
            "Attachments": [
                {
                    "Name": attachment_name,
                    "Content": content_b64,
                    "ContentType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                }
            ],
        }
        if reply_message_id:
            # Thread into the original conversation — improves deliverability.
            payload["Headers"] = [
                {"Name": "In-Reply-To", "Value": reply_message_id},
                {"Name": "References", "Value": reply_message_id},
            ]
        logger.info(
            f"Sending CV email to {to_email} | from={sender} "
            f"| ({len(docx_bytes):,} bytes)"
        )
        resp = _requests.post(
            "https://api.postmarkapp.com/email",
            json=payload,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "X-Postmark-Server-Token": settings.postmark_server_token,
            },
            timeout=30,
        )
        logger.info(f"Postmark response: HTTP {resp.status_code} — {resp.text[:300]}")
        resp.raise_for_status()
        logger.info(f"Formatted CV sent to {to_email}")
        return True

    except Exception as e:
        logger.error(f"Failed to send formatted CV to {to_email}: {e}")
        return False


def send_error_email(to_email: str, reason: str = "processing") -> bool:
    """
    Send a failure notification to the consultant.

    Args:
        to_email: Consultant's email
        reason: Short reason string for logging (not shown to user verbatim)
    """
    settings = get_settings()

    body_text = (
        "Hi,\n\n"
        "We weren't able to process the CV you sent. This can happen if:\n"
        "  • The file is password-protected\n"
        "  • The PDF is a scanned image with no extractable text\n"
        "  • The file is corrupted\n\n"
        "Please try again with a different file, or contact us at "
        f"{settings.dresscode_support_email} if the problem persists.\n\n"
        "— Dresscode"
    )

    try:
        client = _postmark_client()
        client.emails.send(
            From=f"Dresscode <{settings.dresscode_from_email}>",
            To=to_email,
            Subject="We couldn't process this CV",
            TextBody=body_text,
        )
        logger.info(f"Error email sent to {to_email} (reason: {reason})")
        return True
    except Exception as e:
        logger.error(f"Failed to send error email to {to_email}: {e}")
        return False


def send_plain_email(to_email: str, subject: str, body_text: str) -> bool:
    """Send a simple internal text email (no attachment). Used for the daily trial digest."""
    settings = get_settings()
    try:
        client = _postmark_client()
        client.emails.send(
            From=f"Dresscode <{settings.dresscode_from_email}>",
            To=to_email,
            Subject=subject,
            TextBody=body_text,
        )
        logger.info(f"Plain email sent to {to_email}: {subject}")
        return True
    except Exception as e:
        logger.error(f"Failed to send plain email to {to_email}: {e}")
        return False


def send_limit_warning_email(to_email: str, org_name: str, cv_count: int, cv_limit: int) -> bool:
    """
    90% usage warning, to the consultant who sent the CV, copied to George.

    George is copied deliberately. Ally's consultant was warned at 23 of 25 and
    George never saw it, so the first he knew of the account running out was
    the client telling him. A warning is a sales trigger, not just a courtesy.

    Everything is inside the try, deliberately. This used to build body_text
    first, so a missing setting raised OUTSIDE the handler, propagated up
    through inbound.py and returned a 500 to Postmark - a courtesy email taking
    down CV delivery for the whole account. A notification must never be able
    to do that.
    """
    try:
        settings = get_settings()
        remaining = cv_limit - cv_count
        # getattr, not settings.x: if a setting is absent the line is simply
        # omitted rather than killing the request.
        booking = getattr(settings, "booking_url", None)
        support = getattr(settings, "dresscode_support_email", None)

        # cv_count INCLUDES the CV being processed right now: inbound.py passes
        # org.cv_count + 1, matching what worker.py already does for the usage
        # line on the returned CV. So remaining can legitimately be 0 here —
        # this is the last CV of the allowance and it IS going through.
        # "just 0 remaining" reads as a contradiction next to "nearly at your
        # limit", so the last one gets its own wording.
        last_one = remaining <= 0

        body_text = (
            f"Hi {org_name},\n\n"
            + f"You've used {cv_count} of your {cv_limit} CVs this month"
            + (" - that was the last one.\n\n" if last_one
               else f" - just {remaining} remaining.\n\n")
            + "Once the allowance is used, CVs sent to Dresscode are not processed "
            + "until the plan resets or you move up a plan.\n\n"
            "Need more this month? Just reply to this email"
            + (f", or book a time here: {booking}" if booking else "")
            + ".\n\n"
            "George\n"
            + (f"{support}\n" if support else "")
        )

        client = _postmark_client()
        client.emails.send(
            From=f"Dresscode <{settings.dresscode_from_email}>",
            To=to_email,
            Cc=support or None,
            ReplyTo=support or None,
            Subject=(
                "You've used your last CV this month"
                if last_one
                else f"You're nearly at your CV limit this month — {remaining} remaining"
            ),
            TextBody=body_text,
        )
        return True
    except Exception as e:
        logger.error(f"Failed to send limit warning to {to_email}: {e}")
        return False


def send_limit_reached_email(to_email: str, org_name: str, cv_limit: int) -> bool:
    """
    The allowance is used up and this CV was NOT processed. Sent to the
    consultant who tried, copied to George.

    Wrapped end to end for the same reason as the warning above: a notification
    must never be able to take down the webhook.
    """
    try:
        settings = get_settings()
        booking = getattr(settings, "booking_url", None)
        support = getattr(settings, "dresscode_support_email", None)

        body_text = (
            f"Hi {org_name},\n\n"
            f"That CV has not been formatted - you've used all {cv_limit} CVs "
            f"included in your plan this month.\n\n"
            "Send it again once your plan resets and it will go through as normal.\n\n"
            "Need more this month? Just reply to this email"
            + (f", or book a time here: {booking}" if booking else "")
            + " and I'll sort it out.\n\n"
            "George\n"
            + (f"{support}\n" if support else "")
        )

        client = _postmark_client()
        client.emails.send(
            From=f"Dresscode <{settings.dresscode_from_email}>",
            To=to_email,
            Cc=support or None,
            ReplyTo=support or None,
            Subject=f"CV not formatted — you've used all {cv_limit} CVs this month",
            TextBody=body_text,
        )
        return True
    except Exception as e:
        logger.error(f"Failed to send limit-reached email to {to_email}: {e}")
        return False


def send_not_authorised_email(to_email: str, dresscode_address: str) -> bool:
    """Notify a sender that their domain isn't whitelisted for this agency address."""
    settings = get_settings()

    body_text = (
        f"Hi,\n\n"
        f"Your email address isn't authorised to send CVs to {dresscode_address}.\n\n"
        f"If you think this is a mistake, ask your agency admin to add your email domain "
        f"in the Dresscode settings, or contact {settings.dresscode_support_email}.\n\n"
        "— Dresscode"
    )

    try:
        client = _postmark_client()
        client.emails.send(
            From=f"Dresscode <{settings.dresscode_from_email}>",
            To=to_email,
            Subject="Your email address isn't authorised for this Dresscode address",
            TextBody=body_text,
        )
        return True
    except Exception as e:
        logger.error(f"Failed to send not-authorised email to {to_email}: {e}")
        return False


def send_trial_expired_email(
    to_email: str,
    org_name: str,
    cv_count: int,
    cv_limit: int | None,
) -> bool:
    """
    Tell a pilot account their 30-day window has closed.

    This is the last email the account ever sends, so it does a job: it states
    what they actually used (the number is the argument) and makes carrying on
    a reply rather than a signup flow.
    """
    settings = get_settings()

    used = f"{cv_count} CV{'s' if cv_count != 1 else ''}"
    used_line = (
        f"You put {used} through it during the trial.\n\n"
        if cv_count else
        "The inbox went unused during the trial, so this may be no loss at all.\n\n"
    )

    body_text = (
        f"Hi,\n\n"
        f"The 30-day Dresscode trial for {org_name} has ended, so this inbox has "
        f"stopped formatting CVs. Nothing has been deleted — your template and "
        f"branding are still set up exactly as they were.\n\n"
        f"{used_line}"
        f"To switch it back on, just reply to this email and I'll do it today. "
        f"Plans and pricing are at https://cvdresscode.com if you'd rather look "
        f"first, or reach me directly at {settings.dresscode_support_email}.\n\n"
        "— Dresscode"
    )

    try:
        client = _postmark_client()
        client.emails.send(
            From=f"Dresscode <{settings.dresscode_from_email}>",
            To=to_email,
            Subject=f"Your Dresscode trial has ended — {org_name}",
            TextBody=body_text,
        )
        logger.info(f"Trial-expired email sent to {to_email} ({org_name})")
        return True
    except Exception as e:
        logger.error(f"Failed to send trial-expired email to {to_email}: {e}")
        return False


def send_no_attachment_email(to_email: str) -> bool:
    """Notify sender that no valid CV attachment was found."""
    settings = get_settings()

    body_text = (
        "Hi,\n\n"
        "We received your email but couldn't find a CV attachment (PDF or Word document).\n\n"
        "Please re-send with the CV file attached.\n\n"
        "— Dresscode"
    )

    try:
        client = _postmark_client()
        client.emails.send(
            From=f"Dresscode <{settings.dresscode_from_email}>",
            To=to_email,
            Subject="No CV attachment found",
            TextBody=body_text,
        )
        return True
    except Exception as e:
        logger.error(f"Failed to send no-attachment email to {to_email}: {e}")
        return False
