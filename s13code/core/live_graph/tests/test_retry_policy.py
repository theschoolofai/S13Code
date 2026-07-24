"""Retry policy tests for the live graph executor.

Six tests total: five prove the policy mechanism (transient → retry,
permanent → no retry, cap on attempts, no-policy default, deterministic
ordering under parallelism) and one adversarial test proves the
cancellation-safety invariant — a scheduled retry never executes on a
node the planner has cancelled, and the store rejects any late positive
outcome that tries to slip past.
"""
from __future__ import annotations

import asyncio

import pytest

from s13code.core.live_graph import (
    GraphPatch,
    GraphStore,
    LiveGraphExecutor,
    NodeState,
    PermanentError,
    RetryPolicy,
    TaskSpec,
    TransientError,
)
from s13code.core.live_graph.store import GraphMutationError


class ScriptedPlanner:
    """Mirror of the planner used by the pre-existing live graph tests."""

    def __init__(self, script):
        self.script = script

    async def plan(self, graph, event):
        return self.script(graph, event)


def _event_kinds(store: GraphStore, run_id: str, node_id: str) -> list[str]:
    return [event.kind for event in store.events(run_id) if event.node_id == node_id]


@pytest.mark.asyncio
async def test_transient_error_retries_and_succeeds(tmp_path):
    """Two transient failures should be journalled and the third attempt succeeds."""
    attempts = {"count": 0}
    policy = RetryPolicy(max_attempts=3, backoff_ms=(1, 1))

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("flaky", "worker", retry_policy=policy),))
        return GraphPatch(finish=True, reason="done")

    async def worker(task):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise TransientError(f"blip #{attempts['count']}")
        return {"attempt": attempts["count"]}

    store = GraphStore(tmp_path / "graph.db")
    report = await LiveGraphExecutor(store, ScriptedPlanner(plan), {"worker": worker}).run("t1")

    assert report.finished
    assert attempts["count"] == 3
    assert store.node_state("t1", "flaky") == NodeState.SUCCEEDED
    kinds = _event_kinds(store, "t1", "flaky")
    # task_started → retry_scheduled → retry_scheduled → task_succeeded
    assert kinds == ["task_started", "task_retry_scheduled", "task_retry_scheduled", "task_succeeded"]
    retries = [event for event in store.events("t1") if event.kind == "task_retry_scheduled"]
    assert [event.payload["attempt"] for event in retries] == [1, 2]
    assert all(event.payload["error"].startswith("TransientError:") for event in retries)


@pytest.mark.asyncio
async def test_permanent_error_does_not_retry(tmp_path):
    """PermanentError vetoes retry even when the policy would otherwise allow it."""
    attempts = {"count": 0}
    policy = RetryPolicy(max_attempts=5, backoff_ms=(1,))

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("hard", "worker", retry_policy=policy),))
        return GraphPatch(finish=True)

    async def worker(task):
        attempts["count"] += 1
        raise PermanentError("do not retry")

    store = GraphStore(tmp_path / "graph.db")
    await LiveGraphExecutor(store, ScriptedPlanner(plan), {"worker": worker}).run("t2")

    assert attempts["count"] == 1
    assert store.node_state("t2", "hard") == NodeState.FAILED
    kinds = _event_kinds(store, "t2", "hard")
    assert kinds == ["task_started", "task_failed"]
    assert "task_retry_scheduled" not in kinds


@pytest.mark.asyncio
async def test_max_attempts_enforced(tmp_path):
    """A worker that always raises TransientError fails after exactly max_attempts."""
    attempts = {"count": 0}
    policy = RetryPolicy(max_attempts=3, backoff_ms=(1, 1))

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("stubborn", "worker", retry_policy=policy),))
        return GraphPatch(finish=True)

    async def worker(task):
        attempts["count"] += 1
        raise TransientError(f"blip #{attempts['count']}")

    store = GraphStore(tmp_path / "graph.db")
    await LiveGraphExecutor(store, ScriptedPlanner(plan), {"worker": worker}).run("t3")

    assert attempts["count"] == 3  # exactly max_attempts
    assert store.node_state("t3", "stubborn") == NodeState.FAILED
    kinds = _event_kinds(store, "t3", "stubborn")
    assert kinds == ["task_started", "task_retry_scheduled", "task_retry_scheduled", "task_failed"]


@pytest.mark.asyncio
async def test_no_policy_means_single_attempt(tmp_path):
    """A TaskSpec without a retry_policy fails on the first exception (backward compat)."""
    attempts = {"count": 0}

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("bare", "worker"),))  # no policy
        return GraphPatch(finish=True)

    async def worker(task):
        attempts["count"] += 1
        raise TransientError("would-be transient, ignored without a policy")

    store = GraphStore(tmp_path / "graph.db")
    await LiveGraphExecutor(store, ScriptedPlanner(plan), {"worker": worker}).run("t4")

    assert attempts["count"] == 1
    assert store.node_state("t4", "bare") == NodeState.FAILED
    kinds = _event_kinds(store, "t4", "bare")
    assert kinds == ["task_started", "task_failed"]


@pytest.mark.asyncio
async def test_retry_events_ordered_deterministically_under_parallelism(tmp_path):
    """Two parallel retrying tasks: per-node retry events precede that node's terminal event."""
    a_ready = asyncio.Event()
    b_ready = asyncio.Event()
    attempts = {"a": 0, "b": 0}
    policy = RetryPolicy(max_attempts=2, backoff_ms=(1,))

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(
                TaskSpec("a", "worker", retry_policy=policy),
                TaskSpec("b", "worker", retry_policy=policy),
            ))
        succeeded = [node for node in graph.nodes.values() if node["state"] == "succeeded"]
        if len(succeeded) == 2:
            return GraphPatch(finish=True)
        return GraphPatch()

    async def worker(task):
        attempts[task.id] += 1
        if attempts[task.id] == 1:
            # Cross-await so both tasks are known to enter the retry loop
            # before either resumes past the first backoff.
            (a_ready if task.id == "a" else b_ready).set()
            await (b_ready if task.id == "a" else a_ready).wait()
            raise TransientError("first attempt")
        return {"task": task.id}

    store = GraphStore(tmp_path / "graph.db")
    report = await LiveGraphExecutor(store, ScriptedPlanner(plan), {"worker": worker},
                                     max_workers=2).run("t5")

    assert report.finished
    # Per-node ordering: for each node the retry event precedes the terminal event.
    for node_id in ("a", "b"):
        kinds = _event_kinds(store, "t5", node_id)
        assert kinds == ["task_started", "task_retry_scheduled", "task_succeeded"], \
            f"unexpected event order for {node_id}: {kinds}"


@pytest.mark.asyncio
async def test_late_retry_after_cancel_is_dropped(tmp_path):
    """Adversarial: a retry scheduled during backoff must not execute or leak after cancel.

    Attack surface:
      - ``flaky`` raises TransientError on attempt 1 → executor journals a
        ``task_retry_scheduled`` event and enters the backoff sleep.
      - Meanwhile ``canceller`` completes; the planner cancels ``flaky``.
      - The retry loop must not start attempt 2, and no ``task_succeeded``
        event may ever appear for ``flaky``.  The store's ``record_outcome``
        guard is verified as a defense-in-depth against a late positive
        payload sneaking past the retry loop's own CANCELLED check.
    """
    flaky_calls = {"count": 0}
    canceller_may_proceed = asyncio.Event()

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(
                TaskSpec("flaky", "worker",
                         retry_policy=RetryPolicy(max_attempts=3, backoff_ms=(50, 50))),
                TaskSpec("canceller", "worker"),
            ))
        if event.node_id == "canceller" and event.kind == "task_succeeded":
            return GraphPatch(cancel=("flaky",), finish=True,
                              reason="sibling outcome invalidates flaky")
        return GraphPatch()

    async def worker(task):
        if task.id == "flaky":
            flaky_calls["count"] += 1
            if flaky_calls["count"] == 1:
                raise TransientError("simulated network blip")
            # Reaching attempt 2 means the retry leaked past cancellation:
            return {"leaked": True, "attempt": flaky_calls["count"]}
        if task.id == "canceller":
            # Wait until flaky's retry event is journalled so cancellation
            # arrives deterministically *during* the backoff window.
            await canceller_may_proceed.wait()
            return {"task": "canceller"}
        return {}

    store = GraphStore(tmp_path / "graph.db")
    # Observe the retry event so the canceller releases exactly when flaky
    # has committed to sleeping for the backoff.  This wraps the private
    # _event helper without touching the store's public surface.
    original_event = store._event
    def observing_event(run_id, kind, node_id, payload):
        result = original_event(run_id, kind, node_id, payload)
        if kind == "task_retry_scheduled" and node_id == "flaky":
            canceller_may_proceed.set()
        return result
    store._event = observing_event

    runner = LiveGraphExecutor(store, ScriptedPlanner(plan), {"worker": worker}, max_workers=2)
    report = await asyncio.wait_for(runner.run("adv"), timeout=1.0)

    # 1. The retry loop did NOT re-invoke the flaky worker.
    assert flaky_calls["count"] == 1, (
        f"cancelled retry executed a late attempt: flaky_calls={flaky_calls['count']}"
    )
    # 2. The node is CANCELLED, not SUCCEEDED or FAILED.
    assert store.node_state("adv", "flaky") == NodeState.CANCELLED
    # 3. The event journal shows retry_scheduled precedes cancellation and
    #    no task_succeeded event exists for flaky.
    flaky_kinds = _event_kinds(store, "adv", "flaky")
    assert "task_retry_scheduled" in flaky_kinds
    assert "task_cancelled" in flaky_kinds
    assert "task_succeeded" not in flaky_kinds
    assert flaky_kinds.index("task_retry_scheduled") < flaky_kinds.index("task_cancelled")
    # 4. Defense-in-depth: even if the retry loop's guard were removed, the
    #    store's outcome guard would still refuse a late positive outcome.
    with pytest.raises(GraphMutationError):
        store.record_outcome("adv", "flaky", True, {"leaked": "attempt after cancel"})
    # 5. And the graph finished cleanly via the canceller.
    assert report.finished


@pytest.mark.asyncio
async def test_retry_loop_bails_when_store_marks_cancelled_out_of_band(tmp_path):
    """Adversarial: prove the retry loop's own ``NodeState.CANCELLED`` guard.

    The prior test relies on asyncio task cancellation to interrupt the
    backoff sleep. This test targets the exact race window that guard
    defends: the store is marked CANCELLED *while the backoff sleep
    completes normally*, so the retry loop must observe the store state
    itself before launching another attempt.

    Simulation: an event observer marks the node CANCELLED via a raw
    store update at the moment the ``task_retry_scheduled`` event is
    journalled. The sleep is ``backoff_ms=0`` so it returns without an
    asyncio cancellation. Only the retry loop's ``store.node_state``
    check prevents attempt 2 from firing.
    """
    flaky_calls = {"count": 0}
    external_cancel_applied = asyncio.Event()

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("flaky", "worker",
                retry_policy=RetryPolicy(max_attempts=3, backoff_ms=(0,))),))
        # Once flaky reaches a terminal state (cancelled), wrap up.
        if event.node_id == "flaky":
            return GraphPatch(finish=True)
        return GraphPatch()

    async def worker(task):
        flaky_calls["count"] += 1
        if flaky_calls["count"] == 1:
            raise TransientError("simulated blip")
        # If we ever reach attempt 2, the retry loop failed to observe
        # the out-of-band cancellation.
        return {"leaked": True, "attempt": flaky_calls["count"]}

    store = GraphStore(tmp_path / "graph.db")
    original_event = store._event
    def observing_event(run_id, kind, node_id, payload):
        result = original_event(run_id, kind, node_id, payload)
        if kind == "task_retry_scheduled" and node_id == "flaky":
            # Simulate an external cancellation path: mark CANCELLED in
            # the store without going through apply_patch/planner. The
            # executor's outer loop will only learn about it via the
            # retry loop's own state check.
            store.db.execute("UPDATE nodes SET state=? WHERE run_id=? AND id=?",
                             (NodeState.CANCELLED, run_id, node_id))
            store.db.commit()
            external_cancel_applied.set()
        return result
    store._event = observing_event

    runner = LiveGraphExecutor(store, ScriptedPlanner(plan), {"worker": worker}, max_workers=1)
    # The retry loop bails via CancelledError; the executor's outer loop
    # observes the empty in-flight set and returns without recording an
    # outcome for flaky. The run does not "finish" (no finish patch) but
    # neither does it hang: flaky is stuck in CANCELLED and there is no
    # more ready work.
    report = await asyncio.wait_for(runner.run("adv2"), timeout=1.0)

    assert external_cancel_applied.is_set()
    assert flaky_calls["count"] == 1, (
        f"retry loop ignored out-of-band cancellation: flaky_calls={flaky_calls['count']}"
    )
    assert not report.finished
    assert store.node_state("adv2", "flaky") == NodeState.CANCELLED
    flaky_kinds = _event_kinds(store, "adv2", "flaky")
    assert flaky_kinds == ["task_started", "task_retry_scheduled"]
    assert "task_succeeded" not in flaky_kinds
    assert "task_failed" not in flaky_kinds
