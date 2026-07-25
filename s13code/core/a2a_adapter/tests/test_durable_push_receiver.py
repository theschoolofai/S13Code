"""In-repo durable push proof: auth, idempotency, WAITING resume, restart-safe artifact."""

from __future__ import annotations

import json

import pytest

from s13code.core.a2a_adapter.durable_push_store import DurablePushStore
from s13code.core.a2a_adapter.push_receiver import PushReceiver
from s13code.core.live_graph import GraphPatch, GraphStore, LiveGraphExecutor, NodeState, TaskSpec


def _push_body(remote_task_id: str, *, text: str, state: str = "completed") -> tuple[dict, bytes]:
    body = {
        "jsonrpc": "2.0",
        "method": "tasks/statusUpdate",
        "params": {
            "kind": "task",
            "id": remote_task_id,
            "status": {"state": state},
            "artifacts": [{"artifactId": "report", "parts": [{"kind": "text", "text": text}]}],
        },
    }
    raw = json.dumps(body, separators=(",", ":")).encode()
    return body, raw


@pytest.mark.asyncio
async def test_durable_push_auth_dedup_resume_and_restart(tmp_path):
    graph = GraphStore(tmp_path / "graph.sqlite")
    push_path = tmp_path / "push.sqlite"
    store = DurablePushStore(push_path)
    receiver = PushReceiver(store, graph)
    run_id = "durable-a2a-push-proof-student-01"
    artifact_text = (
        "An Agent Card advertises capabilities and transports; it grants no local-memory authority.\n"
        "The coordinator must send only explicitly authorized task context and validate the returned artifact."
    )

    class Planner:
        async def plan(self, snapshot, event):
            if event.kind == "run_started":
                node = TaskSpec(
                    "remote_specialist",
                    "a2a_result",
                    {"run_id": snapshot.run_id},
                    {"agent": "remote-a2a-architecture-specialist"},
                )
                return GraphPatch(add=(node,), wait=("remote_specialist",), reason="wait for durable push")
            if event.node_id == "remote_specialist":
                return GraphPatch(finish=True, reason="remote result joined graph")
            return GraphPatch()

    async def result_skill(task: TaskSpec) -> dict:
        binding = store.binding_for_node(task.input["run_id"], task.id)
        assert binding is not None
        snapshot = store.snapshot(binding.remote_task_id)
        assert snapshot is not None
        texts = [part.get("text", "") for item in snapshot["artifacts"] for part in item.get("parts", [])]
        return {
            "remote_task_id": binding.remote_task_id,
            "state": snapshot["state"],
            "artifact_text": "\n".join(texts).strip(),
        }

    runner = LiveGraphExecutor(graph, Planner(), {"a2a_result": result_skill})
    try:
        parked = await runner.run(run_id)
        assert parked.waiting == ("remote_specialist",)
        assert graph.node_state(run_id, "remote_specialist") == NodeState.WAITING

        remote_task_id, token = store.create_binding(run_id=run_id, node_id="remote_specialist")
        body, raw = _push_body(remote_task_id, text=artifact_text)

        denied = await receiver.handle(
            body,
            remote_task_id=remote_task_id,
            idempotency_key="push-1",
            authorization="Bearer wrong-token",
            signature=None,
            raw_payload=raw,
        )
        assert not denied.accepted
        assert "authentication" in denied.reason
        assert graph.node_state(run_id, "remote_specialist") == NodeState.WAITING

        first = await receiver.handle(
            body,
            remote_task_id=remote_task_id,
            idempotency_key="push-1",
            authorization=f"Bearer {token}",
            signature=None,
            raw_payload=raw,
        )
        assert first.accepted and first.resumed and not first.duplicate

        duplicate = await receiver.handle(
            body,
            remote_task_id=remote_task_id,
            idempotency_key="push-1",
            authorization=f"Bearer {token}",
            signature=None,
            raw_payload=raw,
        )
        assert duplicate.accepted and duplicate.duplicate and not duplicate.resumed

        report = await runner.run(run_id, resume=True)
        assert report.finished
        assert report.executed == ("remote_specialist",)
        kinds = [event.kind for event in graph.events(run_id)]
        assert "run_started" in kinds
        assert "a2a_push_received" in kinds
        assert "a2a_task_completed" in kinds
        assert "run_resumed" in kinds

        # Restart-safe: reopen store and still read the terminal artifact.
        store.close()
        restarted = DurablePushStore(push_path)
        snapshot = restarted.snapshot(remote_task_id)
        assert snapshot is not None
        texts = [part.get("text", "") for item in snapshot["artifacts"] for part in item.get("parts", [])]
        assert artifact_text == "\n".join(texts).strip()
        restarted.close()
    finally:
        try:
            store.close()
        except Exception:
            pass
        graph.close()
