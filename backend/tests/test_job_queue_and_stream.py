from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_graph
from app.api.routes import research, stream
from app.main import app
from app.models.schemas import Report
from app.services import job_queue as job_queue_module
from app.services.job_queue import ResearchJobQueue, emit_progress


class _InMemoryReportStore:
    def __init__(self):
        self._data: dict[str, Report] = {}

    def save(self, job_id: str, report: Report) -> None:
        self._data[job_id] = report

    def get(self, job_id: str) -> Report | None:
        return self._data.get(job_id)


class _InMemorySessionStore:
    def __init__(self):
        self._data: dict[str, dict] = {}

    def save(self, session_id: str, state: dict) -> None:
        self._data[session_id] = state

    def get(self, session_id: str) -> dict | None:
        return self._data.get(session_id)


def _setup_isolated_queue(monkeypatch) -> ResearchJobQueue:
    queue = ResearchJobQueue(max_concurrency=2)
    report_store = _InMemoryReportStore()
    session_store = _InMemorySessionStore()
    monkeypatch.setattr(job_queue_module, "_job_queue", queue)
    monkeypatch.setattr(job_queue_module, "get_job_queue", lambda: queue)
    monkeypatch.setattr(job_queue_module, "get_report_store", lambda: report_store)
    monkeypatch.setattr(job_queue_module, "get_session_store", lambda: session_store)
    monkeypatch.setattr(research, "get_job_queue", lambda: queue)
    monkeypatch.setattr(research, "get_report_store", lambda: report_store)
    monkeypatch.setattr(research, "get_session_store", lambda: session_store)
    monkeypatch.setattr(stream, "get_job_queue", lambda: queue)
    monkeypatch.setattr(stream, "get_report_store", lambda: report_store)
    monkeypatch.setattr(stream, "get_session_store", lambda: session_store)
    return queue


@pytest.mark.asyncio
async def test_post_research_enqueues_and_runs_in_background(monkeypatch):
    queue = _setup_isolated_queue(monkeypatch)

    class _FakeGraph:
        async def ainvoke(self, state, config):
            sid = state["session_id"]
            emit_progress(sid, stage="planning", progress=10, message="Planning...")
            emit_progress(sid, stage="researching", progress=40, message="researching 1/2")
            emit_progress(sid, stage="critiquing", progress=75, message="Critiquing...")
            emit_progress(sid, stage="writing", progress=90, message="Writing...")
            return {
                **state,
                "status": "done",
                "report": Report(
                    session_id=sid,
                    title="Async Report",
                    executive_summary="Done.",
                ),
                "open_questions": [],
                "errors": [],
            }

    await queue.start()
    try:
        resp = await research.run_research(
            research.ResearchRequest(query="async test", session_id="job-1"),
            graph=_FakeGraph(),
        )
        assert resp.job_id == "job-1"
        assert resp.session_id == "job-1"
        assert resp.status == "queued"
        assert resp.stage == "queued"
        assert resp.progress == 0
        assert resp.report_ready is False

        record = await queue.wait_for_job("job-1", timeout=5.0)
        assert record is not None
        assert record.status == "completed"
        assert record.stage == "completed"
        assert record.progress == 100
        assert record.report_ready is True

        status_resp = await research.get_research_status("job-1")
        assert status_resp.status == "completed"
        assert status_resp.report_ready is True
        assert status_resp.report is not None
        assert status_resp.report.title == "Async Report"
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_background_job_failure_transitions_to_failed(monkeypatch):
    queue = _setup_isolated_queue(monkeypatch)

    class _FailingGraph:
        async def ainvoke(self, state, config):
            raise RuntimeError("boom")

    await queue.start()
    try:
        resp = await research.run_research(
            research.ResearchRequest(query="fail test", session_id="job-fail"),
            graph=_FailingGraph(),
        )
        assert resp.status == "queued"

        record = await queue.wait_for_job("job-fail", timeout=5.0)
        assert record is not None
        assert record.status == "failed"
        assert record.stage == "failed"
        assert record.error == "boom"
        assert record.report_ready is False

        latest = queue.event_bus.get_latest("job-fail")
        assert latest is not None
        assert latest["stage"] == "failed"
        assert latest["error"] == "boom"
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_stream_live_events_and_late_subscriber(monkeypatch):
    queue = _setup_isolated_queue(monkeypatch)
    gate = asyncio.Event()

    class _ControlledGraph:
        async def ainvoke(self, state, config):
            sid = state["session_id"]
            await gate.wait()
            emit_progress(sid, stage="planning", progress=15, message="Planned 2 sub-questions")
            emit_progress(sid, stage="researching", progress=50, message="researching 2/2")
            emit_progress(sid, stage="critiquing", progress=75, message="Verified 3 claims")
            emit_progress(sid, stage="writing", progress=90, message="Synthesizing...")
            return {
                **state,
                "status": "done",
                "report": Report(session_id=sid, title="Streamed", executive_summary="Ok"),
                "open_questions": [],
                "errors": [],
            }

    await queue.start()
    try:
        await research.run_research(
            research.ResearchRequest(query="stream test", session_id="job-stream"),
            graph=_ControlledGraph(),
        )

        # Connect live subscriber before graph finishes
        response = await stream.stream_progress("job-stream")
        received_events: list[tuple[str, dict]] = []

        async def _consume():
            async for chunk in response.body_iterator:
                text = chunk.decode() if isinstance(chunk, bytes) else chunk
                for block in text.strip().split("\n\n"):
                    lines = block.splitlines()
                    ev_name = ""
                    ev_data = {}
                    for line in lines:
                        if line.startswith("event: "):
                            ev_name = line[len("event: "):]
                        elif line.startswith("data: "):
                            ev_data = json.loads(line[len("data: "):])
                    if ev_name:
                        received_events.append((ev_name, ev_data))

        consumer_task = asyncio.create_task(_consume())
        await asyncio.sleep(0.05)
        gate.set()
        await asyncio.wait_for(consumer_task, timeout=5.0)

        stages = [name for name, _ in received_events]
        assert "queued" in stages
        assert "planning" in stages
        assert "researching" in stages
        assert "critiquing" in stages
        assert "writing" in stages
        assert stages[-1] == "completed"
        assert received_events[-1][1]["report_ready"] is True

        # Late subscriber after job completion should immediately get terminal event and close
        late_response = await stream.stream_progress("job-stream")
        late_events: list[str] = []
        async for chunk in late_response.body_iterator:
            text = chunk.decode() if isinstance(chunk, bytes) else chunk
            if "event: completed" in text:
                late_events.append("completed")
        assert late_events == ["completed"]
    finally:
        await queue.stop()


def test_lifespan_starts_and_stops_job_queue(monkeypatch):
    queue = _setup_isolated_queue(monkeypatch)
    app.dependency_overrides[get_graph] = lambda: object()
    try:
        with TestClient(app) as client:
            assert queue._worker_task is not None
            assert not queue._worker_task.done()
            health = client.get("/health")
            assert health.status_code == 200
        assert queue._worker_task is None
    finally:
        app.dependency_overrides.clear()
