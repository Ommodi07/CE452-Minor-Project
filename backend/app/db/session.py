"""SQLAlchemy session factory for the PostgreSQL-backed stores."""
from __future__ import annotations

from functools import lru_cache

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.db.models import Base


def _normalize_database_url(database_url: str) -> str:
    """Prefer psycopg v3 for PostgreSQL URLs to match project dependencies."""
    if database_url.startswith("postgresql://"):
        return database_url.replace("postgresql://", "postgresql+psycopg://", 1)
    if database_url.startswith("postgresql+psycopg2://"):
        return database_url.replace("postgresql+psycopg2://", "postgresql+psycopg://", 1)
    return database_url


@lru_cache(maxsize=1)
def get_engine():
    if not settings.database_url:
        raise RuntimeError("DATABASE_URL not configured.")
    database_url = _normalize_database_url(settings.database_url)
    connect_args = {}
    if database_url.startswith("postgresql+psycopg://"):
        connect_args["connect_timeout"] = settings.database_connect_timeout_seconds
    return create_engine(
        database_url,
        pool_pre_ping=True,
        future=True,
        connect_args=connect_args,
    )


@lru_cache(maxsize=1)
def get_session_factory() -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(), autoflush=False, autocommit=False, future=True)


def init_db() -> None:
    engine = get_engine()
    Base.metadata.create_all(bind=engine)
    inspector = inspect(engine)
    with engine.begin() as connection:
        for table_name in ("reports", "sessions"):
            if table_name in inspector.get_table_names() and "user_id" not in {
                column["name"] for column in inspector.get_columns(table_name)
            }:
                connection.execute(
                    text(f"ALTER TABLE {table_name} ADD COLUMN user_id VARCHAR(128)")
                )
