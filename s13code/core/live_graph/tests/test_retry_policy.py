"""Transient/permanent retry policy and the adversarial permanent-retry attack."""

from __future__ import annotations

import asyncio

import pytest

from s13code.core.live_graph import (
    GraphMutationError,
    GraphPatch,
    GraphStore,
    LiveGraphExecutor,
    PermanentSkillError,
    TaskSpec,
    TransientSkillError,
)


class ScriptedPlanner:
    def __init__(self, script):
        self.script = script
        self.calls = []

    async def plan(self, graph, event):
        self.calls.append((event.kind, event.node_id, event.payload.get("failure_class")))
        return self.script(graph, event)


@pytest.mark.asyncio
async def test_transient_failure_retries_same_task_id(tmp_path):
    attempts = {"fetch_quote": 0}

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(
                add=(TaskSpec("fetch_quote", "worker", {}, {"max_attempts": 3}),),
                reason="first frontier",
            )
        if event.node_id == "fetch_quote" and event.kind == "task_failed":
            assert event.payload["failure_class"] == "transient"
            return GraphPatch(retry=("fetch_quote",), reason="retry transient vendor blip")
        if event.node_id == "fetch_quote" and event.kind == "task_succeeded":
            return GraphPatch(finish=True, reason="quote recovered")
        return GraphPatch()

    async def worker(task):
        attempts[task.id] += 1
        if attempts[task.id] == 1:
            raise TransientSkillError("timeout")
        return {"price": 72000, "attempt": attempts[task.id]}

    store = GraphStore(tmp_path / "retry.db")
    report = await LiveGraphExecutor(store, ScriptedPlanner(plan), {"worker": worker}).run("retry-ok")
    assert report.finished
    assert attempts["fetch_quote"] == 2
    assert store.snapshot("retry-ok").nodes["fetch_quote"]["result"]["price"] == 72000
    kinds = [event.kind for event in store.events("retry-ok")]
    assert kinds.count("task_failed") == 1
    assert kinds.count("task_retried") == 1
    assert kinds.count("task_succeeded") == 1


@pytest.mark.asyncio
async def test_future_recommend_absent_until_quote_succeeds(tmp_path):
    """Prove the recommend node does not exist before its quote input lands."""
    saw_recommend_before_success = False

    def plan(graph, event):
        nonlocal saw_recommend_before_success
        if "recommend" in graph.nodes and event.kind != "task_succeeded":
            saw_recommend_before_success = True
        if event.kind == "run_started":
            return GraphPatch(
                add=(
                    TaskSpec("fetch_quote", "worker", {}, {"max_attempts": 3, "agent": "vendor_quote"}),
                    TaskSpec("hold_inventory", "hold", {}, {"agent": "inventory_hold"}),
                ),
                reason="quote plus speculative hold",
            )
        if event.node_id == "fetch_quote" and event.kind == "task_failed":
            return GraphPatch(retry=("fetch_quote",), reason="retry blip")
        if event.node_id == "fetch_quote" and event.kind == "task_succeeded":
            assert "recommend" not in graph.nodes
            cancel = ("hold_inventory",) if graph.nodes["hold_inventory"]["state"] in {
                "pending", "running", "waiting",
            } else ()
            return GraphPatch(
                add=(TaskSpec("recommend", "worker", {}, {"agent": "quote_recommender"}),),
                connect=(("fetch_quote", "recommend"),),
                cancel=cancel,
                reason="expand only after quote",
            )
        if event.node_id == "recommend":
            return GraphPatch(finish=True, reason="done")
        return GraphPatch()

    quote_tries = {"n": 0}

    async def worker(task):
        if task.id == "fetch_quote":
            quote_tries["n"] += 1
            if quote_tries["n"] == 1:
                raise TransientSkillError("blip")
            return {"sku": "SKU-1", "price_inr": 72000}
        return {"answer": "recommend Framework at 72000"}

    async def hold(_task):
        await asyncio.sleep(0.05)
        return {"held": True}

    store = GraphStore(tmp_path / "expand.db")
    report = await LiveGraphExecutor(
        store, ScriptedPlanner(plan), {"worker": worker, "hold": hold}, max_workers=2,
    ).run("expand-after-quote")
    assert report.finished
    assert not saw_recommend_before_success
    assert store.snapshot("expand-after-quote").nodes["hold_inventory"]["state"] == "cancelled"
    assert "recommend" in store.snapshot("expand-after-quote").nodes


@pytest.mark.asyncio
async def test_cancelled_hold_late_result_does_not_enter_graph(tmp_path):
    hold_started = asyncio.Event()
    allow_hold_finish = asyncio.Event()
    hold_finished = asyncio.Event()

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(
                add=(
                    TaskSpec("fetch_quote", "quote", {}, {"max_attempts": 2}),
                    TaskSpec("hold_inventory", "hold", {}),
                ),
            )
        if event.node_id == "fetch_quote" and event.kind == "task_failed":
            if event.payload.get("failure_class") == "transient":
                return GraphPatch(retry=("fetch_quote",), reason="one blip")
            return GraphPatch(
                cancel=("hold_inventory",),
                finish=True,
                reason="permanent failure cancels speculative hold",
            )
        if event.node_id == "fetch_quote" and event.kind == "task_succeeded":
            return GraphPatch(cancel=("hold_inventory",), finish=True, reason="quote wins")
        return GraphPatch()

    tries = {"n": 0}

    async def quote(_task):
        tries["n"] += 1
        if tries["n"] == 1:
            await hold_started.wait()
            raise TransientSkillError("blip")
        raise PermanentSkillError("SKU gone")

    async def hold(_task):
        hold_started.set()
        try:
            await allow_hold_finish.wait()
        except asyncio.CancelledError:
            hold_finished.set()
            raise
        hold_finished.set()
        return {"held": True, "leaked": True}

    store = GraphStore(tmp_path / "cancel.db")
    running = asyncio.create_task(
        LiveGraphExecutor(
            store, ScriptedPlanner(plan), {"quote": quote, "hold": hold}, max_workers=2,
        ).run("late-hold")
    )
    await asyncio.wait_for(hold_started.wait(), timeout=0.5)
    # Let the permanent failure cancel the hold, then try to deliver a late result.
    await asyncio.sleep(0.05)
    allow_hold_finish.set()
    report = await asyncio.wait_for(running, timeout=1.0)
    assert report.finished
    snap = store.snapshot("late-hold")
    assert snap.nodes["hold_inventory"]["state"] == "cancelled"
    assert snap.nodes["hold_inventory"]["result"] is None
    assert not any(
        event.kind == "task_succeeded" and event.node_id == "hold_inventory"
        for event in store.events("late-hold")
    )


def test_adversarial_permanent_retry_rejected_after_fix(tmp_path):
    """Before the fix, a blind PENDING reset could re-arm a permanent failure.

    After the fix, ``GraphPatch.retry`` on a permanent failure raises and the
    node stays failed so speculative work cannot be revived through that path.
    """
    store = GraphStore(tmp_path / "adv.db")
    store.start("adv-permanent")
    started = store.latest_event("adv-permanent")
    assert started is not None
    store.apply_patch(
        "adv-permanent",
        GraphPatch(
            add=(
                TaskSpec("fetch_quote", "worker", {}, {"max_attempts": 3}),
                TaskSpec("hold_inventory", "hold", {}),
            ),
            reason="frontier",
        ),
        trigger_event=started.sequence,
    )
    ready = store.ready("adv-permanent", limit=2)
    store.mark_running("adv-permanent", ready)
    failed = store.record_outcome(
        "adv-permanent", "fetch_quote", False,
        {"error": "SKU gone", "failure_class": "permanent"},
    )

    # --- historical attack (pre-fix behaviour): blind re-arm to pending ---
    with store.db:
        store.db.execute(
            "UPDATE nodes SET state='pending', result_json=NULL WHERE run_id=? AND id=?",
            ("adv-permanent", "fetch_quote"),
        )
    assert store.node_state("adv-permanent", "fetch_quote") == "pending"
    # Restore the durable failed state so the real API can be attacked next.
    with store.db:
        store.db.execute(
            "UPDATE nodes SET state='failed', result_json=? WHERE run_id=? AND id=?",
            (
                '{"error": "SKU gone", "failure_class": "permanent"}',
                "adv-permanent",
                "fetch_quote",
            ),
        )

    # --- after fix: retry of a permanent failure is rejected ---
    with pytest.raises(GraphMutationError, match="transient"):
        store.apply_patch(
            "adv-permanent",
            GraphPatch(retry=("fetch_quote",), reason="adversarial permanent retry"),
            trigger_event=failed.sequence,
        )
    assert store.node_state("adv-permanent", "fetch_quote") == "failed"
    assert store.snapshot("adv-permanent").nodes["fetch_quote"]["result"]["failure_class"] == "permanent"


def test_adversarial_retry_after_max_attempts_rejected(tmp_path):
    store = GraphStore(tmp_path / "max.db")
    store.start("max-attempts")
    started = store.latest_event("max-attempts")
    assert started is not None
    store.apply_patch(
        "max-attempts",
        GraphPatch(add=(TaskSpec("fetch_quote", "worker", {}, {"max_attempts": 1}),)),
        trigger_event=started.sequence,
    )
    ready = store.ready("max-attempts", limit=1)
    store.mark_running("max-attempts", ready)
    failed = store.record_outcome(
        "max-attempts", "fetch_quote", False,
        {"error": "timeout", "failure_class": "transient"},
    )
    node = store.snapshot("max-attempts").nodes["fetch_quote"]
    assert node["metadata"]["attempts"] == 1
    with pytest.raises(GraphMutationError, match="retry exhausted"):
        store.apply_patch(
            "max-attempts",
            GraphPatch(retry=("fetch_quote",), reason="over budget"),
            trigger_event=failed.sequence,
        )
    assert store.node_state("max-attempts", "fetch_quote") == "failed"


@pytest.mark.asyncio
async def test_unclassified_exception_defaults_to_permanent(tmp_path):
    async def boom(_task):
        raise RuntimeError("surprise")

    def safe_plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("x", "boom", {}, {"max_attempts": 3}),))
        if event.kind == "task_failed":
            assert event.payload["failure_class"] == "permanent"
            return GraphPatch(reason="leave failed node inspectable")
        return GraphPatch()

    store = GraphStore(tmp_path / "unclassified.db")
    report = await LiveGraphExecutor(store, ScriptedPlanner(safe_plan), {"boom": boom}).run("unclassified")
    assert not report.finished
    failed = next(e for e in store.events("unclassified") if e.kind == "task_failed")
    assert failed.payload["failure_class"] == "permanent"
    with pytest.raises(GraphMutationError, match="transient"):
        store.apply_patch(
            "unclassified",
            GraphPatch(retry=("x",), reason="launder"),
            trigger_event=failed.sequence + 1000,
        )
