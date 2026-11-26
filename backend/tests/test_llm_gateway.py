from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.graph.nodes import researcher as researcher_module
from app.models.schemas import (
    ResearchAngle,
    ResearchMethod,
    SourceDoc,
    SubQuestion,
)
from app.services import llm_client as llm_module
from app.services.gemini_api import ProviderError


class _FakeGemini:
    is_configured = True
    model = "gemini-test"

    def __init__(self, *, result='{"ok": true}', error=None):
        self.generate_json = AsyncMock(return_value=result)
        if error is not None:
            self.generate_json.side_effect = error


class _FakeGroq:
    is_configured = True
    model = "groq-test"

    def __init__(self, *, results=None):
        if results is None:
            self.generate = AsyncMock(return_value='{"ok": true}')
        else:
            self.generate = AsyncMock(side_effect=results)


def _gateway(monkeypatch, *, threshold=3):
    monkeypatch.setattr(llm_module.settings, "circuit_breaker_threshold", threshold)
    gateway = llm_module.ProviderGateway()
    gateway._gemini_limiter.acquire = AsyncMock()
    gateway._groq_limiter.acquire = AsyncMock()
    return gateway


def _sub_question(text: str) -> SubQuestion:
    return SubQuestion(
        parent_query="test query",
        question_text=text,
        angle=ResearchAngle.FACTUAL,
        research_method=ResearchMethod.WEB_SEARCH,
    )


def _source_doc(sub_question: SubQuestion, url: str, snippet: str) -> SourceDoc:
    return SourceDoc(
        sub_question_id=sub_question.id,
        url=url,
        title=f"Source for {sub_question.question_text}",
        snippet=snippet,
    )


@pytest.mark.asyncio
async def test_gateway_retries_429_and_honors_retry_after(monkeypatch):
    gateway = _gateway(monkeypatch)
    gateway._gemini = _FakeGemini(
        error=ProviderError(
            "Gemini rate limited",
            status_code=429,
            provider="gemini",
        )
    )
    gateway._groq = _FakeGroq(
        results=[
            ProviderError(
                "Groq rate limited",
                status_code=429,
                retry_after=4.5,
                provider="groq",
            ),
            '{"ok": true}',
        ]
    )
    sleep_calls = []

    async def record_sleep(delay):
        sleep_calls.append(delay)

    monkeypatch.setattr(llm_module.asyncio, "sleep", record_sleep)
    monkeypatch.setattr(llm_module.random, "uniform", lambda _low, _high: 0)

    response = await gateway.call(
        "json",
        system_prompt="system",
        user_prompt="query",
        max_output_tokens=100,
    )

    assert response.content == {"ok": True}
    assert gateway._gemini.generate_json.await_count == 1
    assert gateway._groq.generate.await_count == 2
    assert sleep_calls == [4.5]


@pytest.mark.asyncio
async def test_gateway_opens_primary_circuit_and_fails_over(monkeypatch):
    gateway = _gateway(monkeypatch, threshold=2)
    gateway._gemini = _FakeGemini(error=RuntimeError("Gemini unavailable"))
    gateway._groq = _FakeGroq()

    for query in ("first query", "second query"):
        response = await gateway.call(
            "json",
            system_prompt="system",
            user_prompt=query,
            max_output_tokens=100,
        )
        assert response.provider == "groq"

    assert gateway._gemini_cb.is_open
    assert gateway._gemini.generate_json.await_count == 2

    response = await gateway.call(
        "json",
        system_prompt="system",
        user_prompt="third query",
        max_output_tokens=100,
    )

    assert response.provider == "groq"
    assert response.mode == "fallback"
    assert gateway._gemini.generate_json.await_count == 2
    assert gateway._groq.generate.await_count == 3


@pytest.mark.asyncio
async def test_gateway_caches_identical_provider_model_prompt(monkeypatch):
    gateway = _gateway(monkeypatch)
    gateway._gemini = _FakeGemini(result={"answer": 42})
    gateway._groq = _FakeGroq()

    kwargs = {
        "mode": "json",
        "system_prompt": "system",
        "user_prompt": "same query",
        "max_output_tokens": 100,
    }
    first = await gateway.call(**kwargs)
    second = await gateway.call(**kwargs)

    assert first.content == second.content == {"answer": 42}
    assert first.mode == "llm"
    assert second.mode == "cache"
    assert gateway._gemini.generate_json.await_count == 1


@pytest.mark.asyncio
async def test_batch_claim_extraction_maps_claims_in_one_call(monkeypatch):
    client = llm_module.LLMClient()
    client._client = SimpleNamespace(is_configured=True)
    client._groq = SimpleNamespace(is_configured=False)

    sq_one = _sub_question("What happened to A?")
    sq_two = _sub_question("What happened to B?")
    doc_one = _source_doc(sq_one, "https://example.com/a", "A source excerpt.")
    doc_one.full_text = "Fetched page text with richer evidence."
    # A shared URL across questions must still map to each question's own doc ID.
    doc_two = _source_doc(sq_two, doc_one.url, "B source excerpt.")
    payload = {
        "claims": [
            {
                "sub_question_id": sq_one.id,
                "source_url": doc_one.url,
                "claim_text": "Finding about A",
                "confidence": 0.9,
                "supporting_excerpt": "A excerpt",
            },
            {
                "sub_question_id": sq_two.id,
                "source_url": doc_two.url,
                "claim_text": "Finding about B",
                "confidence": 0.8,
                "supporting_excerpt": "B excerpt",
            },
        ]
    }
    calls = []

    async def fake_generate_json_extraction(**kwargs):
        calls.append(kwargs)
        return payload

    monkeypatch.setattr(client, "_generate_json_extraction", fake_generate_json_extraction)

    result = await client.extract_claims_batch(
        sub_questions_with_docs=[(sq_one, [doc_one]), (sq_two, [doc_two])],
        system_prompt="Extract supported claims.",
    )

    assert len(calls) == 1
    assert sq_one.id in calls[0]["user_prompt"]
    assert sq_two.id in calls[0]["user_prompt"]
    assert "Fetched page text with richer evidence." in calls[0]["user_prompt"]
    assert "A source excerpt." not in calls[0]["user_prompt"]
    assert len(result[sq_one.id]) == 1
    assert result[sq_one.id][0].source_doc_id == doc_one.id
    assert result[sq_one.id][0].sub_question_id == sq_one.id
    assert result[sq_one.id][0].claim_text == "Finding about A"
    assert result[sq_one.id][0].supporting_urls == [doc_one.url]
    assert result[sq_two.id][0].source_doc_id == doc_two.id
    assert result[sq_two.id][0].supporting_urls == [doc_two.url]


@pytest.mark.asyncio
async def test_batch_extraction_propagates_gateway_failure(monkeypatch):
    client = llm_module.LLMClient()
    client._client = SimpleNamespace(is_configured=True)
    client._groq = SimpleNamespace(is_configured=False)

    sub_question = _sub_question("What happened?")
    doc = _source_doc(sub_question, "https://example.com/a", "Useful source excerpt.")

    async def fail_batch(**_kwargs):
        raise RuntimeError("all providers failed")

    monkeypatch.setattr(client, "_generate_json_extraction", fail_batch)

    with pytest.raises(RuntimeError, match="all providers failed"):
        await client.extract_claims_batch(
            sub_questions_with_docs=[(sub_question, [doc])],
            system_prompt="Extract supported claims.",
        )


@pytest.mark.asyncio
async def test_researcher_uses_source_claim_fallback_when_extraction_fails(monkeypatch):
    sub_question = _sub_question("What happened?")

    async def fake_web_search(_query, max_uses=4):
        return [
            {
                "url": "https://example.com/a",
                "title": "Source A",
                "snippet": "The reported value increased by 10 percent.",
            }
        ]

    class _FailingLLM:
        is_configured = True

        async def extract_claims(self, **_kwargs):
            raise RuntimeError("batch/provider extraction failed")

    monkeypatch.setattr(researcher_module, "web_search", fake_web_search)

    async def fake_web_fetch(_url):
        return ""

    monkeypatch.setattr(researcher_module, "web_fetch", fake_web_fetch)
    monkeypatch.setattr(researcher_module, "build_llm_client", lambda: _FailingLLM())

    result = await researcher_module.researcher_node(
        {"active_sub_question": sub_question}
    )

    assert len(result["claims"]) == 1
    assert result["claims"][0].source_doc_id == result["source_docs"][0].id
    assert result["claims"][0].supporting_urls == [result["source_docs"][0].url]
    assert result["claims"][0].confidence == 0.4
    assert any("claim extraction failed" in error for error in result["errors"])
