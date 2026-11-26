import httpx
import pytest

from app.tools import web_fetch as web_fetch_module


class _FakeResponse:
    def __init__(self, *, status_code=200, content_type="text/html", text="<html>"):
        self.status_code = status_code
        self.headers = {"content-type": content_type}
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("GET", "https://example.com/")
            response = httpx.Response(self.status_code, request=request)
            raise httpx.HTTPStatusError("request failed", request=request, response=response)


class _FakeAsyncClient:
    def __init__(self, response=None, error=None, **kwargs):
        self.response = response
        self.error = error
        self.options = kwargs
        self.requested_urls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def get(self, url):
        self.requested_urls.append(url)
        if self.error is not None:
            raise self.error
        return self.response


@pytest.mark.asyncio
async def test_web_fetch_extracts_and_truncates_main_text(monkeypatch):
    extracted_text = "A" * 5000
    response = _FakeResponse()
    clients = []

    def fake_client(**kwargs):
        client = _FakeAsyncClient(response=response, **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(web_fetch_module.httpx, "AsyncClient", fake_client)
    monkeypatch.setattr(
        web_fetch_module.trafilatura,
        "extract",
        lambda html, **kwargs: extracted_text,
    )

    result = await web_fetch_module.web_fetch("https://example.com/article")

    assert result == extracted_text[:3500]
    assert clients[0].options["timeout"] == 8.0
    assert clients[0].options["headers"]["User-Agent"]
    assert clients[0].requested_urls == ["https://example.com/article"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "response"),
    [
        ("https://example.com/private", _FakeResponse(status_code=403)),
        (
            "https://example.com/document.pdf",
            _FakeResponse(content_type="application/pdf"),
        ),
        (
            "https://example.com/download?id=123",
            _FakeResponse(content_type="application/pdf"),
        ),
    ],
)
async def test_web_fetch_skips_forbidden_pages_and_pdfs(monkeypatch, url, response):
    monkeypatch.setattr(
        web_fetch_module.httpx,
        "AsyncClient",
        lambda **kwargs: _FakeAsyncClient(response=response, **kwargs),
    )

    def fail_if_extracted(*_args, **_kwargs):
        raise AssertionError("access-denied and PDF content must not be extracted")

    monkeypatch.setattr(web_fetch_module.trafilatura, "extract", fail_if_extracted)

    assert await web_fetch_module.web_fetch(url) == ""


@pytest.mark.asyncio
async def test_web_fetch_returns_empty_text_after_timeout(monkeypatch):
    monkeypatch.setattr(
        web_fetch_module.httpx,
        "AsyncClient",
        lambda **kwargs: _FakeAsyncClient(
            error=httpx.TimeoutException("timed out"),
            **kwargs,
        ),
    )

    assert await web_fetch_module.web_fetch("https://example.com/slow") == ""


@pytest.mark.asyncio
async def test_web_fetch_rejects_non_http_urls_without_request(monkeypatch):
    def fail_if_requested(**_kwargs):
        raise AssertionError("unsupported URL must not be requested")

    monkeypatch.setattr(web_fetch_module.httpx, "AsyncClient", fail_if_requested)

    assert await web_fetch_module.web_fetch("file:///etc/passwd") == ""
