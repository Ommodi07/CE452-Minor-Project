"""
/research routes.

POST /research enqueues a background research job and returns immediately
with `job_id` (same as `session_id`) and `status="queued"`. Clients watch
real-time progress via GET /stream/{job_id} or poll GET /research/{job_id}.

The completed Report is saved to the report store, keyed by job_id /
session_id — this is what lets GET /research/{job_id}/export retrieve it later.
"""
from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.deps import get_graph
from app.auth.deps import OptionalCurrentUser, ensure_record_owner, record_owner_id
from app.core.config import settings
from app.graph.state import initial_state
from app.models.schemas import Report
from app.services.job_queue import get_job_queue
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
    job_id: str
    session_id: str
    status: str
    stage: str = "queued"
    progress: int = 0
    message: str = "Queued for research"
    error: str | None = None
    report_ready: bool = False
    report: Report | None = None
    open_questions: list[str] = []
    errors: list[str] = []


@router.post("", response_model=ResearchResponse)
async def run_research(
    request: ResearchRequest,
    graph=Depends(get_graph),
    current_user: OptionalCurrentUser = None,
) -> ResearchResponse:
    session_id = request.session_id or uuid.uuid4().hex

    start_state = initial_state(
        session_id=session_id,
        query=request.query,
        max_iterations=request.max_iterations or settings.default_max_iterations,
    )

    record = get_job_queue().enqueue(
        session_id,
        graph,
        start_state,
        user_id=current_user.id if current_user is not None else None,
    )
    return ResearchResponse(
        job_id=record.job_id,
        session_id=record.session_id,
        status=record.status,
        stage=record.stage,
        progress=record.progress,
        message=record.message,
        error=record.error,
        report_ready=record.report_ready,
        report=record.report,
        open_questions=record.open_questions,
        errors=record.errors,
    )


@router.get("/{job_id}", response_model=ResearchResponse)
async def get_research_status(
    job_id: str,
    current_user: OptionalCurrentUser = None,
) -> ResearchResponse:
    record = get_job_queue().get_job(job_id)
    if record is not None:
        ensure_record_owner(record.user_id, current_user)
        ensure_record_owner(
            record_owner_id(get_session_store(), job_id),
            current_user,
        )
        ensure_record_owner(
            record_owner_id(get_report_store(), job_id),
            current_user,
        )
        return ResearchResponse(
            job_id=record.job_id,
            session_id=record.session_id,
            status=record.status,
            stage=record.stage,
            progress=record.progress,
            message=record.message,
            error=record.error,
            report_ready=record.report_ready,
            report=record.report,
            open_questions=record.open_questions,
            errors=record.errors,
        )

    state = get_session_store().get(job_id)
    report = get_report_store().get(job_id)
    if state is None and report is None:
        raise HTTPException(status_code=404, detail=f"Research job {job_id!r} not found.")

    session_store = get_session_store()
    report_store = get_report_store()
    ensure_record_owner(
        record_owner_id(session_store, job_id) or (state or {}).get("user_id"),
        current_user,
    )
    ensure_record_owner(record_owner_id(report_store, job_id), current_user)

    state = state or {}
    raw_status = state.get("status", "completed" if report is not None else "unknown")
    if raw_status == "done":
        raw_status = "completed"

    return ResearchResponse(
        job_id=job_id,
        session_id=job_id,
        status=raw_status,
        stage=state.get("stage", raw_status),
        progress=state.get("progress", 100 if report is not None else 0),
        message=state.get("message", ""),
        error=state.get("error"),
        report_ready=report is not None,
        report=report,
        open_questions=state.get("open_questions", []),
        errors=state.get("errors", []),
    )
