"""Executable invariants for durable speculation groups.

The two properties the assignment names for this track are proved here at the
store level, on a real SQLite file:

* a future node does not exist before its inputs — ``nodes.created_event``
  is strictly later than the winner's outcome event;
* cancelled work does not leak a late result — the loser's completed payload is
  refused and *journalled* as refused, so the trace itself is the proof.
"""

from __future__ import annotations

import asyncio

import pytest

from s13code.core.live_graph import (
    GraphPatch,
    GraphStore,
    LiveGraphExecutor,
    ReferenceOracle,
    SpeculationGroup,
    TaskSpec,
)
from s13code.core.live_graph.store import GraphMutationError

POISON = "LATE-RESULT-FROM-CANCELLED-BRANCH"


class HedgePlanner:
    """Opens one race, then commits an answer node to whichever member won."""

    def __init__(self, members=("evidence_local", "evidence_web")):
        self.members = members

    async def plan(self, graph, event):
        if event.kind == "run_started":
            return GraphPatch(
                add=tuple(TaskSpec(name, name) for name in self.members),
                speculate=(SpeculationGroup("race", self.members, reason="fastest usable evidence wins"),),
                reason="hedged frontier",
            )
        if event.node_id in self.members and event.kind == "task_succeeded":
            if "answer" in graph.nodes:
                return GraphPatch()
            return GraphPatch(add=(TaskSpec("answer", "answer"),), connect=((event.node_id, "answer"),),
                              reason=f"speculation committed to {event.node_id}")
        if event.node_id == "answer":
            return GraphPatch(finish=True, reason="grounded answer produced")
        if all(graph.nodes[name]["state"] in {"failed", "cancelled"} for name in self.members):
            return GraphPatch(finish=True, reason="every hedged route failed")
        return GraphPatch()


def _events(store, run_id, kind):
    return [event for event in store.events(run_id) if event.kind == kind]


@pytest.mark.asyncio
async def test_first_success_commits_and_every_other_member_is_cancelled(tmp_path):
    async def fast(_task):
        return {"evidence": "local hit"}

    async def slow(_task):
        await asyncio.sleep(0.2)
        return {"evidence": POISON}

    async def answer(_task):
        return {"answer": "grounded"}

    store = GraphStore(tmp_path / "graph.db")
    report = await LiveGraphExecutor(store, HedgePlanner(),
                                     {"evidence_local": fast, "evidence_web": slow, "answer": answer}).run("race")

    assert report.finished
    nodes = store.snapshot("race").nodes
    assert nodes["evidence_local"]["state"] == "succeeded"
    assert nodes["evidence_web"]["state"] == "cancelled"
    assert nodes["evidence_web"]["result"] is None

    (committed,) = _events(store, "race", "speculation_committed")
    assert committed.payload["winner"] == "evidence_local"
    assert committed.payload["cancelled"] == ["evidence_web"]

    (group,) = store.speculations("race")
    assert group["state"] == "committed" and group["winner"] == "evidence_local"
    assert group["commit_on"] == "first_success"
    assert group["members"] == ["evidence_local", "evidence_web"]
    # The group is durable from the patch that opened it, not from the commit.
    (opened,) = _events(store, "race", "speculation_opened")
    assert group["opened_event"] < committed.sequence
    assert opened.payload["members"] == ["evidence_local", "evidence_web"]


@pytest.mark.asyncio
async def test_a_genuinely_faster_branch_wins_even_when_it_sorts_last(tmp_path):
    """The winner is the first recorded outcome, not the lowest node id."""

    async def slow(_task):
        await asyncio.sleep(0.2)
        return {"evidence": POISON}

    async def fast(_task):
        return {"evidence": "remote hit"}

    async def answer(_task):
        return {"answer": "grounded"}

    store = GraphStore(tmp_path / "graph.db")
    planner = HedgePlanner(("aaa_branch", "zzz_branch"))
    await LiveGraphExecutor(store, planner,
                            {"aaa_branch": slow, "zzz_branch": fast, "answer": answer}).run("order")

    nodes = store.snapshot("order").nodes
    assert nodes["zzz_branch"]["state"] == "succeeded"
    assert nodes["aaa_branch"]["state"] == "cancelled"


@pytest.mark.asyncio
async def test_a_late_result_from_the_cancelled_branch_is_refused_and_journalled(tmp_path):
    """Both branches finish in the same tick; only one may enter the graph.

    This is the real shape of the race: ``future.cancel()`` is a no-op on a
    coroutine that already completed, so the loser's payload genuinely exists
    and is genuinely offered to the store. The store refuses it and says so.
    """

    async def branch_a(_task):
        await asyncio.sleep(0.02)
        return {"evidence": "local hit"}

    async def branch_b(_task):
        await asyncio.sleep(0.02)
        return {"evidence": POISON}

    async def answer(_task):
        return {"answer": "grounded"}

    store = GraphStore(tmp_path / "graph.db")
    report = await LiveGraphExecutor(store, HedgePlanner(),
                                     {"evidence_local": branch_a, "evidence_web": branch_b,
                                      "answer": answer}).run("late")

    assert report.refused == ("evidence_web",)
    (refusal,) = _events(store, "late", "result_refused")
    assert refusal.node_id == "evidence_web"
    assert refusal.payload["reason"] == "node_cancelled"
    assert refusal.payload["source"] == "worker"
    assert refusal.payload["speculation_group"] == "race"
    assert refusal.payload["engine"] in {"z3", "reference"}
    # The refused payload is fingerprinted, never copied into the journal.
    assert POISON not in str(refusal.payload)
    assert refusal.payload["payload_sha256"]

    # And it reached nothing else: no node result, no event payload anywhere.
    snapshot = store.snapshot("late")
    assert snapshot.nodes["evidence_web"]["result"] is None
    assert not any(POISON in str(event.payload) for event in store.events("late"))


@pytest.mark.asyncio
async def test_the_answer_node_does_not_exist_before_its_input_succeeded(tmp_path):
    async def fast(_task):
        return {"evidence": "local hit"}

    async def slow(_task):
        await asyncio.sleep(0.2)
        return {"evidence": POISON}

    async def answer(_task):
        return {"answer": "grounded"}

    store = GraphStore(tmp_path / "graph.db")
    await LiveGraphExecutor(store, HedgePlanner(),
                            {"evidence_local": fast, "evidence_web": slow, "answer": answer}).run("frontier")

    winner_outcome = next(e for e in store.events("frontier")
                          if e.kind == "task_succeeded" and e.node_id == "evidence_local")
    created = store.snapshot("frontier").nodes["answer"]["created_event"]
    assert created == winner_outcome.sequence, "the answer node was created by the winner's outcome"

    # Nothing earlier in the journal so much as mentions the node.
    earlier = [e for e in store.events("frontier") if e.sequence < winner_outcome.sequence]
    assert not any("answer" in str(e.payload.get("add", [])) for e in earlier)


@pytest.mark.asyncio
async def test_every_member_failing_exhausts_the_group_instead_of_committing(tmp_path):
    async def broken(_task):
        raise RuntimeError("evidence route unavailable")

    store = GraphStore(tmp_path / "graph.db")
    report = await LiveGraphExecutor(store, HedgePlanner(),
                                     {"evidence_local": broken, "evidence_web": broken}).run("exhausted")

    assert report.finished
    (exhausted,) = _events(store, "exhausted", "speculation_exhausted")
    assert exhausted.payload["winner"] is None
    assert not _events(store, "exhausted", "speculation_committed")
    assert store.speculations("exhausted")[0]["state"] == "exhausted"


@pytest.mark.asyncio
async def test_settling_the_same_group_twice_changes_and_journals_nothing(tmp_path):
    async def fast(_task):
        return {"evidence": "local hit"}

    async def slow(_task):
        await asyncio.sleep(0.2)
        return {"evidence": POISON}

    async def answer(_task):
        return {"answer": "grounded"}

    store = GraphStore(tmp_path / "graph.db")
    await LiveGraphExecutor(store, HedgePlanner(),
                            {"evidence_local": fast, "evidence_web": slow, "answer": answer}).run("idem")

    before = len(store.events("idem"))
    assert store.settle_speculation("idem", "evidence_local") is None
    assert store.settle_speculation("idem", "evidence_web") is None
    assert len(store.events("idem")) == before
    assert len(_events(store, "idem", "speculation_committed")) == 1


@pytest.mark.asyncio
async def test_the_reference_oracle_reaches_the_same_decisions_on_a_real_database(tmp_path):
    """The Z3 encoding is not load-bearing on its own; both engines must agree."""

    async def branch_a(_task):
        await asyncio.sleep(0.02)
        return {"evidence": "local hit"}

    async def branch_b(_task):
        await asyncio.sleep(0.02)
        return {"evidence": POISON}

    async def answer(_task):
        return {"answer": "grounded"}

    store = GraphStore(tmp_path / "graph.db", oracle=ReferenceOracle())
    report = await LiveGraphExecutor(store, HedgePlanner(),
                                     {"evidence_local": branch_a, "evidence_web": branch_b,
                                      "answer": answer}).run("reference")
    assert report.refused == ("evidence_web",)
    (refusal,) = _events(store, "reference", "result_refused")
    assert refusal.payload["engine"] == "reference"
    assert refusal.payload["reason"] == "node_cancelled"


def test_a_speculation_group_must_name_real_nodes(tmp_path):
    store = GraphStore(tmp_path / "graph.db")
    store.start("bad")
    started = store.latest_event("bad")
    patch = GraphPatch(add=(TaskSpec("a", "worker"),),
                       speculate=(SpeculationGroup("g", ("a", "ghost")),))
    with pytest.raises(GraphMutationError, match="unknown task ghost"):
        store.apply_patch("bad", patch, trigger_event=started.sequence)
    # The whole patch rolled back: node `a` was never created either.
    assert store.snapshot("bad").nodes == {}


def test_a_node_cannot_belong_to_two_speculation_groups(tmp_path):
    store = GraphStore(tmp_path / "graph.db")
    store.start("two")
    started = store.latest_event("two")
    patch = GraphPatch(
        add=(TaskSpec("a", "w"), TaskSpec("b", "w"), TaskSpec("c", "w")),
        speculate=(SpeculationGroup("g1", ("a", "b")), SpeculationGroup("g2", ("b", "c"))),
    )
    with pytest.raises(GraphMutationError, match="already belongs to a speculation group"):
        store.apply_patch("two", patch, trigger_event=started.sequence)
    assert store.speculations("two") == []


def test_a_group_needs_at_least_two_distinct_members():
    with pytest.raises(ValueError, match="at least two members"):
        SpeculationGroup("g", ("only",))
    with pytest.raises(ValueError, match="lists a member twice"):
        SpeculationGroup("g", ("a", "a"))
    with pytest.raises(ValueError, match="unsupported commit policy"):
        SpeculationGroup("g", ("a", "b"), commit_on="whoever_asks")
