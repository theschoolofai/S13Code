"""Durable speculation groups: N branches, exactly one commit, the rest cancelled.

A planner could already write "add two nodes, then cancel one" with the existing
patch verbs. What it could not write is a *group* — a durable statement that
these nodes are alternatives, that at most one of them may ever commit, and that
the winner is chosen by a rule rather than by whichever coroutine the event loop
happened to resume first.

Without the group the outcome depends on ``sorted(done, key=node_id)`` in the
executor, so the same race can commit to a different branch on a different
machine, and a crash between the winner's outcome and the planner's cancel patch
leaves the losers runnable on restart. Both are fixed by making the group a row.
"""

from __future__ import annotations

from dataclasses import dataclass

# Only one policy exists today. It is named rather than implied so that a
# quorum or budget policy can be added later without changing the wire shape of
# a journalled `speculation_opened` event.
COMMIT_POLICIES = frozenset({"first_success"})


@dataclass(frozen=True)
class SpeculationGroup:
    """Alternatives raced against each other under one commit policy."""

    id: str
    members: tuple[str, ...]
    commit_on: str = "first_success"
    reason: str = ""

    def __post_init__(self) -> None:
        if len(self.members) < 2:
            raise ValueError("a speculation group needs at least two members")
        if len(set(self.members)) != len(self.members):
            raise ValueError("a speculation group lists a member twice")
        if self.commit_on not in COMMIT_POLICIES:
            raise ValueError(f"unsupported commit policy {self.commit_on!r}")

    def as_payload(self) -> dict[str, object]:
        return {"group": self.id, "members": list(self.members),
                "commit_on": self.commit_on, "reason": self.reason}


@dataclass(frozen=True)
class Settlement:
    """What one settle pass decided. ``None`` winner means nothing committed."""

    group_id: str
    state: str  # open | committed | exhausted
    winner: str | None
    cancelled: tuple[str, ...]

    def as_payload(self) -> dict[str, object]:
        return {"group": self.group_id, "state": self.state,
                "winner": self.winner, "cancelled": list(self.cancelled)}


def choose_winner(successes: list[tuple[str, int]]) -> str | None:
    """The commit rule: the success with the lowest journal sequence wins.

    ``events.sequence`` is a SQLite ``AUTOINCREMENT`` assigned inside the same
    transaction that recorded the outcome, so it is a total order over real
    outcomes that survives a restart and does not depend on wall-clock time,
    node id ordering, or event-loop scheduling. ``prove_safety``'s P6 proofs
    state this rule formally.
    """
    if not successes:
        return None
    return min(successes, key=lambda pair: pair[1])[0]
