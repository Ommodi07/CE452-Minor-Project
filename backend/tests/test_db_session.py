from app.core.config import settings
from app.db import session as db_session


def test_postgres_engine_uses_configured_connect_timeout(monkeypatch):
    captured = {}

    def fake_create_engine(url, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(settings, "database_url", "postgresql://user:pass@db.example/test")
    monkeypatch.setattr(settings, "database_connect_timeout_seconds", 7)
    monkeypatch.setattr(db_session, "create_engine", fake_create_engine)
    db_session.get_engine.cache_clear()
    try:
        db_session.get_engine()
    finally:
        db_session.get_engine.cache_clear()

    assert captured["url"] == "postgresql+psycopg://user:pass@db.example/test"
    assert captured["kwargs"]["connect_args"] == {"connect_timeout": 7}


def test_non_postgres_engine_does_not_receive_postgres_connect_args(monkeypatch):
    captured = {}

    def fake_create_engine(url, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(settings, "database_url", "sqlite+pysqlite:///:memory:")
    monkeypatch.setattr(db_session, "create_engine", fake_create_engine)
    db_session.get_engine.cache_clear()
    try:
        db_session.get_engine()
    finally:
        db_session.get_engine.cache_clear()

    assert captured["kwargs"]["connect_args"] == {}
