import pytest
from sqlalchemy.exc import OperationalError

from app.api.routes import research
from app.models.schemas import Report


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


@pytest.mark.asyncio
async def test_completed_report_is_returned_when_persistence_is_unavailable(monkeypatch):
    monkeypatch.setattr(research, "get_report_store", lambda: _UnavailableReportStore())

    response = await research.run_research(
        research.ResearchRequest(query="test query", session_id="test-session"),
        graph=_Graph(),
    )

    assert response.status == "completed_with_warnings"
    assert response.report_ready is True
    assert response.report is not None
    assert any("persistence did not complete" in error for error in response.errors)
