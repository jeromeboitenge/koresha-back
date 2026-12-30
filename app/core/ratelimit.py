import hmac
import time
from collections import deque

from slowapi import Limiter
from starlette.requests import Request

from app.core.config import get_settings

CLIENT_IP_HEADER = "x-koresha-client-ip"
PROXY_SECRET_HEADER = "x-koresha-proxy-secret"


def client_ip(request: Request) -> str:
    """The visitor's IP address, in a way a caller can't forge to dodge rate limits.

    - Through the website's /api/v1 proxy: the proxy proves itself with PROXY_SECRET and passes the
      visitor's address in X-Koresha-Client-IP.
    - Otherwise: the right-most X-Forwarded-For entry, which the hosting load balancer appends and the
      caller can't control (left-most entries are whatever the caller sent).
    """
    secret = get_settings().proxy_secret
    sent = request.headers.get(PROXY_SECRET_HEADER, "")
    if secret and sent and hmac.compare_digest(sent, secret):
        forwarded_client = request.headers.get(CLIENT_IP_HEADER, "").strip()
        if forwarded_client:
            return forwarded_client[:64]
    forwarded = [part.strip() for part in request.headers.get("x-forwarded-for", "").split(",") if part.strip()]
    if forwarded:
        return forwarded[-1][:64]
    return request.client.host if request.client else "unknown"


limiter = Limiter(key_func=client_ip, enabled=get_settings().rate_limit_enabled)


class SignInGuard:
    """Slows down guessing one account's password from many addresses (the per-IP limit can't see that).

    Kept in memory, like the per-IP limits. Resetting the password by email clears it, so the owner
    can always get back in.
    """

    MAX_FAILURES = 10
    WINDOW = 15 * 60  # seconds
    MAX_ACCOUNTS = 10_000

    def __init__(self) -> None:
        self._failures: dict[str, deque[float]] = {}

    def _recent(self, email: str) -> deque[float]:
        failures = self._failures.get(email) or deque()
        while failures and failures[0] <= time.monotonic() - self.WINDOW:
            failures.popleft()
        return failures

    def blocked(self, email: str) -> bool:
        return get_settings().rate_limit_enabled and len(self._recent(email)) >= self.MAX_FAILURES

    def failed(self, email: str) -> None:
        failures = self._recent(email)
        failures.append(time.monotonic())
        self._failures.pop(email, None)
        self._failures[email] = failures  # most recent last
        while len(self._failures) > self.MAX_ACCOUNTS:
            self._failures.pop(next(iter(self._failures)), None)

    def clear(self, email: str) -> None:
        self._failures.pop(email, None)


sign_in_guard = SignInGuard()
