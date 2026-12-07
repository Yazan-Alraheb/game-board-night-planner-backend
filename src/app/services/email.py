import logging
import re
from datetime import datetime, timezone
from html import escape

import resend

from app.core.email_settings import get_email_settings

logger = logging.getLogger(__name__)

# Resend accepts a limited number of emails per batch request (100 at the time of writing).
BATCH_SIZE = 100

# Resend's per-email error messages may quote the rejected address; never log it.
EMAIL_ADDRESS_PATTERN = re.compile(r"[^\s<>\"'`@]+@[^\s<>\"'`]+")


def format_start_time(starts_at: datetime) -> str:
    # The database stores UTC; SQLite can hand back naive datetimes, so assume UTC for those.
    if starts_at.tzinfo is None:
        starts_at = starts_at.replace(tzinfo=timezone.utc)
    return starts_at.astimezone(timezone.utc).strftime("%A, %B %d, %Y at %I:%M %p UTC")


def send_game_night_invitations(
    recipient_emails: list[str],
    host_name: str,
    game_night_id: int,
    game_night_name: str,
    starts_at: datetime,
    location: str,
) -> None:
    """Send one separate invitation email per recipient.

    Batches use permissive validation: a recipient Resend rejects is logged
    (without the address) and skipped, and the other recipients still get
    their email. Raises if the settings are missing or a whole request fails.
    """
    if not recipient_emails:
        return

    settings = get_email_settings()
    if not settings.is_configured:
        raise RuntimeError("Email settings are missing.")

    resend.api_key = settings.resend_api_key.get_secret_value()

    link = f"{settings.frontend_url.rstrip('/')}/game-nights/{game_night_id}"
    when = format_start_time(starts_at)

    # split()/join collapses any line breaks so user text cannot add email headers.
    subject = " ".join(f"Invitation to {game_night_name}".split())[:150]

    # Escape every user-provided value before it goes into the HTML.
    html = f"""
        <h2>You have been invited to a game night</h2>
        <p>{escape(host_name)} invited you to join:</p>
        <h3>{escape(game_night_name)}</h3>
        <p><strong>Date and time:</strong> {escape(when)}</p>
        <p><strong>Location:</strong> {escape(location)}</p>
        <p><a href="{escape(link, quote=True)}">View the invitation in GameNight</a></p>
    """
    text = (
        "You have been invited to a game night\n\n"
        f"{host_name} invited you to join: {game_night_name}\n"
        f"Date and time: {when}\n"
        f"Location: {location}\n\n"
        f"View the invitation: {link}\n"
    )

    # One email per person (never one email with everyone in "to"), so invitees
    # cannot see each other's addresses.
    emails = [
        {
            "from": settings.email_from,
            "to": [recipient],
            "subject": subject,
            "html": html,
            "text": text,
        }
        for recipient in recipient_emails
    ]

    for start in range(0, len(emails), BATCH_SIZE):
        response = resend.Batch.send(
            emails[start : start + BATCH_SIZE],
            {"batch_validation": "permissive"},
        )
        for error in (response or {}).get("errors") or []:
            logger.warning(
                "Invitation email %s of %s for game night %s was rejected: %s",
                start + error.get("index", 0) + 1,
                len(emails),
                game_night_id,
                EMAIL_ADDRESS_PATTERN.sub("[redacted]", str(error.get("message", ""))),
            )


def send_game_night_invitations_safely(**kwargs) -> None:
    """Send invitations but never raise: a failed email must not break the request."""
    if not get_email_settings().is_configured:
        logger.warning("Email is not configured; skipping game night invitation email.")
        return

    try:
        send_game_night_invitations(**kwargs)
    except Exception:
        logger.exception("Could not send game night invitation email")
