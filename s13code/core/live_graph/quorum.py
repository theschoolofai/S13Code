"""Deterministic completion-quorum policy for speculative sibling tasks."""

from __future__ import annotations

from dataclasses import dataclass

from .core import GraphSnapshot, NodeState

SPECULATION_GROUP = "speculation_group"
QUORUM_K = "quorum_k"

_CANCELLABLE_STATES = {NodeState.PENDING, NodeState.WAITING, NodeState.RUNNING}


@dataclass(frozen=True)
class QuorumDecision:
    """The next deterministic action for one speculative completion group.

    ``losers`` contains the cancellable members once the quorum is satisfied or exhausted.
    """

    satisfied: bool
    winners: tuple[str, ...]
    losers: tuple[str, ...]
    exhausted: bool


def evaluate_quorum(graph: GraphSnapshot, group: str) -> QuorumDecision:
    """Evaluate a first-K-success completion quorum from a graph snapshot.

    Members and winners are ordered by stable node id. In normal executor operation
    the planner runs after every durable outcome, so the satisfying snapshot contains
    exactly K successes; node-id ordering defines the replayable tie-break when several
    workers finish in the same event-loop turn.
    """
    members = tuple(
        (node_id, node)
        for node_id, node in sorted(graph.nodes.items())
        if node["metadata"].get(SPECULATION_GROUP) == group
    )
    if not members:
        raise ValueError(f"speculation group {group!r} has no members")

    quorum_values = [node["metadata"].get(QUORUM_K) for _, node in members]
    if any(isinstance(value, bool) or not isinstance(value, int) for value in quorum_values):
        raise ValueError("quorum_k must be an integer")
    if len(set(quorum_values)) != 1:
        raise ValueError(f"speculation group {group!r} has inconsistent quorum_k values")
    quorum_k = quorum_values[0]
    if not 1 <= quorum_k <= len(members):
        raise ValueError("quorum_k must be between one and the speculation group size")

    successes = tuple(node_id for node_id, node in members if node["state"] == NodeState.SUCCEEDED)
    cancellable = tuple(
        node_id for node_id, node in members if node["state"] in _CANCELLABLE_STATES
    )
    satisfied = len(successes) >= quorum_k
    exhausted = not satisfied and len(successes) + len(cancellable) < quorum_k
    winners = successes[:quorum_k] if satisfied else ()
    losers = cancellable if satisfied or exhausted else ()
    return QuorumDecision(satisfied=satisfied, winners=winners, losers=losers, exhausted=exhausted)
