from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.auth.schemas import AuthUser
from app.auth.service import AuthProviderError, get_auth_service

bearer_scheme = HTTPBearer(auto_error=False)


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> AuthUser:
    if not credentials:
        raise HTTPException(status_code=401, detail="A bearer access token is required.")
    try:
        return await get_auth_service().get_user(credentials.credentials)
    except AuthProviderError as exc:
        status = 401 if exc.status_code in {400, 401, 403} else exc.status_code
        raise HTTPException(status_code=status, detail=str(exc)) from exc


async def get_optional_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> AuthUser | None:
    if not credentials:
        return None
    try:
        return await get_auth_service().get_user(credentials.credentials)
    except AuthProviderError as exc:
        status = 401 if exc.status_code in {400, 401, 403} else exc.status_code
        raise HTTPException(status_code=status, detail=str(exc)) from exc


def ensure_record_owner(owner_id: str | None, current_user: AuthUser | None) -> None:
    """Hide a private record when the request user is absent or not its owner."""
    if owner_id is not None and (
        current_user is None or current_user.id != owner_id
    ):
        raise HTTPException(status_code=404, detail="Resource not found.")


def record_owner_id(store, record_id: str) -> str | None:
    get_owner_id = getattr(store, "get_owner_id", None)
    return get_owner_id(record_id) if get_owner_id is not None else None


OptionalCurrentUser = Annotated[AuthUser | None, Depends(get_optional_current_user)]