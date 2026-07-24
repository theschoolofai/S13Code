"""Interactive Terminal Menu to execute and inspect S13Code Live Graph Workflows."""

import asyncio
import sys
from pathlib import Path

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


def clear_screen():
    print("\033[H\033[J", end="")


# --- Skills ---
async def mock_search_skill(task: TaskSpec):
    print("  🔎 [SEARCH SKILL] Searching web for 'Python asyncio best practices'...")
    await asyncio.sleep(0.5)
    return {"urls": ["https://python.org/asyncio", "https://realpython.com/asyncio-guide"]}


async def mock_approval_skill(task: TaskSpec):
    return {"status": "approval_required"}


async def mock_deploy_skill(task: TaskSpec):
    print("  🚀 [DEPLOY SKILL] Production deployment executed successfully!")
    return {"status": "deployed_to_prod"}


flaky_attempts = 0


async def mock_flaky_skill(task: TaskSpec):
    global flaky_attempts
    flaky_attempts += 1
    print(f"  ⚡ [FLAKY SKILL] Attempt {flaky_attempts}...")
    if flaky_attempts == 1:
        print("  ⚠️ [ERROR] RateLimitError: 429 Too Many Requests (Transient Failure)")
        raise RuntimeError("RateLimitError: 429 Too Many Requests")
    print("  ✅ [SUCCESS] Flaky task succeeded on retry attempt 2!")
    return {"status": "success_after_retry"}


async def mock_perm_skill(task: TaskSpec):
    print("  ⛔ [PERM SKILL] PermissionError: Access Denied to /admin/keys (Permanent Failure)")
    raise PermissionError("PermissionError: Access Denied")


# --- Planners ---
class DemoPlanner:

    async def plan(self, graph: GraphSnapshot, event: Event) -> GraphPatch:
        print(f"  📌 [Planner] Event: {event.kind} (node={event.node_id})")
        if event.kind == "run_started":
            return GraphPatch(
                add=(TaskSpec("approval_task", "approval_skill"),),
                wait=("approval_task",),
                reason="Production deploy requires human authorization",
            )
        if event.kind == "task_succeeded" and event.node_id == "approval_task":
            return GraphPatch(
                add=(TaskSpec("deploy_task", "deploy_skill"),),
                connect=(("approval_task", "deploy_task"),),
            )
        if event.kind == "task_succeeded" and event.node_id == "deploy_task":
            return GraphPatch(finish=True, reason="Deploy completed")
        return GraphPatch()


class RetryPlanner:

    async def plan(self, graph: GraphSnapshot, event: Event) -> GraphPatch:
        print(f"  📌 [Planner] Event: {event.kind} (node={event.node_id})")
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("flaky_node", "flaky_skill"),))
        if event.kind == "task_succeeded" and event.node_id == "flaky_node":
            return GraphPatch(finish=True, reason="Workflow finished after retry")
        if event.kind == "task_failed":
            return GraphPatch(finish=True, reason="Permanent failure aborted graph")
        return GraphPatch()


class PermPlanner:

    async def plan(self, graph: GraphSnapshot, event: Event) -> GraphPatch:
        print(f"  📌 [Planner] Event: {event.kind} (node={event.node_id})")
        if event.kind == "run_started":
            return GraphPatch(add=(TaskSpec("perm_node", "perm_skill"),))
        if event.kind == "task_failed":
            return GraphPatch(finish=True, reason="Aborted due to permanent permission failure")
        return GraphPatch()


# --- Workflows ---
async def run_hitl_workflow():
    print("\n=======================================================")
    print(" 🕹️  WORKFLOW 1: HUMAN-IN-THE-LOOP (HITL) APPROVAL")
    print("=======================================================")
    db_path = Path("/tmp/cli_hitl.db")
    if db_path.exists():
        db_path.unlink()
    store = GraphStore(db_path)
    skills = {"approval_skill": mock_approval_skill, "deploy_skill": mock_deploy_skill}
    executor = LiveGraphExecutor(store, DemoPlanner(), skills)
    run_id = "run_hitl_01"

    print("\n▶️  Stage 1: Launching Graph...")
    report1 = await executor.run(run_id)
    print(f"   • Graph Finished: {report1.finished}")
    print(f"   • Waiting Nodes: {report1.waiting}")
    print(f"   • Node 'approval_task' state: {store.node_state(run_id, 'approval_task')}")
    print("   💡 [Notice] Task is parked in WAITING state! No worker thread is held open.")

    input("\n👉 Press ENTER to grant Human Approval (simulating user clicking Approve in UI)...")

    print("\n▶️  Stage 2: Recording External Approval...")
    store.record_approval_decision(
        run_id, "approval_task", approved=True, payload={"approver": "lead_sec_admin"}
    )
    print(f"   • Node 'approval_task' state updated -> {store.node_state(run_id, 'approval_task')}")

    print("\n▶️  Stage 3: Resuming Graph...")
    report2 = await executor.run(run_id, resume=True)
    print(f"   • Graph Finished: {report2.finished}")
    print(f"   • Executed Tasks: {report2.executed}")
    print(f"   • Node 'deploy_task' state: {store.node_state(run_id, 'deploy_task')}")
    print("\n✅ WORKFLOW COMPLETED SUCCESSFULLY!\n")


async def run_retry_workflow():
    global flaky_attempts
    flaky_attempts = 0
    print("\n=======================================================")
    print(" 🔄 WORKFLOW 2: TRANSIENT ERROR RETRY (429 RateLimit)")
    print("=======================================================")
    db_path = Path("/tmp/cli_retry.db")
    if db_path.exists():
        db_path.unlink()
    store = GraphStore(db_path)
    skills = {"flaky_skill": mock_flaky_skill}
    policy = RetryPolicy(max_retries=3)
    executor = LiveGraphExecutor(store, RetryPlanner(), skills, retry_policy=policy)
    run_id = "run_retry_01"

    print("\n▶️  Executing Graph with RetryPolicy (max_retries=3)...")
    report = await executor.run(run_id)
    print(f"\n   • Graph Finished: {report.finished}")
    print(f"   • Total Attempts Executed: {flaky_attempts}")
    print(f"   • Node 'flaky_node' final state: {store.node_state(run_id, 'flaky_node')}")
    print("\n✅ TRANSIENT RETRY WORKFLOW COMPLETED!\n")


async def run_perm_workflow():
    print("\n=======================================================")
    print(" ⛔ WORKFLOW 3: PERMANENT ERROR FAILURE (PermissionError)")
    print("=======================================================")
    db_path = Path("/tmp/cli_perm.db")
    if db_path.exists():
        db_path.unlink()
    store = GraphStore(db_path)
    skills = {"perm_skill": mock_perm_skill}
    policy = RetryPolicy(max_retries=3)
    executor = LiveGraphExecutor(store, PermPlanner(), skills, retry_policy=policy)
    run_id = "run_perm_01"

    print("\n▶️  Executing Graph with Permanent Error...")
    report = await executor.run(run_id)
    print(f"\n   • Graph Finished: {report.finished}")
    print(f"   • Node 'perm_node' state: {store.node_state(run_id, 'perm_node')}")
    print("   💡 [Notice] Permanent error stopped immediately without wasting retry budget!")
    print("\n✅ PERMANENT ERROR WORKFLOW COMPLETED!\n")


async def run_adversarial_attack():
    print("\n=======================================================")
    print(" 🛡️ WORKFLOW 4: ADVERSARIAL SECURITY ATTACK DEMO")
    print("=======================================================")
    db_path = Path("/tmp/cli_adv.db")
    if db_path.exists():
        db_path.unlink()
    store = GraphStore(db_path)
    skills = {"deploy_skill": mock_deploy_skill}

    class AdvPlanner:

        async def plan(self, graph, event):
            if event.kind == "run_started":
                return GraphPatch(add=(TaskSpec("task1", "deploy_skill"),), finish=True)
            return GraphPatch()

    executor = LiveGraphExecutor(store, AdvPlanner(), skills)
    run_id = "run_adv_01"
    await executor.run(run_id)

    print("\n😈 Attempting Adversarial Attack: Submitting approval to a non-waiting/finished graph...")
    try:
        store.record_approval_decision(run_id, "task1", approved=True)
        print("❌ SECURITY FAILURE: Illegal mutation was allowed!")
    except GraphMutationError as exc:
        print(f"🛡️ ATTACK BLOCKED SUCCESSFULLY! Store raised: {exc}")
    print("\n✅ ADVERSARIAL SECURITY DEMO COMPLETED!\n")


async def main():
    while True:
        print("\n" + "=" * 55)
        print("       🤖 S13Code Live Graph Interactive Runner")
        print("=" * 55)
        print(" 1. Run Human-in-the-Loop Approval Workflow")
        print(" 2. Run Transient Error Retry Workflow (429 RateLimit)")
        print(" 3. Run Permanent Error Workflow (PermissionDenied)")
        print(" 4. Run Adversarial Security Attack Demo")
        print(" 5. Exit")
        print("=" * 55)

        choice = input("Select an option (1-5): ").strip()
        if choice == "1":
            await run_hitl_workflow()
        elif choice == "2":
            await run_retry_workflow()
        elif choice == "3":
            await run_perm_workflow()
        elif choice == "4":
            await run_adversarial_attack()
        elif choice == "5":
            print("\n👋 Exiting S13Code Runner. Goodbye!\n")
            break
        else:
            print("Invalid choice, try again.")


if __name__ == "__main__":
    asyncio.run(main())
