"""Outgoing email through Brevo's transactional HTTP API.

HTTP rather than SMTP because several hosts (including Render's free plan) block outbound SMTP.
Without BREVO_API_KEY/EMAIL_FROM_ADDRESS, messages are logged in development and refused in
production, so a misconfigured deployment fails loudly instead of silently dropping codes.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request

from app.core.config import get_settings

log = logging.getLogger("koresha.email")

BREVO_ENDPOINT = "https://api.brevo.com/v3/smtp/email"


class EmailDeliveryError(RuntimeError):
    """The message could not be handed to the email provider."""


# Demo accounts (app.seed) use this made-up domain. Mail to them would bounce, which wastes the
# daily allowance and hurts the sender's reputation, so it is never sent.
UNDELIVERABLE_DOMAINS = ("demo.koresha", "deleted.koresha")


def is_deliverable(address: str) -> bool:
    return address.rsplit("@", 1)[-1].lower() not in UNDELIVERABLE_DOMAINS


def send_email(to: str, to_name: str, subject: str, text: str, html: str) -> None:
    if not is_deliverable(to):
        log.info("Skipping email to demo address %s: %s", to, subject)
        return
    settings = get_settings()
    if not settings.email_enabled:
        if settings.is_production:
            raise EmailDeliveryError("Email delivery is not configured")
        log.warning("Email not configured; would send to %s: %s\n%s", to, subject, text)
        return

    payload = {
        "sender": {"email": settings.email_from_address, "name": settings.email_from_name},
        "to": [{"email": to, "name": to_name or to}],
        "subject": subject,
        "textContent": text,
        "htmlContent": html,
    }
    request = urllib.request.Request(
        BREVO_ENDPOINT,
        data=json.dumps(payload).encode(),
        headers={"api-key": settings.brevo_api_key, "Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            if response.status >= 300:
                raise EmailDeliveryError(f"Brevo answered {response.status}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        log.error("Brevo rejected email to %s: %s %s", to, exc.code, detail)
        raise EmailDeliveryError(f"Brevo answered {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        log.error("Could not reach Brevo: %s", exc)
        raise EmailDeliveryError("Email provider unreachable") from exc
