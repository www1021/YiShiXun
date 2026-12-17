"""Minimal LangGraph graph used by the M0 smoke test.

It proves three things the classroom graph in M2 depends on:
1. state reducers accumulate per-node updates;
2. `interrupt()` pauses a run and persists the checkpoint;
3. `Command(resume=...)` continues the same thread and updates state.
"""

import operator
from typing import Annotated, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt


class SmokeState(TypedDict, total=False):
    steps: Annotated[list[str], operator.add]
    input: str
    approved: bool


def draft_node(state: SmokeState) -> SmokeState:
    return {"steps": ["draft"], "approved": False}


def review_node(state: SmokeState) -> SmokeState:
    decision = interrupt({"question": "approve draft?", "input": state.get("input", "")})
    return {"steps": ["review"], "approved": bool(decision)}


def build_smoke_graph(saver: SqliteSaver):
    builder = StateGraph(SmokeState)
    builder.add_node("draft", draft_node)
    builder.add_node("review", review_node)
    builder.add_edge(START, "draft")
    builder.add_edge("draft", "review")
    builder.add_edge("review", END)
    return builder.compile(checkpointer=saver)


__all__ = ["Command", "SmokeState", "build_smoke_graph"]
