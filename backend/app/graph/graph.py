"""
Builds and compiles the research graph:

    START -> planner -> (fan-out via Send) -> researcher searches -> claim_extractor -> critic
                                                                                         |
                                                   (conditional: gaps?) ----------------+--> writer -> END
                                                            |
                                                            +--> back to researcher searches

Import `get_compiled_graph()` from here anywhere you need to run the graph
(e.g. the /research API route). The graph is built once and cached.
"""
from __future__ import annotations

from functools import lru_cache

from langgraph.graph import END, START, StateGraph

from app.graph.nodes.critic import critic_node
from app.graph.checkpointer import get_checkpointer
from app.graph.nodes.planner import planner_node
from app.graph.nodes.researcher import claim_extractor_node, researcher_search_node
from app.graph.nodes.writer import writer_node
from app.graph.routing import dispatch_researchers, route_after_critic
from app.graph.state import GraphState


def build_graph():
    graph = StateGraph(GraphState)

    graph.add_node("planner", planner_node)
    graph.add_node("researcher_search", researcher_search_node)
    graph.add_node("claim_extractor", claim_extractor_node)
    graph.add_node("critic", critic_node)
    graph.add_node("writer", writer_node)

    graph.add_edge(START, "planner")

    # Search all sub-questions in parallel, then extract claims once per round.
    graph.add_conditional_edges("planner", dispatch_researchers, ["researcher_search"])

    # The static edge joins the parallel search branches before batch extraction.
    graph.add_edge("researcher_search", "claim_extractor")
    graph.add_edge("claim_extractor", "critic")

    # Retry only flagged searches, then batch their newly gathered sources.
    graph.add_conditional_edges(
        "critic", route_after_critic, ["researcher_search", "writer"]
    )

    graph.add_edge("writer", END)

    return graph


@lru_cache(maxsize=1)
def get_compiled_graph():
    """
    Compile once and reuse across requests. Pass a `checkpointer=` here
    (see app/graph/checkpointer.py, not yet implemented) once you want
    resumable/inspectable runs persisted to Postgres.
    """
    return build_graph().compile(checkpointer=get_checkpointer())
