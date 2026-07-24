from __future__ import annotations

import asyncio
import json

import pytest

from s13code.core.live_graph import (
    QUORUM_K,
    SPECULATION_GROUP,
    GraphPatch,
    GraphSnapshot,
    GraphStore,
    LiveGraphExecutor,
    TaskSpec,
    evaluate_quorum,
)


def _snapshot(states: dict[str, str], *, quorum_values: dict[str, object] | None = None) -> GraphSnapshot:
    quorum_values = quorum_values or {node_id: 2 for node_id in states}
    return GraphSnapshot(
        "run",
        False,
        {
            node_id: {
                "id": node_id,
                "skill": "worker",
                "input": {},
                "metadata": {SPECULATION_GROUP: "group", QUORUM_K: quorum_values[node_id]},
                "state": state,
                "result": {"node": node_id} if state == "succeeded" else None,
            }
            for node_id, state in states.items()
        },
        (),
    )


def test_completion_quorum_waits_below_k() -> None:
    decision = evaluate_quorum(
        _snapshot({"spec_a": "succeeded", "spec_b": "running", "spec_c": "pending"}),
        "group",
    )

    assert not decision.satisfied
    assert decision.winners == ()
    assert decision.losers == ()
    assert not decision.exhausted


def test_completion_quorum_selects_exactly_k_and_cancellable_losers() -> None:
    decision = evaluate_quorum(
        _snapshot({"spec_c": "running", "spec_b": "succeeded", "spec_a": "succeeded"}),
        "group",
    )

    assert decision.satisfied
    assert decision.winners == ("spec_a", "spec_b")
    assert decision.losers == ("spec_c",)
    assert not decision.exhausted


def test_completion_quorum_is_exhausted_when_k_cannot_be_reached() -> None:
    decision = evaluate_quorum(
        _snapshot({"spec_a": "succeeded", "spec_b": "failed", "spec_c": "cancelled"}),
        "group",
    )

    assert not decision.satisfied
    assert decision.winners == ()
    assert decision.losers == ()
    assert decision.exhausted


def test_completion_quorum_exhausts_early_and_returns_cancellable_members() -> None:
    decision = evaluate_quorum(
        _snapshot({"spec_a": "failed", "spec_b": "failed", "spec_c": "running"}),
        "group",
    )

    assert not decision.satisfied
    assert decision.winners == ()
    assert decision.losers == ("spec_c",)
    assert decision.exhausted


@pytest.mark.parametrize(
    ("graph", "group", "message"),
    [
        (GraphSnapshot("run", False, {}, ()), "missing", "has no members"),
        (
            _snapshot(
                {"spec_a": "pending", "spec_b": "pending"},
                quorum_values={"spec_a": 1, "spec_b": 2},
            ),
            "group",
            "inconsistent",
        ),
        (
            _snapshot({"spec_a": "pending"}, quorum_values={"spec_a": True}),
            "group",
            "must be an integer",
        ),
        (
            _snapshot(
                {"spec_a": "pending", "spec_b": "pending"},
                quorum_values={"spec_a": 3, "spec_b": 3},
            ),
            "group",
            "between one",
        ),
    ],
)
def test_completion_quorum_rejects_invalid_policies(
    graph: GraphSnapshot, group: str, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        evaluate_quorum(graph, group)


class QuorumPlanner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []

    async def plan(self, graph: GraphSnapshot, event) -> GraphPatch:
        self.calls.append((event.kind, event.node_id))
        if event.kind == "run_started":
            metadata = {SPECULATION_GROUP: "group", QUORUM_K: 2}
            return GraphPatch(add=tuple(TaskSpec(f"spec_{suffix}", "worker", metadata=metadata)
                                        for suffix in ("a", "b", "c")))
        if event.node_id and event.node_id.startswith("spec_"):
            decision = evaluate_quorum(graph, "group")
            if decision.satisfied:
                return GraphPatch(
                    add=(TaskSpec("join", "worker"),),
                    connect=tuple((winner, "join") for winner in decision.winners),
                    cancel=decision.losers,
                    reason="completion quorum reached",
                )
            if decision.exhausted:
                return GraphPatch(finish=True, reason="completion quorum exhausted")
            return GraphPatch()
        if event.node_id == "join":
            return GraphPatch(finish=True, reason="join completed")
        return GraphPatch()


@pytest.mark.asyncio
async def test_quorum_join_is_created_only_after_k_durable_successes(tmp_path) -> None:
    loser_started = asyncio.Event()

    async def worker(task: TaskSpec) -> dict[str, str]:
        if task.id == "spec_c":
            loser_started.set()
            await asyncio.Event().wait()
        await loser_started.wait()
        return {"node": task.id}

    store = GraphStore(tmp_path / "graph.db")
    report = await asyncio.wait_for(
        LiveGraphExecutor(store, QuorumPlanner(), {"worker": worker}, max_workers=3).run("join-proof"),
        timeout=2,
    )

    assert report.finished
    events = store.events("join-proof")
    winner_sequences = [
        event.sequence
        for event in events
        if event.kind == "task_succeeded" and event.node_id in {"spec_a", "spec_b"}
    ]
    join_patch = next(event for event in events if event.kind == "graph_patched" and "join" in event.payload["add"])
    join_start = next(event for event in events if event.kind == "task_started" and event.node_id == "join")
    first_join_mention = next(
        event
        for event in events
        if event.node_id == "join" or "join" in event.payload.get("add", [])
    )
    assert len(winner_sequences) == 2
    assert join_patch.sequence > max(winner_sequences)
    assert join_start.sequence > join_patch.sequence
    assert first_join_mention == join_patch
    assert store.snapshot("join-proof").edges == (("spec_a", "join"), ("spec_b", "join"))


@pytest.mark.asyncio
async def test_same_tick_poisoned_loser_result_never_enters_durable_graph(tmp_path) -> None:
    release = asyncio.Event()
    all_started = asyncio.Event()
    started = 0

    async def worker(task: TaskSpec) -> dict[str, str]:
        nonlocal started
        if task.id == "join":
            return {"joined": "safe"}
        started += 1
        if started == 3:
            all_started.set()
        await release.wait()
        return {"value": "POISONED late result" if task.id == "spec_c" else task.id}

    store = GraphStore(tmp_path / "graph.db")
    planner = QuorumPlanner()
    running = asyncio.create_task(
        LiveGraphExecutor(store, planner, {"worker": worker}, max_workers=3).run("same-tick")
    )
    await asyncio.wait_for(all_started.wait(), timeout=2)
    release.set()
    report = await asyncio.wait_for(running, timeout=2)

    snapshot = store.snapshot("same-tick")
    assert report.finished
    assert snapshot.nodes["spec_c"]["state"] == "cancelled"
    assert snapshot.nodes["spec_c"]["result"] is None
    assert ("task_succeeded", "spec_c") not in planner.calls
    assert any(event.kind == "task_cancelled" and event.node_id == "spec_c"
               for event in store.events("same-tick"))
    assert not any(event.kind == "task_succeeded" and event.node_id == "spec_c"
                   for event in store.events("same-tick"))
    assert "POISONED" not in json.dumps([event.__dict__ for event in store.events("same-tick")])


@pytest.mark.asyncio
async def test_running_quorum_loser_observes_durable_cancellation_first(tmp_path) -> None:
    store = GraphStore(tmp_path / "graph.db")
    loser_started = asyncio.Event()
    loser_cancelled = asyncio.Event()
    cancellation_was_durable = False

    async def worker(task: TaskSpec) -> dict[str, str]:
        nonlocal cancellation_was_durable
        if task.id == "spec_c":
            loser_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancellation_was_durable = any(
                    event.kind == "task_cancelled" and event.node_id == "spec_c"
                    for event in store.events("running-loser")
                )
                loser_cancelled.set()
                raise
        if task.id.startswith("spec_"):
            await loser_started.wait()
        return {"node": task.id}

    report = await asyncio.wait_for(
        LiveGraphExecutor(store, QuorumPlanner(), {"worker": worker}, max_workers=3).run("running-loser"),
        timeout=2,
    )

    assert report.finished
    assert loser_cancelled.is_set()
    assert cancellation_was_durable
    assert store.node_state("running-loser", "spec_c") == "cancelled"
