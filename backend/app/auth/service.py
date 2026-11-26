from __future__ import annotations

from typing import Any

import httpx

from app.auth.schemas import AuthSession, AuthUser
from app.core.config import settings


class AuthProviderError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


class SupabaseAuthService:
    """Small REST adapter around Supabase Auth (GoTrue)."""

    def __init__(self, base_url: str, anon_key: str, client: httpx.AsyncClient | None = None):
        self.base_url = base_url.rstrip("/")
        self.anon_key = anon_key
        self._client = client

    def _headers(self, access_token: str | None = None) -> dict[str, str]:
        headers = {"apikey": self.anon_key, "Content-Type": "application/json"}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        access_token: str | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        client = self._client or httpx.AsyncClient(timeout=15.0)
        owns_client = self._client is None
        try:
            response = await client.request(
                method,
                f"{self.base_url}{path}",
                headers=self._headers(access_token),
                json=body,
                params=params,
            )
        except httpx.HTTPError as exc:
            raise AuthProviderError("Authentication provider is unavailable.") from exc
        finally:
            if owns_client:
                await client.aclose()

        if response.is_success:
            if not response.content:
                return {}
            return response.json()

        try:
            payload = response.json()
            detail = payload.get("msg") or payload.get("message") or payload.get("error_description")
        except ValueError:
            detail = None
        raise AuthProviderError(detail or "Authentication request failed.", response.status_code)

    @staticmethod
    def _user(payload: dict[str, Any] | None) -> AuthUser | None:
        return AuthUser.model_validate(payload) if payload else None

    @classmethod
    def _session(cls, payload: dict[str, Any]) -> AuthSession:
        return AuthSession(
            access_token=payload["access_token"],
            refresh_token=payload["refresh_token"],
            token_type=payload.get("token_type", "bearer"),
            expires_in=payload.get("expires_in"),
            expires_at=payload.get("expires_at"),
            user=cls._user(payload.get("user")),
        )

    async def sign_up(self, email: str, password: str) -> tuple[AuthUser | None, AuthSession | None]:
        payload = await self._request("POST", "/auth/v1/signup", body={"email": email, "password": password})
        user_payload = payload.get("user") or payload
        session = self._session(payload) if payload.get("access_token") else None
        return self._user(user_payload), session

    async def sign_in(self, email: str, password: str) -> AuthSession:
        payload = await self._request(
            "POST", "/auth/v1/token", params={"grant_type": "password"},
            body={"email": email, "password": password},
        )
        return self._session(payload)

    async def refresh(self, refresh_token: str) -> AuthSession:
        payload = await self._request(
            "POST", "/auth/v1/token", params={"grant_type": "refresh_token"},
            body={"refresh_token": refresh_token},
        )
        return self._session(payload)

    async def get_user(self, access_token: str) -> AuthUser:
        payload = await self._request("GET", "/auth/v1/user", access_token=access_token)
        return AuthUser.model_validate(payload)

    async def logout(self, access_token: str) -> None:
        await self._request("POST", "/auth/v1/logout", access_token=access_token)

    async def send_password_reset(self, email: str) -> None:
        body: dict[str, str] = {"email": email}
        if settings.auth_redirect_url:
            body["redirect_to"] = settings.auth_redirect_url
        await self._request("POST", "/auth/v1/recover", body=body)

    async def resend_verification(self, email: str) -> None:
        await self._request("POST", "/auth/v1/resend", body={"type": "signup", "email": email})

    async def update_password(self, access_token: str, password: str) -> AuthUser:
        payload = await self._request(
            "PUT", "/auth/v1/user", body={"password": password}, access_token=access_token
        )
        return AuthUser.model_validate(payload)


def get_auth_service() -> SupabaseAuthService:
    if not settings.supabase_url or not settings.supabase_anon_key:
        raise AuthProviderError("Supabase Auth is not configured.", 503)
    return SupabaseAuthService(settings.supabase_url, settings.supabase_anon_key)