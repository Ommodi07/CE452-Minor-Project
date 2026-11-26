"""Gemini-backed model wrapper used by the planner, researcher, critic, and writer nodes."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.config import settings
from app.models.schemas import Claim, ResearchAngle, ResearchMethod, SourceDoc, SubQuestion, VerifiedClaim
from app.services.gemini_api import GeminiAPIClient, GroqAPIClient, ProviderError, _coerce_json

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Pydantic payload schemas (unchanged)
# ---------------------------------------------------------------------------

class _SubQuestionPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    question_text: str = Field(min_length=1)
    rationale: str = ""
    angle: ResearchAngle
    research_method: ResearchMethod
    priority: int = 2


class _ClaimPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source_url: str = Field(min_length=1)
    claim_text: str = Field(min_length=1)
    confidence: float = 0.5
    supporting_excerpt: str = ""


class _EvidencePayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    claim_text: str = Field(min_length=1)
    primary_source_url: str = Field(min_length=1)
    supporting_quote: str = ""
    supporting_source_urls: list[str] = Field(default_factory=list)
    contradicting_source_urls: list[str] = Field(default_factory=list)
    critic_notes: str = ""


# ---------------------------------------------------------------------------
# Task categories — used by ProviderGateway for routing decisions
# ---------------------------------------------------------------------------

class _TaskCategory:
    """Lightweight labels so the gateway can route by task type."""
    EXTRACTION = "extraction"       # high-volume extraction (claims, etc.)
    QUALITY = "quality"             # planning, critic, final synthesis


# ---------------------------------------------------------------------------
# Token-bucket rate limiter (async)
# ---------------------------------------------------------------------------

class _TokenBucket:
    """Async token-bucket rate limiter with *rpm* requests per 60-second window."""

    def __init__(self, rpm: int) -> None:
        self._rpm = max(rpm, 1)
        self._tokens = float(self._rpm)
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                elapsed = now - self._last_refill
                self._tokens = min(self._rpm, self._tokens + elapsed * (self._rpm / 60.0))
                self._last_refill = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
            # Not enough tokens — sleep briefly then retry
            await asyncio.sleep(0.5 + random.uniform(0, 0.3))


# ---------------------------------------------------------------------------
# Circuit breaker
# ---------------------------------------------------------------------------

class _CircuitBreaker:
    """Per-provider circuit breaker: opens after *threshold* consecutive
    failures, stays open for *cooldown* seconds, then half-opens (allows
    one probe)."""

    def __init__(self, threshold: int, cooldown: float) -> None:
        self._threshold = threshold
        self._cooldown = cooldown
        self._consecutive_failures = 0
        self._opened_at: float | None = None

    @property
    def is_open(self) -> bool:
        if self._opened_at is None:
            return False
        if time.monotonic() - self._opened_at >= self._cooldown:
            # half-open: allow one probe
            return False
        return True

    def record_success(self) -> None:
        self._consecutive_failures = 0
        self._opened_at = None

    def record_failure(self) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._threshold:
            self._opened_at = time.monotonic()


# ---------------------------------------------------------------------------
# LRU + TTL prompt cache
# ---------------------------------------------------------------------------

@dataclass
class _CacheEntry:
    value: Any
    expires_at: float


class _PromptCache:
    """Bounded LRU cache with TTL, keyed by sha256(provider:model:prompt)."""

    def __init__(self, maxsize: int, ttl: float) -> None:
        self._maxsize = maxsize
        self._ttl = ttl
        self._store: OrderedDict[str, _CacheEntry] = OrderedDict()

    @staticmethod
    def _make_key(provider: str, model: str, prompt: str) -> str:
        raw = f"{provider}:{model}:{prompt}"
        return hashlib.sha256(raw.encode()).hexdigest()

    def get(self, provider: str, model: str, prompt: str) -> Any | None:
        key = self._make_key(provider, model, prompt)
        entry = self._store.get(key)
        if entry is None:
            return None
        if time.monotonic() > entry.expires_at:
            self._store.pop(key, None)
            return None
        self._store.move_to_end(key)
        return entry.value

    def put(self, provider: str, model: str, prompt: str, value: Any) -> None:
        key = self._make_key(provider, model, prompt)
        self._store[key] = _CacheEntry(value=value, expires_at=time.monotonic() + self._ttl)
        self._store.move_to_end(key)
        while len(self._store) > self._maxsize:
            self._store.popitem(last=False)


# ---------------------------------------------------------------------------
# Provenance metadata
# ---------------------------------------------------------------------------

@dataclass
class LLMResponse:
    """Wraps an LLM response with provenance metadata."""
    content: Any
    provider: str           # "gemini" | "groq"
    model: str
    mode: str = "llm"       # "llm" | "fallback" | "cache"


# ---------------------------------------------------------------------------
# ProviderGateway — internal orchestration layer
# ---------------------------------------------------------------------------

class ProviderGateway:
    """Central gateway managing rate limits, circuit breakers, retries,
    failover, caching, and task-based routing for Gemini + Groq providers.

    Not exposed publicly — the ``LLMClient`` class below wraps this and
    maintains the same public signatures every graph node and test expects.
    """

    def __init__(self) -> None:
        self._gemini = GeminiAPIClient()
        self._groq = GroqAPIClient()

        # Rate limiters
        self._gemini_limiter = _TokenBucket(settings.gemini_rpm)
        self._groq_limiter = _TokenBucket(settings.groq_rpm)

        # Concurrency semaphore
        self._semaphore = asyncio.Semaphore(settings.gateway_max_concurrency)

        # Circuit breakers
        self._gemini_cb = _CircuitBreaker(
            settings.circuit_breaker_threshold,
            settings.circuit_breaker_cooldown_seconds,
        )
        self._groq_cb = _CircuitBreaker(
            settings.circuit_breaker_threshold,
            settings.circuit_breaker_cooldown_seconds,
        )

        # Prompt cache
        self._cache = _PromptCache(
            settings.prompt_cache_maxsize,
            settings.prompt_cache_ttl_seconds,
        )

    @property
    def is_configured(self) -> bool:
        return self._gemini.is_configured or self._groq.is_configured

    # --- provider ordering by task category ---

    def _provider_order(self, task_category: str) -> list[str]:
        """Return provider names in preferred order for the given task type."""
        if task_category == _TaskCategory.EXTRACTION:
            # For extraction: pick whichever isn't circuit-broken;
            # prefer the one with more headroom (Groq has higher RPM on free tier).
            if self._groq.is_configured and not self._groq_cb.is_open:
                return ["groq", "gemini"]
            return ["gemini", "groq"]
        # Quality tasks: Gemini first, Groq fallback
        return ["gemini", "groq"]

    # --- internal call with retry + backoff ---

    async def _call_provider(
        self,
        provider_name: str,
        mode: str,  # "json" | "text"
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
    ) -> LLMResponse:
        """Call a single provider with rate-limit wait and return an LLMResponse."""
        if provider_name == "gemini":
            if not self._gemini.is_configured:
                raise RuntimeError("Gemini not configured")
            if self._gemini_cb.is_open:
                raise ProviderError(
                    "Gemini circuit breaker open",
                    status_code=503,
                    provider="gemini",
                )
            await self._gemini_limiter.acquire()
            try:
                if mode == "json":
                    result = await self._gemini.generate_json(
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        max_output_tokens=max_output_tokens,
                    )
                else:
                    result = await self._gemini.generate_text(
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        max_output_tokens=max_output_tokens,
                    )
                self._gemini_cb.record_success()
                return LLMResponse(
                    content=result, provider="gemini",
                    model=self._gemini.model or settings.default_model,
                    mode="llm",
                )
            except ProviderError:
                self._gemini_cb.record_failure()
                raise
            except Exception:
                self._gemini_cb.record_failure()
                raise

        # provider_name == "groq"
        if not self._groq.is_configured:
            raise RuntimeError("Groq not configured")
        if self._groq_cb.is_open:
            raise ProviderError(
                "Groq circuit breaker open",
                status_code=503,
                provider="groq",
            )
        await self._groq_limiter.acquire()
        try:
            json_mode = mode == "json"
            text = await self._groq.generate(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                max_output_tokens=max_output_tokens,
                json_mode=json_mode,
            )
            if json_mode:
                result = _coerce_json(text)
            else:
                result = text
            self._groq_cb.record_success()
            return LLMResponse(
                content=result, provider="groq",
                model=self._groq.model or settings.groq_model,
                mode="llm",
            )
        except ProviderError:
            self._groq_cb.record_failure()
            raise
        except Exception:
            self._groq_cb.record_failure()
            raise

    # --- public dispatch with failover, caching, backoff ---

    async def call(
        self,
        mode: str,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
        task_category: str = _TaskCategory.QUALITY,
    ) -> LLMResponse:
        """Dispatch to providers with failover, rate limiting, caching and
        circuit-breaking.  Returns the first successful LLMResponse."""
        order = self._provider_order(task_category)

        # Check cache first
        cache_prompt_key = f"{system_prompt}\n---\n{user_prompt}"
        for prov in order:
            prov_model = (
                (self._gemini.model or settings.default_model)
                if prov == "gemini"
                else (self._groq.model or settings.groq_model)
            )
            cached = self._cache.get(prov, prov_model, cache_prompt_key)
            if cached is not None:
                logger.debug("prompt cache hit for provider=%s", prov)
                return LLMResponse(
                    content=cached, provider=prov, model=prov_model, mode="cache",
                )

        errors: list[str] = []
        async with self._semaphore:
            for idx, prov in enumerate(order):
                try:
                    resp = await self._call_provider(
                        prov, mode,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        max_output_tokens=max_output_tokens,
                    )
                    # Cache successful result
                    self._cache.put(resp.provider, resp.model, cache_prompt_key, resp.content)
                    if idx > 0:
                        resp.mode = "fallback"
                    return resp
                except ProviderError as exc:
                    logger.warning(
                        "%s failed (status=%s retry_after=%s), trying next provider: %s",
                        prov, exc.status_code, exc.retry_after, exc,
                    )
                    errors.append(f"{prov}: {exc}")
                    # If 429 and we have a retry-after and this is the last
                    # provider, honor it with a brief backoff before giving up
                    if exc.retry_after and idx == len(order) - 1:
                        wait = min(exc.retry_after, 10.0)
                        logger.info("honoring Retry-After %.1fs on last provider", wait)
                        await asyncio.sleep(wait + random.uniform(0, 1))
                        try:
                            resp = await self._call_provider(
                                prov, mode,
                                system_prompt=system_prompt,
                                user_prompt=user_prompt,
                                max_output_tokens=max_output_tokens,
                            )
                            self._cache.put(resp.provider, resp.model, cache_prompt_key, resp.content)
                            resp.mode = "fallback"
                            return resp
                        except Exception as retry_exc:
                            errors.append(f"{prov} (retry): {retry_exc}")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("%s request failed, trying next provider: %s", prov, exc)
                    errors.append(f"{prov}: {exc}")

        raise RuntimeError("All configured LLM providers failed. " + " | ".join(errors))


# ---------------------------------------------------------------------------
# Singleton gateway instance (created once, reused across LLMClient instances)
# ---------------------------------------------------------------------------

_gateway: ProviderGateway | None = None


def _get_gateway() -> ProviderGateway:
    global _gateway
    if _gateway is None:
        _gateway = ProviderGateway()
    return _gateway


# ---------------------------------------------------------------------------
# Batch claim extraction payload
# ---------------------------------------------------------------------------

class _BatchClaimPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    sub_question_id: str = Field(min_length=1)
    source_url: str = Field(min_length=1)
    claim_text: str = Field(min_length=1)
    confidence: float = 0.5
    supporting_excerpt: str = ""


# ---------------------------------------------------------------------------
# LLMClient — public API (backward-compatible)
# ---------------------------------------------------------------------------

class LLMClient:
    def __init__(self, model: str | None = None):
        self.model = model
        self._client = GeminiAPIClient(model=model)
        self._groq = GroqAPIClient()
        self._gateway = _get_gateway()

    @property
    def is_configured(self) -> bool:
        return self._client.is_configured or self._groq.is_configured

    async def _generate_json(self, *, system_prompt: str, user_prompt: str, max_output_tokens: int) -> dict:
        resp = await self._gateway.call(
            "json",
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_output_tokens=max_output_tokens,
            task_category=_TaskCategory.QUALITY,
        )
        return resp.content

    async def _generate_json_extraction(self, *, system_prompt: str, user_prompt: str, max_output_tokens: int) -> dict:
        """Like _generate_json but routed as an extraction (high-volume) task."""
        resp = await self._gateway.call(
            "json",
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_output_tokens=max_output_tokens,
            task_category=_TaskCategory.EXTRACTION,
        )
        return resp.content

    async def _generate_text(self, *, system_prompt: str, user_prompt: str, max_output_tokens: int) -> str:
        resp = await self._gateway.call(
            "text",
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_output_tokens=max_output_tokens,
            task_category=_TaskCategory.QUALITY,
        )
        return resp.content

    async def generate_sub_questions(
        self, *, query: str, system_prompt: str, user_prompt: str
    ) -> list[SubQuestion]:
        if not self.is_configured:
            raise RuntimeError(
                "GEMINI_API_KEY is not configured; cannot call generate_sub_questions()."
            )

        payload = await self._generate_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_output_tokens=2000,
        )
        raw_items = payload.get("sub_questions", [])
        if not raw_items:
            raise RuntimeError("Gemini returned an empty sub-question list.")

        sub_questions: list[SubQuestion] = []
        for index, item in enumerate(raw_items):
            try:
                parsed = _SubQuestionPayload.model_validate(item)
            except ValidationError as exc:
                raise RuntimeError(f"Invalid planner item at index {index}: {exc.errors()[0]['msg']}") from exc
            sub_questions.append(SubQuestion(parent_query=query, **parsed.model_dump()))
        return sub_questions

    async def extract_claims(
        self,
        *,
        sub_question: SubQuestion,
        source_docs: list[SourceDoc],
        system_prompt: str,
        user_prompt: str,
    ) -> list[Claim]:
        if not self.is_configured:
            raise RuntimeError("GEMINI_API_KEY is not configured; cannot call extract_claims().")

        payload = await self._generate_json_extraction(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_output_tokens=1500,
        )

        url_to_doc_id = {doc.url: doc.id for doc in source_docs}
        docs_by_id = {doc.id: doc for doc in source_docs}
        claims: list[Claim] = []
        for index, item in enumerate(payload.get("claims", [])):
            try:
                parsed = _ClaimPayload.model_validate(item)
            except ValidationError as exc:
                logger.warning("extract_claims: skipping invalid item index=%s: %s", index, exc.errors()[0]["msg"])
                continue
            source_doc_id = url_to_doc_id.get(parsed.source_url)
            if source_doc_id is None:
                logger.warning(
                    "extract_claims: dropping claim with unrecognized source_url=%r",
                    parsed.source_url,
                )
                continue
            claims.append(
                Claim(
                    source_doc_id=source_doc_id,
                    sub_question_id=sub_question.id,
                    claim_text=parsed.claim_text,
                    confidence=parsed.confidence,
                    supporting_excerpt=parsed.supporting_excerpt,
                    supporting_urls=[docs_by_id[source_doc_id].url],
                )
            )
        return claims

    async def extract_claims_batch(
        self,
        *,
        sub_questions_with_docs: list[tuple[SubQuestion, list[SourceDoc]]],
        system_prompt: str,
    ) -> dict[str, list[Claim]]:
        """Extract claims for multiple sub-questions in a single batched LLM call.

        Args:
            sub_questions_with_docs: List of ``(SubQuestion, [SourceDoc, ...])``
                tuples — one per sub-question that has gathered results.
            system_prompt: The claim-extraction system prompt.

        Returns:
            A dict mapping ``sub_question.id`` → ``list[Claim]``.
        """
        if not self.is_configured:
            raise RuntimeError("GEMINI_API_KEY is not configured; cannot call extract_claims_batch().")

        # Build a combined user prompt with sub_question_id annotations
        url_to_doc_id_by_sub_question: dict[tuple[str, str], str] = {}
        all_docs_by_id: dict[str, SourceDoc] = {}
        sq_ids: set[str] = set()

        sections: list[str] = []
        for sq, docs in sub_questions_with_docs:
            sq_ids.add(sq.id)
            sources_block = "\n".join(
                f'  - url: {doc.url}\n    title: {doc.title}\n'
                f"    excerpt: {json.dumps(doc.full_text or doc.snippet, ensure_ascii=False)}"
                for doc in docs
            )
            sections.append(
                f'### Sub-question (id="{sq.id}"): {sq.question_text}\n'
                f"Sources:\n{sources_block}"
            )
            for doc in docs:
                url_to_doc_id_by_sub_question[(sq.id, doc.url)] = doc.id
                all_docs_by_id[doc.id] = doc

        batched_user_prompt = (
            "Extract claims from ALL sub-questions below. For each claim, include "
            "the sub_question_id it belongs to.\n\n"
            + "\n\n".join(sections)
            + '\n\nReturn JSON: {"claims": [{"sub_question_id": "...", '
            '"source_url": "exact url", "claim_text": "...", '
            '"confidence": 0.8, "supporting_excerpt": "..."}]}'
        )

        payload = await self._generate_json_extraction(
            system_prompt=system_prompt,
            user_prompt=batched_user_prompt,
            max_output_tokens=3000,
        )

        # Parse and distribute claims back to their sub-questions
        result: dict[str, list[Claim]] = {sq_id: [] for sq_id in sq_ids}
        for index, item in enumerate(payload.get("claims", [])):
            try:
                parsed = _BatchClaimPayload.model_validate(item)
            except ValidationError as exc:
                logger.warning("extract_claims_batch: skipping invalid item index=%s: %s", index, exc.errors()[0]["msg"])
                continue
            if parsed.sub_question_id not in sq_ids:
                logger.warning(
                    "extract_claims_batch: dropping claim with unrecognized sub_question_id=%r",
                    parsed.sub_question_id,
                )
                continue
            source_doc_id = url_to_doc_id_by_sub_question.get(
                (parsed.sub_question_id, parsed.source_url)
            )
            if source_doc_id is None:
                logger.warning(
                    "extract_claims_batch: dropping claim with unrecognized source_url=%r",
                    parsed.source_url,
                )
                continue
            result[parsed.sub_question_id].append(
                Claim(
                    source_doc_id=source_doc_id,
                    sub_question_id=parsed.sub_question_id,
                    claim_text=parsed.claim_text,
                    confidence=parsed.confidence,
                    supporting_excerpt=parsed.supporting_excerpt,
                    supporting_urls=[all_docs_by_id[source_doc_id].url],
                )
            )
        return result

    async def extract_and_verify_claims(
        self, *, source_docs: list[SourceDoc], system_prompt: str, user_prompt: str
    ) -> list[dict]:
        if not self.is_configured:
            raise RuntimeError(
                "GEMINI_API_KEY is not configured; cannot call extract_and_verify_claims()."
            )

        payload = await self._generate_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_output_tokens=4000,
        )

        known_urls = {doc.url for doc in source_docs}
        evidence: list[dict] = []
        for index, item in enumerate(payload.get("claims", [])):
            try:
                parsed = _EvidencePayload.model_validate(item)
            except ValidationError as exc:
                logger.warning("extract_and_verify_claims: skipping invalid item index=%s: %s", index, exc.errors()[0]["msg"])
                continue
            primary_url = parsed.primary_source_url
            if primary_url not in known_urls:
                logger.warning(
                    "extract_and_verify_claims: dropping claim with unrecognized primary_source_url=%r",
                    primary_url,
                )
                continue

            supporting = [u for u in parsed.supporting_source_urls if u in known_urls]
            contradicting = [u for u in parsed.contradicting_source_urls if u in known_urls]

            evidence.append(
                {
                    "claim_text": parsed.claim_text,
                    "primary_source_url": primary_url,
                    "supporting_quote": parsed.supporting_quote,
                    "supporting_source_urls": supporting,
                    "contradicting_source_urls": contradicting,
                    "critic_notes": parsed.critic_notes,
                }
            )
        return evidence

    async def refine_search_query(
        self,
        *,
        sub_question: SubQuestion,
        problematic_claims: list[VerifiedClaim],
        system_prompt: str,
        user_prompt: str,
    ) -> str:
        if not self.is_configured:
            raise RuntimeError("GEMINI_API_KEY is not configured; cannot call refine_search_query().")

        payload = await self._generate_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_output_tokens=300,
        )

        refined_query = (payload.get("refined_query") or "").strip()
        if not refined_query:
            raise RuntimeError("Gemini returned an empty refined query.")
        return refined_query

    async def complete(self, system_prompt: str, user_prompt: str) -> str:
        if not self.is_configured:
            raise RuntimeError("GEMINI_API_KEY is not configured; cannot call complete().")

        text = await self._generate_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_output_tokens=700,
        )
        if not text:
            raise RuntimeError("Model response contained no text content.")
        return text

    async def complete_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: type,
        *,
        validator: Any = None,
    ) -> object:
        """Lightweight structured completion — parse JSON into a Pydantic
        schema with one repair retry if validation or JSON parsing fails."""
        if not self.is_configured:
            raise RuntimeError("GEMINI_API_KEY is not configured; cannot call complete_structured().")

        try:
            payload = await self._generate_json(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                max_output_tokens=2000,
            )
            parsed = schema.model_validate(payload)
            if validator is not None:
                validator(parsed)
            return parsed
        except (ValidationError, ValueError) as exc:
            # One targeted repair retry passing the validation error back
            repair_prompt = (
                f"{user_prompt}\n\n"
                f"Your previous response failed validation with error:\n{exc}\n"
                f"Please fix the error and return valid JSON matching the schema exactly."
            )
            payload = await self._generate_json(
                system_prompt=system_prompt,
                user_prompt=repair_prompt,
                max_output_tokens=2000,
            )
            parsed = schema.model_validate(payload)
            if validator is not None:
                validator(parsed)
            return parsed


def build_llm_client() -> LLMClient:
    return LLMClient()
