"""Interactive Demonstration of Human-in-the-Loop (HITL) Approval in S13Code Live Graph."""

import asyncio
import os
from pathlib import Path

from s13code.core.live_graph import (
    GraphPatch,
    GraphStore,
    LiveGraphExecutor,
    NodeState,
    TaskSpec,
)


async def approval_skill(task: TaskSpec):
    return {"status": "approval_granted"}


async def deploy_skill(task: TaskSpec):
    print("\n🚀 [ACTION EXECUTED] High-stakes deployment to Production succeeded!")
    return {"status": "deployed_to_production", "environment": "prod-us-east-1"}


class HITLPlanner:
    """Outcome-driven planner that pauses high-stakes tasks for human approval."""

    async def plan(self, graph, event):
        print(f"  [Graph Event] {event.kind} (node={event.node_id})")
        if event.kind == "run_started":
            # Park deploy_approval node in WAITING state
            return GraphPatch(
                add=(TaskSpec("deploy_approval", "approval_skill"),),
                wait=("deploy_approval",),
                reason="High-stakes deployment requires human approval",
            )
        if event.kind == "task_succeeded" and event.node_id == "deploy_approval":
            # Triggered after human approval resumes deploy_approval
            return GraphPatch(
                add=(TaskSpec("production_deploy", "deploy_skill"),),
                connect=(("deploy_approval", "production_deploy"),),
            )
        if event.kind == "task_succeeded" and event.node_id == "production_deploy":
            return GraphPatch(finish=True, reason="Deployment process complete")
        return GraphPatch()


async def main():
    db_path = Path("/tmp/demo_hitl.db")
    if db_path.exists():
        db_path.unlink()

    store = GraphStore(db_path)
    planner = HITLPlanner()
    skills = {"approval_skill": approval_skill, "deploy_skill": deploy_skill}
    executor = LiveGraphExecutor(store, planner, skills)
    run_id = "hitl_run_001"

    print("\n" + "=" * 60)
    print("STEP 1: Starting Live Task Graph (HITL Pause Mode)")
    print("=" * 60)
    report1 = await executor.run(run_id)

    print(f"\n📊 Run Finished: {report1.finished}")
    print(f"⏳ Waiting Nodes: {report1.waiting}")
    print(f"🔒 Task 'deploy_approval' State: {store.node_state(run_id, 'deploy_approval')}")
    print("💡 Notice: The task is parked in WAITING state without blocking any worker thread!")

    print("\n" + "=" * 60)
    print("STEP 2: Recording External Human Approval Decision")
    print("=" * 60)

    # Record Human Approval
    store.record_approval_decision(
        run_id,
        "deploy_approval",
        approved=True,
        payload={"approver": "security_admin@company.com", "role": "lead_engineer"},
    )
    print(f"✅ Approval Recorded! Task 'deploy_approval' State -> {store.node_state(run_id, 'deploy_approval')}")

    print("\n" + "=" * 60)
    print("STEP 3: Resuming Live Task Graph Execution")
    print("=" * 60)
    report2 = await executor.run(run_id, resume=True)

    print(f"\n🎉 Final Run Finished: {report2.finished}")
    print(f"✅ Executed Tasks: {report2.executed}")
    print(f"🏁 Task 'production_deploy' State -> {store.node_state(run_id, 'production_deploy')}")
    print("=" * 60 + "\n")


if __name__ == "__main__":
    asyncio.run(main())
