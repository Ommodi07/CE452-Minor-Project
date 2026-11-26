from __future__ import annotations

import httpx
import pytest

from app.services import gemini_api


class _FakeAsyncClient:
    def __init__(self, outcomes):
        self._outcomes = iter(outcomes)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, *args, **kwargs):
        outcome = next(self._outcomes)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _response(status_code: int) -> httpx.Response:
    request = httpx.Request("POST", "https://example.test")
    return httpx.Response(status_code, json={}, request=request)


@pytest.mark.asyncio
async def test_gemini_retries_one_transient_response(monkeypatch):
    sleeps: list[float] = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(delay)

    client = _FakeAsyncClient([_response(429), _response(200)])
    monkeypatch.setattr(gemini_api.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(gemini_api.random, "uniform", lambda start, end: 0.0)
    monkeypatch.setattr(gemini_api.asyncio, "sleep", record_sleep)

    result = await gemini_api.GeminiAPIClient(api_key="test")._post("/test", {})

    assert result == {}
    assert sleeps == [gemini_api._RETRY_DELAY_SECONDS]


@pytest.mark.asyncio
async def test_gemini_retries_one_timeout_then_succeeds(monkeypatch):
    sleeps: list[float] = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(delay)

    timeout = httpx.ReadTimeout("timed out", request=httpx.Request("POST", "https://example.test"))
    client = _FakeAsyncClient([timeout, _response(200)])
    monkeypatch.setattr(gemini_api.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(gemini_api.random, "uniform", lambda start, end: 0.0)
    monkeypatch.setattr(gemini_api.asyncio, "sleep", record_sleep)

    result = await gemini_api.GeminiAPIClient(api_key="test")._post("/test", {})

    assert result == {}
    assert sleeps == [gemini_api._RETRY_DELAY_SECONDS]
