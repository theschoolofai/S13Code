import asyncio

import pytest

from s13code.core.live_graph import GraphPatch, GraphStore, LiveGraphExecutor, TaskSpec
from s13code.core.live_graph.store import GraphMutationError


class ScriptedPlanner:
    def __init__(self, script):
        self.script = script
        self.calls = []

    async def plan(self, graph, event):
        self.calls.append((event.kind, event.node_id, tuple(graph.nodes)))
        return self.script(graph, event)


@pytest.mark.asyncio
async def test_expands_only_after_real_outcome(tmp_path):
    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("research", "worker"),), reason="first frontier")
        if event.node_id == "research":
            assert event.payload == {"answer": "evidence"}
            return GraphPatch(add=(TaskSpec("verify", "worker"),), connect=(("research", "verify"),), reason="evidence changed frontier")
        return GraphPatch(finish=True, reason="verified")

    async def worker(task):
        return {"answer": "evidence" if task.id == "research" else "verified"}

    store = GraphStore(tmp_path / "graph.db")
    runner = LiveGraphExecutor(store, ScriptedPlanner(plan), {"worker": worker})
    report = await runner.run("expansion")
    assert report.finished and report.executed == ("research", "verify")
    patches = [e for e in store.events("expansion") if e.kind == "graph_patched"]
    assert patches[1].payload["add"] == ["verify"]


@pytest.mark.asyncio
async def test_planner_cancels_future_work_after_outcome(tmp_path):
    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("choose", "worker"), TaskSpec("obsolete", "worker")),
                              connect=(("choose", "obsolete"),))
        if event.node_id == "choose":
            return GraphPatch(cancel=("obsolete",), finish=True, reason="outcome made it unnecessary")
        raise AssertionError("cancelled task ran")

    async def worker(task): return {"choice": "done"}
    store = GraphStore(tmp_path / "graph.db")
    report = await LiveGraphExecutor(store, ScriptedPlanner(plan), {"worker": worker}).run("cancel")
    assert report.executed == ("choose",)
    assert store.snapshot("cancel").nodes["obsolete"]["state"] == "cancelled"


@pytest.mark.asyncio
async def test_ready_independent_tasks_run_bounded_concurrently(tmp_path):
    active = 0
    peak = 0
    lock = asyncio.Lock()

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("a", "worker"), TaskSpec("b", "worker"), TaskSpec("c", "worker")))
        if len([n for n in graph.nodes.values() if n["state"] == "succeeded"]) == 3:
            return GraphPatch(finish=True)
        return GraphPatch()

    async def worker(task):
        nonlocal active, peak
        async with lock:
            active += 1; peak = max(peak, active)
        await asyncio.sleep(0.02)
        async with lock: active -= 1
        return {"task": task.id}

    store = GraphStore(tmp_path / "graph.db")
    report = await LiveGraphExecutor(store, ScriptedPlanner(plan), {"worker": worker}, max_workers=2).run("parallel")
    assert report.finished and peak == 2
    assert set(report.executed) == {"a", "b", "c"}


@pytest.mark.asyncio
async def test_resume_preserves_successful_nodes(tmp_path):
    counts = {"first": 0, "second": 0}
    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("first", "worker"), TaskSpec("second", "worker")), connect=(("first", "second"),))
        if event.node_id == "second": return GraphPatch(finish=True)
        return GraphPatch()
    async def worker(task):
        counts[task.id] += 1
        return {"task": task.id}

    store = GraphStore(tmp_path / "graph.db")
    runner = LiveGraphExecutor(store, ScriptedPlanner(plan), {"worker": worker})
    partial = await runner.run("resume", max_completed=1)
    assert not partial.finished and counts == {"first": 1, "second": 0}
    done = await runner.run("resume", resume=True)
    assert done.finished and counts == {"first": 1, "second": 1}


@pytest.mark.asyncio
async def test_fast_outcome_expands_before_slow_sibling_finishes(tmp_path):
    fast_done = asyncio.Event()
    allow_slow_to_finish = asyncio.Event()
    expanded = asyncio.Event()

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("fast", "worker"), TaskSpec("slow", "worker")))
        if event.node_id == "fast":
            return GraphPatch(add=(TaskSpec("follow_up", "worker"),), connect=(("fast", "follow_up"),))
        if event.node_id == "follow_up":
            expanded.set()
            return GraphPatch()
        if event.node_id == "slow":
            return GraphPatch(finish=True)
        return GraphPatch()

    async def worker(task):
        if task.id == "fast":
            fast_done.set()
            return {"task": "fast"}
        if task.id == "slow":
            await allow_slow_to_finish.wait()
            return {"task": "slow"}
        return {"task": "follow_up"}

    store = GraphStore(tmp_path / "graph.db")
    runner = LiveGraphExecutor(store, ScriptedPlanner(plan), {"worker": worker}, max_workers=2)
    running = asyncio.create_task(runner.run("first-completion"))
    await asyncio.wait_for(fast_done.wait(), timeout=0.2)
    await asyncio.wait_for(expanded.wait(), timeout=0.2)
    assert store.node_state("first-completion", "slow") == "running"
    allow_slow_to_finish.set()
    report = await asyncio.wait_for(running, timeout=0.2)
    assert report.finished


@pytest.mark.asyncio
async def test_planner_cancels_running_sibling(tmp_path):
    slow_started = asyncio.Event()
    slow_cancelled = asyncio.Event()

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("decide", "worker"), TaskSpec("obsolete", "worker")))
        if event.node_id == "decide":
            return GraphPatch(cancel=("obsolete",), finish=True, reason="decision made sibling obsolete")
        return GraphPatch()

    async def worker(task):
        if task.id == "obsolete":
            slow_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                slow_cancelled.set()
                raise
        await slow_started.wait()
        return {"decision": "cancel sibling"}

    store = GraphStore(tmp_path / "graph.db")
    report = await asyncio.wait_for(
        LiveGraphExecutor(store, ScriptedPlanner(plan), {"worker": worker}, max_workers=2).run("cancel-running"),
        timeout=0.3,
    )
    assert report.finished
    assert store.node_state("cancel-running", "obsolete") == "cancelled"
    assert slow_cancelled.is_set()
    assert any(event.kind == "task_cancelled" and event.node_id == "obsolete"
               for event in store.events("cancel-running"))


def test_record_outcome_rejects_a_result_for_an_already_cancelled_node(tmp_path):
    """A speculative-race winner's patch cancels its sibling in the same
    transaction the winner's own outcome is recorded in. If that sibling's
    worker had *already* computed a real result — the exact same-tick race
    the live executor's own `state == CANCELLED: continue` guard exists to
    handle (core.py) — the store itself must independently refuse to let
    that late result overwrite the cancelled node. This tests the
    persistence-layer half of that guarantee directly, with no dependence
    on asyncio scheduling order.
    """
    store = GraphStore(tmp_path / "graph.db")
    store.start("race")
    started = store.latest_event("race")
    assert started is not None
    store.apply_patch("race", GraphPatch(add=(TaskSpec("a", "worker"), TaskSpec("b", "worker"))),
                      trigger_event=started.sequence)
    store.mark_running("race", store.ready("race", limit=2))

    # "a" finishes for real; in reaction, the planner cancels "b" — exactly
    # what DeterministicPlanner's race_fetch branch does on a winning fetch.
    won = store.record_outcome("race", "a", True, {"real_value": "A"})
    store.apply_patch("race", GraphPatch(cancel=("b",), reason="a won the race"), trigger_event=won.sequence)
    assert store.node_state("race", "b") == "cancelled"

    # "b"'s worker had already produced a real value before the cancel
    # landed. The store must refuse to record it, not silently accept it.
    with pytest.raises(GraphMutationError):
        store.record_outcome("race", "b", True, {"real_value": "B, computed too late"})
    assert store.snapshot("race").nodes["b"]["result"] is None
    assert not any(event.kind == "task_succeeded" and event.node_id == "b" for event in store.events("race"))


@pytest.mark.asyncio
async def test_resume_replays_outcome_that_crashed_before_its_patch(tmp_path):
    """The outcome is durable first; its missing patch is recovered once."""
    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("first", "worker"),))
        if event.node_id == "first":
            return GraphPatch(add=(TaskSpec("second", "worker"),), connect=(("first", "second"),))
        if event.node_id == "second":
            return GraphPatch(finish=True)
        return GraphPatch()

    async def worker(task): return {"task": task.id}
    store = GraphStore(tmp_path / "graph.db")
    planner = ScriptedPlanner(plan)
    store.start("crash-gap")
    started = store.latest_event("crash-gap")
    assert started is not None
    store.apply_patch("crash-gap", plan(store.snapshot("crash-gap"), started), trigger_event=started.sequence)
    first = store.ready("crash-gap", limit=1)
    store.mark_running("crash-gap", first)
    outcome = store.record_outcome("crash-gap", "first", True, {"task": "first"})
    assert [event.sequence for event in store.pending_planner_events("crash-gap")] == [outcome.sequence]

    done = await LiveGraphExecutor(store, planner, {"worker": worker}).run("crash-gap", resume=True)
    assert done.finished and done.executed == ("second",)
    assert store.pending_planner_events("crash-gap") == []
    assert len([event for event in store.events("crash-gap") if event.kind == "graph_patched" and event.payload["trigger_event"] == outcome.sequence]) == 1
