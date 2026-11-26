"""Lifecycle-managed persistent LangGraph checkpointer."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import MemorySaver

from app.core.config import BACKEND_ROOT, settings

_checkpointer: Any | None = None
_checkpointer_context: Any | None = None


def _is_test_environment() -> bool:
    return "PYTEST_CURRENT_TEST" in os.environ or "pytest" in sys.modules


def _resolve_backend(backend: str | None) -> str:
    selected = backend or settings.checkpoint_backend
    if backend is None and selected == "auto" and _is_test_environment():
        return "memory"
    if selected == "auto":
        return "postgres" if settings.database_url else "sqlite"
    return selected


def get_checkpointer():
    """Return the initialized saver; tests may lazily use an in-memory saver."""
    global _checkpointer
    if _checkpointer is not None:
        return _checkpointer
    if _is_test_environment() or settings.checkpoint_backend == "memory":
        _checkpointer = MemorySaver()
        return _checkpointer
    raise RuntimeError("The LangGraph checkpointer must be initialized during app lifespan.")


async def initialize_checkpointer(
    *, backend: str | None = None, db_path: str | Path | None = None
):
    """Open and initialize the configured persistent checkpointer.

    Relative SQLite paths are resolved from the backend directory. Pass an
    explicit ``backend='sqlite'`` to exercise SQLite when running under tests.
    """
    global _checkpointer, _checkpointer_context
    if _checkpointer is not None:
        return _checkpointer

    selected = _resolve_backend(backend)
    if selected == "memory":
        _checkpointer = MemorySaver()
        return _checkpointer

    if selected == "sqlite":
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        configured_path = Path(db_path or settings.checkpoint_db_path)
        if not configured_path.is_absolute():
            configured_path = BACKEND_ROOT / configured_path
        configured_path = configured_path.resolve()
        configured_path.parent.mkdir(parents=True, exist_ok=True)

        context = AsyncSqliteSaver.from_conn_string(str(configured_path))
    elif selected == "postgres":
        if not settings.database_url:
            raise RuntimeError("DATABASE_URL is required for the PostgreSQL checkpointer.")
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

        conn_string = settings.database_url
        conn_string = conn_string.replace("postgresql+psycopg://", "postgresql://", 1)
        conn_string = conn_string.replace("postgresql+psycopg2://", "postgresql://", 1)
        context = AsyncPostgresSaver.from_conn_string(conn_string)
    else:
        raise ValueError(f"Unsupported checkpointer backend: {selected}")

    saver = await context.__aenter__()
    try:
        await saver.setup()
    except BaseException:
        await context.__aexit__(*sys.exc_info())
        raise

    _checkpointer = saver
    _checkpointer_context = context
    _clear_compiled_graph()
    return saver


async def close_checkpointer() -> None:
    """Close the saver connection and clear the graph compiled with it."""
    global _checkpointer, _checkpointer_context
    context = _checkpointer_context
    _checkpointer = None
    _checkpointer_context = None
    if context is not None:
        await context.__aexit__(None, None, None)
    _clear_compiled_graph()


def _clear_compiled_graph() -> None:
    from app.graph.graph import get_compiled_graph

    get_compiled_graph.cache_clear()
