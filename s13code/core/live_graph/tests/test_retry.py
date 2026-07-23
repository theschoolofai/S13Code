import pytest

from s13code.core.live_graph import (
    Event,
    GraphPatch,
    GraphSnapshot,
    GraphStore,
    LiveGraphExecutor,
    NodeState,
    TaskSpec,
    build_retry_patch,
    classify_failure,
)


def _node(node_id, *, skill="fetch_url", input=None, metadata=None, state="failed"):
    return {"id": node_id, "skill": skill, "input": input or {"url": "https://example.com"},
            "metadata": metadata or {}, "state": state, "result": None}


def _snapshot(nodes, edges=()):
    return GraphSnapshot("run", False, nodes, edges)


def test_classify_failure_recognises_transient_httpx_exceptions():
    assert classify_failure({"error": "ConnectTimeout: synthetic"}) == "transient"
    assert classify_failure({"error": "TimeoutError: read timed out"}) == "transient"


def test_classify_failure_treats_unknown_and_input_errors_as_permanent():
    assert classify_failure({"error": "ValueError: fetch_url permits only http(s)"}) == "permanent"
    assert classify_failure({"error": "PermissionError: path escapes sandbox"}) == "permanent"
    assert classify_failure({"error": "unknown skill: not_a_real_skill"}) == "permanent"


def test_transient_failure_on_root_node_produces_deterministic_retry():
    nodes = {"fetch_1": _node("fetch_1"), "search": _node("search", state="succeeded")}
    graph = _snapshot(nodes, edges=(("search", "fetch_1"),))
    event = Event(7, "task_failed", "fetch_1", {"error": "ConnectTimeout: boom"})

    patch = build_retry_patch(graph, event, max_retries=2)

    assert patch is not None
    assert [task.id for task in patch.add] == ["fetch_1__retry1"]
    retry_task = patch.add[0]
    assert retry_task.skill == "fetch_url"
    assert retry_task.input == nodes["fetch_1"]["input"]
    assert retry_task.metadata == {"retry_of": "fetch_1", "attempt": 1}
    assert patch.connect == (("search", "fetch_1__retry1"),)


def test_permanent_failure_is_never_retried():
    nodes = {"fetch_1": _node("fetch_1")}
    graph = _snapshot(nodes)
    event = Event(1, "task_failed", "fetch_1", {"error": "ValueError: fetch_url permits only http(s)"})

    assert build_retry_patch(graph, event, max_retries=2) is None


def test_second_order_retry_increments_attempt_against_the_original_root():
    nodes = {"fetch_1__retry1": _node("fetch_1__retry1", metadata={"retry_of": "fetch_1", "attempt": 1})}
    graph = _snapshot(nodes)
    event = Event(2, "task_failed", "fetch_1__retry1", {"error": "ConnectTimeout: boom again"})

    patch = build_retry_patch(graph, event, max_retries=2)

    assert patch is not None
    retry_task = patch.add[0]
    assert retry_task.id == "fetch_1__retry2"
    assert retry_task.metadata == {"retry_of": "fetch_1", "attempt": 2}


def test_retry_budget_is_exhausted_once_max_retries_is_reached():
    nodes = {"fetch_1__retry2": _node("fetch_1__retry2", metadata={"retry_of": "fetch_1", "attempt": 2})}
    graph = _snapshot(nodes)
    event = Event(3, "task_failed", "fetch_1__retry2", {"error": "ConnectTimeout: boom yet again"})

    assert build_retry_patch(graph, event, max_retries=2) is None


@pytest.mark.asyncio
async def test_executor_retries_a_transient_failure_then_succeeds(tmp_path):
    """End-to-end: a fetch that fails once transiently is retried and lands."""
    attempts: list[int] = []

    def plan(graph, event):
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("fetch_1", "worker"),))
        if event.kind == "task_failed":
            patch = build_retry_patch(graph, event, max_retries=2)
            return patch if patch is not None else GraphPatch(finish=True, reason="permanent failure")
        if event.node_id and event.node_id.startswith("fetch_1"):
            return GraphPatch(finish=True, reason="fetch succeeded")
        return GraphPatch()

    async def worker(task):
        attempts.append(1)
        if len(attempts) == 1:
            raise ConnectionError("synthetic transient failure")
        return {"task": task.id}

    class ScriptedPlanner:
        async def plan(self, graph, event):
            return plan(graph, event)

    store = GraphStore(tmp_path / "graph.db")
    report = await LiveGraphExecutor(store, ScriptedPlanner(), {"worker": worker}).run("retry-run")

    assert report.finished
    assert len(attempts) == 2
    assert store.node_state("retry-run", "fetch_1") == NodeState.FAILED
    assert store.node_state("retry-run", "fetch_1__retry1") == NodeState.SUCCEEDED
    events = store.events("retry-run")
    failed = next(event for event in events if event.kind == "task_failed")
    retry_patch = next(event for event in events
                       if event.kind == "graph_patched" and event.payload["add"] == ["fetch_1__retry1"])
    assert failed.sequence < retry_patch.sequence


# --- Part 3: adversarial test -------------------------------------------
#
# build_retry_patch reads the attempt counter from the FAILED NODE's OWN
# stored metadata. The tempting-looking alternative -- reading it from the
# failure payload the worker returned -- is broken: a worker's error dict
# (e.g. {"error": "ConnectTimeout: ..."}) never carries retry bookkeeping,
# so "attempt" is always absent and the naive computation is always 0 + 1 =
# 1. The retry cap then never trips, and a permanently-flaky dependency is
# retried forever. The buggy variant below exists only in this test, to
# prove the real implementation does not have this defect.

def _buggy_build_retry_patch(graph, event, *, max_retries):
    """Reproduces the rejected design: attempt read from event.payload."""
    node = graph.nodes[event.node_id]
    if classify_failure(event.payload) == "permanent":
        return None
    root_id = node["metadata"].get("retry_of", event.node_id)
    attempt = event.payload.get("attempt", 0) + 1  # BUG: payload never has this
    if attempt > max_retries:
        return None
    retry_id = f"{root_id}__retry{attempt}"
    return GraphPatch(add=(TaskSpec(retry_id, node["skill"], node["input"],
                                     {**node["metadata"], "retry_of": root_id, "attempt": attempt}),),
                       reason="buggy retry")


def test_before_fix_naive_attempt_counting_retries_forever():
    """Red: the buggy variant never enforces the retry cap."""
    nodes = {"flaky": _node("flaky", metadata={"retry_of": "flaky", "attempt": 5})}
    graph = _snapshot(nodes)
    event = Event(99, "task_failed", "flaky", {"error": "ConnectTimeout: always fails"})

    for _ in range(10):
        patch = _buggy_build_retry_patch(graph, event, max_retries=2)
        assert patch is not None, "bug reproduced: cap should have tripped long before this"


def test_after_fix_attempt_is_read_from_node_metadata_and_cap_holds():
    """Green: the real build_retry_patch enforces the cap using node metadata."""
    nodes = {"flaky": _node("flaky", metadata={"retry_of": "flaky", "attempt": 5})}
    graph = _snapshot(nodes)
    event = Event(99, "task_failed", "flaky", {"error": "ConnectTimeout: always fails"})

    assert build_retry_patch(graph, event, max_retries=2) is None
