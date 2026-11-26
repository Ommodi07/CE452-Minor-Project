"""In-process async background job queue and SSE event bus for research runs."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine

from fastapi.encoders import jsonable_encoder
from sqlalchemy.exc import SQLAlchemyError

from app.models.schemas import Report
from app.services.report_store import get_report_store
from app.services.session_store import get_session_store

logger = logging.getLogger(__name__)

TERMINAL_STAGES = frozenset({"completed", "failed"})


@dataclass
class JobRecord:
    job_id: str
    session_id: str
    query: str
    user_id: str | None = None
    status: str = "queued"  # queued | running | completed | failed
    stage: str = "queued"   # queued | planning | researching | critiquing | writing | completed | failed
    progress: int = 0
    message: str = "Queued for research"
    error: str | None = None
    report_ready: bool = False
    report: Report | None = None
    open_questions: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class EventBus:
    """Per-job_id async pub/sub bus backed by asyncio.Queue subscribers."""

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
        self._latest: dict[str, dict[str, Any]] = {}
        self._research_counts: dict[str, dict[str, int]] = {}

    def subscribe(self, job_id: str) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers.setdefault(job_id, set()).add(queue)
        return queue

    def unsubscribe(self, job_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        subs = self._subscribers.get(job_id)
        if subs is not None:
            subs.discard(queue)
            if not subs:
                self._subscribers.pop(job_id, None)

    def get_latest(self, job_id: str) -> dict[str, Any] | None:
        return self._latest.get(job_id)

    def set_research_total(self, job_id: str, total: int) -> None:
        self._research_counts[job_id] = {"completed": 0, "total": max(total, 1)}

    def increment_research_completed(self, job_id: str) -> tuple[int, int]:
        counts = self._research_counts.setdefault(job_id, {"completed": 0, "total": 1})
        counts["completed"] += 1
        return counts["completed"], max(counts["total"], counts["completed"])

    def publish(
        self,
        job_id: str,
        *,
        stage: str,
        status: str | None = None,
        progress: int = 0,
        message: str = "",
        error: str | None = None,
        report_ready: bool = False,
        report: Report | None = None,
        open_questions: list[str] | None = None,
        errors: list[str] | None = None,
    ) -> dict[str, Any]:
        resolved_status = status or ("completed" if stage == "completed" else "failed" if stage == "failed" else "running")
        payload: dict[str, Any] = {
            "job_id": job_id,
            "session_id": job_id,
            "status": resolved_status,
            "stage": stage,
            "progress": progress,
            "message": message,
            "error": error,
            "report_ready": report_ready,
            "report": report.model_dump(mode="json") if report is not None else None,
            "open_questions": open_questions or [],
            "errors": errors or [],
        }
        self._latest[job_id] = payload
        for queue in list(self._subscribers.get(job_id, ())):
            queue.put_nowait(payload)
        return payload

    def clear_job(self, job_id: str) -> None:
        self._latest.pop(job_id, None)
        self._research_counts.pop(job_id, None)
        self._subscribers.pop(job_id, None)


class ResearchJobQueue:
    """In-process asyncio worker pool with bounded concurrency for research jobs."""

    def __init__(self, max_concurrency: int = 2) -> None:
        self._max_concurrency = max(1, max_concurrency)
        self._semaphore = asyncio.Semaphore(self._max_concurrency)
        self._queue: asyncio.Queue[tuple[str, Any, dict[str, Any]]] = asyncio.Queue()
        self._jobs: dict[str, JobRecord] = {}
        self._done_events: dict[str, asyncio.Event] = {}
        self._worker_task: asyncio.Task[None] | None = None
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._event_bus = EventBus()

    @property
    def event_bus(self) -> EventBus:
        return self._event_bus

    def get_job(self, job_id: str) -> JobRecord | None:
        return self._jobs.get(job_id)

    async def start(self) -> None:
        if self._worker_task is not None and not self._worker_task.done():
            return
        self._semaphore = asyncio.Semaphore(self._max_concurrency)
        self._worker_task = asyncio.create_task(self._dispatch_loop(), name="research-job-dispatcher")
        logger.info("ResearchJobQueue started (max_concurrency=%d)", self._max_concurrency)

    async def stop(self) -> None:
        if self._worker_task is not None:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
            self._worker_task = None

        for task in list(self._active_tasks):
            task.cancel()
        if self._active_tasks:
            await asyncio.gather(*self._active_tasks, return_exceptions=True)
            self._active_tasks.clear()
        logger.info("ResearchJobQueue stopped")

    def enqueue(
        self,
        job_id: str,
        graph: Any,
        start_state: dict[str, Any],
        *,
        user_id: str | None = None,
    ) -> JobRecord:
        query = start_state.get("original_query", "")
        record = JobRecord(
            job_id=job_id,
            session_id=job_id,
            query=query,
            user_id=user_id,
            status="queued",
            stage="queued",
            progress=0,
            message="Queued for research",
        )
        self._jobs[job_id] = record
        self._done_events[job_id] = asyncio.Event()
        self._event_bus.publish(
            job_id,
            stage="queued",
            status="queued",
            progress=0,
            message="Queued for research",
        )
        self._persist_session_snapshot(record)

        # Lazily start dispatcher if enqueue() is called outside FastAPI lifespan (e.g. unit tests)
        if self._worker_task is None or self._worker_task.done():
            self._semaphore = asyncio.Semaphore(self._max_concurrency)
            self._worker_task = asyncio.create_task(self._dispatch_loop(), name="research-job-dispatcher")

        self._queue.put_nowait((job_id, graph, start_state))
        return record

    async def wait_for_job(self, job_id: str, timeout: float | None = None) -> JobRecord | None:
        event = self._done_events.get(job_id)
        if event is None:
            return self._jobs.get(job_id)
        if timeout is not None:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        else:
            await event.wait()
        return self._jobs.get(job_id)

    async def _dispatch_loop(self) -> None:
        try:
            while True:
                job_id, graph, start_state = await self._queue.get()
                await self._semaphore.acquire()
                task = asyncio.create_task(
                    self._run_job_wrapper(job_id, graph, start_state),
                    name=f"research-job-{job_id}",
                )
                self._active_tasks.add(task)
                task.add_done_callback(self._active_tasks.discard)
                self._queue.task_done()
        except asyncio.CancelledError:
            raise

    async def _run_job_wrapper(self, job_id: str, graph: Any, start_state: dict[str, Any]) -> None:
        try:
            await self._execute_job(job_id, graph, start_state)
        finally:
            self._semaphore.release()
            done_event = self._done_events.get(job_id)
            if done_event is not None:
                done_event.set()

    def _persist_session_snapshot(self, record: JobRecord, state: dict[str, Any] | None = None) -> None:
        snapshot = state if state is not None else {
            "session_id": record.session_id,
            "job_id": record.job_id,
            "original_query": record.query,
            "status": record.status,
            "stage": record.stage,
            "progress": record.progress,
            "message": record.message,
            "error": record.error,
            "open_questions": record.open_questions,
            "errors": record.errors,
        }
        try:
            store = get_session_store()
            if record.user_id is None:
                store.save(record.session_id, jsonable_encoder(snapshot))
            else:
                store.save(
                    record.session_id,
                    jsonable_encoder(snapshot),
                    user_id=record.user_id,
                )
        except SQLAlchemyError:
            logger.exception("Could not persist session snapshot for job_id=%s", record.job_id)

    async def _persist_completed(
        self,
        job_id: str,
        report: Report,
        state: dict[str, Any],
        user_id: str | None = None,
    ) -> list[str]:
        def _save() -> None:
            report_store = get_report_store()
            session_store = get_session_store()
            if user_id is None:
                report_store.save(job_id, report)
                session_store.save(job_id, jsonable_encoder(state))
            else:
                report_store.save(job_id, report, user_id=user_id)
                session_store.save(
                    job_id,
                    jsonable_encoder(state),
                    user_id=user_id,
                )

        try:
            await asyncio.to_thread(_save)
        except SQLAlchemyError:
            logger.exception("Could not persist completed research for job_id=%s", job_id)
            return [
                "research: persistence did not complete; the report is included in this response, "
                "but later retrieval may be unavailable"
            ]
        return []

    async def _execute_job(self, job_id: str, graph: Any, start_state: dict[str, Any]) -> None:
        record = self._jobs[job_id]
        record.status = "running"
        record.stage = "planning"
        record.progress = 5
        record.message = "Starting research pipeline..."
        self._persist_session_snapshot(record)

        try:
            final_state = await graph.ainvoke(
                start_state,
                config={"configurable": {"thread_id": job_id}},
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Background research job failed for job_id=%s", job_id)
            record.status = "failed"
            record.stage = "failed"
            record.progress = 100
            record.error = str(exc)
            record.message = f"Research failed: {exc}"
            record.errors = [*record.errors, f"research: pipeline failed ({exc})"]
            self._persist_session_snapshot(record)
            self._event_bus.publish(
                job_id,
                stage="failed",
                status="failed",
                progress=100,
                message=record.message,
                error=record.error,
                report_ready=False,
                errors=record.errors,
            )
            return

        report = final_state.get("report")
        if report is None:
            error_msg = "Research graph completed without producing a report."
            logger.error("Graph returned no report for job_id=%s", job_id)
            record.status = "failed"
            record.stage = "failed"
            record.progress = 100
            record.error = error_msg
            record.message = error_msg
            record.errors = [*final_state.get("errors", []), error_msg]
            self._persist_session_snapshot(record, final_state)
            self._event_bus.publish(
                job_id,
                stage="failed",
                status="failed",
                progress=100,
                message=error_msg,
                error=error_msg,
                report_ready=False,
                errors=record.errors,
            )
            return

        persistence_errors = await self._persist_completed(
            job_id, report, final_state, user_id=record.user_id
        )
        all_errors = [*final_state.get("errors", []), *persistence_errors]
        open_questions = final_state.get("open_questions", [])

        record.status = "completed"
        record.stage = "completed"
        record.progress = 100
        record.message = "Research completed"
        record.report_ready = True
        record.report = report
        record.open_questions = open_questions
        record.errors = all_errors

        self._event_bus.publish(
            job_id,
            stage="completed",
            status="completed",
            progress=100,
            message=record.message,
            report_ready=True,
            report=report,
            open_questions=open_questions,
            errors=all_errors,
        )


_job_queue: ResearchJobQueue | None = None


def get_job_queue() -> ResearchJobQueue:
    global _job_queue
    if _job_queue is None:
        _job_queue = ResearchJobQueue(max_concurrency=2)
    return _job_queue


def emit_progress(
    session_id: str | None,
    *,
    stage: str,
    progress: int,
    message: str,
) -> None:
    """Helper for graph nodes to publish progress events if session_id is present."""
    if not session_id:
        return
    queue = get_job_queue()
    record = queue.get_job(session_id)
    if record is not None and record.status not in TERMINAL_STAGES:
        record.status = "running"
        record.stage = stage
        record.progress = progress
        record.message = message
    queue.event_bus.publish(
        session_id,
        stage=stage,
        status="running",
        progress=progress,
        message=message,
    )
