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
