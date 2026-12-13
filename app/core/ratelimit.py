import hmac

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
