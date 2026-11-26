from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, EmailStr, Field


class SignUpRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=72)


class SignInRequest(SignUpRequest):
    pass


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=1)


class EmailRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    password: str = Field(min_length=8, max_length=72)


class AuthUser(BaseModel):
    id: str
    email: EmailStr | None = None
    email_confirmed_at: datetime | None = None
    created_at: datetime | None = None


class AuthSession(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int | None = None
    expires_at: int | None = None
    user: AuthUser | None = None


class AuthResponse(BaseModel):
    message: str
    session: AuthSession | None = None
    user: AuthUser | None = None