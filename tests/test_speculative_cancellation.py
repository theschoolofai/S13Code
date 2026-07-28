"""Part 3 – Adversarial test: speculative cancellation result-leak prevention.

Attack scenario
───────────────
A cancelled speculative researcher coroutine completes *after* the quorum patch
is committed.  In the original runtime, ``record_outcome`` is guarded by a SQL
``AND state='running'`` predicate, so the outcome is rejected and raises
``GraphMutationError``.  This test verifies that invariant end-to-end using the
actual ``GraphStore`` (SQLite), not a mock.

Three sub-cases are tested:

1. **Happy path**: run completes normally, quorum is respected, and the
   cancelled node is recorded as ``cancelled`` in the journal.
2. **Attack – late SUCCEEDED write**: directly calling ``record_outcome`` on a
   cancelled node must raise ``GraphMutationError`` (rowcount == 0).
3. **Downstream isolation**: the ``distill`` node's ``input.sources`` must
   contain only the quorum-approved nodes, never the cancelled one.
"""

from __future__ import annotations

import asyncio

import pytest

from s13code.core.live_graph import GraphPatch, GraphStore, LiveGraphExecutor, NodeState, TaskSpec
from s13code.core.live_graph.store import GraphMutationError
from s13code.speculative_planner import CITIES, QUORUM, SpeculativeQuorumPlanner


# ── Helpers ──────────────────────────────────────────────────────────────────

async def _city_skill(task: TaskSpec) -> dict:
    """Deterministic stub: each city returns instantly."""
    city = task.input.get("city", "Unknown")
    pop = {"London": "9.5M", "Berlin": "3.7M", "Paris": "2.1M"}.get(city, "1.0M")
    return {"city": city, "population": pop}


async def _distill_skill(task: TaskSpec) -> dict:
    sources = task.input.get("sources", [])
    return {"closest_pair": sources[:QUORUM], "summary": "distilled"}


async def _answer_skill(task: TaskSpec) -> dict:
    return {"answer": "Speculative quorum synthesis complete."}


SKILLS = {
    "researcher": _city_skill,
    "distiller": _distill_skill,
    "formatter": _answer_skill,
}


# ── Test 1: happy path ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_speculative_quorum_run_completes(tmp_path):
    """Full run finishes; exactly QUORUM cities contribute to distill."""
    store = GraphStore(tmp_path / "graph.db")
    planner = SpeculativeQuorumPlanner()
    report = await LiveGraphExecutor(store, planner, SKILLS, max_workers=3).run("quorum-happy")

    assert report.finished, "run must finish after quorum + distill + answer"

    snap = store.snapshot("quorum-happy")
    city_nodes = {nid: n for nid, n in snap.nodes.items() if nid.startswith("res_")}
    succeeded_cities = [nid for nid, n in city_nodes.items() if n["state"] == NodeState.SUCCEEDED]
    cancelled_cities = [nid for nid, n in city_nodes.items() if n["state"] == NodeState.CANCELLED]

    assert len(succeeded_cities) == QUORUM, (
        f"Exactly {QUORUM} city researchers should succeed; got {succeeded_cities}"
    )
    assert len(cancelled_cities) == len(CITIES) - QUORUM, (
        f"Remaining {len(CITIES) - QUORUM} cities should be cancelled; got {cancelled_cities}"
    )

    # Distill's source list must only reference quorum-approved nodes.
    distill_sources = snap.nodes["distill"]["input"]["sources"]
    for cancelled_id in cancelled_cities:
        assert cancelled_id not in distill_sources, (
            f"Cancelled node {cancelled_id!r} leaked into distill inputs: {distill_sources}"
        )


# ── Test 2: adversarial – late SUCCEEDED result from cancelled node ───────────

@pytest.mark.asyncio
async def test_adversarial_late_result_from_cancelled_node_is_rejected(tmp_path):
    """
    BEFORE FIX: record_outcome would silently overwrite state if the guard was absent.
    AFTER FIX:  record_outcome raises GraphMutationError (rowcount == 0 because the
                SQL WHERE clause includes AND state='running').

    We simulate the attack by manually calling record_outcome on a node that was
    set to CANCELLED by the quorum patch before the stale coroutine could complete.
    """
    store = GraphStore(tmp_path / "graph.db")
    planner = SpeculativeQuorumPlanner()

    # Run to completion so quorum patch has been applied.
    report = await LiveGraphExecutor(store, planner, SKILLS, max_workers=3).run("quorum-attack")
    assert report.finished

    snap = store.snapshot("quorum-attack")
    cancelled_cities = [nid for nid, n in snap.nodes.items()
                        if nid.startswith("res_") and n["state"] == NodeState.CANCELLED]
    assert cancelled_cities, "Need at least one cancelled node to test the attack."

    victim = cancelled_cities[0]

    # ── ATTACK: stale coroutine tries to record SUCCEEDED on a CANCELLED node.
    with pytest.raises(GraphMutationError):
        store.record_outcome("quorum-attack", victim, success=True,
                             payload={"city": "AttackPayload", "population": "999M"})

    # State must still be CANCELLED after the rejected attack.
    assert store.node_state("quorum-attack", victim) == NodeState.CANCELLED, (
        f"Node {victim!r} was mutated to SUCCEEDED by late result – invariant violated!"
    )


# ── Test 3: downstream isolation after cancellation ──────────────────────────

@pytest.mark.asyncio
async def test_cancelled_node_result_absent_from_distill_inputs(tmp_path):
    """Distill's source list must never contain the cancelled researcher id."""
    store = GraphStore(tmp_path / "graph.db")
    await LiveGraphExecutor(store, SpeculativeQuorumPlanner(), SKILLS, max_workers=3).run("quorum-isolation")

    snap = store.snapshot("quorum-isolation")
    cancelled = [nid for nid, n in snap.nodes.items()
                 if nid.startswith("res_") and n["state"] == NodeState.CANCELLED]
    distill_sources = snap.nodes["distill"]["input"]["sources"]

    for nid in cancelled:
        assert nid not in distill_sources, (
            f"Cancelled node {nid!r} found in distill sources {distill_sources}"
        )
