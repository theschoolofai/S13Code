"""Tests for Live Graph Extension: Human Approval Wait State, Retry Policies, and Adversarial Scenarios."""

import pytest
from s13code.core.live_graph import (
    Event,
    GraphMutationError,
    GraphPatch,
    GraphSnapshot,
    GraphStore,
    LiveGraphExecutor,
    NodeState,
    RetryPolicy,
    TaskSpec,
)


class SimplePlanner:
    """Mock planner that plans initial graph or handles outcomes."""

    def __init__(self, initial_patch: GraphPatch):
        self.initial_patch = initial_patch
        self.planned_events = []

    async def plan(self, graph: GraphSnapshot, event: Event) -> GraphPatch:
        self.planned_events.append(event)
        if event.kind == "run_started":
            return self.initial_patch
        if event.kind == "task_succeeded":
            if event.node_id == "approval_task":
                return GraphPatch(
                    add=(TaskSpec("action_task", "action_skill"),),
                    connect=(("approval_task", "action_task"),),
                )
            if event.node_id == "action_task":
                return GraphPatch(finish=True, reason="All work completed")
            if event.node_id == "flaky_task":
                return GraphPatch(
                    add=(TaskSpec("final_task", "final_skill"),),
                    connect=(("flaky_task", "final_task"),),
                )
            if event.node_id == "final_task":
                return GraphPatch(finish=True, reason="Retry flow finished")
        if event.kind == "task_failed":
            # Cancel remaining speculative work on failure
            return GraphPatch(finish=True, reason="Task failure aborted run")
        return GraphPatch()


@pytest.mark.asyncio
async def test_human_approval_granted(tmp_path):
    store = GraphStore(tmp_path / "test_approval.db")
    initial_patch = GraphPatch(
        add=(TaskSpec("approval_task", "approval_skill"),),
        wait=("approval_task",),
    )
    planner = SimplePlanner(initial_patch)
    action_executed = False

    async def approval_skill(task: TaskSpec):
        return {"status": "ok"}

    async def action_skill(task: TaskSpec):
        nonlocal action_executed
        action_executed = True
        return {"status": "action performed"}

    skills = {"approval_skill": approval_skill, "action_skill": action_skill}
    executor = LiveGraphExecutor(store, planner, skills)

    # 1. Run initially: approval_task is placed in WAITING state
    report1 = await executor.run("run_001")
    assert not report1.finished
    assert "approval_task" in report1.waiting
    assert store.node_state("run_001", "approval_task") == NodeState.WAITING

    # 2. Record external human approval decision
    store.record_approval_decision("run_001", "approval_task", approved=True, payload={"approver": "admin"})
    assert store.node_state("run_001", "approval_task") == NodeState.PENDING

    # 3. Resume run: approval_task executes, spawns action_task, finishes
    report2 = await executor.run("run_001", resume=True)
    assert report2.finished
    assert action_executed
    assert store.node_state("run_001", "action_task") == NodeState.SUCCEEDED


@pytest.mark.asyncio
async def test_human_approval_denied(tmp_path):
    store = GraphStore(tmp_path / "test_denied.db")
    initial_patch = GraphPatch(
        add=(TaskSpec("approval_task", "approval_skill"),),
        wait=("approval_task",),
    )
    planner = SimplePlanner(initial_patch)
    executor = LiveGraphExecutor(store, planner, {})

    # Run initial
    report = await executor.run("run_002")
    assert "approval_task" in report.waiting

    # Record human rejection
    store.record_approval_decision("run_002", "approval_task", approved=False, payload={"reason": "security restriction"})
    assert store.node_state("run_002", "approval_task") == NodeState.CANCELLED

    # Check journal has task_cancelled event
    events = [e.kind for e in store.events("run_002")]
    assert "human_approval_denied" in events
    assert "task_cancelled" in events


@pytest.mark.asyncio
async def test_transient_error_retry(tmp_path):
    store = GraphStore(tmp_path / "test_retry.db")
    initial_patch = GraphPatch(add=(TaskSpec("flaky_task", "flaky_skill"),))
    planner = SimplePlanner(initial_patch)
    attempts = 0

    async def flaky_skill(task: TaskSpec):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("RateLimitError: 429 Too Many Requests")
        return {"result": "success on retry"}

    async def final_skill(task: TaskSpec):
        return {"status": "done"}

    skills = {
        "flaky_skill": flaky_skill,
        "final_skill": final_skill,
    }
    policy = RetryPolicy(max_retries=3)
    executor = LiveGraphExecutor(store, planner, skills, retry_policy=policy)

    report = await executor.run("run_003")
    assert report.finished
    assert attempts == 2
    assert store.node_state("run_003", "flaky_task") == NodeState.SUCCEEDED
    assert store.node_state("run_003", "final_task") == NodeState.SUCCEEDED


@pytest.mark.asyncio
async def test_permanent_error_no_retry(tmp_path):
    store = GraphStore(tmp_path / "test_permanent.db")
    initial_patch = GraphPatch(add=(TaskSpec("perm_task", "perm_skill"),))
    planner = SimplePlanner(initial_patch)
    attempts = 0

    async def perm_skill(task: TaskSpec):
        nonlocal attempts
        attempts += 1
        raise PermissionError("PermissionDenied: Invalid tenant credential")

    skills = {"perm_skill": perm_skill}
    policy = RetryPolicy(max_retries=3)
    executor = LiveGraphExecutor(store, planner, skills, retry_policy=policy)

    report = await executor.run("run_004")
    assert attempts == 1
    assert store.node_state("run_004", "perm_task") == NodeState.FAILED


@pytest.mark.asyncio
async def test_adversarial_approval_on_finished_graph(tmp_path):
    """Adversarial Attack: Attempting to record approval on a non-waiting node or finished graph."""
    store = GraphStore(tmp_path / "test_adv.db")
    initial_patch = GraphPatch(
        add=(TaskSpec("task_1", "skill_1"),),
        finish=True,
    )
    planner = SimplePlanner(initial_patch)

    async def skill_1(task: TaskSpec):
        return {"ok": True}

    skills = {"skill_1": skill_1}
    executor = LiveGraphExecutor(store, planner, skills)

    report = await executor.run("run_adv")
    assert report.finished

    # Adversarial approval call on a non-waiting task / finished graph
    with pytest.raises((GraphMutationError, KeyError)):
        store.record_approval_decision("run_adv", "task_1", approved=True)

