"""Quorum (k of n): resume once k of n independent candidates agree.

No change to GraphPatch or GraphStore is needed here — add/cancel/finish
already express everything this planner does. What's missing from the
existing DeterministicPlanner is the counting *policy*: every "has this
frontier landed" check in runtime.py waits for either every sibling
(``all(...)``) or a single decision (first result cancels the rest). Neither
expresses "resume once k of n agree, cancel the remaining n-k."
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from s13code.core.live_graph import Event, GraphPatch, GraphSnapshot, TaskSpec

Agree = Callable[[Any, Any], bool]


class QuorumPlanner:
    """Resume once k of n independent candidates agree; cancel the rest."""

    def __init__(
        self,
        candidate_specs: tuple[TaskSpec, ...],
        *,
        k: int,
        agree: Agree = lambda a, b: a == b,
        answer_from: str = "answer",
    ) -> None:
        if not 1 <= k <= len(candidate_specs):
            raise ValueError(f"k must be between 1 and {len(candidate_specs)}, got {k}")
        self.specs, self.k, self.agree, self.answer_from = candidate_specs, k, agree, answer_from
        self._candidate_ids = frozenset(spec.id for spec in candidate_specs)

    async def plan(self, graph: GraphSnapshot, event: Event) -> GraphPatch:
        if event.kind == "run_started":
            return GraphPatch(add=self.specs, reason=f"quorum of {self.k}/{len(self.specs)} launched")

        if event.node_id == self.answer_from:
            return GraphPatch(finish=True, reason="quorum-backed answer reached a terminal outcome")

        if self.answer_from in graph.nodes:
            return GraphPatch()

        succeeded = {
            node_id: node["result"]["answer"]
            for node_id, node in graph.nodes.items()
            if node["state"] == "succeeded" and node_id in self._candidate_ids
        }
        for value in succeeded.values():
            agreeing = [node_id for node_id, other in succeeded.items() if self.agree(value, other)]
            if len(agreeing) >= self.k:
                still_open = tuple(
                    node_id
                    for node_id, node in graph.nodes.items()
                    if node_id in self._candidate_ids and node["state"] in ("pending", "running")
                )
                return GraphPatch(
                    add=(TaskSpec(self.answer_from, "answer_with_evidence", {"agreed": value, "votes": agreeing}),),
                    connect=tuple((node_id, self.answer_from) for node_id in agreeing),
                    cancel=still_open,
                    finish=False,
                    reason=f"{len(agreeing)} of {len(self.specs)} candidates agreed on {value!r}",
                )
        return GraphPatch()
