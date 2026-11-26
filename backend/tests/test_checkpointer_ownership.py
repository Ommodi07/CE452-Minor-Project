from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import inspect, text

from app.api.routes import export, research, sessions, status, stream
from app.auth.schemas import AuthUser
from app.core.config import settings
from app.db.repositories.report_repo import ReportRepo
from app.db.repositories.session_repo import SessionRepo
from app.db.session import get_engine, get_session_factory, init_db
from app.graph.checkpointer import close_checkpointer, get_checkpointer
from app import main
from app.models.schemas import Report
from app.services.job_queue import JobRecord, ResearchJobQueue
from app.services.report_store import InMemoryReportStore
from app.services.session_store import InMemorySessionStore

OWNER = AuthUser(id="user-owner", email="owner@example.com", created_at=datetime.now(timezone.utc))
OTHER = AuthUser(id="user-other", email="other@example.com", created_at=datetime.now(timezone.utc))


@pytest.mark.asyncio
async def test_sqlite_checkpointer_initializes_during_app_lifespan(tmp_path, monkeypatch):
    await close_checkpointer()
    database_path = tmp_path / "checkpoints.sqlite"
    monkeypatch.setattr(settings, "checkpoint_backend", "sqlite")
    monkeypatch.setattr(settings, "checkpoint_db_path", str(database_path))

    class QueueStub:
        async def start(self):
            pass

        async def stop(self):
            pass

    monkeypatch.setattr(main, "get_job_queue", lambda: QueueStub())
    try:
        async with main.lifespan(main.app):
            saver = get_checkpointer()
            assert database_path.exists()
            cursor = await saver.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
            table_names = {row[0] for row in await cursor.fetchall()}
            assert "checkpoints" in table_names

        assert get_checkpointer() is not saver
    finally:
        await close_checkpointer()


def test_session_and_report_owner_ids_persist_in_database(monkeypatch):
    monkeypatch.setattr(settings, "database_url", "sqlite+pysqlite:///:memory:")
    get_session_factory.cache_clear()
    get_engine.cache_clear()
    engine = None
    try:
        engine = get_engine()
        with engine.begin() as connection:
            connection.execute(
                text(
                    "CREATE TABLE reports (job_id VARCHAR(64) PRIMARY KEY, "
                    "report_json JSON NOT NULL, created_at DATETIME, updated_at DATETIME)"
                )
            )
            connection.execute(
                text(
                    "CREATE TABLE sessions (session_id VARCHAR(64) PRIMARY KEY, "
                    "state_json JSON NOT NULL, created_at DATETIME, updated_at DATETIME)"
                )
            )
        init_db()
        assert "user_id" in {
            column["name"] for column in inspect(engine).get_columns("reports")
        }
        assert "user_id" in {
            column["name"] for column in inspect(engine).get_columns("sessions")
        }

        session_repo = SessionRepo()
        report_repo = ReportRepo()
        session_repo.save("owned-session", {"status": "completed"}, user_id=OWNER.id)
        report_repo.save(
            "owned-session",
            Report(
                session_id="owned-session",
                title="Owned report",
                executive_summary="Summary",
            ),
            user_id=OWNER.id,
        )

        assert session_repo.get_owner_id("owned-session") == OWNER.id
        assert report_repo.get_owner_id("owned-session") == OWNER.id
    finally:
        get_session_factory.cache_clear()
        get_engine.cache_clear()
        if engine is not None:
            engine.dispose()


@pytest.mark.asyncio
async def test_private_jobs_sessions_status_stream_and_export_reject_other_user(monkeypatch):
    queue = ResearchJobQueue()
    queue._jobs["private-job"] = JobRecord(
        job_id="private-job",
        session_id="private-job",
        query="private query",
        user_id=OWNER.id,
    )
    report_store = InMemoryReportStore()
    session_store = InMemorySessionStore()
    private_report = Report(
        session_id="private-session",
        title="Private report",
        executive_summary="Private summary",
    )
    report_store.save("private-session", private_report, user_id=OWNER.id)
    session_store.save(
        "private-session",
        {"session_id": "private-session", "status": "completed"},
        user_id=OWNER.id,
    )

    monkeypatch.setattr(research, "get_job_queue", lambda: queue)
    monkeypatch.setattr(research, "get_session_store", lambda: session_store)
    monkeypatch.setattr(research, "get_report_store", lambda: report_store)
    monkeypatch.setattr(stream, "get_job_queue", lambda: queue)
    monkeypatch.setattr(stream, "get_session_store", lambda: session_store)
    monkeypatch.setattr(stream, "get_report_store", lambda: report_store)
    monkeypatch.setattr(sessions, "get_session_store", lambda: session_store)
    monkeypatch.setattr(status, "get_job_queue", lambda: queue)
    monkeypatch.setattr(status, "get_session_store", lambda: session_store)
    monkeypatch.setattr(status, "get_report_store", lambda: report_store)
    monkeypatch.setattr(export, "get_report_store", lambda: report_store)

    protected_routes = (
        research.get_research_status("private-job", current_user=OTHER),
        stream.stream_progress("private-job", current_user=OTHER),
        sessions.get_session("private-session", current_user=OTHER),
        status.get_session_status("private-session", current_user=OTHER),
        export.export_report("private-session", current_user=OTHER),
    )
    for route_call in protected_routes:
        with pytest.raises(HTTPException) as error:
            await route_call
        assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_unowned_local_session_remains_accessible_without_auth(monkeypatch):
    store = InMemorySessionStore()
    store.save("local-session", {"session_id": "local-session", "status": "created"})
    monkeypatch.setattr(sessions, "get_session_store", lambda: store)

    response = await sessions.get_session("local-session")

    assert response.session_id == "local-session"
    assert response.state["status"] == "created"
