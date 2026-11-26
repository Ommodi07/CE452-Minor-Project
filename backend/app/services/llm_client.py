"""Gemini-backed model wrapper used by the planner, researcher, critic, and writer nodes."""
from __future__ import annotations

import logging

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.models.schemas import Claim, ResearchAngle, ResearchMethod, SourceDoc, SubQuestion, VerifiedClaim
from app.services.gemini_api import GeminiAPIClient, GroqAPIClient, _coerce_json

logger = logging.getLogger(__name__)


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
    supporting_source_urls: list[str] = Field(default_factory=list)
    contradicting_source_urls: list[str] = Field(default_factory=list)
    critic_notes: str = ""


class LLMClient:
    def __init__(self, model: str | None = None):
        self.model = model
        self._client = GeminiAPIClient(model=model)
        self._groq = GroqAPIClient()

    @property
    def is_configured(self) -> bool:
        return self._client.is_configured or self._groq.is_configured

    async def _generate_json(self, *, system_prompt: str, user_prompt: str, max_output_tokens: int) -> dict:
        errors: list[str] = []
        if self._client.is_configured:
            try:
                return await self._client.generate_json(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    max_output_tokens=max_output_tokens,
                )
            except Exception as exc:  # noqa: BLE001 - try the configured backup provider
                logger.warning("Gemini request failed, trying Groq fallback: %s", exc)
                errors.append(f"Gemini: {exc}")
        if self._groq.is_configured:
            try:
                text = await self._groq.generate(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    max_output_tokens=max_output_tokens,
                    json_mode=True,
                )
                return _coerce_json(text)
            except Exception as exc:  # noqa: BLE001 - caller supplies static fallback
                logger.warning("Groq request failed, using static fallback: %s", exc)
                errors.append(f"Groq: {exc}")
        raise RuntimeError("All configured LLM providers failed. " + " | ".join(errors))

    async def _generate_text(self, *, system_prompt: str, user_prompt: str, max_output_tokens: int) -> str:
        errors: list[str] = []
        if self._client.is_configured:
            try:
                return await self._client.generate_text(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    max_output_tokens=max_output_tokens,
                )
            except Exception as exc:  # noqa: BLE001 - try the configured backup provider
                logger.warning("Gemini request failed, trying Groq fallback: %s", exc)
                errors.append(f"Gemini: {exc}")
        if self._groq.is_configured:
            try:
                return await self._groq.generate(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    max_output_tokens=max_output_tokens,
                )
            except Exception as exc:  # noqa: BLE001 - caller supplies static fallback
                logger.warning("Groq request failed, using static fallback: %s", exc)
                errors.append(f"Groq: {exc}")
        raise RuntimeError("All configured LLM providers failed. " + " | ".join(errors))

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

        payload = await self._generate_json(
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

    async def complete_structured(self, system_prompt: str, user_prompt: str, schema: type) -> object:
        raise NotImplementedError("Wire this up for the writer node.")


def build_llm_client() -> LLMClient:
    return LLMClient()