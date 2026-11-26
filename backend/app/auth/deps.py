from __future__ import annotations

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