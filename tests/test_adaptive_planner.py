"""The adaptive planner: structured decoding, a strict boundary, visible fallback.

`ConstrainedGraphPatchPlanner` shipped complete but unreachable: enabling it
made every event fall back, because chat models wrap JSON in a markdown block
and the parser called `json.loads` on the raw reply. The `test_before_fix_*`
cases drive that original code path directly so the defect stays reproducible.
"""
from __future__ import annotations

import json

import pytest

from s13code.core.live_graph import Event, GraphPatch, GraphSnapshot, TaskSpec
from s13code.planner import JSON_RESPONSE_FORMAT, ConstrainedGraphPatchPlanner

PATCH = {"add": [{"id": "research_paris", "role": "researcher",
                  "input": {"query": "family-friendly things to do in Paris"},
                  "metadata": {}}],
         "connect": [], "cancel": [], "wait": [], "resume": [], "finish": False,
         "reason": "research the goal's own city"}

FENCED = "```json\n" + json.dumps(PATCH) + "\n```"


class Fallback:
    """Stands in for the DeterministicPlanner's fixed frontier."""

    def __init__(self) -> None:
        self.calls = 0

    async def plan(self, graph: GraphSnapshot, event: Event) -> GraphPatch:
        self.calls += 1
        return GraphPatch(reason="deterministic frontier")


def snapshot() -> GraphSnapshot:
    return GraphSnapshot("run-test", False, {}, ())


def started() -> Event:
    return Event(1, "run_started", None, {})


def replying(text: str, **extra):
    async def llm(prompt: str, system: str, **options):
        return {"text": text, "provider": "gemini_4", "model": "gemini-flash-latest", **extra}
    return llm


def planner(llm, fallback: Fallback | None = None) -> ConstrainedGraphPatchPlanner:
    return ConstrainedGraphPatchPlanner(llm, fallback or Fallback(), goal="things to do in Paris")


# --- the defect, driven through the original parsing path -------------------

def test_before_fix_a_fenced_reply_is_not_json():
    """`json.loads` on the raw reply is what the planner used to do."""
    with pytest.raises(json.JSONDecodeError) as raised:
        json.loads(FENCED)
    # The exact error S13Code reported for every planning event.
    assert "Expecting value: line 1 column 1 (char 0)" in str(raised.value)


@pytest.mark.asyncio
async def test_before_fix_fenced_reply_would_fall_back_without_fence_handling():
    fallback = Fallback()
    subject = planner(replying(FENCED), fallback)
    subject._parse = lambda text: GraphPatch(*json.loads(text))  # original bare-loads behaviour
    await subject.plan(snapshot(), started())
    assert fallback.calls == 1
    assert subject.last_selection["mode"] == "deterministic_fallback"


# --- the fix ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_planner_asks_the_gateway_for_structured_output():
    seen: dict[str, object] = {}

    async def llm(prompt: str, system: str, **options):
        seen.update(options)
        return {"text": json.dumps(PATCH), "provider": "gemini_4", "model": "gemini-flash-latest"}

    await planner(llm).plan(snapshot(), started())
    assert seen["response_format"] == JSON_RESPONSE_FORMAT


@pytest.mark.asyncio
async def test_a_fenced_reply_still_plans():
    fallback = Fallback()
    subject = planner(replying(FENCED), fallback)
    patch = await subject.plan(snapshot(), started())
    assert fallback.calls == 0
    assert subject.last_selection["mode"] == "llm"
    assert [task.id for task in patch.add] == ["research_paris"]
    assert patch.add[0].input["query"] == "family-friendly things to do in Paris"


@pytest.mark.asyncio
async def test_a_two_argument_llm_seam_is_still_supported():
    """Older test doubles take (prompt, system) only; probe once, then stop."""
    calls: list[int] = []

    async def llm(prompt: str, system: str):
        calls.append(1)
        return {"text": json.dumps(PATCH)}

    subject = planner(llm)
    await subject.plan(snapshot(), started())
    await subject.plan(snapshot(), started())
    assert subject.structured_output is False
    assert subject.last_selection["mode"] == "llm"
    assert len(calls) == 2


# --- adversarial: a malformed model patch -----------------------------------

@pytest.mark.parametrize("patch, why", [
    ({"add": [{"id": "x", "role": "read_file", "input": {"path": "/etc/passwd"}}]}, "tool role"),
    ({"add": [{"id": "../../etc/passwd", "role": "researcher", "input": {"query": "q"}}]}, "path as id"),
    ({"add": [{"id": "r", "role": "researcher", "input": {}}]}, "researcher without query"),
    ({"add": [{"id": "r", "role": "researcher", "input": {"query": "   "}}]}, "blank query"),
    ({"add": [{"id": "r", "role": "researcher", "input": {"query": "q"}, "cmd": "rm -rf /"}]}, "extra key"),
    ({"finish": True, "sudo": True}, "unknown top-level key"),
])
@pytest.mark.asyncio
async def test_a_malformed_patch_is_refused_and_the_run_falls_back(patch, why):
    fallback = Fallback()
    subject = planner(replying(json.dumps(patch)), fallback)
    result = await subject.plan(snapshot(), started())
    assert fallback.calls == 1, why
    assert result.reason == "deterministic frontier"
    assert subject.last_selection["mode"] == "deterministic_fallback"


@pytest.mark.asyncio
async def test_a_truncated_reply_is_refused_rather_than_half_planned():
    """A budget-cut reply can still parse; planning on half a patch must not happen."""
    fallback = Fallback()
    subject = planner(replying(json.dumps(PATCH), stop_reason="max_tokens"), fallback)
    await subject.plan(snapshot(), started())
    assert fallback.calls == 1
    assert "token budget" in subject.last_selection["reason"]


# --- the fallback must be visible -------------------------------------------

@pytest.mark.asyncio
async def test_every_planning_decision_is_journaled():
    subject = planner(replying("not json at all"))
    for _ in range(3):
        await subject.plan(snapshot(), started())
    assert len(subject.selections) == 3
    assert {entry["mode"] for entry in subject.selections} == {"deterministic_fallback"}
    assert all("JSONDecodeError" in entry["reason"] for entry in subject.selections)


# --- adversarial: a patch that is well-formed but illegal for this graph -----

def graph_with(**states) -> GraphSnapshot:
    return GraphSnapshot("run-test", False, {k: {"state": v, "skill": "researcher"} for k, v in states.items()}, ())


@pytest.mark.parametrize("patch, graph, why", [
    ({"wait": ["done"]}, graph_with(done="succeeded"), "wait on a finished task"),
    ({"resume": ["busy"]}, graph_with(busy="running"), "resume a task that never waited"),
    ({"cancel": ["done"]}, graph_with(done="succeeded"), "cancel a finished task"),
    ({"wait": ["ghost"]}, graph_with(), "reference an unknown task"),
    ({"connect": [["ghost", "other"]]}, graph_with(other="pending"), "edge from an unknown task"),
    ({"add": [{"id": "dup", "role": "distiller", "input": {}}]}, graph_with(dup="pending"), "duplicate id"),
])
@pytest.mark.asyncio
async def test_an_illegal_patch_falls_back_instead_of_ending_the_run(patch, graph, why):
    """The store raises past the executor's reach; the boundary must catch it first."""
    fallback = Fallback()
    subject = planner(replying(json.dumps(patch)), fallback)
    result = await subject.plan(graph, started())
    assert fallback.calls == 1, why
    assert result.reason == "deterministic frontier"


# --- live graph track invariants, on the adaptively planned path -------------

@pytest.mark.asyncio
async def test_a_planned_node_does_not_exist_before_the_outcome_that_earns_it(tmp_path):
    """A node the model proposes must not appear until its input has landed."""
    from s13code.core.live_graph import GraphStore, LiveGraphExecutor

    store = GraphStore(tmp_path / "graph.db")
    mid_run: dict[str, set[str]] = {}
    replies = iter([
        json.dumps({"add": [{"id": "search", "role": "researcher", "input": {"query": "when"}}],
                    "reason": "start from the goal"}),
        json.dumps({"add": [{"id": "answer", "role": "formatter", "input": {}}],
                    "connect": [["search", "answer"]], "reason": "evidence landed"}),
        json.dumps({"finish": True, "reason": "answered"}),
    ])

    async def llm(prompt: str, system: str, **options):
        return {"text": next(replies), "provider": "test", "model": "test"}

    async def worker(task):
        # Observed while this task is still running, before its outcome exists.
        mid_run[task.id] = set(store.snapshot("inv-frontier").nodes)
        return {"text": "1889"}

    subject = ConstrainedGraphPatchPlanner(llm, Fallback(), goal="which is older")
    await LiveGraphExecutor(store, subject, {"researcher": worker, "formatter": worker}).run("inv-frontier")

    assert "answer" not in mid_run["search"], "the answer node existed before its input landed"
    final = store.snapshot("inv-frontier")
    assert "answer" in final.nodes
    assert ("search", "answer") in [tuple(edge) for edge in final.edges]


@pytest.mark.asyncio
async def test_a_late_result_from_a_cancelled_planned_node_never_lands(tmp_path):
    """A cancelled branch that finishes anyway must not rejoin the graph."""
    from s13code.core.live_graph import GraphStore
    from s13code.core.live_graph.store import GraphMutationError

    store = GraphStore(tmp_path / "graph.db")
    store.start("inv-cancel", context={})
    started = store.latest_event("inv-cancel")
    speculative = TaskSpec("speculative", "researcher", {"query": "slow branch"})
    store.apply_patch("inv-cancel", GraphPatch(add=(speculative,), reason="model proposed a branch"),
                      trigger_event=started.sequence)
    store.mark_running("inv-cancel", [speculative])
    assert store.node_state("inv-cancel", "speculative") == "running"

    outcome = store.record_outcome("inv-cancel", "speculative", True, {"text": "in flight"})
    store.apply_patch("inv-cancel", GraphPatch(add=(TaskSpec("other", "researcher", {"query": "q"}),),
                                               reason="second branch"), trigger_event=outcome.sequence)
    other = TaskSpec("other", "researcher", {"query": "q"})
    store.mark_running("inv-cancel", [other])
    store.apply_patch("inv-cancel", GraphPatch(cancel=("other",), reason="a better branch won"),
                      trigger_event=outcome.sequence + 1)
    assert store.node_state("inv-cancel", "other") == "cancelled"

    # The cancelled worker finishes a moment later and offers its result.
    with pytest.raises(GraphMutationError) as refused:
        store.record_outcome("inv-cancel", "other", True, {"text": "late result"})
    assert "not running" in str(refused.value)

    node = store.snapshot("inv-cancel").nodes["other"]
    assert node["state"] == "cancelled"
    assert not node.get("result"), "a cancelled node must carry no result"
