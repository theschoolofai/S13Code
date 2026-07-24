import asyncio

import pytest

from s13code.core.live_graph import GraphStore, LiveGraphExecutor, TaskSpec
from s13code.quorum import QuorumPlanner


def _specs() -> tuple[TaskSpec, ...]:
    return (TaskSpec("candidate_1", "worker"), TaskSpec("candidate_2", "worker"), TaskSpec("candidate_3", "worker"))


@pytest.mark.asyncio
async def test_quorum_resumes_once_k_of_n_agree_and_cancels_the_rest(tmp_path):
    slow_cancelled = asyncio.Event()

    async def worker(task: TaskSpec) -> dict:
        if task.id == "candidate_3":
            try:
                await asyncio.Event().wait()  # blocks until the graph cancels it
            except asyncio.CancelledError:
                slow_cancelled.set()
                raise
        return {"answer": "same"}

    store = GraphStore(tmp_path / "graph.db")
    planner = QuorumPlanner(_specs(), k=2)
    executor = LiveGraphExecutor(store, planner, {"worker": worker, "answer_with_evidence": worker}, max_workers=3)
    report = await asyncio.wait_for(executor.run("quorum-basic"), timeout=2)

    assert report.finished
    snapshot = store.snapshot("quorum-basic")
    assert snapshot.nodes["candidate_3"]["state"] == "cancelled"
    assert slow_cancelled.is_set()
    assert snapshot.nodes["answer"]["input"]["votes"] == ["candidate_1", "candidate_2"]
    assert {edge for edge in snapshot.edges if edge[1] == "answer" and edge[0] != "candidate_3"} == {
        ("candidate_1", "answer"),
        ("candidate_2", "answer"),
    }
    assert not any(edge == ("candidate_3", "answer") for edge in snapshot.edges)


@pytest.mark.asyncio
async def test_answer_node_does_not_exist_before_quorum_is_reached(tmp_path):
    async def worker(task: TaskSpec) -> dict:
        return {"answer": "same"}

    store = GraphStore(tmp_path / "graph.db")
    planner = QuorumPlanner(_specs(), k=2)
    executor = LiveGraphExecutor(store, planner, {"worker": worker, "answer_with_evidence": worker}, max_workers=1)
    report = await executor.run("quorum-partial", max_completed=1)

    assert not report.finished
    snapshot = store.snapshot("quorum-partial")
    assert "answer" not in snapshot.nodes


@pytest.mark.asyncio
async def test_disagreeing_candidates_never_reach_quorum_without_a_third(tmp_path):
    async def worker(task: TaskSpec) -> dict:
        return {"answer": "yes" if task.id == "candidate_1" else "no"}

    store = GraphStore(tmp_path / "graph.db")
    planner = QuorumPlanner(_specs(), k=2)
    executor = LiveGraphExecutor(store, planner, {"worker": worker, "answer_with_evidence": worker}, max_workers=2)
    report = await executor.run("quorum-disagree", max_completed=2)

    assert not report.finished
    snapshot = store.snapshot("quorum-disagree")
    assert "answer" not in snapshot.nodes
    assert snapshot.nodes["candidate_1"]["state"] == "succeeded"
    assert snapshot.nodes["candidate_2"]["state"] == "succeeded"


@pytest.mark.asyncio
async def test_late_result_from_a_cancelled_candidate_never_counts_toward_quorum(tmp_path):
    """Adversarial: candidate_3's coroutine 'completes' with a real (disagreeing)
    value in the same tick its cancellation was requested, instead of honouring
    CancelledError by re-raising it. The durable store already marked it
    cancelled by the time this happens, so the executor's own
    ``node_state(...) == CANCELLED`` guard must discard the result regardless —
    proving a race at the coroutine level can't leak a late vote into the graph.
    """

    async def worker(task: TaskSpec) -> dict:
        if task.id == "candidate_3":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return {"answer": "different"}  # deliberately does not re-raise
        return {"answer": "same"}

    store = GraphStore(tmp_path / "graph.db")
    planner = QuorumPlanner(_specs(), k=2)
    executor = LiveGraphExecutor(store, planner, {"worker": worker, "answer_with_evidence": worker}, max_workers=3)
    report = await asyncio.wait_for(executor.run("quorum-race"), timeout=2)

    assert report.finished
    snapshot = store.snapshot("quorum-race")
    assert snapshot.nodes["candidate_3"]["state"] == "cancelled"
    events = store.events("quorum-race")
    assert not any(event.kind == "task_succeeded" and event.node_id == "candidate_3" for event in events)
    assert snapshot.nodes["answer"]["input"]["votes"] == ["candidate_1", "candidate_2"]


def test_quorum_planner_rejects_k_outside_candidate_range():
    with pytest.raises(ValueError):
        QuorumPlanner(_specs(), k=0)
    with pytest.raises(ValueError):
        QuorumPlanner(_specs(), k=4)
