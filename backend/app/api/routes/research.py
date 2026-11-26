"""
/research routes.

For this skeleton, POST /research runs the graph synchronously to
completion and returns the final Report. Once streaming is wired up
(app/api/routes/stream.py), prefer POST /research to *start* a run and
GET/WS /stream/{session_id} to watch node-by-node progress instead of
blocking on the full ainvoke().

The completed Report is also saved to the report store, keyed by
session_id — this is what lets GET /research/{job_id}/export (see
app/api/routes/export.py) retrieve it later. `job_id` and `session_id` are
the same value today; kept as distinct names in the URL/store interface in
case they diverge later (e.g. one session producing multiple export jobs).
"""
from __future__ import annotations

import asyncio
import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from app.api.deps import get_graph
from app.core.config import settings
from app.graph.state import initial_state
from app.models.schemas import Report, ReportSection
from app.services.report_store import get_report_store
from app.services.session_store import get_session_store

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/research", tags=["research"])


class ResearchRequest(BaseModel):
    query: str = Field(..., min_length=1, description="The research question to investigate.")
    session_id: str | None = Field(
        default=None, description="Optional client-supplied session id; generated if omitted."
    )
    max_iterations: int | None = Field(
        default=None, description="Override the default critic re-research loop cap."
    )


class ResearchResponse(BaseModel):
    session_id: str
    status: str
    report_ready: bool = False
    report: Report | None = None
    open_questions: list[str] = []
    errors: list[str] = []


def _static_report(session_id: str, query: str, error: Exception) -> Report:
    message = (
        "The research providers were unavailable, so this is a static fallback result. "
        "Retry the request after configuring GEMINI_API_KEY or GROQ_API_KEY."
    )
    return Report(
        session_id=session_id,
        title=f"Research Report: {query}",
        executive_summary=message,
        sections=[
            ReportSection(
                heading=query,
                content="No live sources could be collected for this request.",
            )
        ],
        limitations=[f"Research pipeline failed: {error}"],
        markdown=(
            f"# Research Report: {query}\n\n{message}\n\n"
            f"## {query}\n\nNo live sources could be collected for this request.\n"
        ),
    )


def _persist_result(session_id: str, report: Report, state: dict) -> None:
    get_report_store().save(session_id, report)
    get_session_store().save(session_id, jsonable_encoder(state))


async def _persist_completed_result(
    session_id: str, report: Report, state: dict
) -> list[str]:
    try:
        await asyncio.to_thread(_persist_result, session_id, report, state)
    except SQLAlchemyError:
        logger.exception("Could not persist completed research for session_id=%s", session_id)
        return [
            "research: persistence did not complete; the report is included in this response, "
            "but later retrieval may be unavailable"
        ]
    return []


@router.post("", response_model=ResearchResponse)
async def run_research(request: ResearchRequest, graph=Depends(get_graph)) -> ResearchResponse:
    session_id = request.session_id or uuid.uuid4().hex

    start_state = initial_state(
        session_id=session_id,
        query=request.query,
        max_iterations=request.max_iterations or settings.default_max_iterations,
    )

    try:
        final_state = await graph.ainvoke(
            start_state,
            config={"configurable": {"thread_id": session_id}},
        )
    except Exception as exc:  # noqa: BLE001 - surfaced to client as 500 below
        logger.exception("Graph run failed for session_id=%s", session_id)
        report = _static_report(session_id, request.query, exc)
        fallback_state = {
            "session_id": session_id,
            "original_query": request.query,
            "status": "fallback",
            "report": report,
            "open_questions": [request.query],
            "errors": [f"research: live pipeline failed, used static fallback ({exc})"],
        }
        persistence_errors = await _persist_completed_result(
            session_id, report, fallback_state
        )
        return ResearchResponse(
            session_id=session_id,
            status="fallback",
            report_ready=True,
            report=report,
            open_questions=[request.query],
            errors=[*fallback_state["errors"], *persistence_errors],
        )

    report = final_state.get("report")
    if report is None:
        error = RuntimeError("Research graph completed without producing a report.")
        logger.error("Graph returned no report for session_id=%s; using static fallback", session_id)
        report = _static_report(session_id, request.query, error)
        final_state = {
            **final_state,
            "report": report,
            "status": "fallback",
            "errors": [
                *final_state.get("errors", []),
                "research: graph completed without a report, used static fallback",
            ],
        }

    persistence_errors = await _persist_completed_result(session_id, report, final_state)

    response_errors = [*final_state.get("errors", []), *persistence_errors]
    response_status = "completed_with_warnings" if response_errors else "completed"
    return ResearchResponse(
        session_id=session_id,
        status=(response_status if final_state.get("status") == "done" else final_state.get("status", "error")),
        report_ready=report is not None,
        report=report,
        open_questions=final_state.get("open_questions", []),
        errors=response_errors,
    )
