# AI Research Analyst Backend

An AI-assisted research backend that turns a broad research question into a
source-backed report. It is designed to reduce the manual work of decomposing
a question, collecting evidence, extracting claims, checking whether claims
are corroborated or disputed, and producing a readable report with citations.

This repository contains the backend prototype. It exposes a FastAPI API and
uses LangGraph to coordinate the research workflow.

## What problem it solves

Single-prompt research answers are difficult to verify: they may miss relevant
angles, mix unsupported claims with evidence, or hide conflicting sources.
This project addresses that problem with a repeatable pipeline that:

- decomposes one question into several research angles;
- searches independently for each sub-question;
- associates claims with the source snippets that support them;
- checks evidence across different domains;
- retries weak or unresolved sub-questions with refined queries; and
- renders every claim with explicit corroborated, disputed, or unverified
  status and source references.

It is an evidence-organizing assistant, not an autonomous fact-checking
authority. Reports should be reviewed by a human before use in academic,
legal, medical, financial, or other high-impact contexts.

## Current implementation

### Main components

| Component | Responsibility |
|---|---|
| FastAPI | HTTP API, CORS, request logging, health and status endpoints |
| LangGraph | Stateful workflow, parallel fan-out/fan-in, retry routing |
| Gemini | Primary LLM for planning, claim extraction, critique, refinement, and summary |
| Groq | Optional fallback LLM when Gemini is unavailable or fails |
| DuckDuckGo (`ddgs`) | Web search source discovery |
| Trafilatura | Main-text extraction for fetched source pages |
| Chroma | Retained vector-store utility; not used by the report pipeline |
| PostgreSQL | Optional report/session persistence |
| Supabase Auth | Signup, signin, token refresh/revocation, email verification, and password reset |
| python-docx | DOCX report export |

The backend falls back to in-memory report/session stores when
`DATABASE_URL` is not configured. The Chroma utility remains available but
is not called by research runs, avoiding unnecessary embedding requests.
Missing providers are recorded as warnings and generally result in a degraded
report instead of an unavailable API.

## End-to-end pipeline

```text
POST /research
      |
      v
  Planner
  - LLM generates 3-5 typed SubQuestions (configurable)
  - fallback questions are used if no LLM is configured
      |
      v
  Parallel Researchers (one search per SubQuestion)
  - API registry lookup when applicable
  - DuckDuckGo search
  - URL/content deduplication
  - source-type and quality heuristics
  - fetches up to two unique source pages per sub-question
      |
      v
  Batch Claim Extraction (once per research round)
  - waits for all parallel search branches
  - sends all newly gathered sources in one LLM call
  - falls back to deterministic source-text claims if the batch call fails
      |
      v
  Critic
  - sees merged sources and claims from all branches
  - asks the LLM to report supporting/contradicting evidence
  - deterministic classification:
      2+ distinct supporting domains -> CORROBORATED
      any contradiction -> DISPUTED
      otherwise -> UNVERIFIED
  - flags weak sub-questions and creates refined search queries
      |
      +---- targeted Researcher retry while iteration_count < max_iterations
      |       (only flagged sub-questions are re-searched)
      |
      v
  Writer
  - creates one section per planned sub-question
  - deterministically renders all verified claims and citations
  - uses the LLM only for the executive summary
  - produces structured Report plus Markdown
      |
      v
  Save report/session state -> return API response
```

The default `DEFAULT_MAX_ITERATIONS` is `2`. The loop is bounded, so a
request cannot retry indefinitely. `source_docs`, `claims`, `errors`, and
`processed_source_doc_ids` use additive LangGraph reducers. The processed IDs
keep reflection retries from re-extracting claims from sources gathered in
earlier rounds.

## Evidence and report behavior

1. Search results become `SourceDoc` records containing URL, title, snippet,
   optional bounded full text, source type, publication date, quality flags,
   and credibility score.
2. URLs are normalized to remove tracking parameters and cosmetic differences.
   Near-identical snippets are also deduplicated within each researcher
   branch.
3. Source type is inferred from domain patterns such as `.gov`, `.edu`,
   academic publishers, major news sites, and blogs.
4. Quality scoring currently uses lightweight heuristics: missing dates,
   unknown authors, illustrative content-farm domains, and a small trust boost
   for government/academic domains.
5. The critic does not trust a model-provided verdict. It calculates the
   verification status from the evidence URLs and source credibility.
6. The writer assigns stable citation numbers in first-use order. Disputed
   claims remain in the report and show both supporting and contradicting
   citations; they are not silently removed.
7. If an LLM is unavailable, deterministic planner/claim/critic/writer
   fallbacks keep the workflow runnable, but evidence quality is lower and
   warnings are returned.

## API surface

Base URL during development: `http://127.0.0.1:8000`

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Basic service health |
| GET | `/status` | Route inventory and Gemini, database, vector-store, and state-store checks |
| GET | `/status/{session_id}` | Read research job/session status |
| POST | `/research` | Enqueue a research run and return its job/session ID |
| GET | `/research/{job_id}` | Poll research job status |
| GET | `/research/{job_id}/export`, `/export/{session_id}` | Download a saved report as DOCX |
| POST | `/sessions` | Create a session ID |
| GET | `/sessions/{session_id}` | Read saved session state |
| GET | `/stream/{session_id}` | Stream research progress through Server-Sent Events |
| POST | `/auth/signup` | Create a Supabase account |
| POST | `/auth/signin` | Sign in and receive access/refresh tokens |
| POST | `/auth/refresh` | Refresh an access token |
| POST | `/auth/logout` | Revoke the current token |
| GET | `/auth/me` | Read the authenticated user |
| GET | `/auth/verify-email` | Check email verification state |
| POST | `/auth/resend-verification` | Resend verification email |
| POST | `/auth/forgot-password` | Start password recovery |
| POST | `/auth/reset-password` | Set a new password |

Example research request:

```bash
curl -X POST http://127.0.0.1:8000/research \
  -H "Content-Type: application/json" \
  -d "{\"query\":\"Impact of remote work on urban housing markets\"}"
```

The initial response contains `session_id`, `status`, `report_ready`, a
structured `report`, `open_questions`, and `errors`. Poll `/research/{job_id}`
or listen on `/stream/{session_id}` after it returns `queued`; final statuses
include `completed`, `completed_with_warnings`, and `fallback`.

See [`API.md`](API.md) for request/response details and
[`FRONTEND_AUTH_GUIDE.md`](FRONTEND_AUTH_GUIDE.md) for the frontend auth
contract.

## Local setup

### Requirements

- Python 3.11+
- Gemini and/or Groq credentials for live LLM behavior
- PostgreSQL only if durable report/session storage is required
- Supabase project only if authentication is required

From the `backend` directory:

```bash
pip install -e ".[dev]"
copy .env.example .env
uvicorn app.main:app --reload
```

On PowerShell, the equivalent environment-file command is:

```powershell
Copy-Item .env.example .env
```

Important settings:

```env
GEMINI_API_KEY=
GROQ_API_KEY=
DATABASE_URL=
CHROMA_PATH=./.chroma
DEFAULT_MAX_ITERATIONS=2
WRITER_TIMEOUT_SECONDS=30
PLANNER_MIN_QUESTIONS=3
PLANNER_MAX_QUESTIONS=5
FRONTEND_ORIGIN=http://localhost:3000
SUPABASE_URL=
SUPABASE_ANON_KEY=
AUTH_REDIRECT_URL=http://localhost:3000/auth/callback
```

If no `DATABASE_URL` is set, data is process-local and is lost on restart.
Planner question counts are controlled by `PLANNER_MIN_QUESTIONS` and
`PLANNER_MAX_QUESTIONS`. The report pipeline does not index into Chroma, so
research runs do not make embedding calls; `CHROMA_PATH` is only used by the
standalone vector-store utility and status check. Supabase credentials are not
needed for the research graph itself.
The writer’s optional executive-summary call is bounded by
`WRITER_TIMEOUT_SECONDS`; if it times out, the already assembled sections and
citations are returned with a deterministic summary and warning.

Interactive API documentation is available at `/docs` and `/redoc`.

## Repository map

```text
backend/
  app/
    api/routes/       FastAPI route handlers
    auth/              Supabase authentication service
    graph/             LangGraph state, nodes, prompts, routing, checkpointing
    models/            Pydantic request and report schemas
    services/          LLM clients, persistence wrappers, DOCX export
    tools/             Search/fetch, API-provider registry, dedup, quality, vector store
    db/                SQLAlchemy database session and repositories
  tests/               Unit and endpoint tests
  supabase/schema.sql  Supabase profile/RLS schema
  API.md               Detailed endpoint reference
```

## Bottlenecks and known limitations

### Latency and scale

- A normal run includes one planning call, parallel searches with up to two
  page fetches per sub-question, one batched claim-extraction call per round,
  a critic call, and a writer call. Reflection retries add search, fetching,
  and LLM work.
- LLM requests share a semaphore of two concurrent requests and use a
  30-second HTTP timeout with limited retries. This protects the provider but
  can increase queueing time.
- Search is external and may be slow, rate-limited, incomplete, or blocked.
- Fetched page text is bounded to 3,500 characters per source. Pages that are
  slow, inaccessible, paywalled, or PDFs fall back to their search snippets.
- Near-duplicate content comparison uses pairwise `SequenceMatcher` within a
  branch, which becomes expensive as the result count grows.

### Correctness and durability

- Page text is extracted with Trafilatura for up to two unique URLs per
  sub-question. Some sites block automated requests or expose only paywalls;
  those sources use their search snippets instead.
- The API-provider registry has no providers registered by default. Sub-questions
  requesting structured APIs therefore fall back to web search.
- Source credibility is heuristic, author metadata is currently unavailable,
  and content-farm detection is intentionally small.
- Cross-sub-question source deduplication is computed locally by the critic and
  writer; the shared reducer retains accumulated branch results.
- LangGraph checkpoints persist to SQLite by default, or PostgreSQL when
  `DATABASE_URL` is configured. Set `CHECKPOINT_BACKEND=memory` for an
  explicitly in-memory checkpointer; tests use memory unless SQLite is selected.
  `CHECKPOINT_DB_PATH` controls the local SQLite file path.
- Research runs execute in the in-process background queue. SSE streams publish
  queue events with periodic keepalives and use persisted state for late
  subscribers; the queue itself is not durable across process restarts.
- Authenticated jobs, sessions, and reports are linked to their owner and
  private reads are hidden from other users. Unowned records remain accessible
  for anonymous local-MVP use. Rate limiting, quotas, and retention are not
  implemented.
- Fallback reports are useful diagnostics, but should not be mistaken for
  source-backed research.

## Tests

From `backend`:

```bash
pytest
```

The tests cover graph nodes, fallback behavior, deduplication, quality
classification, report storage, export behavior, reflection-loop routing, and
authentication.

## Project status

This is a functional research-analyst backend prototype. The core
Planner -> parallel Researcher -> Critic/reflection -> Writer flow is
implemented and testable, with optional persistence, standalone vector-store
utilities, authentication, SSE result delivery, and DOCX export. The most
important next steps for production use are stronger source verification,
rate limiting, quotas, and broader site-specific fetch handling.
