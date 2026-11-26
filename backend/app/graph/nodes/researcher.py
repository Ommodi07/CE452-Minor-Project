"""Research searches and round-level batched claim extraction."""
from __future__ import annotations

import asyncio
import logging
import re
from time import perf_counter

from app.graph.prompts.researcher import CLAIM_SYSTEM_PROMPT, build_claim_extraction_prompt
from app.graph.state import GraphState
from app.models.schemas import Claim, ResearchMethod, SourceDoc, SourceType, SubQuestion
from app.services.job_queue import emit_progress, get_job_queue
from app.services.llm_client import build_llm_client
from app.tools.api_lookup import api_lookup
from app.tools.dedup import dedupe_source_docs
from app.tools.quality import assess_source_quality
from app.tools.web_fetch import web_fetch
from app.tools.web_search import web_search

logger = logging.getLogger(__name__)

_ACADEMIC_PATTERNS = (".edu", "arxiv.org", "ncbi.nlm.nih.gov", "nature.com", "sciencedirect.com")
_GOV_PATTERNS = (".gov", ".mil")
_NEWS_PATTERNS = (
    "reuters.com", "apnews.com", "bloomberg.com", "nytimes.com", "wsj.com",
    "bbc.co", "theguardian.com", "ft.com", "npr.org",
)
_BLOG_PATTERNS = ("medium.com", "substack.com", "blogspot.", "wordpress.com")
_SEARCH_STOPWORDS = {
    "a", "an", "and", "are", "associated", "for", "how", "in", "is", "of",
    "on", "regarding", "terms", "the", "to", "using", "what", "with",
}
_LEADING_SEARCH_PHRASES = (
    "what are the", "what is the", "what is", "how do issues of",
    "how do", "how does", "how can", "why are", "why does",
)


def to_search_query(question: str, max_keywords: int = 8) -> str:
    """Reduce a natural-language sub-question to high-signal search terms."""
    normalized = re.sub(r"\s+", " ", question.strip().rstrip("?!."))
    lowered = normalized.lower()
    for phrase in _LEADING_SEARCH_PHRASES:
        if lowered.startswith(phrase):
            normalized = normalized[len(phrase):].strip()
            break

    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9'-]*", normalized)
    keywords = [
        word for word in words
        if word.lower() not in _SEARCH_STOPWORDS and len(word) > 1
    ]
    return " ".join(keywords[:max_keywords])


def _infer_source_type(url: str) -> SourceType:
    """Cheap domain-pattern heuristic. Swap for a real classifier if credibility scoring matters."""
    url_lower = url.lower()
    if any(p in url_lower for p in _GOV_PATTERNS):
        return SourceType.GOV
    if any(p in url_lower for p in _ACADEMIC_PATTERNS):
        return SourceType.ACADEMIC
    if any(p in url_lower for p in _NEWS_PATTERNS):
        return SourceType.NEWS
    if any(p in url_lower for p in _BLOG_PATTERNS):
        return SourceType.BLOG
    return SourceType.OTHER


def _fallback_claims(source_docs: list[SourceDoc], sub_question: SubQuestion) -> list[Claim]:
    """Naive 1-claim-per-doc fallback used when the LLM isn't available for extraction."""
    claims = []
    for doc in source_docs:
        source_text = doc.full_text or doc.snippet
        if not source_text:
            continue
        claims.append(
            Claim(
                source_doc_id=doc.id,
                sub_question_id=sub_question.id,
                claim_text=re.sub(r"\s+", " ", source_text).strip()[:280],
                confidence=0.4,  # low-confidence: unverified heuristic extraction, not LLM-reasoned
                supporting_excerpt=source_text[:500],
                supporting_urls=[doc.url],
            )
        )
    return claims


async def _fetch_source_text(source_docs: list[SourceDoc]) -> None:
    """Fetch at most two unique (already-deduplicated) pages for this sub-question."""

    async def fetch_one(doc: SourceDoc) -> None:
        page_text = await web_fetch(doc.url)
        if page_text and page_text.strip():
            doc.full_text = page_text.strip()

    await asyncio.gather(*(fetch_one(doc) for doc in source_docs[:2]))


async def _gather_source_docs(sub_question: SubQuestion) -> tuple[list[SourceDoc], list[str]]:
    """Phase 1: dispatch to web_search / api_lookup per research_method. Returns (docs, error_notes)."""
    errors: list[str] = []
    raw_results: list[dict] = []

    if sub_question.research_method in (ResearchMethod.API, ResearchMethod.BOTH):
        try:
            api_results = await api_lookup(sub_question)
        except Exception as exc:  # noqa: BLE001
            logger.warning("api_lookup failed for sub_question=%s: %s", sub_question.id, exc)
            errors.append(f"researcher: api_lookup failed for '{sub_question.question_text}': {exc}")
            api_results = None

        if api_results:
            raw_results.extend(api_results)
        elif sub_question.research_method == ResearchMethod.API:
            errors.append(
                f"researcher: no API provider registered for '{sub_question.question_text}', "
                "falling back to web search"
            )

    # web_search runs whenever method is WEB_SEARCH/BOTH, or when API was requested
    # but no provider matched (better a degraded answer than none).
    needs_web_search = (
        sub_question.research_method in (ResearchMethod.WEB_SEARCH, ResearchMethod.BOTH)
        or not raw_results
    )
    if needs_web_search:
        # A refined_query means this is a reflection-loop retry (see
        # critic_node) — the sub-question's meaning hasn't changed, but the
        # Critic decided the original phrasing wasn't finding good enough
        # sources, so search with its more targeted follow-up query instead.
        search_query = sub_question.refined_query or sub_question.question_text
        if sub_question.refined_query:
            logger.info(
                "researcher: using refined query for sub_question=%s: %r",
                sub_question.id, search_query,
            )
        try:
            primary_results = await web_search(search_query)
            raw_results.extend(primary_results)
            if not primary_results:
                compact_query = to_search_query(search_query, max_keywords=5)
                if compact_query and compact_query != search_query:
                    logger.info(
                        "researcher: retrying empty search with compact query=%r",
                        compact_query,
                    )
                    raw_results.extend(await web_search(compact_query))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "web_search failed for sub_question=%s: %s",
                sub_question.id,
                exc,
            )
            errors.append(f"researcher: web_search failed for '{sub_question.question_text}': {exc}")

    source_docs = [
        SourceDoc(
            sub_question_id=sub_question.id,
            url=r["url"],
            title=r.get("title") or r["url"],
            snippet=r.get("snippet", ""),
            source_type=_infer_source_type(r["url"]),
            published_date=r.get("page_age"),
        )
        for r in raw_results
        if r.get("url")
    ]

    deduped_count = len(source_docs)
    source_docs = dedupe_source_docs(source_docs)
    if len(source_docs) < deduped_count:
        logger.info(
            "researcher: deduped %d duplicate source(s) for sub_question=%s",
            deduped_count - len(source_docs),
            sub_question.id,
        )

    for doc in source_docs:
        quality_flags, credibility_score = assess_source_quality(doc)
        doc.quality_flags = quality_flags
        doc.credibility_score = credibility_score

    await _fetch_source_text(source_docs)

    return source_docs, errors


async def researcher_search_node(state: GraphState) -> dict:
    """Gather and score sources for one sub-question in parallel with peers."""
    started_at = perf_counter()
    session_id = state.get("session_id")
    sub_question: SubQuestion = state["active_sub_question"]  # type: ignore[typeddict-item]
    source_docs, gather_errors = await _gather_source_docs(sub_question)
    errors = list(gather_errors)

    if not source_docs:
        errors.append(f"researcher: no sources found for sub-question '{sub_question.question_text}'")

    if session_id:
        done_count, total_count = get_job_queue().event_bus.increment_research_completed(session_id)
        emit_progress(
            session_id,
            stage="researching",
            progress=20 + int(35 * done_count / total_count),
            message=f"researching {done_count}/{total_count}",
        )

    result: dict = {"source_docs": source_docs}
    if errors:
        result["errors"] = errors
    logger.info(
        "researcher search completed sub_question=%s sources=%d errors=%d elapsed_ms=%.1f",
        sub_question.id, len(source_docs), len(errors), (perf_counter() - started_at) * 1000,
    )
    return result


async def claim_extractor_node(state: GraphState) -> dict:
    """Extract claims once from all newly gathered sources in this research round."""
    session_id = state.get("session_id")
    emit_progress(
        session_id,
        stage="researching",
        progress=60,
        message="Extracting claims from gathered sources...",
    )
    processed_ids = set(state.get("processed_source_doc_ids", []))
    new_docs = [
        doc for doc in state.get("source_docs", []) if doc.id not in processed_ids
    ]
    if not new_docs:
        return {}

    sub_questions = state.get("sub_questions", [])
    sub_questions_by_id = {sq.id: sq for sq in sub_questions}
    docs_by_sub_question: dict[str, list[SourceDoc]] = {}
    errors: list[str] = []

    for doc in new_docs:
        if doc.sub_question_id not in sub_questions_by_id:
            errors.append(
                f"researcher: source {doc.id} has unknown sub-question "
                f"{doc.sub_question_id}; skipped batch extraction"
            )
            continue
        docs_by_sub_question.setdefault(doc.sub_question_id, []).append(doc)

    batches = [
        (sq, docs_by_sub_question[sq.id])
        for sq in sub_questions
        if sq.id in docs_by_sub_question
    ]
    claims_by_sub_question: dict[str, list[Claim]] = {}
    batch_failed = False

    if batches:
        llm_client = build_llm_client()
        if llm_client.is_configured:
            try:
                claims_by_sub_question = await llm_client.extract_claims_batch(
                    sub_questions_with_docs=batches,
                    system_prompt=CLAIM_SYSTEM_PROMPT,
                )
            except Exception as exc:  # noqa: BLE001 - deterministic fallback below
                logger.warning("Batch claim extraction failed; using source snippets: %s", exc)
                errors.append(
                    f"researcher: batch claim extraction failed, used fallback claims ({exc})"
                )
                batch_failed = True
        else:
            claims_by_sub_question = {}

    claims: list[Claim] = []
    for sub_question, source_docs in batches:
        extracted_claims = claims_by_sub_question.get(sub_question.id, [])
        if not extracted_claims:
            if llm_client.is_configured and not batch_failed:
                errors.append(
                    "researcher: batch claim extraction returned no claims for "
                    f"'{sub_question.question_text}', used deterministic source claims"
                )
            extracted_claims = _fallback_claims(source_docs, sub_question)
        claims.extend(extracted_claims)

    result: dict = {
        "claims": claims,
        "processed_source_doc_ids": [doc.id for doc in new_docs],
    }
    if errors:
        result["errors"] = errors
    logger.info(
        "batch claim extraction completed sub_questions=%d sources=%d claims=%d errors=%d",
        len(batches), len(new_docs), len(claims), len(errors),
    )
    return result


async def researcher_node(state: GraphState) -> dict:
    """Backward-compatible single-sub-question search and extraction node.

    The compiled research graph uses ``researcher_search_node`` followed by
    ``claim_extractor_node``. Keeping this wrapper preserves direct callers
    and existing node tests that expect claims in the researcher result.
    """
    sub_question: SubQuestion = state["active_sub_question"]  # type: ignore[typeddict-item]
    search_result = await researcher_search_node(state)
    source_docs = search_result["source_docs"]
    errors = list(search_result.get("errors", []))

    if not source_docs:
        return {"source_docs": source_docs, "claims": [], "errors": errors}

    llm_client = build_llm_client()
    if llm_client.is_configured:
        try:
            claims = await llm_client.extract_claims(
                sub_question=sub_question,
                source_docs=source_docs,
                system_prompt=CLAIM_SYSTEM_PROMPT,
                user_prompt=build_claim_extraction_prompt(sub_question, source_docs),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("extract_claims failed for sub_question=%s: %s", sub_question.id, exc)
            errors.append(f"researcher: claim extraction failed, used fallback claims ({exc})")
            claims = _fallback_claims(source_docs, sub_question)
    else:
        claims = _fallback_claims(source_docs, sub_question)

    if not claims:
        errors.append(
            "researcher: claim extraction returned no claims, used deterministic source claims"
        )
        claims = _fallback_claims(source_docs, sub_question)

    result = {"source_docs": source_docs, "claims": claims}
    if errors:
        result["errors"] = errors
    return result
