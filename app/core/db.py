from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings


class Base(DeclarativeBase):
    pass


def make_engine(url: str):
    if url.startswith("sqlite"):
        args = {"check_same_thread": False}
        if url in ("sqlite://", "sqlite:///:memory:"):
            # In-memory DB (tests): every session must share the one connection that holds the data.
            return create_engine(url, connect_args=args, poolclass=StaticPool)
        return create_engine(url, connect_args={**args, "timeout": 15})
    # Enough connections for the API's worker threads; replaced every 5 minutes because hosted
    # databases close idle ones. Fail after 10 seconds instead of hanging when the database is down.
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=10,
        pool_timeout=10,
        pool_recycle=300,
        connect_args={"connect_timeout": 10},
    )


engine = make_engine(get_settings().database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
