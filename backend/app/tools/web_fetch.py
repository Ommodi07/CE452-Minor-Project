"""Fetch web pages and extract bounded main text for research."""
from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import urlsplit

import httpx
import trafilatura

logger = logging.getLogger(__name__)

_FETCH_TIMEOUT_SECONDS = 8.0
_MAX_TEXT_CHARS = 3500
_USER_AGENT = "Mozilla/5.0 (compatible; AIResearchAnalyst/1.0)"


def _is_pdf(url: str, content_type: str) -> bool:
    return (
        "application/pdf" in content_type.lower()
        or urlsplit(url).path.lower().endswith(".pdf")
    )


async def web_fetch(url: str) -> str:
    """Return up to 3,500 characters of extracted page text, or an empty string.

    HTTP failures, access-denied/paywall statuses, PDF files, and pages without
    extractable text are treated as fetch misses so callers can use search snippets.
    """
    try:
        parsed_url = urlsplit(url)
        hostname = parsed_url.hostname
    except ValueError as exc:
        logger.warning("web_fetch skipped malformed URL %r: %s", url, exc)
        return ""
    if parsed_url.scheme not in {"http", "https"} or not hostname:
        logger.warning("web_fetch skipped unsupported URL: %r", url)
        return ""
    if parsed_url.path.lower().endswith(".pdf"):
        logger.info("web_fetch skipped PDF URL: %s", url)
        return ""

    try:
        async with httpx.AsyncClient(
            timeout=_FETCH_TIMEOUT_SECONDS,
            follow_redirects=True,
            headers={"User-Agent": _USER_AGENT},
        ) as client:
            response = await client.get(url)
            if response.status_code in {401, 402, 403}:
                logger.info("web_fetch access denied for url=%s status=%d", url, response.status_code)
                return ""
            response.raise_for_status()
    except httpx.TimeoutException as exc:
        logger.warning("web_fetch timed out for url=%s: %s", url, exc)
        return ""
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        logger.warning("web_fetch request failed for url=%s: %s", url, exc)
        return ""

    content_type = response.headers.get("content-type", "")
    if _is_pdf(url, content_type):
        logger.info("web_fetch skipped PDF URL: %s", url)
        return ""

    try:
        extracted = await asyncio.to_thread(
            trafilatura.extract,
            response.text,
            url=url,
            include_comments=False,
            include_tables=False,
            favor_precision=True,
        )
    except (TypeError, ValueError) as exc:
        logger.warning("web_fetch extraction failed for url=%s: %s", url, exc)
        return ""
    if not extracted:
        return ""
    return re.sub(r"\s+", " ", extracted).strip()[:_MAX_TEXT_CHARS]
