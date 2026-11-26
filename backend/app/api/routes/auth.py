from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials

from app.auth.deps import bearer_scheme, get_current_user
from app.auth.schemas import AuthResponse, EmailRequest, RefreshRequest, ResetPasswordRequest, SignInRequest, SignUpRequest
from app.auth.service import AuthProviderError, get_auth_service

router = APIRouter(prefix="/auth", tags=["auth"])


def _provider_error(exc: AuthProviderError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=str(exc))


@router.post("/signup", response_model=AuthResponse)
async def signup(request: SignUpRequest) -> AuthResponse:
    try:
        user, session = await get_auth_service().sign_up(request.email, request.password)
    except AuthProviderError as exc:
        raise _provider_error(exc) from exc
    message = "Account created. Check your email to verify it." if not session else "Account created."
    return AuthResponse(message=message, user=user, session=session)


@router.post("/signin", response_model=AuthResponse)
async def signin(request: SignInRequest) -> AuthResponse:
    try:
        session = await get_auth_service().sign_in(request.email, request.password)
    except AuthProviderError as exc:
        raise _provider_error(exc) from exc
    return AuthResponse(message="Signed in.", session=session, user=session.user)


@router.post("/refresh", response_model=AuthResponse)
async def refresh(request: RefreshRequest) -> AuthResponse:
    try:
        session = await get_auth_service().refresh(request.refresh_token)
    except AuthProviderError as exc:
        raise _provider_error(exc) from exc
    return AuthResponse(message="Session refreshed.", session=session, user=session.user)


@router.post("/logout", response_model=AuthResponse)
async def logout(credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme)) -> AuthResponse:
    if not credentials:
        raise HTTPException(status_code=401, detail="A bearer access token is required.")
    try:
        await get_auth_service().logout(credentials.credentials)
    except AuthProviderError as exc:
        raise _provider_error(exc) from exc
    return AuthResponse(message="Signed out.")


@router.post("/forgot-password", response_model=AuthResponse)
async def forgot_password(request: EmailRequest) -> AuthResponse:
    try:
        await get_auth_service().send_password_reset(request.email)
    except AuthProviderError as exc:
        raise _provider_error(exc) from exc
    return AuthResponse(message="If an account exists, a password reset email has been sent.")


@router.post("/resend-verification", response_model=AuthResponse)
async def resend_verification(request: EmailRequest) -> AuthResponse:
    try:
        await get_auth_service().resend_verification(request.email)
    except AuthProviderError as exc:
        raise _provider_error(exc) from exc
    return AuthResponse(message="If the account needs verification, a verification email has been sent.")


@router.post("/reset-password", response_model=AuthResponse)
async def reset_password(
    request: ResetPasswordRequest,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> AuthResponse:
    if not credentials:
        raise HTTPException(status_code=401, detail="Use the access token from the recovery link.")
    try:
        user = await get_auth_service().update_password(credentials.credentials, request.password)
    except AuthProviderError as exc:
        raise _provider_error(exc) from exc
    return AuthResponse(message="Password updated.", user=user)


@router.get("/verify-email", response_model=AuthResponse)
async def verify_email(user=Depends(get_current_user)) -> AuthResponse:
    if not user.email_confirmed_at:
        raise HTTPException(status_code=403, detail="Email address is not verified yet.")
    return AuthResponse(message="Email address verified.", user=user)


@router.get("/me", response_model=AuthResponse)
async def me(user=Depends(get_current_user)) -> AuthResponse:
    return AuthResponse(message="Authenticated.", user=user)