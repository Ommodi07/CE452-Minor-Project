"""Web search backed by DuckDuckGo results.

This keeps the researcher node functional without a vendor-specific hosted
search tool. The caller still receives the same url/title/snippet/page_age
shape used elsewhere in the pipeline.
"""
from __future__ import annotations

import asyncio
import logging
import random
import threading
import time

from ddgs import DDGS

logger = logging.getLogger(__name__)
_SEARCH_LOCK = threading.Lock()
_SEARCH_JITTER_RANGE_SECONDS = (1.2, 2.2)
_SEARCH_RETRY_DELAY_SECONDS = 2.5


async def web_search(
    query: str, max_uses: int = 4, *, max_results: int | None = None
) -> list[dict]:
    """Return readable search results as url/title/snippet/page_age dicts."""

    result_limit = max_results if max_results is not None else max_uses

    def _search() -> list[dict]:
        results: dict[str, dict] = {}
        with _SEARCH_LOCK:
            time.sleep(random.uniform(*_SEARCH_JITTER_RANGE_SECONDS))
            try:
                with DDGS() as ddgs:
                    raw_results = ddgs.text(
                        query,
                        max_results=result_limit,
                        safesearch="moderate",
                    )
                    items = list(raw_results)
            except Exception as exc:
                logger.warning(
                    "DuckDuckGo search failed for query=%r; retrying with lite backend: %s",
                    query,
                    exc,
                )
                time.sleep(_SEARCH_RETRY_DELAY_SECONDS)
                time.sleep(random.uniform(*_SEARCH_JITTER_RANGE_SECONDS))
                with DDGS() as ddgs:
                    items = list(
                        ddgs.text(
                            query,
                            max_results=result_limit,
                            safesearch="moderate",
                            backend="lite",
                        )
                    )

        for item in items:
            url = str(
                item.get("href") or item.get("url") or item.get("link") or ""
            ).strip()
            snippet = str(
                item.get("body")
                or item.get("snippet")
                or item.get("content")
                or ""
            ).strip()
            title = str(item.get("title") or "Untitled Source").strip()
            if not url or not snippet:
                continue

            entry = results.get(url)
            if entry is None:
                entry = {
                    "url": url,
                    "title": title,
                    "snippet": snippet,
                    "page_age": item.get("date"),
                }
                results[url] = entry
            else:
                if title != "Untitled Source" and entry["title"] == "Untitled Source":
                    entry["title"] = title
                if snippet not in entry["snippet"]:
                    entry["snippet"] = f"{entry['snippet']} {snippet}".strip()
                if item.get("date") and not entry.get("page_age"):
                    entry["page_age"] = item["date"]

        return list(results.values())

    try:
        return await asyncio.to_thread(_search)
    except Exception as exc:  # noqa: BLE001
        logger.warning("web_search failed for query=%r: %s", query, exc)
        raise