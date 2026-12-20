"""
Resend delivery events: what happened to an email after Resend accepted it.

`app/services/email.py` only knows whether Resend took the message. A mistyped or
full mailbox bounces later, and Resend reports that here. The webhook covers the
whole Resend account, so it also sees what Supabase Auth sends through Resend
(signup confirmations, password resets).

An undelivered email is logged as ERROR, which raises the "email not sent" alert
(scripts/betterstack_alerts.py), and recorded for the admin dashboard.
"""
import base64
import binascii
import hashlib
import hmac
import logging
import time
from typing import Any, Dict, Optional

from app.services.activity_log_service import ActivityLogService

logger = logging.getLogger(__name__)

TIMESTAMP_TOLERANCE_SECONDS = 300
UNDELIVERED = {"email.bounced": "bounced", "email.failed": "failed"}


def signature_is_valid(
    raw_body: bytes,
    message_id: Optional[str],
    timestamp: Optional[str],
    signatures: Optional[str],
    secret: str,
    now: Optional[float] = None,
) -> bool:
    """Svix scheme: base64 HMAC-SHA256 over "id.timestamp.body", keyed on the decoded whsec_ secret."""
    if not (message_id and timestamp and signatures):
        return False
    try:
        sent_at = int(timestamp)
        key = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    except (ValueError, binascii.Error):
        return False
    if abs((time.time() if now is None else now) - sent_at) > TIMESTAMP_TOLERANCE_SECONDS:
        return False
    signed = f"{message_id}.{timestamp}.".encode() + raw_body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest())
    # The header can hold several space-separated "v1,<signature>" while a secret is rotated.
    return any(
        version == "v1" and hmac.compare_digest(expected, value.encode())
        for version, _, value in (part.partition(",") for part in signatures.split())
    )


async def handle_event(event: Dict[str, Any]) -> str:
    """Act on one verified event. Returns what was done."""
    kind = event.get("type")
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    to = data.get("to")
    recipient = ", ".join(map(str, to)) if isinstance(to, list) else str(to or "unknown")
    subject = str(data.get("subject") or "")

    if kind == "email.complained":
        logger.warning(f"Email marked as spam by {recipient}: {subject}")
        return "complaint_logged"
    if kind not in UNDELIVERED:
        return "ignored"

    outcome = UNDELIVERED[kind]
    detail = data.get(outcome if outcome == "failed" else "bounce")
    detail = detail if isinstance(detail, dict) else {}
    reason = str(detail.get("message") or detail.get("reason") or "no reason given")[:500]
    logger.error(f"Email {outcome} for {recipient}: {subject} ({reason})")
    try:
        await ActivityLogService.log(
            user_id=None,
            action="email_failed",
            entity_type=None,
            entity_id=None,
            details={"email_type": outcome, "recipient": recipient, "subject": subject, "error": reason},
        )
    except Exception as e:
        logger.warning(f"Could not record the {outcome} email on the dashboard: {e}")
    return f"{outcome}_logged"
