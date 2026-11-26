from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.auth.schemas import AuthSession, AuthUser
from app.auth.service import AuthProviderError
from app.auth import deps as auth_deps
from app.api.routes import auth as auth_routes
from app.main import app

client = TestClient(app)

USER = AuthUser(
    id="user-1",
    email="user@example.com",
    email_confirmed_at=datetime.now(timezone.utc),
)
SESSION = AuthSession(
    access_token="access-token",
    refresh_token="refresh-token",
    user=USER,
)


class FakeAuthService:
    async def sign_up(self, email: str, password: str):
        return USER, None

    async def sign_in(self, email: str, password: str):
        return SESSION

    async def refresh(self, refresh_token: str):
        return SESSION

    async def logout(self, access_token: str):
        return None

    async def send_password_reset(self, email: str):
        return None

    async def resend_verification(self, email: str):
        return None

    async def update_password(self, access_token: str, password: str):
        return USER

    async def get_user(self, access_token: str):
        return USER


def test_auth_endpoints_use_provider_adapter(monkeypatch):
    monkeypatch.setattr(auth_routes, "get_auth_service", lambda: FakeAuthService())
    monkeypatch.setattr(auth_deps, "get_auth_service", lambda: FakeAuthService())

    signup = client.post("/auth/signup", json={"email": "user@example.com", "password": "password123"})
    signin = client.post("/auth/signin", json={"email": "user@example.com", "password": "password123"})
    me = client.get("/auth/me", headers={"Authorization": "Bearer access-token"})
    reset = client.post(
        "/auth/reset-password",
        json={"password": "new-password"},
        headers={"Authorization": "Bearer access-token"},
    )

    assert signup.status_code == 200
    assert "verify" in signup.json()["message"]
    assert signin.json()["session"]["access_token"] == "access-token"
    assert me.json()["user"]["id"] == "user-1"
    assert reset.status_code == 200


def test_protected_auth_endpoint_requires_bearer_token():
    response = client.get("/auth/me")

    assert response.status_code == 401


def test_unconfigured_provider_returns_503(monkeypatch):
    def unavailable():
        raise AuthProviderError("Supabase Auth is not configured.", 503)

    monkeypatch.setattr(auth_routes, "get_auth_service", unavailable)
    response = client.post(
        "/auth/signin", json={"email": "user@example.com", "password": "password123"}
    )

    assert response.status_code == 503