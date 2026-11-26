from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from dataclasses import dataclass

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_GROQ_BASE_URL = "https://api.groq.com/openai/v1"
_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
_MAX_ATTEMPTS = 2
_RETRY_DELAY_SECONDS = 2.0
_REQUEST_TIMEOUT_SECONDS = 30.0
_REQUEST_SEMAPHORE = asyncio.Semaphore(2)


# ---------------------------------------------------------------------------
# Structured provider error — preserves HTTP status & Retry-After
# ---------------------------------------------------------------------------

class ProviderError(Exception):
    """Raised when a provider returns a retryable or terminal HTTP error.

    Attributes:
        status_code: The HTTP status code from the upstream provider.
        retry_after: Seconds to wait before retrying (from ``Retry-After``
                     header), or *None* if the header was absent.
        provider: ``"gemini"`` or ``"groq"``.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        retry_after: float | None = None,
        provider: str,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.provider = provider

    @property
    def is_rate_limit(self) -> bool:
        return self.status_code == 429

    @property
    def is_server_error(self) -> bool:
        return 500 <= self.status_code < 600


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Extract ``Retry-After`` as seconds (int or HTTP-date → delta)."""
    value = response.headers.get("retry-after")
    if value is None:
        return None
    try:
        return float(value)
    except (ValueError, TypeError):
        return None


async def _sleep_before_retry() -> None:
    await asyncio.sleep(_RETRY_DELAY_SECONDS + random.uniform(0.0, 1.0))


def _extract_text(payload: dict) -> str:
    candidates = payload.get("candidates") or []
    chunks: list[str] = []
    for candidate in candidates:
        content = candidate.get("content") or {}
        for part in content.get("parts") or []:
            text = part.get("text")
            if text:
                chunks.append(text)
    return " ".join(piece.strip() for piece in chunks if piece).strip()


def _coerce_json(text: str) -> dict:
    candidate = text.strip()
    if candidate.startswith("```"):
        candidate = re.sub(r"^```(?:json)?\s*", "", candidate)
        candidate = re.sub(r"\s*```$", "", candidate)
    try:
        parsed = json.loads(candidate)
        if isinstance(parsed, dict):
            return parsed
        raise ValueError("Gemini JSON response was not an object")
    except json.JSONDecodeError:
        match = re.search(r"(\{.*\})", candidate, re.S)
        if match:
            parsed = json.loads(match.group(1))
            if isinstance(parsed, dict):
                return parsed
    raise ValueError(f"Gemini response did not contain valid JSON: {text[:500]!r}")


@dataclass(slots=True)
class GeminiAPIClient:
    model: str | None = None
    api_key: str | None = None

    def __post_init__(self) -> None:
        self.model = self.model or settings.default_model
        self.api_key = self.api_key or settings.gemini_api_key

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    async def _post(self, path: str, payload: dict) -> dict:
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY is not configured.")

        url = f"{_GEMINI_BASE_URL}{path}"
        async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT_SECONDS) as client:
            async with _REQUEST_SEMAPHORE:
                for attempt in range(_MAX_ATTEMPTS):
                    try:
                        response = await client.post(
                            url,
                            headers={"x-goog-api-key": self.api_key},
                            json=payload,
                        )
                    except httpx.TimeoutException:
                        if attempt >= _MAX_ATTEMPTS - 1:
                            raise
                        logger.warning(
                            "Gemini request timed out; retrying once before provider fallback"
                        )
                        await _sleep_before_retry()
                        continue

                    if response.status_code not in _RETRYABLE_STATUS_CODES:
                        response.raise_for_status()
                        return response.json()
                    if attempt < _MAX_ATTEMPTS - 1:
                        logger.warning(
                            "Gemini returned transient status %s; retrying once before provider fallback",
                            response.status_code,
                        )
                        await _sleep_before_retry()

                # All retries exhausted — raise structured ProviderError
                raise ProviderError(
                    f"Gemini returned {response.status_code} after {_MAX_ATTEMPTS} attempts",
                    status_code=response.status_code,
                    retry_after=_parse_retry_after(response),
                    provider="gemini",
                )

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
    ) -> dict:
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "maxOutputTokens": max_output_tokens,
                "temperature": 0.2,
                "responseMimeType": "application/json",
            },
        }
        response = await self._post(f"/models/{self.model}:generateContent", payload)
        text = _extract_text(response)
        if not text:
            raise RuntimeError("Gemini response contained no text content.")
        return _coerce_json(text)

    async def generate_text(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
    ) -> str:
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"maxOutputTokens": max_output_tokens, "temperature": 0.4},
        }
        response = await self._post(f"/models/{self.model}:generateContent", payload)
        text = _extract_text(response)
        if not text:
            raise RuntimeError("Gemini response contained no text content.")
        return text

    async def embed_text(self, text: str, *, model: str | None = None) -> list[float]:
        embedding_model = model or settings.embedding_model
        payload = {
            "content": {"parts": [{"text": text}]},
            "outputDimensionality": settings.embedding_dimension,
        }
        response = await self._post(f"/models/{embedding_model}:embedContent", payload)

        embedding = response.get("embedding") or {}
        values = embedding.get("values") or embedding.get("value")
        if not values:
            raise RuntimeError("Gemini embedding response did not contain values.")
        return [float(value) for value in values]


@dataclass(slots=True)
class GroqAPIClient:
    """OpenAI-compatible Groq client used when Gemini is unavailable."""

    model: str | None = None
    api_key: str | None = None

    def __post_init__(self) -> None:
        self.model = self.model or settings.groq_model
        self.api_key = self.api_key or settings.groq_api_key

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key)

    async def generate(self, *, system_prompt: str, user_prompt: str, max_output_tokens: int, json_mode: bool = False) -> str:
        if not self.api_key:
            raise RuntimeError("GROQ_API_KEY is not configured.")

        json_instruction = (
            "\n\nReturn only a valid JSON object. The response must contain the word JSON "
            "in this instruction and must not include Markdown fences."
        ) if json_mode else ""
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt + json_instruction},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.2,
            "max_tokens": max_output_tokens,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT_SECONDS) as client:
            response = await client.post(
                f"{_GROQ_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=payload,
            )
            if response.is_error:
                raise ProviderError(
                    f"Groq returned {response.status_code}: {response.text[:1000]}",
                    status_code=response.status_code,
                    retry_after=_parse_retry_after(response),
                    provider="groq",
                )
            result = response.json()

        choices = result.get("choices") or []
        content = ((choices[0].get("message") or {}).get("content") if choices else "")
        if not content:
            raise RuntimeError("Groq response contained no text content.")
        return content
