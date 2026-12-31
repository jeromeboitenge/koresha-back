import logging
import uuid
from datetime import timedelta

from fastapi import APIRouter, HTTPException, Request, Response, status
from sqlalchemy import select, update

from app import schemas as s
from app.core.config import get_settings
from app.core.deps import DB, CurrentUser, parse_uuid, support_viewer
from app.core.enums import (
    AccountStatus,
    ActivityTone,
    NotificationKind,
    UserRole,
)
from app.core.ratelimit import client_ip, limiter, sign_in_guard
from app.core.security import (
    aware,
    create_access_token,
    hash_password,
    hash_token,
    needs_rehash,
    new_opaque_token,
    utcnow,
    verify_password,
)
from app.models import CodePurpose, RefreshToken, User, UserSession
from app.services import two_factor
from app.services.accounts import DEFAULT_PREFERENCES, SUPPORT_VIEW_AGENT, check_categories, create_technician_profile, split_name
from app.services.core import announce_if_onboarded, apply_main_admin, log_activity, notify, notify_admins, user_out
from app.services.email import EmailDeliveryError
from app.services.referrals import referrer_of
from app.services.reminders import format_when
from app.services.verification import CodeCooldown, consume_code, issue_code, verify_code

router = APIRouter(prefix="/auth", tags=["auth"])
log = logging.getLogger("koresha.auth")

REFRESH_COOKIE = "koresha_refresh"
DEMO_EMAIL_DOMAIN = "@demo.koresha"
CLIENT_HEADER = "x-koresha-client"
# The phone app can't use the browser's httpOnly cookie: it receives the refresh token in the response
# body, keeps it in the device's secure storage, and sends it back in this header.
REFRESH_HEADER = "x-refresh-token"
SHORT_SESSION = timedelta(hours=12)
# Two tabs refreshing at once both present the same cookie; tolerate that briefly before treating it as theft.
REUSE_GRACE = timedelta(seconds=30)


def _cookie_path() -> str:
    return f"{get_settings().api_v1_prefix}/auth"


def _require_client_header(request: Request) -> None:
    # Cookie-authenticated endpoints require a custom header, which forces a CORS preflight
    # and blocks cross-site form posts (CSRF) even if SameSite is relaxed.
    if request.headers.get(CLIENT_HEADER) not in ("web", "mobile"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Missing client header")


def _is_mobile(request: Request) -> bool:
    return request.headers.get(CLIENT_HEADER) == "mobile"


def _read_refresh(request: Request) -> str | None:
    """The mobile app sends its refresh token in a header; browsers send the cookie."""
    if _is_mobile(request):
        return request.headers.get(REFRESH_HEADER) or None
    return request.cookies.get(REFRESH_COOKIE)


def _hand_over_refresh(request: Request, response: Response, token: str, persistent: bool) -> str | None:
    """Give the new refresh token to the client: in the body for the app, as a cookie for browsers."""
    if _is_mobile(request):
        return token
    _set_refresh_cookie(response, token, persistent)
    return None


def _set_refresh_cookie(response: Response, token: str, persistent: bool) -> None:
    settings = get_settings()
    response.set_cookie(
        REFRESH_COOKIE,
        token,
        max_age=settings.refresh_token_days * 86400 if persistent else None,
        httponly=True,
        secure=settings.cookie_secure,
        samesite=settings.cookie_samesite,
        path=_cookie_path(),
    )


def _clear_refresh_cookie(response: Response) -> None:
    settings = get_settings()
    response.delete_cookie(
        REFRESH_COOKIE, path=_cookie_path(), secure=settings.cookie_secure, httponly=True, samesite=settings.cookie_samesite
    )


def _issue(db: DB, request: Request, response: Response, user: User, persistent: bool = True) -> s.AuthOut:
    settings = get_settings()
    lifetime = timedelta(days=settings.refresh_token_days) if persistent else SHORT_SESSION
    session = UserSession(
        user_id=user.id,
        user_agent=(request.headers.get("user-agent") or "")[:500] or None,
        ip_address=client_ip(request),
        expires_at=utcnow() + lifetime,
    )
    db.add(session)
    db.flush()
    refresh = new_opaque_token()
    db.add(RefreshToken(session_id=session.id, token_hash=hash_token(refresh), expires_at=session.expires_at))
    user.last_seen_at = utcnow()
    db.commit()
    return s.AuthOut(
        user=user_out(user),
        access_token=create_access_token(user.id, user.role.value, session.id),
        expires_in=settings.access_token_minutes * 60,
        refresh_token=_hand_over_refresh(request, response, refresh, persistent),
    )


@router.post("/register", response_model=s.AuthOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("10/hour")
def register(request: Request, response: Response, data: s.RegisterIn, db: DB):
    if db.scalar(select(User.id).where(User.email == data.email)):
        raise HTTPException(status.HTTP_409_CONFLICT, "An account with this email already exists")
    check_categories(db, data.specialties)
    first, last = split_name(data.full_name)
    is_tech = data.role == "technician"
    if is_tech:
        missing = [f for f, v in (("city", data.city), ("phone", data.phone), ("specialties", data.specialties)) if not v]
        if missing or data.experience_years is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Technicians must provide city, phone, specialties and experience")
    user = User(
        email=data.email,
        password_hash=hash_password(data.password),
        first_name=first,
        last_name=last,
        phone=data.phone,
        city=data.city,
        role=UserRole.TECHNICIAN if is_tech else UserRole.CUSTOMER,
        preferences=dict(DEFAULT_PREFERENCES),
        referred_by_id=inviter.id if (inviter := referrer_of(db, data.referral_code)) else None,
    )
    db.add(user)
    db.flush()
    if is_tech:
        create_technician_profile(db, user, data.full_name, data.specialties, data.experience_years or 0, data.bio)
        log_activity(
            db,
            "verification.requested",
            "Verification requested",
            f"{user.name} applied to join as a technician.",
            ActivityTone.AMBER,
            user.id,
        )
        notify_admins(
            db,
            NotificationKind.VERIFICATION,
            "New technician application",
            f"{user.name} ({data.city}) signed up and is completing onboarding.",
            "/admin/dashboard?section=verifications",
        )
    else:
        log_activity(db, "user.registered", "New customer", f"{user.name} created a customer account.", ActivityTone.BRAND, user.id)
    db.flush()
    db.refresh(user)
    dev_code = None
    # Every new account confirms its email with a code. A delivery failure must not lose the
    # account: they can request a new code from the verification screen.
    try:
        code = issue_code(db, user, enforce_cooldown=False)
        dev_code = code if get_settings().allow_dev_tokens else None
    except EmailDeliveryError:
        log.exception("Could not send the verification email to user %s", user.id)
    auth = _issue(db, request, response, user)
    auth.dev_code = dev_code
    return auth


@router.post("/email/send", response_model=s.EmailCodeOut)
@limiter.limit("5/hour")
def send_email_code(request: Request, user: CurrentUser, db: DB):
    if user.email_verified:
        return s.EmailCodeOut(message="Your email is already verified.")
    try:
        code = issue_code(db, user)
    except CodeCooldown as wait:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, f"Please wait {wait.wait} seconds before requesting a new code") from None
    except EmailDeliveryError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "We couldn't send the email right now. Try again shortly.") from exc
    db.commit()
    return s.EmailCodeOut(
        message=f"We sent a new code to {user.email}.",
        dev_code=code if get_settings().allow_dev_tokens else None,
    )


@router.post("/email/verify", response_model=s.UserOut)
@limiter.limit("20/hour")
def verify_email(request: Request, data: s.VerifyEmailIn, user: CurrentUser, db: DB):
    tech = user.technician if user.role == UserRole.TECHNICIAN else None
    was_complete = tech.onboarding_complete if tech else True
    verify_code(db, user, data.code)
    apply_main_admin(user)  # the owner becomes admin as soon as they prove the email
    if tech is not None:
        announce_if_onboarded(db, tech, was_complete)
    if user.role == UserRole.TECHNICIAN:
        log_activity(db, "user.email_verified", "Email verified", f"{user.name} confirmed their email.", ActivityTone.BRAND, user.id)
    db.commit()
    db.refresh(user)
    return user_out(user)


class TwoFactorNeeded(HTTPException):
    """The password is right; `details` tells the app to ask for a code."""

    def __init__(self, message: str):
        super().__init__(status.HTTP_401_UNAUTHORIZED, message)
        self.details = [{"field": "code", "message": message}]


def _tell_about_new_device(db: DB, request: Request, user: User) -> None:
    """Email the owner when someone signs in from a kind of device this account hasn't used lately."""
    seen = {_device_label(agent) for agent in db.scalars(select(UserSession.user_agent).where(UserSession.user_id == user.id))}
    device = _device_label(request.headers.get("user-agent"))
    if not any(not label.startswith(SUPPORT_VIEW_AGENT) for label in seen) or device in seen:
        return  # the first sign-in ever, or a known device
    notify(
        db,
        user.id,
        NotificationKind.SYSTEM,
        "New sign-in to your account",
        f"{device}, {format_when(utcnow())}. If this wasn't you, change your password now: it signs out every other device.",
        email=True,
    )


@router.post("/login", response_model=s.AuthOut)
@limiter.limit("10/minute")
def login(request: Request, response: Response, data: s.LoginIn, db: DB):
    if sign_in_guard.blocked(data.email):
        # The same answer whether or not the account exists.
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "Too many failed sign-ins. Wait 15 minutes, or reset your password to get back in now."
        )
    user = db.scalar(select(User).where(User.email == data.email))
    if not verify_password(data.password, user.password_hash if user else None) or user is None:
        sign_in_guard.failed(data.email)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Incorrect email or password")
    settings = get_settings()
    if settings.is_production and not settings.allow_demo_logins and user.email.endswith(DEMO_EMAIL_DOMAIN):
        # Demo accounts share a password that is printed in the docs (app.seed).
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Demo accounts are turned off on this site.")
    if user.two_factor_enabled_at is not None:
        if not (data.code or "").strip():
            raise TwoFactorNeeded("Enter the 6-digit code from your authenticator app")
        if not two_factor.check_code(db, user, data.code or ""):
            sign_in_guard.failed(data.email)
            raise TwoFactorNeeded("That code isn't right. Try the newest one, or use a recovery code")
    sign_in_guard.clear(data.email)
    apply_main_admin(user)  # the owner is always an active admin
    if user.status != AccountStatus.ACTIVE:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This account is suspended. Contact support for help.")
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(data.password)
    _tell_about_new_device(db, request, user)
    return _issue(db, request, response, user, persistent=data.remember_me)


@router.post("/refresh", response_model=s.AuthOut)
@limiter.limit("60/minute")
def refresh(request: Request, response: Response, db: DB):
    _require_client_header(request)
    raw = _read_refresh(request)
    if not raw:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "No active session")
    token = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == hash_token(raw)))
    session = db.get(UserSession, token.session_id) if token else None
    now = utcnow()
    if token is None or session is None or session.revoked_at is not None or aware(token.expires_at) < now:
        _clear_refresh_cookie(response)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session expired")
    if token.consumed_at is not None and now - aware(token.consumed_at) > REUSE_GRACE:
        # A rotated token was replayed: assume theft and end the whole session.
        session.revoked_at = now
        db.commit()
        _clear_refresh_cookie(response)
        log.warning("Refresh token reuse detected for session %s", session.id)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session expired")
    user = db.get(User, session.user_id)
    if user is None or user.status != AccountStatus.ACTIVE:
        session.revoked_at = now
        db.commit()
        _clear_refresh_cookie(response)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session expired")

    token.consumed_at = now
    session.last_used_at = now
    new_raw = new_opaque_token()
    db.add(RefreshToken(session_id=session.id, token_hash=hash_token(new_raw), expires_at=session.expires_at))
    user.last_seen_at = now
    db.commit()
    persistent = aware(session.expires_at) - aware(session.created_at) > SHORT_SESSION
    settings = get_settings()
    return s.AuthOut(
        user=user_out(user),
        access_token=create_access_token(user.id, user.role.value, session.id),
        expires_in=settings.access_token_minutes * 60,
        refresh_token=_hand_over_refresh(request, response, new_raw, persistent),
    )


@router.post("/logout", response_model=s.Ok)
def logout(request: Request, response: Response, db: DB):
    _require_client_header(request)
    raw = _read_refresh(request)
    if raw:
        token = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == hash_token(raw)))
        if token:
            session = db.get(UserSession, token.session_id)
            if session and session.revoked_at is None:
                session.revoked_at = utcnow()
                db.commit()
    _clear_refresh_cookie(response)
    return s.Ok(message="Signed out")


@router.get("/me", response_model=s.UserOut)
def me(user: CurrentUser):
    return user_out(user)


@router.post("/password/forgot", response_model=s.ForgotPasswordOut)
@limiter.limit("5/hour")
def forgot_password(request: Request, data: s.ForgotPasswordIn, db: DB):
    """Email a six-digit reset code. The answer is the same whether or not the account exists."""
    settings = get_settings()
    if settings.is_production and not settings.email_enabled:
        # A configuration problem, reported the same way for every address (reveals no accounts).
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Password reset emails are unavailable right now. Try again later.")
    message = "If an account exists for that email, we've sent a 6-digit code to it."
    user = db.scalar(select(User).where(User.email == data.email))
    if user is None or user.status != AccountStatus.ACTIVE:
        return s.ForgotPasswordOut(message=message)
    try:
        code = issue_code(db, user, CodePurpose.RESET_PASSWORD)
    except CodeCooldown:
        # A code was just sent; keep the same answer so the cooldown doesn't reveal the account.
        return s.ForgotPasswordOut(message=message)
    except EmailDeliveryError:
        db.rollback()
        log.exception("Could not send the password reset email to user %s", user.id)
        return s.ForgotPasswordOut(message=message)
    db.commit()
    log.info("Password reset code sent to user %s", user.id)
    return s.ForgotPasswordOut(message=message, dev_code=code if settings.allow_dev_tokens else None)


@router.post("/password/reset", response_model=s.Ok)
@limiter.limit("10/hour")
def reset_password(request: Request, data: s.ResetPasswordIn, db: DB):
    user = db.scalar(select(User).where(User.email == data.email))
    if user is not None and user.status != AccountStatus.ACTIVE:
        user = None  # suspended accounts can't reset; same error as a wrong code
    consume_code(db, user, data.code, CodePurpose.RESET_PASSWORD)
    if user is None:  # unreachable: consume_code rejects a missing user
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "That code is incorrect or has expired. Request a new one.")
    now = utcnow()
    user.password_hash = hash_password(data.new_password)
    # Reading the emailed code proves the address belongs to them.
    if user.email_verified_at is None:
        user.email_verified_at = now
    apply_main_admin(user)
    # Sign out every device: whoever knew the old password loses access.
    db.execute(update(UserSession).where(UserSession.user_id == user.id, UserSession.revoked_at.is_(None)).values(revoked_at=now))
    db.commit()
    sign_in_guard.clear(user.email)
    log.info("Password reset for user %s", user.id)
    return s.Ok(message="Password updated. You can now sign in.")


@router.post("/password/change", response_model=s.Ok)
@limiter.limit("10/hour")
def change_password(request: Request, data: s.ChangePasswordIn, user: CurrentUser, db: DB):
    if not verify_password(data.current_password, user.password_hash):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Current password is incorrect")
    user.password_hash = hash_password(data.new_password)
    current: uuid.UUID = request.state.session_id
    db.execute(
        update(UserSession)
        .where(UserSession.user_id == user.id, UserSession.id != current, UserSession.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )
    db.commit()
    return s.Ok(message="Password changed. Other devices have been signed out.")


def _device_label(agent: str | None) -> str:
    if not agent:
        return "Unknown device"
    if agent.startswith(SUPPORT_VIEW_AGENT):
        return agent
    agent_l = agent.lower()
    browser = next(
        (b for k, b in (("edg", "Edge"), ("chrome", "Chrome"), ("firefox", "Firefox"), ("safari", "Safari")) if k in agent_l), "Browser"
    )
    os = next(
        (
            o
            for k, o in (("iphone", "iPhone"), ("android", "Android"), ("mac os", "macOS"), ("windows", "Windows"), ("linux", "Linux"))
            if k in agent_l
        ),
        "",
    )
    return f"{browser} on {os}" if os else browser


@router.post("/two-factor/setup", response_model=s.TwoFactorSetupOut)
@limiter.limit("10/hour")
def two_factor_setup(request: Request, data: s.TwoFactorSetupIn, user: CurrentUser, db: DB):
    """Step 1: a QR code for the authenticator app. Nothing changes until a code from it is confirmed."""
    if not verify_password(data.password, user.password_hash):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Current password is incorrect")
    if user.two_factor_enabled_at is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Two-factor sign-in is already on")
    key, qr_code = two_factor.start_setup(user)
    db.commit()
    return s.TwoFactorSetupOut(key=key, qr_code=qr_code)


@router.post("/two-factor/enable", response_model=s.RecoveryCodesOut)
@limiter.limit("20/hour")
def two_factor_enable(request: Request, data: s.TwoFactorCodeIn, user: CurrentUser, db: DB):
    """Step 2: a code from the app proves it works. Answers with recovery codes, shown only now."""
    if user.two_factor_enabled_at is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Two-factor sign-in is already on")
    if not two_factor.check_code(db, user, data.code, recovery=False):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "That code isn't right. Check your phone's clock and try the newest code")
    user.two_factor_enabled_at = utcnow()
    codes = two_factor.new_recovery_codes(user)
    # Whoever else is signed in hasn't passed the second step.
    db.execute(
        update(UserSession)
        .where(UserSession.user_id == user.id, UserSession.id != request.state.session_id, UserSession.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )
    notify(
        db,
        user.id,
        NotificationKind.SYSTEM,
        "Two-factor sign-in is on",
        "Signing in now needs a code from your authenticator app. Keep your recovery codes somewhere safe.",
        email=True,
    )
    db.commit()
    return s.RecoveryCodesOut(recovery_codes=codes)


@router.post("/two-factor/disable", response_model=s.Ok)
@limiter.limit("10/hour")
def two_factor_disable(request: Request, data: s.TwoFactorOffIn, user: CurrentUser, db: DB):
    if user.two_factor_enabled_at is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Two-factor sign-in is not on")
    if not verify_password(data.password, user.password_hash) or not two_factor.check_code(db, user, data.code):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The password or code is incorrect")
    two_factor.turn_off(user)
    notify(
        db,
        user.id,
        NotificationKind.SYSTEM,
        "Two-factor sign-in was turned off",
        "If this wasn't you, change your password and contact Koresha right away.",
        email=True,
    )
    db.commit()
    return s.Ok(message="Two-factor sign-in is off")


@router.post("/support-view/end", response_model=s.Ok)
def end_support_view(request: Request, user: CurrentUser, db: DB):
    """Close an administrator's read-only view of this account (the only change a support view may make)."""
    if support_viewer(request) is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "This is not a support view")
    session = db.get(UserSession, request.state.session_id)
    if session is not None and session.revoked_at is None:
        session.revoked_at = utcnow()
        db.commit()
    return s.Ok(message="Support view closed")


@router.get("/sessions", response_model=list[s.SessionOut])
def sessions(request: Request, user: CurrentUser, db: DB):
    rows = db.scalars(
        select(UserSession)
        .where(UserSession.user_id == user.id, UserSession.revoked_at.is_(None), UserSession.expires_at > utcnow())
        .order_by(UserSession.last_used_at.desc())
    ).all()
    return [
        s.SessionOut(
            id=str(r.id),
            device=_device_label(r.user_agent),
            ip_address=r.ip_address,
            created_at=r.created_at,
            last_used_at=r.last_used_at,
            current=r.id == request.state.session_id,
        )
        for r in rows
    ]


@router.delete("/sessions/{session_id}", response_model=s.Ok)
def revoke_session(session_id: str, user: CurrentUser, db: DB):
    session = db.get(UserSession, parse_uuid(session_id, "Session"))
    if session is None or session.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    session.revoked_at = utcnow()
    db.commit()
    return s.Ok(message="Session signed out")
