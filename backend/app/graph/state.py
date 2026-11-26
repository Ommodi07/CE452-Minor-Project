"""
Shared state schema passed between every node in the research graph.

`source_docs` and `claims` use additive reducers because they are written
across research rounds. `processed_source_doc_ids` is additive as well so the
claim-extraction node can identify only documents gathered in the current
round, including after targeted reflection retries.
"""
from __future__ import annotations

import operator
from typing import Annotated, Literal, TypedDict

from app.models.schemas import Claim, Report, SourceDoc, SubQuestion, VerifiedClaim

GraphStatus = Literal[
    "planning", "researching", "critiquing", "writing", "done", "error"
]


class GraphState(TypedDict, total=False):
    # --- run identity / input ---
    session_id: str
    original_query: str

    # --- planning ---
    sub_questions: list[SubQuestion]

    # Set only on the per-dispatch state handed to an individual Researcher
    # invocation via Send(); not present on the "main" graph state.
    active_sub_question: SubQuestion

    # --- research (written concurrently across fanned-out Researcher nodes) ---
    source_docs: Annotated[list[SourceDoc], operator.add]
    claims: Annotated[list[Claim], operator.add]
    processed_source_doc_ids: Annotated[list[str], operator.add]

    # --- critique ---
    verified_claims: list[VerifiedClaim]
    critic_feedback: list[str]
    open_questions: list[str]

    # --- control flow ---
    iteration_count: int
    max_iterations: int
    status: GraphStatus
    errors: Annotated[list[str], operator.add]

    # --- output ---
    report: Report | None


def initial_state(
    session_id: str, query: str, max_iterations: int = 2
) -> GraphState:
    """Build the starting state for a new graph run."""
    return GraphState(
        session_id=session_id,
        original_query=query,
        sub_questions=[],
        source_docs=[],
        claims=[],
        processed_source_doc_ids=[],
        verified_claims=[],
        critic_feedback=[],
        open_questions=[],
        iteration_count=0,
        max_iterations=max_iterations,
        status="planning",
        errors=[],
        report=None,
    )
