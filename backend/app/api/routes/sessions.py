"""Session management routes backed by the configured session store."""
from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.auth.deps import OptionalCurrentUser, ensure_record_owner, record_owner_id
from app.services.session_store import get_session_store

router = APIRouter(prefix="/sessions", tags=["sessions"])


class SessionCreateResponse(BaseModel):
    session_id: str


class SessionResponse(BaseModel):
    session_id: str
    state: dict


@router.post("", response_model=SessionCreateResponse)
async def create_session(
    current_user: OptionalCurrentUser = None,
) -> SessionCreateResponse:
    session_id = uuid.uuid4().hex
    store = get_session_store()
    state = {"session_id": session_id, "status": "created"}
    if current_user is None:
        store.save(session_id, state)
    else:
        store.save(session_id, state, user_id=current_user.id)
    return SessionCreateResponse(session_id=session_id)


@router.get("/{session_id}")
async def get_session(
    session_id: str,
    current_user: OptionalCurrentUser = None,
) -> SessionResponse:
    store = get_session_store()
    state = store.get(session_id)
    if state is None:
        raise HTTPException(status_code=404, detail="Session not found.")
    ensure_record_owner(
        record_owner_id(store, session_id) or state.get("user_id"),
        current_user,
    )
    return SessionResponse(
        session_id=session_id,
        state={key: value for key, value in state.items() if key != "user_id"},
    )
