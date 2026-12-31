import asyncio
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api import (
    account,
    admin,
    auth,
    businesses,
    comments,
    devices,
    disputes,
    engagement,
    internal,
    job_posts,
    payments,
    public,
    referrals,
    reports,
    requests,
    technician,
)
from app.core.config import get_settings
from app.core.db import SessionLocal, engine
from app.core.middleware import BodyLimitMiddleware
from app.core.ratelimit import limiter
from app.services.categories import ensure_categories
from app.services.core import ensure_main_admin
from app.services.jobs import run_scheduled_jobs

settings = get_settings()

if settings.sentry_dsn:
    import sentry_sdk

    # No personal data: Sentry gets the error and stack trace, not IPs, cookies or request bodies.
    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.app_env,
        send_default_pii=False,
        traces_sample_rate=settings.sentry_traces_sample_rate,
    )

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("koresha")


def _send_reminders() -> None:
    with SessionLocal() as db:
        run_scheduled_jobs(db)


async def _reminder_loop() -> None:
    """While the API is awake, run the scheduled jobs (reminders, review requests, stats) every few minutes."""
    while True:
        try:
            await asyncio.to_thread(_send_reminders)
        except Exception:
            log.exception("Scheduled jobs failed")
        await asyncio.sleep(settings.reminder_check_minutes * 60)


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Never block startup on this: a database hiccup shouldn't take the API down.
    try:
        with SessionLocal() as db:
            ensure_main_admin(db)
    except Exception:
        log.exception("Could not check the main admin account at startup")
    try:
        with SessionLocal() as db:
            ensure_categories(db)
            db.commit()
    except Exception:
        log.exception("Could not check the repair categories at startup")
    reminders = asyncio.create_task(_reminder_loop())
    yield
    reminders.cancel()


app = FastAPI(
    lifespan=lifespan,
    title=settings.app_name,
    version="1.0.0",
    docs_url="/docs" if settings.docs_enabled else None,
    redoc_url=None,
    openapi_url="/openapi.json" if settings.docs_enabled else None,
)
app.state.limiter = limiter

app.add_middleware(GZipMiddleware, minimum_size=1024)
app.add_middleware(BodyLimitMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-Koresha-Client", "X-Refresh-Token"],
    expose_headers=["Content-Disposition"],
    max_age=600,
)


# Ids from callers end up in our logs: accept only plain ones.
REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    sent_id = request.headers.get("x-request-id", "")
    request_id = sent_id if REQUEST_ID.fullmatch(sent_id) else uuid.uuid4().hex
    started = time.perf_counter()
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Cache-Control"] = response.headers.get("Cache-Control", "no-store")
    if settings.is_production:
        response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
        response.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
    log.info("%s %s %s %.1fms", request.method, request.url.path, response.status_code, (time.perf_counter() - started) * 1000)
    return response


def _error(status_code: int, message: str, details=None) -> JSONResponse:
    body = {"error": {"message": message}}
    if details is not None:
        body["error"]["details"] = details
    return JSONResponse(status_code=status_code, content=body)


@app.exception_handler(RateLimitExceeded)
async def rate_limited(_: Request, exc: RateLimitExceeded):
    return _error(429, "Too many attempts. Please wait a moment and try again.")


@app.exception_handler(RequestValidationError)
async def validation_error(_: Request, exc: RequestValidationError):
    details = [
        {"field": ".".join(str(p) for p in err["loc"][1:]), "message": err["msg"].removeprefix("Value error, ")} for err in exc.errors()
    ]
    first = details[0] if details else None
    message = f"{first['field']}: {first['message']}" if first and first["field"] else (first["message"] if first else "Invalid request")
    return _error(422, message, details)


@app.exception_handler(IntegrityError)
async def conflict(request: Request, exc: IntegrityError):
    """Two identical requests at once (a double tap): the database kept one and refused the other.
    Any other broken rule is a bug, so it is reported like one."""
    if getattr(exc.orig, "sqlstate", None) != "23505" and "UNIQUE constraint" not in str(exc.orig):
        return await unhandled(request, exc)
    log.warning("Conflicting change on %s %s: %s", request.method, request.url.path, type(exc.orig).__name__)
    return _error(409, "This was already done. Refresh the page to see the latest version.")


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    log.exception("Unhandled error on %s %s", request.method, request.url.path)
    return _error(500, "Something went wrong on our side. Please try again.")


@app.exception_handler(StarletteHTTPException)
async def http_error(_: Request, exc: HTTPException):
    response = _error(exc.status_code, str(exc.detail), getattr(exc, "details", None))
    for key, value in (exc.headers or {}).items():
        response.headers[key] = value
    return response


for router in (
    auth.router,
    account.router,
    public.router,
    requests.router,
    disputes.router,
    job_posts.router,
    comments.router,
    devices.router,
    businesses.router,
    referrals.router,
    payments.router,
    engagement.router,
    technician.router,
    admin.router,
    reports.router,
    internal.router,
):
    app.include_router(router, prefix=settings.api_v1_prefix)


@app.get("/health", tags=["ops"])
def health():
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return {"status": "ok"}
