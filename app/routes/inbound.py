"""
POST /webhooks/inbound
Receives Postmark inbound email webhooks, validates the request,
and queues a job in async_jobs. All heavy processing is done by the worker.
"""

import base64
import logging
import uuid
from datetime import datetime
from fastapi import APIRouter, Request, HTTPException
from app.models import PostmarkInboundPayload
from app.database import get_supabase
from app.config import get_settings
from app.services.limits import (
    get_organisation_by_domain,
    get_organisation_by_email_username,
    get_profile_by_inbox,
    org_has_profiles,
    check_limits,
    LimitStatus,
)
from app.services.emailer import (
    send_plain_email,
    send_not_authorised_email,
    send_no_attachment_email,
    send_limit_warning_email,
    send_limit_reached_email,
    send_trial_expired_email,
)
from app.services.trial_leads import record_trial_lead, extract_phone

router = APIRouter()
logger = logging.getLogger(__name__)

MAX_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB


@router.post("/webhooks/inbound")
async def handle_inbound(request: Request):
    """
    Main inbound webhook handler. Called by Postmark for every email received.
    Returns 200 quickly — all processing is async.
    """
    settings = get_settings()
    supabase = get_supabase()

    # Parse the Postmark payload
    try:
        body = await request.json()
        payload = PostmarkInboundPayload(**body)
    except Exception as e:
        logger.error(f"Failed to parse inbound webhook payload: {e}")
        # Return 200 to prevent Postmark retrying a malformed payload
        return {"status": "ignored", "reason": "invalid_payload"}

    sender_email = payload.From
    recipient = payload.OriginalRecipient
    sender_domain = payload.sender_domain()

    logger.info(f"Inbound email from {sender_email} to {recipient}")

    # Is this the public trial inbox (trial@cvdresscode.com)?
    # ONLY a recipient whose local-part matches settings.trial_username triggers
    # trial mode. Every other address falls through to normal customer auth below.
    recipient_local = (recipient or "").split("@")[0].strip().lower()
    is_trial = recipient_local == settings.trial_username.lower()

    # ── 1. Resolve the organisation ────────────────────────────────────────────
    # profile stays None for every account that does not resell. Initialised
    # here so the trial branch and the job insert can both see it.
    profile = None

    if is_trial:
        # Trial mode: public lead magnet — skip FROM-domain auth, use the 'trial' org.
        org = get_organisation_by_email_username(settings.trial_username)
        if not org:
            logger.error(
                f"Trial org (email_username='{settings.trial_username}') not found — "
                f"cannot process trial CV from {sender_email}"
            )
            return {"status": "ignored", "reason": "trial_org_missing"}
        logger.info(f"Trial request from {sender_email} → routed to '{org.name}' org")
        # Capture the lead (best-effort — never blocks the CV).
        record_trial_lead(
            email=sender_email,
            name=payload.FromName,
            domain=sender_domain,
            phone=extract_phone(payload.TextBody),
        )
    else:
        # Normal mode: finding the org by sender domain IS the auth check.
        org = get_organisation_by_domain(sender_domain)
        if not org:
            logger.warning(f"No active organisation found for sender domain: {sender_domain}")
            # Don't send an email back — could be spam/probing
            return {"status": "ignored", "reason": "unknown_sender_domain"}

        # ── 2. Which house style? ─────────────────────────────────────────────
        # The FROM domain said WHO. The TO address says WHICH STYLE, but only
        # for accounts that resell to their own clients (Ally). Accounts with no
        # profiles skip all of this and behave exactly as they always have.
        #
        # DO NOT DELETE THIS BLOCK. Without it every reseller job is queued with
        # profile_id null, the worker falls back to the account's own slug,
        # finds no builder there and drops through to the generic formatter —
        # which puts the candidate's phone number and email address in front of
        # the end client. That is exactly what happened on 28 Sep 2026 when this
        # block was lost while editing the limits section below.
        profile = get_profile_by_inbox(org.id, recipient_local)

        if profile:
            logger.info(
                f"Profile matched for {recipient_local}@ → "
                f"'{profile.get('name')}' (slug {profile.get('slug')})"
            )
        elif org_has_profiles(org.id) and recipient_local != (org.email_username or "").lower():
            # This account DOES use per-client styles and we cannot match the
            # address. Never guess: falling through would put one client's CV on
            # another client's letterhead, or drop it into the generic layout
            # with no error — the silent failure that caused the 2 Sep incident.
            logger.warning(
                f"{org.name} uses per-client profiles but '{recipient_local}' matches none — rejecting"
            )
            send_plain_email(
                sender_email,
                "We could not match that address to a client",
                f"Hi,\n\nWe could not match {recipient_local}@ to one of your clients, "
                f"so that CV has not been formatted.\n\nCheck the address and send it "
                f"again, or reply to this email and we'll sort it out.\n\nDresscode\n",
            )
            return {"status": "rejected", "reason": "unknown_profile"}

    # ── 3. Check for a valid CV attachment ────────────────────────────────────
    attachment = payload.first_cv_attachment()
    if not attachment:
        logger.info(f"No CV attachment found in email from {sender_email}")
        send_no_attachment_email(sender_email)
        return {"status": "rejected", "reason": "no_attachment"}

    # Check attachment size
    estimated_size = len(attachment.Content) * 3 // 4  # base64 decode estimate
    if estimated_size > MAX_SIZE_BYTES:
        logger.warning(f"Attachment too large from {sender_email}: ~{estimated_size // 1024}KB")
        send_no_attachment_email(sender_email)
        return {"status": "rejected", "reason": "attachment_too_large"}

    # ── 4. Check usage limits (customer orgs only — never for the public trial) ─
    # Pricing is a FIXED NUMBER OF CVs FOR A FIXED MONTHLY FEE. There is no
    # overage and no pay-as-you-go, so the allowance is a hard stop: at the cap
    # the CV is refused and the account is told. Two statuses reject —
    # EXPIRED (pilot window closed) and AT_CAP (allowance used up).
    #
    # This used to process every CV and "bill the overage", which on a pilot
    # account billed nothing at all: Ally took 29 CVs against a 25 CV pilot and
    # nothing stopped them.
    if not is_trial:
        limit_check = check_limits(org)

        if limit_check.status == LimitStatus.EXPIRED:
            # Pilot window closed. Reject before the file is stored or a job queued.
            logger.info(limit_check.message)
            send_trial_expired_email(sender_email, org.name, org.cv_count, org.cv_limit)
            return {"status": "rejected", "reason": "trial_expired"}

        if limit_check.status == LimitStatus.AT_CAP:
            # Allowance used up. Same treatment: refuse before storing anything.
            logger.info(limit_check.message)
            # Belt and braces — a notification must never take down the webhook.
            try:
                send_limit_reached_email(sender_email, org.name, org.cv_limit)
            except Exception as e:  # noqa: BLE001
                logger.error(f"Limit-reached email failed for {org.name}: {e}")
            return {"status": "rejected", "reason": "allowance_used"}

        if limit_check.status == LimitStatus.APPROACHING_CAP:
            # Process the CV and warn that the allowance is nearly used.
            logger.info(f"Approaching allowance for {org.name} ({org.cv_count}/{org.cv_limit})")
            # COUNT THE CV IN HAND. org.cv_count is the count BEFORE this CV is
            # recorded, so passing it raw told the sender a number one behind
            # what they were actually doing: Emma Hawker (Allen & York, 14 Dec
            # 2026) was told "you've used 14 CVs" while sending her fifteenth,
            # then had her sixteenth refused, which read as losing a credit.
            #
            # This CV is being processed, so it counts. The log line above
            # deliberately keeps the raw stored value for debugging.
            try:
                send_limit_warning_email(sender_email, org.name, org.cv_count + 1, org.cv_limit)
            except Exception as e:  # noqa: BLE001
                logger.error(f"Limit warning email failed for {org.name}: {e}")

    # ── 5. Store the input file in Supabase Storage ───────────────────────────
    job_id = str(uuid.uuid4())
    # Neutral storage name — never put the candidate's filename in storage or the DB.
    # Keep the extension so the worker can detect PDF vs Word for extraction.
    _ext = attachment.Name.rsplit(".", 1)[-1].lower() if "." in attachment.Name else "dat"
    input_path = f"{org.id}/{job_id}/input.{_ext}"

    try:
        file_bytes = base64.b64decode(attachment.Content)
        supabase.storage.from_("cv-inputs").upload(
            path=input_path,
            file=file_bytes,
            file_options={"content-type": attachment.ContentType},
        )
    except Exception as e:
        logger.error(f"Failed to upload input CV to storage: {e}")
        raise HTTPException(status_code=500, detail="Storage error")

    # ── 6. Queue the job ──────────────────────────────────────────────────────
    try:
        supabase.table("async_jobs").insert({
            "id": job_id,
            "org_id": org.id,
            "sender_email": sender_email,
            "input_path": input_path,
            "status": "pending",
            # Reply-threading: reply from the address they wrote to, in their thread.
            "reply_to_address": recipient,
            "reply_subject": payload.Subject,
            "reply_message_id": payload.original_message_id(),
            # The body is the ONLY source for a cover sheet's salary, notice,
            # eligibility and reference: none of that is ever on a CV. Stored
            # raw and parsed in the worker, not here, so a parse problem can
            # never stop a CV being queued.
            #
            # LOST ONCE ALREADY (14 Dec 2026): a later edit to this file was
            # built from a stale copy that predated this line, so it shipped
            # without it and every cover sheet came back blank while looking
            # like a parser fault. If you are editing this file, check this
            # line survives.
            "email_body": payload.TextBody,
            # Which house style the worker must build with. Null for everyone
            # except reseller accounts.
            "profile_id": profile["id"] if profile else None,
        }).execute()
    except Exception as e:
        logger.error(f"Failed to queue job: {e}")
        raise HTTPException(status_code=500, detail="Queue error")

    logger.info(f"Job {job_id} queued for org {org.name} (sender: {sender_email})")
    return {"status": "queued", "job_id": job_id}
