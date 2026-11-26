import pytest
from sqlalchemy.exc import OperationalError

from app.api.routes import research
from app.models.schemas import Report
from app.services import job_queue as job_queue_module
from app.services.job_queue import ResearchJobQueue


class _Graph:
    async def ainvoke(self, state, config):
        assert config["configurable"]["thread_id"] == state["session_id"]
        return {
            **state,
            "status": "done",
            "report": Report(
                session_id=state["session_id"],
                title="Research Report",
                executive_summary="Summary",
            ),
            "errors": [],
            "open_questions": [],
        }


class _UnavailableReportStore:
    def save(self, session_id, report):
        assert report.session_id == session_id
        raise OperationalError("save report", {}, RuntimeError("database unavailable"))


class _InMemorySessionStore:
    def __init__(self):
        self.saved: dict[str, dict] = {}

    def save(self, session_id, state):
        self.saved[session_id] = state

    def get(self, session_id):
        return self.saved.get(session_id)


@pytest.mark.asyncio
async def test_completed_report_is_returned_when_persistence_is_unavailable(monkeypatch):
    queue = ResearchJobQueue(max_concurrency=2)
    monkeypatch.setattr(research, "get_job_queue", lambda: queue)
    monkeypatch.setattr(job_queue_module, "get_report_store", lambda: _UnavailableReportStore())
    monkeypatch.setattr(job_queue_module, "get_session_store", lambda: _InMemorySessionStore())

    await queue.start()
    try:
        response = await research.run_research(
            research.ResearchRequest(query="test query", session_id="test-session"),
            graph=_Graph(),
        )
        assert response.job_id == "test-session"
        assert response.status == "queued"

        record = await queue.wait_for_job("test-session", timeout=5.0)
        assert record is not None
        assert record.status == "completed"
        assert record.report_ready is True
        assert record.report is not None
        assert any("persistence did not complete" in error for error in record.errors)
    finally:
        await queue.stop()
