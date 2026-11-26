from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from time import perf_counter

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.requests import Request

from app.api.routes import auth, export, research, sessions, status, stream
from app.core.config import settings
from app.core.logging import configure_logging
from app.graph.checkpointer import close_checkpointer, initialize_checkpointer
from app.services.job_queue import get_job_queue

configure_logging()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    queue = get_job_queue()
    await initialize_checkpointer()
    try:
        await queue.start()
        yield
    finally:
        try:
            await queue.stop()
        finally:
            await close_checkpointer()


app = FastAPI(title=settings.app_name, lifespan=lifespan)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    started_at = perf_counter()
    logger.info("API request started: %s %s", request.method, request.url.path)
    try:
        response = await call_next(request)
    except Exception:
        elapsed_ms = (perf_counter() - started_at) * 1000
        logger.exception(
            "API request failed: %s %s (%.1f ms)",
            request.method,
            request.url.path,
            elapsed_ms,
        )
        raise

    elapsed_ms = (perf_counter() - started_at) * 1000
    logger.info(
        "API request completed: %s %s -> %s (%.1f ms)",
        request.method,
        request.url.path,
        response.status_code,
        elapsed_ms,
    )
    return response

app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.frontend_origin],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(research.router)
app.include_router(export.router)
app.include_router(sessions.router)
app.include_router(status.router)
app.include_router(stream.router)
app.include_router(auth.router)


@app.get("/health")
async def health():
    return {"status": "ok", "app": settings.app_name}
