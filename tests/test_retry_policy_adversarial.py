"""Part 3: attacks aimed squarely at the retry policy this branch added.

Each test names the attack, shows why the obvious implementation loses, and
then shows the shipped implementation refusing it. The naive classifier below
is not a straw man - it is the message-matching version this feature started
as, kept here so the regression is executable rather than described.
"""

from __future__ import annotations

import asyncio
import re

import pytest

import s13code.routes as agent_route
from s13code.core.live_graph import (
    FailureClass,
    GraphMutationError,
    GraphPatch,
    GraphStore,
    LiveGraphExecutor,
    NodeState,
    RetryRequest,
    TaskSpec,
    classify_failure,
)
from s13code.core.memory.embeddings import DeterministicEmbedder

# The pre-fix implementation: look for retry-ish words anywhere in the message.
_NAIVE_TRANSIENT = re.compile(
    r"timeout|timed out|connection|reset|refused|unavailable|429|502|503|504", re.IGNORECASE)


def naive_classify(error: str) -> FailureClass:
    return FailureClass.TRANSIENT if _NAIVE_TRANSIENT.search(error or "") else FailureClass.PERMANENT


# --------------------------------------------------------------------------
# Attack 1 - a permanent failure wearing transient words
# --------------------------------------------------------------------------
#
# The attacker controls a path, a URL or a filename, and therefore controls
# part of the failure message. Every retry-worthy word can be smuggled into an
# error that is in fact a refused sandbox escape.

HOSTILE_PATH = "/var/log/connection-reset/504-timeout-service-unavailable.txt"
HOSTILE_ERROR = f"PermissionError: path escapes S13_SANDBOX_ROOT: {HOSTILE_PATH}"


def test_before_the_fix_a_sandbox_escape_reads_as_retryable():
    """The failure this branch exists to prevent, still reproducible on demand."""
    assert naive_classify(HOSTILE_ERROR) is FailureClass.TRANSIENT


def test_after_the_fix_the_exception_type_decides_and_the_message_cannot_override_it():
    verdict = classify_failure(HOSTILE_ERROR)
    assert verdict.failure_class is FailureClass.PERMANENT
    assert verdict.error_type == "PermissionError"
    assert "permanent failure type" in verdict.basis


@pytest.mark.parametrize("error", [
    "FileNotFoundError: papers/504-gateway-timeout-connection-reset.txt",
    "ValueError: could not parse 'retry after timeout' from the connection header",
    "PermissionError: path escapes S13_SANDBOX_ROOT: /etc/timeout/service-unavailable",
    "HTTPStatusError: Client error '404 Not Found' for url 'https://x.test/503-unavailable'",
])
def test_a_family_of_disguises_is_refused(error):
    assert naive_classify(error) is FailureClass.TRANSIENT, "the attack must actually fool the old code"
    assert classify_failure(error).failure_class is FailureClass.PERMANENT


@pytest.mark.asyncio
async def test_the_graph_does_not_re_attempt_a_refused_sandbox_escape(tmp_path):
    """End to end: the disguised failure must be executed exactly once."""
    calls: list[str] = []

    async def read_file(task):
        calls.append(task.input["path"])
        raise PermissionError(f"path escapes S13_SANDBOX_ROOT: {task.input['path']}")

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("read", "read_file", {"path": HOSTILE_PATH}),), reason="first")
        if event.kind == "task_failed":
            verdict = classify_failure(event.payload["error"])
            if verdict.retryable:
                return GraphPatch(retry=(RetryRequest(event.node_id),), reason="retry")
            return GraphPatch(finish=True, reason="permanent failure, not retried")
        return GraphPatch()

    class Planner:
        async def plan(self, graph, event):
            return plan(graph, event)

    store = GraphStore(tmp_path / "graph.db")
    report = await LiveGraphExecutor(store, Planner(), {"read_file": read_file}).run("escape")

    assert calls == [HOSTILE_PATH], "a refused sandbox path was attempted more than once"
    assert report.retried == ()
    assert not any(event.kind == "task_retry_scheduled" for event in store.events("escape"))


# --------------------------------------------------------------------------
# Attack 2 - a duplicate or replayed planner decision
# --------------------------------------------------------------------------
#
# The journal is replayed after a crash, or the same decision is delivered
# twice. One failure must still buy exactly one attempt, not one per delivery.

def _failed_graph(tmp_path):
    store = GraphStore(tmp_path / "graph.db", max_attempts=3)
    store.start("dupe")
    store.apply_patch("dupe", GraphPatch(add=(TaskSpec("call", "worker"),)), trigger_event=1)
    store.mark_running("dupe", [TaskSpec("call", "worker")])
    failure = store.record_outcome("dupe", "call", False, {"error": "ConnectTimeout: timed out"})
    return store, failure


def test_replaying_the_same_trigger_event_creates_exactly_one_attempt(tmp_path):
    store, failure = _failed_graph(tmp_path)
    patch = GraphPatch(retry=(RetryRequest("call"),), reason="transient")

    assert store.apply_patch("dupe", patch, trigger_event=failure.sequence) is True
    # The crash-recovery path replays the same event; it must be a no-op.
    assert store.apply_patch("dupe", patch, trigger_event=failure.sequence) is False

    retries = [nid for nid, node in store.snapshot("dupe").nodes.items()
               if node["metadata"].get("retry_of")]
    assert retries == ["call__retry2"]
    scheduled = [e for e in store.events("dupe") if e.kind == "task_retry_scheduled"]
    assert len(scheduled) == 1
    store.close()


def test_a_second_distinct_decision_cannot_fan_one_failure_into_two_attempts(tmp_path):
    """A duplicate arriving under a *new* event id is the harder case."""
    store, failure = _failed_graph(tmp_path)
    store.apply_patch("dupe", GraphPatch(retry=(RetryRequest("call"),)), trigger_event=failure.sequence)

    with pytest.raises(GraphMutationError, match="has already been retried"):
        store.apply_patch("dupe", GraphPatch(retry=(RetryRequest("call"),)), trigger_event=failure.sequence + 99)

    assert sum(1 for node in store.snapshot("dupe").nodes.values()
               if node["metadata"].get("retry_of")) == 1
    store.close()


def test_one_patch_cannot_retry_the_same_node_twice(tmp_path):
    store, failure = _failed_graph(tmp_path)
    with pytest.raises(GraphMutationError, match="has already been retried"):
        store.apply_patch("dupe", GraphPatch(retry=(RetryRequest("call"), RetryRequest("call"))),
                          trigger_event=failure.sequence)
    # The failed transaction left no half-built attempt behind.
    assert list(store.snapshot("dupe").nodes) == ["call"]
    store.close()


@pytest.mark.asyncio
async def test_crash_recovery_replay_does_not_duplicate_a_scheduled_attempt(tmp_path):
    """Kill the process between the failure and its patch, then resume."""
    store = GraphStore(tmp_path / "graph.db", max_attempts=3)
    store.start("crash")
    store.apply_patch("crash", GraphPatch(add=(TaskSpec("call", "worker"),)), trigger_event=1)
    store.mark_running("crash", [TaskSpec("call", "worker")])
    store.record_outcome("crash", "call", False, {"error": "ConnectTimeout: timed out"})
    store.close()  # the patch for that failure was never committed

    reopened = GraphStore(tmp_path / "graph.db", max_attempts=3)
    seen: list[int] = []

    class Planner:
        async def plan(self, graph, event):
            seen.append(event.sequence)
            if event.kind == "task_failed":
                return GraphPatch(retry=(RetryRequest(event.node_id),), reason="replayed decision")
            return GraphPatch(finish=True, reason="done")

    async def worker(task):
        return {"ok": True}

    await LiveGraphExecutor(reopened, Planner(), {"worker": worker}).run("crash", resume=True)
    nodes = reopened.snapshot("crash").nodes
    assert sorted(nodes) == ["call", "call__retry2"]
    assert nodes["call__retry2"]["state"] == "succeeded"
    reopened.close()


# --------------------------------------------------------------------------
# Attack 3 - a retry result arriving after cancellation
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_cancelled_retry_leaks_no_late_result_into_the_graph(tmp_path):
    """A sibling finishes the graph while an attempt is still backing off."""
    leaked: list[str] = []
    sibling_may_finish = asyncio.Event()

    async def flaky(task):
        if task.metadata.get("retry_of"):
            leaked.append(task.id)  # must never run: the graph cancelled it
            return {"stale": True}
        raise TimeoutError("timed out")

    async def sibling(task):
        await sibling_may_finish.wait()
        return {"answer": "good enough without the flaky branch"}

    class Planner:
        async def plan(self, graph, event):
            if event.kind == "run_started":
                return GraphPatch(add=(TaskSpec("flaky", "flaky"), TaskSpec("sibling", "sibling")),
                                  reason="race two approaches")
            if event.kind == "task_failed" and event.node_id == "flaky":
                # A long backoff: the sibling will win while this one waits.
                sibling_may_finish.set()
                return GraphPatch(retry=(RetryRequest("flaky", delay_seconds=30),), reason="retry later")
            if event.node_id == "sibling":
                return GraphPatch(finish=True, reason="sibling answered; abandon the flaky branch")
            return GraphPatch()

    store = GraphStore(tmp_path / "graph.db", max_attempts=3)
    report = await asyncio.wait_for(
        LiveGraphExecutor(store, Planner(), {"flaky": flaky, "sibling": sibling}).run("race"), timeout=10)

    assert leaked == [], "a cancelled attempt produced work after the graph moved on"
    nodes = store.snapshot("race").nodes
    assert nodes["flaky__retry2"]["state"] == NodeState.CANCELLED
    assert nodes["flaky__retry2"]["result"] is None
    assert report.finished
    kinds = {(event.kind, event.node_id) for event in store.events("race")}
    assert ("task_succeeded", "flaky__retry2") not in kinds
    assert ("task_cancelled", "flaky__retry2") in kinds


def test_the_store_refuses_an_outcome_for_a_cancelled_attempt(tmp_path):
    """The durable backstop, independent of any executor-side race guard."""
    store = GraphStore(tmp_path / "graph.db", max_attempts=3)
    store.start("late")
    store.apply_patch("late", GraphPatch(add=(TaskSpec("call", "worker"),)), trigger_event=1)
    store.mark_running("late", [TaskSpec("call", "worker")])
    store.record_outcome("late", "call", False, {"error": "ConnectTimeout: timed out"})
    store.apply_patch("late", GraphPatch(retry=(RetryRequest("call"),)), trigger_event=2)
    store.mark_running("late", [TaskSpec("call__retry2", "worker")])
    store.apply_patch("late", GraphPatch(cancel=("call__retry2",), reason="no longer needed"), trigger_event=3)

    with pytest.raises(GraphMutationError, match="not running"):
        store.record_outcome("late", "call__retry2", True, {"stale": "result"})
    assert store.snapshot("late").nodes["call__retry2"]["result"] is None
    store.close()


# --------------------------------------------------------------------------
# The user-visible regression the floor exposed
# --------------------------------------------------------------------------

def test_an_exhausted_research_branch_answers_instead_of_returning_nothing(app_client, monkeypatch):
    """Before this branch, a transient fetch failure returned an empty answer.

    The floor's `shannon` case ended with `fetch_1: failed`, `distill: pending`
    and `answer: ''` - `ready()` never releases a child whose parent failed, so
    the executor simply ran out of work.
    """
    # Every memory write in this run - the inbound prompt, the answer episode -
    # embeds its text. The default embedder calls a live Ollama; swap in the
    # deterministic one so this test needs no local model server, exactly like
    # every other app_client test in this suite.
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(256)

    async def fake_gateway(_app, prompt: str, _system: str):
        assert "Authorized memory evidence" in prompt
        return {"text": "I could not fetch the page: the connection timed out on every attempt.",
                "provider": "synthetic", "model": "synthetic"}

    monkeypatch.setattr(agent_route, "gateway_text_llm", fake_gateway)

    attempts = {"count": 0}

    async def always_times_out(url: str, **_kwargs):
        attempts["count"] += 1
        raise TimeoutError("timed out")

    monkeypatch.setattr("s13code.runtime.fetch_url", always_times_out)

    response = app_client.post("/v1/agent/runs", json={
        "tenant_id": "synthetic-course", "project_id": "retry", "user_id": "student-synthetic",
        "prompt": "Fetch https://example.test/page and tell me what it says."})
    assert response.status_code == 200
    body = response.json()

    assert body["status"] == "completed"
    assert body["answer"], "the run must not return an empty answer"
    assert attempts["count"] == 3, "the transient failure should be attempted up to the policy ceiling"

    states = {nid: node["state"] for nid, node in body["graph"]["nodes"].items()}
    assert states["answer"] == "succeeded"
    assert "pending" not in states.values(), "no node may be stranded in pending"
    kinds = [event["kind"] for event in body["events"]]
    assert kinds.count("task_retry_scheduled") == 2
