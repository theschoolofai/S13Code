"""Invariants for outcome-driven retry of transiently failed graph nodes."""

import asyncio

import pytest

from s13code.core.live_graph import (
    FailureClass,
    GraphMutationError,
    GraphPatch,
    GraphStore,
    LiveGraphExecutor,
    RetryPolicy,
    RetryRequest,
    TaskSpec,
    classify_failure,
)


class ScriptedPlanner:
    def __init__(self, script):
        self.script = script

    async def plan(self, graph, event):
        return self.script(graph, event)


def transient_then_ok(store_path, *, failures: int):
    """Planner + worker pair: fail `failures` times transiently, then succeed."""
    attempts = {"count": 0}

    async def worker(task):
        attempts["count"] += 1
        if attempts["count"] <= failures:
            raise ConnectionResetError("connection reset by peer")
        return {"ok": True, "attempt": attempts["count"]}

    policy = RetryPolicy(max_attempts=3, base_delay_seconds=0.0)

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("call", "worker"),), reason="first frontier")
        if event.kind == "task_failed":
            node = graph.nodes[event.node_id]
            attempt = int(node["metadata"].get("retry_attempt", 1))
            verdict = classify_failure(event.payload["error"])
            if verdict.retryable and policy.may_retry(attempt):
                return GraphPatch(retry=(RetryRequest(event.node_id, reason=verdict.basis),),
                                  reason="transient failure is worth another attempt")
            return GraphPatch(finish=True, reason="attempts exhausted")
        return GraphPatch(finish=True, reason="done")

    return GraphStore(store_path, max_attempts=3), ScriptedPlanner(plan), {"worker": worker}, attempts


# -- classification ---------------------------------------------------------

@pytest.mark.parametrize("error, expected", [
    ("ConnectTimeout: timed out", FailureClass.TRANSIENT),
    ("ProxyError: 503 Service Unavailable", FailureClass.TRANSIENT),
    ("ConnectionResetError: connection reset by peer", FailureClass.TRANSIENT),
    ("PermissionError: path escapes S13_SANDBOX_ROOT: /etc/passwd", FailureClass.PERMANENT),
    ("FileNotFoundError: papers/missing.txt", FailureClass.PERMANENT),
    ("ValueError: could not safely parse a birthday date", FailureClass.PERMANENT),
    ("unknown skill: teleport", FailureClass.PERMANENT),
    ("", FailureClass.PERMANENT),
])
def test_classification(error, expected):
    assert classify_failure(error).failure_class is expected


def test_http_status_outranks_the_transport_class_that_carried_it():
    """A 404 delivered by a transport exception is still a 404."""
    assert classify_failure("HTTPStatusError: Client error '404 Not Found' for url "
                            "'https://example.test/x'").failure_class is FailureClass.PERMANENT
    assert classify_failure("HTTPStatusError: Server error '503 Service Unavailable' for url "
                            "'https://example.test/x'").failure_class is FailureClass.TRANSIENT
    # ProxyError is a transport type, but a proxy that answers 403 will answer
    # 403 again. The status wins over the class that delivered it.
    forbidden = classify_failure("ProxyError: 403 Forbidden")
    assert forbidden.failure_class is FailureClass.PERMANENT
    assert "403" in forbidden.basis


def test_unrecognised_failures_default_to_permanent():
    verdict = classify_failure("WeirdVendorError: something happened")
    assert verdict.failure_class is FailureClass.PERMANENT
    assert "defaults to permanent" in verdict.basis


# -- mechanism --------------------------------------------------------------

@pytest.mark.asyncio
async def test_transient_failure_is_retried_and_eventually_succeeds(tmp_path):
    store, planner, skills, attempts = transient_then_ok(tmp_path / "graph.db", failures=2)
    report = await LiveGraphExecutor(store, planner, skills).run("retry-run")

    assert attempts["count"] == 3
    assert report.retried == ("call__retry2", "call__retry3")
    nodes = store.snapshot("retry-run").nodes
    # Every attempt keeps its own state. Nothing was edited in place.
    assert nodes["call"]["state"] == "failed"
    assert nodes["call__retry2"]["state"] == "failed"
    assert nodes["call__retry3"]["state"] == "succeeded"
    assert nodes["call__retry3"]["result"] == {"ok": True, "attempt": 3}
    assert nodes["call"]["result"]["error"].startswith("ConnectionResetError")


@pytest.mark.asyncio
async def test_a_retry_node_does_not_exist_before_the_failure_that_created_it(tmp_path):
    store, planner, skills, _ = transient_then_ok(tmp_path / "graph.db", failures=1)
    await LiveGraphExecutor(store, planner, skills).run("ordering")

    events = store.events("ordering")
    kinds = [(event.kind, event.node_id) for event in events]
    failure_at = kinds.index(("task_failed", "call"))
    scheduled_at = kinds.index(("task_retry_scheduled", "call__retry2"))
    started_at = kinds.index(("task_started", "call__retry2"))
    assert failure_at < scheduled_at < started_at

    # No event mentions the retry node before its parent failed.
    assert all(event.node_id != "call__retry2" for event in events[:failure_at])


@pytest.mark.asyncio
async def test_retry_inherits_parents_and_adopts_children(tmp_path):
    async def source(task):
        return {"value": 1}

    async def flaky(task):
        raise TimeoutError("timed out")

    async def sink(task):
        return {"done": True}

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(
                add=(TaskSpec("upstream", "source"), TaskSpec("middle", "flaky"), TaskSpec("downstream", "sink")),
                connect=(("upstream", "middle"), ("middle", "downstream")), reason="pipeline")
        if event.kind == "task_failed" and event.node_id == "middle":
            return GraphPatch(retry=(RetryRequest("middle", reason="transient"),), reason="retry")
        if event.kind == "task_failed":
            return GraphPatch(finish=True, reason="give up")
        return GraphPatch()

    store = GraphStore(tmp_path / "graph.db", max_attempts=2)
    await LiveGraphExecutor(store, ScriptedPlanner(plan), {"source": source, "flaky": flaky, "sink": sink}).run("edges")

    snapshot = store.snapshot("edges")
    edges = set(snapshot.edges)
    assert ("upstream", "middle__retry2") in edges, "the attempt still waits on its own inputs"
    assert ("middle__retry2", "downstream") in edges, "downstream now waits on the live attempt"
    # The failed node must stop gating its child, or the child is unreachable
    # forever: ready() requires every parent to have succeeded.
    assert ("middle", "downstream") not in edges
    assert ("upstream", "middle") in edges, "history of the failed attempt is preserved"


@pytest.mark.asyncio
async def test_permanent_failure_is_never_retried(tmp_path):
    calls = {"count": 0}

    async def worker(task):
        calls["count"] += 1
        raise PermissionError("path escapes S13_SANDBOX_ROOT: /etc/shadow")

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("read", "worker"),), reason="first")
        if event.kind == "task_failed":
            verdict = classify_failure(event.payload["error"])
            if verdict.retryable:
                return GraphPatch(retry=(RetryRequest(event.node_id),), reason="retry")
            return GraphPatch(finish=True, reason=f"permanent: {verdict.basis}")
        return GraphPatch()

    store = GraphStore(tmp_path / "graph.db")
    report = await LiveGraphExecutor(store, ScriptedPlanner(plan), {"worker": worker}).run("permanent")
    assert calls["count"] == 1
    assert report.retried == ()
    assert not any(event.kind == "task_retry_scheduled" for event in store.events("permanent"))


def test_store_enforces_the_attempt_ceiling_independently(tmp_path):
    """The planner may ask for anything; the store still bounds the budget."""
    store = GraphStore(tmp_path / "graph.db", max_attempts=2)
    store.start("ceiling")
    store.apply_patch("ceiling", GraphPatch(add=(TaskSpec("call", "worker"),)), trigger_event=1)
    store.mark_running("ceiling", [TaskSpec("call", "worker")])
    store.record_outcome("ceiling", "call", False, {"error": "ConnectTimeout: timed out"})
    store.apply_patch("ceiling", GraphPatch(retry=(RetryRequest("call"),)), trigger_event=2)

    store.mark_running("ceiling", [TaskSpec("call__retry2", "worker")])
    store.record_outcome("ceiling", "call__retry2", False, {"error": "ConnectTimeout: timed out"})
    with pytest.raises(GraphMutationError, match="exhausted its 2 attempts"):
        store.apply_patch("ceiling", GraphPatch(retry=(RetryRequest("call__retry2"),)), trigger_event=3)
    store.close()


def test_only_a_failed_node_may_be_retried(tmp_path):
    store = GraphStore(tmp_path / "graph.db")
    store.start("states")
    store.apply_patch("states", GraphPatch(add=(TaskSpec("call", "worker"),)), trigger_event=1)
    with pytest.raises(GraphMutationError, match="can only retry a failed task"):
        store.apply_patch("states", GraphPatch(retry=(RetryRequest("call"),)), trigger_event=2)
    with pytest.raises(GraphMutationError, match="retries unknown task"):
        store.apply_patch("states", GraphPatch(retry=(RetryRequest("ghost"),)), trigger_event=3)
    store.close()


@pytest.mark.asyncio
async def test_backoff_is_durable_node_state_not_a_scheduler_timer(tmp_path):
    store, planner, skills, _ = transient_then_ok(tmp_path / "graph.db", failures=1)
    await LiveGraphExecutor(store, planner, skills).run("backoff")
    node = store.snapshot("backoff").nodes["call__retry2"]
    # A resumed process reads the wait from the row, not from lost memory.
    assert "retry_delay_seconds" in node["metadata"]
    assert node["metadata"]["retry_of"] == "call"
    assert node["metadata"]["retry_root"] == "call"
    assert node["metadata"]["retry_attempt"] == 2


@pytest.mark.asyncio
async def test_retry_delay_is_actually_waited(tmp_path):
    store = GraphStore(tmp_path / "graph.db", max_attempts=2)
    started = []

    async def worker(task):
        started.append(asyncio.get_running_loop().time())
        if len(started) == 1:
            raise TimeoutError("timed out")
        return {"ok": True}

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("call", "worker"),), reason="first")
        if event.kind == "task_failed":
            return GraphPatch(retry=(RetryRequest("call", delay_seconds=0.15),), reason="wait then retry")
        return GraphPatch(finish=True, reason="done")

    await LiveGraphExecutor(store, ScriptedPlanner(plan), {"worker": worker}).run("delay")
    assert len(started) == 2
    assert started[1] - started[0] >= 0.15
