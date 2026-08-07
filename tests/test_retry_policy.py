"""Part 2 & 3: Retry policy that distinguishes transient from permanent failure.

Proves:
- Transient failures (TimeoutError, ConnectionError) are retried up to max_retries
- Permanent failures (ValueError, PermissionError) fail immediately without retry
- Future nodes do not exist before their inputs complete
- Cancelled work does not leak a late result into the graph
- Retry metadata tracks attempt count and error classification
- The adversarial case: a result arriving after cancellation is discarded
"""
from __future__ import annotations

import asyncio

import pytest

from s13code.core.live_graph import (
    GraphPatch,
    GraphStore,
    LiveGraphExecutor,
    RetryPolicy,
    TaskSpec,
)
from s13code.runtime import RetryAwarePlanner


# ── Unit tests for RetryPolicy ──────────────────────────────────────


def test_timeout_is_transient():
    policy = RetryPolicy()
    assert policy.is_transient("TimeoutError: connection timed out") is True


def test_connection_error_is_transient():
    policy = RetryPolicy()
    assert policy.is_transient("ConnectionError: refused") is True


def test_rate_limit_429_is_transient():
    policy = RetryPolicy()
    assert policy.is_transient("RateLimitError: 429 Too Many Requests") is True


def test_503_is_transient():
    policy = RetryPolicy()
    assert policy.is_transient("503 Service Unavailable") is True


def test_value_error_is_permanent():
    policy = RetryPolicy()
    assert policy.is_transient("ValueError: invalid input format") is False


def test_permission_error_is_permanent():
    policy = RetryPolicy()
    assert policy.is_transient("PermissionError: access denied to /etc/shadow") is False


def test_404_is_permanent():
    policy = RetryPolicy()
    assert policy.is_transient("404 Not Found") is False


def test_auth_error_is_permanent():
    policy = RetryPolicy()
    assert policy.is_transient("AuthenticationError: invalid token") is False


def test_unknown_error_defaults_to_transient():
    policy = RetryPolicy()
    assert policy.is_transient("SomeNewExceptionType: unexpected") is True


# ── Integration tests: retry planner with live graph ────────────────


class ScriptedPlanner:
    def __init__(self, script):
        self.script = script
        self.calls = []

    async def plan(self, graph, event):
        self.calls.append((event.kind, event.node_id))
        return self.script(graph, event)


@pytest.mark.asyncio
async def test_transient_failure_retries_and_succeeds(tmp_path):
    """A task that fails transiently is retried, and the retry succeeds."""
    attempt = {"count": 0}

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("fetch", "fetch_url", {"url": "https://example.com"}),),
                              reason="start fetch")
        if event.node_id and event.node_id.startswith("fetch") and event.kind == "task_succeeded":
            return GraphPatch(finish=True, reason="fetch succeeded")
        return GraphPatch()

    async def worker(task):
        attempt["count"] += 1
        if attempt["count"] == 1:
            raise TimeoutError("connection timed out")
        return {"url": "https://example.com", "text": "fetched content"}

    store = GraphStore(tmp_path / "graph.db")
    inner = ScriptedPlanner(plan)
    planner = RetryAwarePlanner(inner, RetryPolicy(max_retries=2))
    report = await LiveGraphExecutor(store, planner, {"fetch_url": worker}).run("retry-ok")

    assert report.finished
    assert attempt["count"] == 2
    snapshot = store.snapshot("retry-ok")
    assert snapshot.nodes["fetch"]["state"] == "failed"
    assert snapshot.nodes["fetch_retry_1"]["state"] == "succeeded"
    assert snapshot.nodes["fetch_retry_1"]["metadata"]["retry_attempt"] == 1
    assert snapshot.nodes["fetch_retry_1"]["metadata"]["error_class"] == "transient"


@pytest.mark.asyncio
async def test_permanent_failure_does_not_retry(tmp_path):
    """A permanent failure (ValueError) goes straight to the inner planner."""
    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("parse", "parser", {"input": "bad"}),),
                              reason="start parsing")
        if event.kind == "task_failed":
            return GraphPatch(finish=True, reason="permanent failure, no retry")
        return GraphPatch()

    async def worker(task):
        raise ValueError("invalid input format")

    store = GraphStore(tmp_path / "graph.db")
    inner = ScriptedPlanner(plan)
    planner = RetryAwarePlanner(inner, RetryPolicy(max_retries=2))
    report = await LiveGraphExecutor(store, planner, {"parser": worker}).run("no-retry")

    assert report.finished
    snapshot = store.snapshot("no-retry")
    assert snapshot.nodes["parse"]["state"] == "failed"
    assert "parse_retry_1" not in snapshot.nodes


@pytest.mark.asyncio
async def test_max_retries_exhausted_falls_through(tmp_path):
    """After max_retries transient failures, falls through to inner planner."""
    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("api", "api_call", {"endpoint": "/data"}),),
                              reason="start api call")
        if event.kind == "task_failed":
            return GraphPatch(finish=True, reason="all retries exhausted")
        return GraphPatch()

    async def worker(task):
        raise ConnectionError("connection refused")

    store = GraphStore(tmp_path / "graph.db")
    inner = ScriptedPlanner(plan)
    planner = RetryAwarePlanner(inner, RetryPolicy(max_retries=2))
    report = await LiveGraphExecutor(store, planner, {"api_call": worker}).run("exhaust")

    assert report.finished
    snapshot = store.snapshot("exhaust")
    assert snapshot.nodes["api"]["state"] == "failed"
    assert snapshot.nodes["api_retry_1"]["state"] == "failed"
    assert snapshot.nodes["api_retry_2"]["state"] == "failed"
    assert "api_retry_3" not in snapshot.nodes


@pytest.mark.asyncio
async def test_future_nodes_do_not_exist_before_inputs(tmp_path):
    """The answer node must not exist until the retry succeeds."""
    events_seen: list[tuple[str, set[str]]] = []

    def plan(graph, event):
        events_seen.append((event.kind, set(graph.nodes.keys())))
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("work", "worker"),), reason="start")
        if event.node_id and event.node_id.startswith("work") and event.kind == "task_succeeded":
            return GraphPatch(add=(TaskSpec("answer", "answer_worker"),),
                              connect=((event.node_id, "answer"),), reason="ready to answer")
        if event.node_id == "answer":
            return GraphPatch(finish=True, reason="done")
        return GraphPatch()

    attempt = {"count": 0}

    async def worker(task):
        attempt["count"] += 1
        if task.id == "work" and attempt["count"] == 1:
            raise TimeoutError("transient")
        return {"result": "ok"}

    store = GraphStore(tmp_path / "graph.db")
    inner = ScriptedPlanner(plan)
    planner = RetryAwarePlanner(inner, RetryPolicy(max_retries=2))
    report = await LiveGraphExecutor(store, planner, {"worker": worker, "answer_worker": worker}).run("ordering")

    assert report.finished
    for kind, nodes in events_seen:
        if kind == "task_failed":
            assert "answer" not in nodes, "answer node must not exist before retry succeeds"


@pytest.mark.asyncio
async def test_cancelled_retry_does_not_leak_result(tmp_path):
    """A cancelled retry's late result is discarded by the executor."""
    slow_started = asyncio.Event()
    allow_slow = asyncio.Event()

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("fast", "worker"), TaskSpec("slow", "worker")),
                              reason="parallel work")
        if event.node_id == "fast" and event.kind == "task_succeeded":
            return GraphPatch(cancel=("slow",), finish=True, reason="fast path won")
        return GraphPatch()

    async def worker(task):
        if task.id == "slow":
            slow_started.set()
            try:
                await allow_slow.wait()
                return {"leaked": True}
            except asyncio.CancelledError:
                raise
        await slow_started.wait()
        return {"fast": True}

    store = GraphStore(tmp_path / "graph.db")
    inner = ScriptedPlanner(plan)
    planner = RetryAwarePlanner(inner, RetryPolicy(max_retries=2))
    report = await asyncio.wait_for(
        LiveGraphExecutor(store, planner, {"worker": worker}, max_workers=2).run("no-leak"),
        timeout=1.0,
    )

    assert report.finished
    snapshot = store.snapshot("no-leak")
    assert snapshot.nodes["slow"]["state"] == "cancelled"
    assert snapshot.nodes["slow"].get("result") is None, "cancelled task must not have a result"
    assert snapshot.nodes["fast"]["state"] == "succeeded"


# ── Part 3: Adversarial test ────────────────────────────────────────


@pytest.mark.asyncio
async def test_adversarial_result_after_cancellation_is_discarded(tmp_path):
    """ADVERSARIAL: A worker completes *after* the graph cancelled it.

    Before the fix (in LiveGraphExecutor.run), the late result would be
    recorded, corrupting the graph with stale data from a cancelled task.
    The executor must check node_state before recording the outcome and
    silently discard results from cancelled nodes.

    This test proves that the existing cancellation guard in the executor
    (line ~153 in core.py) correctly handles this race: even though the
    worker produces a result, it is never written to the graph.
    """
    cancel_happened = asyncio.Event()
    worker_done = asyncio.Event()
    slow_started = asyncio.Event()

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(
                add=(TaskSpec("decider", "worker"), TaskSpec("target", "worker")),
                reason="launch both",
            )
        if event.node_id == "decider" and event.kind == "task_succeeded":
            cancel_happened.set()
            return GraphPatch(cancel=("target",), finish=True,
                              reason="decider finished, cancel target")
        return GraphPatch()

    async def worker(task):
        if task.id == "target":
            slow_started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await asyncio.sleep(0.01)
                worker_done.set()
                return {"adversarial": "this result should be discarded"}
        await slow_started.wait()
        return {"decision": "cancel target"}

    store = GraphStore(tmp_path / "graph.db")
    inner = ScriptedPlanner(plan)
    planner = RetryAwarePlanner(inner, RetryPolicy(max_retries=2))
    report = await asyncio.wait_for(
        LiveGraphExecutor(store, planner, {"worker": worker}, max_workers=2).run("adversarial"),
        timeout=2.0,
    )

    assert report.finished
    snapshot = store.snapshot("adversarial")

    assert snapshot.nodes["target"]["state"] == "cancelled", \
        "target must remain cancelled even though its worker produced a result"
    assert snapshot.nodes["target"].get("result") is None, \
        "the late result must not leak into the graph"

    events = store.events("adversarial")
    target_events = [e for e in events if e.node_id == "target"]
    assert not any(e.kind == "task_succeeded" for e in target_events), \
        "no task_succeeded event should exist for the cancelled target"
    assert any(e.kind == "task_cancelled" for e in target_events), \
        "a task_cancelled event must exist for the target"
