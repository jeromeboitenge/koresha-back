from functools import lru_cache

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", case_sensitive=False)

    app_env: str = "development"
    app_name: str = "Koresha API"
    api_v1_prefix: str = "/api/v1"
    port: int = 4000
    database_url: str = "postgresql+psycopg://koresha:koresha@localhost:5432/koresha"
    secret_key: str = "dev-only-insecure-secret-key-change-me-0123456789"
    access_token_minutes: int = 15
    refresh_token_days: int = 30
    frontend_origins: str = "http://localhost:8080,http://localhost:5173"
    cookie_secure: bool = False
    cookie_samesite: str = "lax"
    public_api_docs: bool = True
    allow_dev_tokens: bool = False
    rate_limit_enabled: bool = True
    # Optional: only needed if "enhanced push security" is turned on in the Expo project.
    expo_access_token: str | None = None
    platform_fee_percent: int = 10
    # A completed repair counts towards the technician's balance once the customer confirms it, or
    # automatically this many days after completion if the customer doesn't respond.
    auto_confirm_days: int = 3
    # Koresha can only pay out money it collected. Jobs paid in cash went straight to the technician.
    cash_jobs_withdrawable: bool = False
    # Withdrawals pause this long after the payout account changes, so its owner can react to the alert.
    payout_change_hold_hours: int = 24
    # Hold reviews that look fake until an administrator checks them (app.services.review_checks).
    review_checks_enabled: bool = True
    # A posted problem stays open to offers this long.
    job_post_days: int = 7
    # Reported problems: how long the technician has to answer, then to repair again, before
    # administrators are told.
    claim_answer_hours: int = 48
    claim_redo_days: int = 7
    # Technicians are checked again after this many days (app.services.renewals).
    verification_valid_days: int = 365
    # Paid to someone whose guest finishes a first repair, in RWF. 0 = invitations earn nothing.
    referral_reward_rwf: int = 0
    # Administrators must turn on two-factor sign-in before using the admin tools.
    require_admin_two_factor: bool = False
    # Seeded @demo.koresha accounts share a public password. In production they can't sign in
    # unless this is set (for a temporary demo deployment only).
    allow_demo_logins: bool = False
    # How long an administrator's read-only support view of a user's account lasts.
    support_view_minutes: int = 30
    # Shared with the website's /api/v1 proxy, which passes the visitor's IP in X-Koresha-Client-IP.
    # Rate limits trust that header only with this secret (empty = never trust it).
    proxy_secret: str = ""
    jwt_issuer: str = "koresha-api"
    jwt_audience: str = "koresha-client"

    # The platform owner: always an administrator once the account has proved it owns this email
    # (MAIN_ADMIN_EMAIL; set it to an empty value to turn this off).
    main_admin_email: str = "jeromeboitenge@gmail.com"

    # Outgoing email through Brevo's HTTP API (works on hosts that block SMTP, e.g. Render free).
    brevo_api_key: str = ""
    email_from_address: str = ""
    email_from_name: str = "Koresha"
    # Error monitoring: the DSN from your Sentry project (Settings → Client Keys). Empty = off.
    sentry_dsn: str = ""
    sentry_traces_sample_rate: float = 0.0

    # Appointment reminders: checked every few minutes while the API is awake, and by an external
    # scheduler calling POST /api/v1/internal/reminders with the X-Cron-Secret header (Render's free
    # plan sleeps when idle). Leave CRON_SECRET empty to disable that endpoint.
    cron_secret: str = ""
    reminder_check_minutes: int = 10
    # Email verification codes.
    email_code_minutes: int = 10
    email_code_max_attempts: int = 5
    email_code_resend_seconds: int = 60

    # Text messages for urgent notifications (see app/services/sms.py). Empty = off.
    sms_provider: str = ""
    africastalking_username: str = ""  # "sandbox" for the simulator
    africastalking_api_key: str = ""
    africastalking_sender_id: str = ""  # optional registered sender name, e.g. KORESHA

    # Mobile Money payments. Empty = off (customers pay the technician directly, as before).
    # "mtn_momo": MTN MoMo Collection API (keys from https://momodeveloper.mtn.com or MTN Rwanda).
    # "test": payments succeed instantly without a provider; refused in production.
    payments_provider: str = ""
    mtn_momo_base_url: str = "https://sandbox.momodeveloper.mtn.com"
    mtn_momo_subscription_key: str = ""  # Ocp-Apim-Subscription-Key of the Collection product
    mtn_momo_api_user: str = ""  # API user (a UUID)
    mtn_momo_api_key: str = ""
    # "sandbox" while testing; MTN gives the live value (e.g. "mtnrwanda") when the account goes live.
    mtn_momo_environment: str = "sandbox"
    # The sandbox only accepts EUR; live Rwanda accounts use RWF.
    mtn_momo_currency: str = "RWF"

    # Profile photos: cloudinary://<api_key>:<api_secret>@<cloud_name> (from the Cloudinary dashboard).
    cloudinary_url: str = ""
    photo_max_bytes: int = 2_000_000

    @property
    def email_enabled(self) -> bool:
        return bool(self.brevo_api_key and self.email_from_address)

    @field_validator("database_url")
    @classmethod
    def use_psycopg_driver(cls, value: str) -> str:
        """Hosts such as Neon and Render hand out postgres:// or postgresql:// URLs; use psycopg 3."""
        for prefix in ("postgres://", "postgresql://"):
            if value.startswith(prefix):
                return "postgresql+psycopg://" + value[len(prefix) :]
        return value

    @field_validator("cookie_samesite")
    @classmethod
    def valid_samesite(cls, value: str) -> str:
        value = value.lower()
        if value not in {"strict", "lax", "none"}:
            raise ValueError("COOKIE_SAMESITE must be strict, lax, or none")
        return value

    @model_validator(mode="after")
    def validate_security_configuration(self):
        if len(self.secret_key) < 32:
            raise ValueError("SECRET_KEY must contain at least 32 characters")
        if self.is_production:
            if "dev-only" in self.secret_key:
                raise ValueError("SECRET_KEY must be set in production")
            if not self.cookie_secure:
                raise ValueError("COOKIE_SECURE must be true in production")
            if self.allow_dev_tokens:
                raise ValueError("ALLOW_DEV_TOKENS must be false in production")
            if self.payments_provider == "test":
                raise ValueError("PAYMENTS_PROVIDER=test is for development only")
        if self.sms_provider not in ("", "log", "africastalking"):
            raise ValueError("SMS_PROVIDER must be empty, log or africastalking")
        if self.sms_provider == "africastalking" and not (self.africastalking_username and self.africastalking_api_key):
            raise ValueError("SMS_PROVIDER=africastalking needs AFRICASTALKING_USERNAME and AFRICASTALKING_API_KEY")
        if self.payments_provider not in ("", "test", "mtn_momo"):
            raise ValueError("PAYMENTS_PROVIDER must be empty, test or mtn_momo")
        if self.payments_provider == "mtn_momo" and not (
            self.mtn_momo_subscription_key and self.mtn_momo_api_user and self.mtn_momo_api_key
        ):
            raise ValueError("PAYMENTS_PROVIDER=mtn_momo needs MTN_MOMO_SUBSCRIPTION_KEY, MTN_MOMO_API_USER and MTN_MOMO_API_KEY")
        return self

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"

    @property
    def cors_origins(self) -> list[str]:
        return [origin.strip() for origin in self.frontend_origins.split(",") if origin.strip()]

    @property
    def docs_enabled(self) -> bool:
        return self.public_api_docs and not self.is_production


@lru_cache
def get_settings() -> Settings:
    return Settings()
