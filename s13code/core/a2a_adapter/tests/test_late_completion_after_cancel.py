"""Part 3: late terminal push after cancellation must not resume or leak artifacts."""

import asyncio
import json

import grpc
import pytest
from a2a.types import a2a_pb2 as p
from a2a.types import a2a_pb2_grpc as pb_grpc

from s13code.core.a2a_adapter.durable_push_store import DurablePushStore
from s13code.core.a2a_adapter.official import A2AGraphBridge, GraphA2ARemote, OfficialA2AServer
from s13code.core.a2a_adapter.push_receiver import PushReceiver
from s13code.core.a2a_adapter.server import A2ADemoServer
from s13code.core.live_graph import GraphPatch, GraphStore, LiveGraphExecutor, NodeState, TaskSpec


def card():
    return {
        "name": "durable", "description": "hardening fixture", "version": "1.2.3",
        "supportedInterfaces": [{"url": "http://a2a.test/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
        "capabilities": {"streaming": True, "pushNotifications": True},
        "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"],
        "skills": [{"id": "echo", "name": "Echo", "description": "Echo", "tags": ["test"]}],
    }


def _terminal_push(remote_task_id: str, *, text: str) -> tuple[dict, bytes]:
    body = {
        "jsonrpc": "2.0",
        "method": "tasks/statusUpdate",
        "params": {
            "kind": "task",
            "id": remote_task_id,
            "status": {"state": "completed"},
            "artifacts": [{"artifactId": "late-result", "parts": [{"kind": "text", "text": text}]}],
        },
    }
    raw = json.dumps(body, separators=(",", ":")).encode()
    return body, raw


@pytest.mark.asyncio
async def test_late_completion_push_after_cancel_is_ignored(tmp_path):
    core = A2ADemoServer(card())
    server = OfficialA2AServer(core, tmp_path / "official.sqlite")
    channel = grpc.aio.insecure_channel(await server.start())
    graph = GraphStore(tmp_path / "graph.sqlite")
    push_store = DurablePushStore(tmp_path / "push.sqlite")
    receiver = PushReceiver(push_store, graph)
    bridge = A2AGraphBridge(GraphA2ARemote(pb_grpc.A2AServiceStub(channel)), push_store=push_store)

    class Planner:
        async def plan(self, snapshot, event):
            if event.kind == "run_started":
                node = TaskSpec("remote", "a2a_result", {"run_id": snapshot.run_id}, {"agent": "remote-a2a"})
                return GraphPatch(add=(node,), wait=("remote",), reason="wait for durable push")
            if event.node_id == "remote":
                return GraphPatch(finish=True, reason="remote result joined graph")
            return GraphPatch()

    runner = LiveGraphExecutor(graph, Planner(), {"a2a_result": bridge.result_skill})
    request = p.SendMessageRequest(message=p.Message(message_id="m", role=p.ROLE_USER,
                                                       parts=[p.Part(text="slow remote report")]))
    late_text = "LATE ARTIFACT THAT MUST NOT JOIN THE GRAPH"
    try:
        parked = await runner.run("cancel-run")
        assert parked.waiting == ("remote",)
        dispatch = asyncio.create_task(bridge.dispatch_waiting(graph, "cancel-run", "remote", request))
        for _ in range(40):
            if ("cancel-run", "remote") in bridge.remote_ids:
                break
            await asyncio.sleep(0.005)
        remote_id = bridge.remote_ids[("cancel-run", "remote")]
        binding = push_store.binding(remote_id)
        assert binding is not None

        decision = graph.record_external_event("cancel-run", "graph_cancel_requested", "remote", {})
        graph.apply_patch("cancel-run", GraphPatch(cancel=("remote",), finish=True, reason="caller cancelled"),
                          trigger_event=decision.sequence)
        await bridge.cancel_node(graph, "cancel-run", "remote")
        assert graph.node_state("cancel-run", "remote") == NodeState.CANCELLED

        body, raw = _terminal_push(remote_id, text=late_text)
        outcome = await receiver.handle(
            body,
            remote_task_id=remote_id,
            idempotency_key="late-after-cancel",
            authorization=f"Bearer {binding.callback_token}",
            signature=None,
            raw_payload=raw,
        )
        assert outcome.accepted
        assert outcome.ignored
        assert not outcome.resumed
        assert graph.node_state("cancel-run", "remote") == NodeState.CANCELLED

        await dispatch
        result = await bridge.result_skill(TaskSpec("remote", "a2a_result", {"run_id": "cancel-run"}))
        assert late_text not in result.get("artifact_text", "")
    finally:
        push_store.close()
        graph.close()
        await channel.close()
        await server.stop()
        await core.close()
