"""Text messages (SMS) for urgent notifications, through Africa's Talking.

SMS_PROVIDER:
- "" (default): off.
- "africastalking": https://africastalking.com (username "sandbox" for their simulator).
- "log": messages are written to the log instead of sent (development).

They go out with the notification emails (the same urgent, time-sensitive events), to users who
have a phone number on their account and haven't turned SMS off in their settings.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request

from app.core.config import get_settings
from app.services.payments import normalize_phone

log = logging.getLogger("koresha.sms")

MAX_LENGTH = 160  # one SMS segment


class SmsDeliveryError(RuntimeError):
    pass


def enabled() -> bool:
    return get_settings().sms_provider in ("africastalking", "log")


def compose(title: str, link: str) -> str:
    """'Koresha: <title> <link>', shortened to fit one SMS."""
    suffix = f" {link}"
    room = MAX_LENGTH - len("Koresha: ") - len(suffix)
    text = title if len(title) <= room else title[: room - 1].rstrip() + "…"
    return f"Koresha: {text}{suffix}"


def send_sms(phone: str, message: str) -> None:
    settings = get_settings()
    try:
        to = "+" + normalize_phone(phone)
    except ValueError:
        log.info("Skipping SMS to a number that isn't a Rwandan mobile")
        return
    if settings.sms_provider == "log":
        log.info("SMS to %s: %s", to, message)
        return
    if settings.sms_provider != "africastalking":
        return
    sandbox = settings.africastalking_username == "sandbox"
    host = "api.sandbox.africastalking.com" if sandbox else "api.africastalking.com"
    form = {"username": settings.africastalking_username, "to": to, "message": message}
    if settings.africastalking_sender_id:
        form["from"] = settings.africastalking_sender_id
    request = urllib.request.Request(
        f"https://{host}/version1/messaging",
        data=urllib.parse.urlencode(form).encode(),
        headers={
            "apiKey": settings.africastalking_api_key,
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            data = json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raise SmsDeliveryError(f"Africa's Talking answered {exc.code}: {exc.read().decode(errors='replace')[:200]}") from exc
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise SmsDeliveryError("Africa's Talking unreachable") from exc
    recipients = data.get("SMSMessageData", {}).get("Recipients", [])
    if not recipients or recipients[0].get("status") != "Success":
        detail = recipients[0].get("status") if recipients else data.get("SMSMessageData", {}).get("Message")
        raise SmsDeliveryError(f"SMS not accepted: {detail}")
