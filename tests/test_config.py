import pytest

from app.core.config import Settings


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("postgres://u:p@db.example.com/koresha?sslmode=require", "postgresql+psycopg://u:p@db.example.com/koresha?sslmode=require"),
        ("postgresql://u:p@db.example.com/koresha", "postgresql+psycopg://u:p@db.example.com/koresha"),
        ("postgresql+psycopg://u:p@db.example.com/koresha", "postgresql+psycopg://u:p@db.example.com/koresha"),
        ("sqlite:///./koresha.db", "sqlite:///./koresha.db"),
    ],
)
def test_database_url_uses_psycopg_driver(given, expected):
    assert Settings(database_url=given).database_url == expected


def test_payment_provider_settings():
    production = {"app_env": "production", "secret_key": "s" * 40, "cookie_secure": True, "allow_dev_tokens": False}
    with pytest.raises(ValueError, match="development only"):
        Settings(**production, payments_provider="test")
    with pytest.raises(ValueError, match="MTN_MOMO_SUBSCRIPTION_KEY"):
        Settings(payments_provider="mtn_momo")
    with pytest.raises(ValueError, match="must be empty"):
        Settings(payments_provider="paypal")
    keys = {"mtn_momo_subscription_key": "k", "mtn_momo_api_user": "u", "mtn_momo_api_key": "a"}
    assert Settings(**production, payments_provider="mtn_momo", **keys).payments_provider == "mtn_momo"
