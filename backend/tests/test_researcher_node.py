import asyncio

import pytest

from app.graph.nodes import researcher as researcher_module
from app.models.schemas import (
    Claim,
    ResearchAngle,
    ResearchMethod,
    SourceDoc,
    SourceType,
    SubQuestion,
)


def _sub_question(method: ResearchMethod, text: str = "What is the current state of X?") -> SubQuestion:
    return SubQuestion(
        parent_query="test query",
        question_text=text,
        angle=ResearchAngle.CURRENT_STATUS,
        research_method=method,
    )


@pytest.fixture(autouse=True)
def avoid_external_page_fetches(monkeypatch):
    async def no_fetch(_url):
        return ""

    monkeypatch.setattr(researcher_module, "web_fetch", no_fetch)


class _FakeLLMClient:
    def __init__(self, claims=None, should_raise=False, configured=True):
        self._claims = claims or []
        self._should_raise = should_raise
        self._configured = configured

    @property
    def is_configured(self):
        return self._configured

    async def extract_claims(self, *, sub_question, source_docs, system_prompt, user_prompt):
        if self._should_raise:
            raise RuntimeError("simulated extraction failure")
        return self._claims


@pytest.mark.asyncio
async def test_web_search_method_calls_web_search_only(monkeypatch):
    sub_question = _sub_question(ResearchMethod.WEB_SEARCH)

    async def fake_web_search(query, max_uses=4):
        return [{"url": "https://example.com/a", "title": "A", "snippet": "some fact about X"}]

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("api_lookup should not be called for WEB_SEARCH method")

    monkeypatch.setattr(researcher_module, "web_search", fake_web_search)
    monkeypatch.setattr(researcher_module, "api_lookup", fail_if_called)
    monkeypatch.setattr(researcher_module, "build_llm_client", lambda: _FakeLLMClient())

    result = await researcher_module.researcher_node({"active_sub_question": sub_question})

    assert len(result["source_docs"]) == 1
    assert result["source_docs"][0].url == "https://example.com/a"
    assert result["source_docs"][0].source_type == SourceType.OTHER


@pytest.mark.asyncio
async def test_api_method_falls_back_to_web_search_when_no_provider(monkeypatch):
    sub_question = _sub_question(ResearchMethod.API)

    async def fake_api_lookup(sq):
        return None  # no provider registered

    async def fake_web_search(query, max_uses=4):
        return [{"url": "https://example.gov/data", "title": "Gov data", "snippet": "official figure"}]

    monkeypatch.setattr(researcher_module, "api_lookup", fake_api_lookup)
    monkeypatch.setattr(researcher_module, "web_search", fake_web_search)
    monkeypatch.setattr(researcher_module, "build_llm_client", lambda: _FakeLLMClient())

    result = await researcher_module.researcher_node({"active_sub_question": sub_question})

    assert len(result["source_docs"]) == 1
    assert result["source_docs"][0].source_type == SourceType.GOV
    assert any("falling back to web search" in e for e in result["errors"])


@pytest.mark.asyncio
async def test_both_method_merges_api_and_web_results(monkeypatch):
    sub_question = _sub_question(ResearchMethod.BOTH)

    async def fake_api_lookup(sq):
        return [{"url": "https://api.example.com/stat", "title": "Stat", "snippet": "42%"}]

    async def fake_web_search(query, max_uses=4):
        return [{"url": "https://news.example.com/story", "title": "Story", "snippet": "context"}]

    monkeypatch.setattr(researcher_module, "api_lookup", fake_api_lookup)
    monkeypatch.setattr(researcher_module, "web_search", fake_web_search)
    monkeypatch.setattr(researcher_module, "build_llm_client", lambda: _FakeLLMClient())

    result = await researcher_module.researcher_node({"active_sub_question": sub_question})

    urls = {doc.url for doc in result["source_docs"]}
    assert urls == {"https://api.example.com/stat", "https://news.example.com/story"}


@pytest.mark.asyncio
async def test_total_search_failure_returns_empty_with_error(monkeypatch):
    sub_question = _sub_question(ResearchMethod.WEB_SEARCH)

    async def failing_web_search(query, max_uses=4):
        raise RuntimeError("network down")

    monkeypatch.setattr(researcher_module, "web_search", failing_web_search)
    monkeypatch.setattr(researcher_module, "build_llm_client", lambda: _FakeLLMClient())

    result = await researcher_module.researcher_node({"active_sub_question": sub_question})

    assert result["source_docs"] == []
    assert result["claims"] == []
    assert any("no sources found" in e for e in result["errors"])


@pytest.mark.asyncio
async def test_claim_extraction_fallback_when_llm_not_configured(monkeypatch):
    sub_question = _sub_question(ResearchMethod.WEB_SEARCH)

    async def fake_web_search(query, max_uses=4):
        return [{"url": "https://example.com/a", "title": "A", "snippet": "X increased by 10% in 2026"}]

    monkeypatch.setattr(researcher_module, "web_search", fake_web_search)
    monkeypatch.setattr(researcher_module, "build_llm_client", lambda: _FakeLLMClient(configured=False))

    result = await researcher_module.researcher_node({"active_sub_question": sub_question})

    assert len(result["claims"]) == 1
    assert result["claims"][0].confidence == 0.4  # fallback heuristic marker
    assert "10%" in result["claims"][0].claim_text


@pytest.mark.asyncio
async def test_researcher_node_dedupes_across_api_and_web_results(monkeypatch):
    """Same URL (cosmetically different) returned by both api_lookup and web_search should collapse to one doc."""
    sub_question = _sub_question(ResearchMethod.BOTH)

    async def fake_api_lookup(sq):
        return [{"url": "https://example.com/report?utm_source=x", "title": "Report", "snippet": "short"}]

    async def fake_web_search(query, max_uses=4):
        return [{"url": "https://www.example.com/report/", "title": "Report", "snippet": "a much longer excerpt with real detail"}]

    monkeypatch.setattr(researcher_module, "api_lookup", fake_api_lookup)
    monkeypatch.setattr(researcher_module, "web_search", fake_web_search)
    monkeypatch.setattr(researcher_module, "build_llm_client", lambda: _FakeLLMClient())

    result = await researcher_module.researcher_node({"active_sub_question": sub_question})

    assert len(result["source_docs"]) == 1
    assert "much longer excerpt" in result["source_docs"][0].snippet


@pytest.mark.asyncio
async def test_researcher_node_flags_low_quality_sources(monkeypatch):
    sub_question = _sub_question(ResearchMethod.WEB_SEARCH)

    async def fake_web_search(query, max_uses=4):
        return [
            {"url": "https://quora.com/some-question", "title": "Q", "snippet": "a community answer about X"},
            {"url": "https://reuters.com/article", "title": "R", "snippet": "an official report about X", "page_age": "May 1, 2026"},
        ]

    monkeypatch.setattr(researcher_module, "web_search", fake_web_search)
    monkeypatch.setattr(researcher_module, "build_llm_client", lambda: _FakeLLMClient())

    result = await researcher_module.researcher_node({"active_sub_question": sub_question})

    by_url = {doc.url: doc for doc in result["source_docs"]}
    quora_doc = by_url["https://quora.com/some-question"]
    reuters_doc = by_url["https://reuters.com/article"]

    assert "content_farm_domain" in quora_doc.quality_flags
    assert "no_date" in quora_doc.quality_flags
    assert "no_date" not in reuters_doc.quality_flags
    assert quora_doc.credibility_score < reuters_doc.credibility_score


@pytest.mark.asyncio
async def test_claim_extraction_failure_falls_back_gracefully(monkeypatch):
    sub_question = _sub_question(ResearchMethod.WEB_SEARCH)

    async def fake_web_search(query, max_uses=4):
        return [{"url": "https://example.com/a", "title": "A", "snippet": "some fact"}]

    monkeypatch.setattr(researcher_module, "web_search", fake_web_search)
    monkeypatch.setattr(researcher_module, "build_llm_client", lambda: _FakeLLMClient(should_raise=True))

    result = await researcher_module.researcher_node({"active_sub_question": sub_question})

    assert len(result["claims"]) == 1  # fallback still produced something
    assert any("claim extraction failed" in e for e in result["errors"])


@pytest.mark.asyncio
async def test_search_round_batches_claim_extraction_once_for_all_sub_questions(monkeypatch):
    sub_questions = [
        _sub_question(ResearchMethod.WEB_SEARCH, "Question A?"),
        _sub_question(ResearchMethod.WEB_SEARCH, "Question B?"),
    ]
    searched = []

    async def fake_web_search(query, max_uses=4):
        searched.append(query)
        suffix = "a" if query == "Question A?" else "b"
        return [
            {
                "url": f"https://example.com/{suffix}",
                "title": f"Source {suffix.upper()}",
                "snippet": f"Evidence for {suffix.upper()}.",
            }
        ]

    class _BatchLLMClient:
        is_configured = True

        def __init__(self):
            self.calls = []

        async def extract_claims_batch(self, *, sub_questions_with_docs, system_prompt):
            self.calls.append((sub_questions_with_docs, system_prompt))
            return {
                sq.id: [
                    Claim(
                        source_doc_id=docs[0].id,
                        sub_question_id=sq.id,
                        claim_text=f"Finding for {sq.question_text}",
                        supporting_urls=[docs[0].url],
                    )
                ]
                for sq, docs in sub_questions_with_docs
            }

    llm_client = _BatchLLMClient()
    monkeypatch.setattr(researcher_module, "web_search", fake_web_search)
    monkeypatch.setattr(researcher_module, "build_llm_client", lambda: llm_client)

    search_results = await asyncio.gather(
        *(
            researcher_module.researcher_search_node(
                {"active_sub_question": sub_question}
            )
            for sub_question in sub_questions
        )
    )
    source_docs = [doc for result in search_results for doc in result["source_docs"]]

    extraction_result = await researcher_module.claim_extractor_node(
        {
            "sub_questions": sub_questions,
            "source_docs": source_docs,
            "processed_source_doc_ids": [],
        }
    )

    assert set(searched) == {"Question A?", "Question B?"}
    assert len(llm_client.calls) == 1
    batched_questions, _ = llm_client.calls[0]
    assert {sq.id for sq, _docs in batched_questions} == {
        sq.id for sq in sub_questions
    }
    assert len(extraction_result["claims"]) == 2
    assert {
        claim.sub_question_id for claim in extraction_result["claims"]
    } == {sq.id for sq in sub_questions}
    assert set(extraction_result["processed_source_doc_ids"]) == {
        doc.id for doc in source_docs
    }


@pytest.mark.asyncio
async def test_batch_extraction_failure_falls_back_to_new_source_snippets(monkeypatch):
    sub_questions = [
        _sub_question(ResearchMethod.WEB_SEARCH, "Question A?"),
        _sub_question(ResearchMethod.WEB_SEARCH, "Question B?"),
    ]
    old_doc = SourceDoc(
        sub_question_id=sub_questions[0].id,
        url="https://example.com/old",
        title="Previously processed",
        snippet="Old evidence.",
    )
    new_docs = [
        SourceDoc(
            sub_question_id=sub_questions[0].id,
            url="https://example.com/new",
            title="New source",
            snippet="New evidence for A.",
        ),
        SourceDoc(
            sub_question_id=sub_questions[1].id,
            url="https://example.com/b",
            title="Source B",
            snippet="Evidence for B.",
        ),
    ]

    class _FailingBatchLLM:
        is_configured = True

        def __init__(self):
            self.calls = []

        async def extract_claims_batch(self, *, sub_questions_with_docs, system_prompt):
            self.calls.append(sub_questions_with_docs)
            raise RuntimeError("batch provider unavailable")

    llm_client = _FailingBatchLLM()
    monkeypatch.setattr(researcher_module, "build_llm_client", lambda: llm_client)

    result = await researcher_module.claim_extractor_node(
        {
            "sub_questions": sub_questions,
            "source_docs": [old_doc, *new_docs],
            "processed_source_doc_ids": [old_doc.id],
        }
    )

    assert len(llm_client.calls) == 1
    batched_docs = [
        doc for _sub_question, docs in llm_client.calls[0] for doc in docs
    ]
    assert {doc.id for doc in batched_docs} == {doc.id for doc in new_docs}
    assert {claim.source_doc_id for claim in result["claims"]} == {
        doc.id for doc in new_docs
    }
    assert {claim.sub_question_id for claim in result["claims"]} == {
        sq.id for sq in sub_questions
    }
    assert all(claim.confidence == 0.4 for claim in result["claims"])
    assert any("batch claim extraction failed" in error for error in result["errors"])


@pytest.mark.asyncio
async def test_search_fetches_two_unique_pages_and_batches_full_text(monkeypatch):
    sub_question = _sub_question(ResearchMethod.WEB_SEARCH, "Question about X?")
    fetched_urls = []
    search_results = [
        {"url": "https://example.com/a", "title": "A", "snippet": "Snippet A."},
        {"url": "https://example.com/a", "title": "A duplicate", "snippet": "Duplicate A."},
        {"url": "https://example.com/b", "title": "B", "snippet": "Snippet B."},
        {"url": "https://example.com/c", "title": "C", "snippet": "Snippet C."},
    ]

    async def fake_web_search(_query, max_uses=4):
        return search_results

    async def fake_web_fetch(url):
        fetched_urls.append(url)
        return "Fetched full page facts." if url.endswith("/a") else ""

    class _BatchCaptureClient:
        is_configured = True

        def __init__(self):
            self.calls = []

        async def extract_claims_batch(self, *, sub_questions_with_docs, system_prompt):
            self.calls.append(sub_questions_with_docs)
            return {sub_question.id: []}

    llm_client = _BatchCaptureClient()
    monkeypatch.setattr(researcher_module, "web_search", fake_web_search)
    monkeypatch.setattr(researcher_module, "web_fetch", fake_web_fetch)
    monkeypatch.setattr(researcher_module, "build_llm_client", lambda: llm_client)

    search_result = await researcher_module.researcher_search_node(
        {"active_sub_question": sub_question}
    )
    docs = search_result["source_docs"]
    extraction_result = await researcher_module.claim_extractor_node(
        {
            "sub_questions": [sub_question],
            "source_docs": docs,
            "processed_source_doc_ids": [],
        }
    )

    assert fetched_urls == ["https://example.com/a", "https://example.com/b"]
    assert docs[0].full_text == "Fetched full page facts."
    assert docs[1].full_text is None
    batched_docs = llm_client.calls[0][0][1]
    assert batched_docs[0].full_text == "Fetched full page facts."
    assert len(extraction_result["claims"]) == 3
    claim_by_doc = {claim.source_doc_id: claim for claim in extraction_result["claims"]}
    assert "Fetched full page facts" in claim_by_doc[docs[0].id].claim_text
    assert claim_by_doc[docs[1].id].claim_text == "Snippet B."


@pytest.mark.asyncio
async def test_legacy_researcher_uses_fetched_text_and_snippet_fallback(monkeypatch):
    sub_question = _sub_question(ResearchMethod.WEB_SEARCH)

    async def fake_web_search(_query, max_uses=4):
        return [
            {
                "url": "https://example.com/a",
                "title": "Source A",
                "snippet": "Search snippet evidence.",
            }
        ]

    async def fake_web_fetch(_url):
        return "Fetched source page evidence."

    class _PromptCaptureClient:
        is_configured = True
        user_prompt = ""

        async def extract_claims(self, **kwargs):
            self.user_prompt = kwargs["user_prompt"]
            return []

    llm_client = _PromptCaptureClient()
    monkeypatch.setattr(researcher_module, "web_search", fake_web_search)
    monkeypatch.setattr(researcher_module, "web_fetch", fake_web_fetch)
    monkeypatch.setattr(researcher_module, "build_llm_client", lambda: llm_client)

    result = await researcher_module.researcher_node(
        {"active_sub_question": sub_question}
    )

    assert "Fetched source page evidence." in llm_client.user_prompt
    assert "Search snippet evidence." not in llm_client.user_prompt
    assert "Fetched source page evidence" in result["claims"][0].claim_text
