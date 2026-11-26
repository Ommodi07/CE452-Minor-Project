"""Real-time SSE endpoint backed by the EventBus pub/sub queue."""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from app.auth.deps import OptionalCurrentUser, ensure_record_owner, record_owner_id
from app.services.job_queue import TERMINAL_STAGES, get_job_queue
from app.services.report_store import get_report_store
from app.services.session_store import get_session_store

router = APIRouter(prefix="/stream", tags=["stream"])

_HEARTBEAT_SECONDS = 15.0


def _format_sse(event_name: str, payload: dict) -> str:
    return f"event: {event_name}\ndata: {json.dumps(payload)}\n\n"


@router.get("/{session_id}")
async def stream_progress(
    session_id: str,
    current_user: OptionalCurrentUser = None,
):
    queue = get_job_queue()
    job_record = queue.get_job(session_id)
    session_store = get_session_store()
    report_store = get_report_store()
    if job_record is not None:
        ensure_record_owner(job_record.user_id, current_user)
        ensure_record_owner(record_owner_id(session_store, session_id), current_user)
        ensure_record_owner(record_owner_id(report_store, session_id), current_user)
    else:
        session_state = session_store.get(session_id)
        ensure_record_owner(
            record_owner_id(session_store, session_id)
            or ((session_state or {}).get("user_id")),
            current_user,
        )
        ensure_record_owner(record_owner_id(report_store, session_id), current_user)

    event_bus = queue.event_bus

    async def events():
        queue = event_bus.subscribe(session_id)
        try:
            # Late-subscriber support: immediately emit latest known snapshot
            latest = event_bus.get_latest(session_id)
            if latest is not None:
                yield _format_sse(latest["stage"], latest)
                if latest["stage"] in TERMINAL_STAGES:
                    return
            else:
                # Fallback to persisted stores if the job ran outside current EventBus
                state = get_session_store().get(session_id)
                report = get_report_store().get(session_id)
                if state is not None or report is not None:
                    state = state or {}
                    status = state.get("status", "completed" if report is not None else "running")
                    if status == "done":
                        status = "completed"
                    stage = "completed" if report is not None and status in {"completed", "fallback"} else status
                    snapshot = {
                        "job_id": session_id,
                        "session_id": session_id,
                        "status": status,
                        "stage": stage,
                        "progress": 100 if stage in TERMINAL_STAGES else state.get("progress", 0),
                        "message": state.get("message", ""),
                        "error": state.get("error"),
                        "report_ready": report is not None,
                        "report": report.model_dump(mode="json") if report is not None else None,
                        "open_questions": state.get("open_questions", []),
                        "errors": state.get("errors", []),
                    }
                    yield _format_sse(stage, snapshot)
                    if stage in TERMINAL_STAGES:
                        return

            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=_HEARTBEAT_SECONDS)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue

                yield _format_sse(event["stage"], event)
                if event["stage"] in TERMINAL_STAGES:
                    return
        finally:
            event_bus.unsubscribe(session_id, queue)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
