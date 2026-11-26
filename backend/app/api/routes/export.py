"""
/research/{job_id}/export route.

Looks up the Report saved by POST /research (see research.py) and returns
it as a downloadable .docx. 404s if the job_id is unknown or the run hasn't
produced a report yet (e.g. it's still in progress, or failed before
reaching the writer).
"""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from app.auth.deps import OptionalCurrentUser, ensure_record_owner, record_owner_id
from app.services.docx_export import render_report_to_docx
from app.services.report_store import get_report_store

logger = logging.getLogger(__name__)
router = APIRouter(tags=["export"])

_DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

@router.get("/research/{session_id}/export")
@router.get("/export/{session_id}")
async def export_report(
    session_id: str,
    current_user: OptionalCurrentUser = None,
) -> Response:
    report_store = get_report_store()
    report = report_store.get(session_id)
    if report is None:
        raise HTTPException(
            status_code=404,
            detail=f"No report found for session_id={session_id!r}. Has the research run completed?",
        )
    ensure_record_owner(record_owner_id(report_store, session_id), current_user)

    try:
        # render_report_to_docx is synchronous/CPU-bound (python-docx has no
        # async API) — run it off the event loop so one export request
        # doesn't stall other concurrent requests this worker is handling.
        docx_bytes = await asyncio.to_thread(render_report_to_docx, report)
    except Exception as exc:  # noqa: BLE001
        logger.exception("DOCX export failed for session_id=%s", session_id)
        raise HTTPException(status_code=500, detail=f"DOCX export failed: {exc}") from exc

    filename = f"research-report-{session_id}.docx"
    return Response(
        content=docx_bytes,
        media_type=_DOCX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
