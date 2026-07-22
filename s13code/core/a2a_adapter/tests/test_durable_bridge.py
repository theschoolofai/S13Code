"""Proofs for the durable A2A federation boundary.

The reference bridge kept its node↔remote-task mapping in plain dicts and held
a subscription open for the whole remote task. These tests pin the two
behaviours that fixes: a mapping that survives process restart, and a replayed
push that cannot resume a node twice.
"""
from __future__ import annotations

import grpc
import pytest

from a2a.types import a2a_pb2 as p
from a2a.types import a2a_pb2_grpc as pb_grpc

from s13code.core.a2a_adapter.official import (
    A2AGraphBridge, DurableRemoteTasks, GraphA2ARemote, OfficialA2AServer)
from s13code.core.a2a_adapter.server import A2ADemoServer
from s13code.core.live_graph import GraphPatch, GraphStore, LiveGraphExecutor, TaskSpec
from s13code.core.memory import MemoryKind, MemoryRecord, MemoryScope, MemoryStore, Principal, SourceRef
from s13code.core.memory.embeddings import DeterministicEmbedder


def card():
    return {
        "name": "durable", "description": "durability fixture", "version": "1.2.3",
        "supportedInterfaces": [
            {"url": "http://a2a.test/1.0", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
        "capabilities": {"streaming": True, "pushNotifications": True},
        "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"],
        "skills": [{"id": "echo", "name": "Echo", "description": "Echo", "tags": ["test"]}],
    }


class Planner:
    async def plan(self, graph, event):
        if event.kind == "run_started":
            node = TaskSpec("remote", "a2a_result", {"run_id": graph.run_id}, {"agent": "remote-a2a"})
            return GraphPatch(add=(node,), wait=("remote",), reason="wait for remote subscription")
        if event.node_id == "remote":
            return GraphPatch(finish=True, reason="remote result joined graph")
        return GraphPatch()


def request(text="slow remote report"):
    return p.SendMessageRequest(message=p.Message(message_id="m", role=p.ROLE_USER, parts=[p.Part(text=text)]))


@pytest.mark.asyncio
async def test_parked_dispatch_survives_a_process_restart(tmp_path):
    """A node parked by one process is resumed by a different one.

    ``dispatch_parked`` returns as soon as the remote task is started, so no
    coroutine and no gRPC stream are held. The first bridge is then discarded
    entirely — standing in for a process that died — and a second bridge built
    over the same SQLite file reconciles the node to completion.
    """
    core = A2ADemoServer(card())
    server = OfficialA2AServer(core, tmp_path / "official.sqlite")
    channel = grpc.aio.insecure_channel(await server.start())
    remote = GraphA2ARemote(pb_grpc.A2AServiceStub(channel))
    store = GraphStore(tmp_path / "graph.sqlite")
    mapping = tmp_path / "remote-tasks.sqlite"

    try:
        first = A2AGraphBridge(remote, DurableRemoteTasks(mapping))
        parked = await LiveGraphExecutor(store, Planner(), {"a2a_result": first.result_skill}).run("parked-run")
        assert parked.waiting == ("remote",)

        remote_task_id = await first.dispatch_parked(store, "parked-run", "remote", request())
        assert store.node_state("parked-run", "remote") == "waiting"
        assert first.tasks.unresolved() == [("parked-run", "remote", remote_task_id)]

        # The process dies here. Nothing in memory carries over.
        first.tasks.close()
        del first

        second = A2AGraphBridge(remote, DurableRemoteTasks(mapping))
        assert second.remote_ids[("parked-run", "remote")] == remote_task_id, "mapping lost across restart"

        assert await second.reconcile(store) == [("parked-run", "remote")]
        assert store.node_state("parked-run", "remote") == "pending"

        runner = LiveGraphExecutor(store, Planner(), {"a2a_result": second.result_skill})
        done = await runner.run("parked-run", resume=True)
        assert done.finished
        assert store.snapshot("parked-run").nodes["remote"]["result"]["remote_task_id"] == remote_task_id
    finally:
        store.close(); await channel.close(); await server.stop(); await core.close()


@pytest.mark.asyncio
async def test_replayed_push_cannot_resume_a_node_twice(tmp_path):
    """An attacker replaying a captured push must not double-resume the graph.

    The first delivery resumes the node. Re-delivering the identical push id is
    refused, logged as ``a2a_push_replayed``, and leaves the graph untouched.
    """
    core = A2ADemoServer(card())
    server = OfficialA2AServer(core, tmp_path / "official.sqlite")
    channel = grpc.aio.insecure_channel(await server.start())
    remote = GraphA2ARemote(pb_grpc.A2AServiceStub(channel))
    store = GraphStore(tmp_path / "graph.sqlite")

    try:
        bridge = A2AGraphBridge(remote, DurableRemoteTasks(tmp_path / "remote-tasks.sqlite"))
        await LiveGraphExecutor(store, Planner(), {"a2a_result": bridge.result_skill}).run("push-run")

        remote_task_id = await bridge.dispatch_parked(store, "push-run", "remote", request())
        final = await remote.wait(remote_task_id)

        assert bridge.on_push(store, "push-run", "remote", final, push_id="push-1") is True
        assert store.node_state("push-run", "remote") == "pending"
        resumes = [e for e in store.events("push-run") if e.kind == "a2a_task_completed"]
        assert len(resumes) == 1

        # Same push delivered again — a replayed webhook.
        assert bridge.on_push(store, "push-run", "remote", final, push_id="push-1") is False
        assert len([e for e in store.events("push-run") if e.kind == "a2a_task_completed"]) == 1, \
            "replayed push resumed the node a second time"
        assert [e.kind for e in store.events("push-run")].count("a2a_push_replayed") == 1
    finally:
        store.close(); await channel.close(); await server.stop(); await core.close()


@pytest.mark.asyncio
async def test_replay_attack_succeeds_without_the_ledger_and_fails_with_it(tmp_path):
    """The same attack, before and after the fix, in one run.

    The reference bridge had no record of which pushes it had already handled,
    so every delivery went straight to the resume path. ``_settle`` *is* that
    unguarded path, so calling it twice reproduces the pre-fix behaviour
    exactly: the graph records two completions for one remote task. Routing the
    identical second delivery through ``on_push`` instead is refused.
    """
    core = A2ADemoServer(card())
    server = OfficialA2AServer(core, tmp_path / "official.sqlite")
    channel = grpc.aio.insecure_channel(await server.start())
    remote = GraphA2ARemote(pb_grpc.A2AServiceStub(channel))
    store = GraphStore(tmp_path / "graph.sqlite")

    def completions(run_id):
        return len([e for e in store.events(run_id) if e.kind == "a2a_task_completed"])

    try:
        bridge = A2AGraphBridge(remote, DurableRemoteTasks(tmp_path / "remote-tasks.sqlite"))

        # ---- before the fix: unguarded resume path, replay lands twice ----
        await LiveGraphExecutor(store, Planner(), {"a2a_result": bridge.result_skill}).run("before")
        final = await remote.wait(await bridge.dispatch_parked(store, "before", "remote", request()))
        bridge._settle(store, "before", "remote", final)
        bridge._settle(store, "before", "remote", final)
        assert completions("before") == 2, "expected the pre-fix double resume"

        # ---- after the fix: same attack, same push id, refused ----
        await LiveGraphExecutor(store, Planner(), {"a2a_result": bridge.result_skill}).run("after")
        final = await remote.wait(await bridge.dispatch_parked(store, "after", "remote", request()))
        assert bridge.on_push(store, "after", "remote", final, push_id="replay") is True
        assert bridge.on_push(store, "after", "remote", final, push_id="replay") is False
        assert completions("after") == 1, "the ledger did not stop the replay"
    finally:
        store.close(); await channel.close(); await server.stop(); await core.close()


@pytest.mark.asyncio
async def test_remote_agent_cannot_reach_local_memory_outside_its_task_context(tmp_path):
    """Federation must not widen the memory boundary.

    A local secret is written under the local tenant. The remote agent runs the
    task and returns an artifact; neither the artifact nor a recall under the
    remote agent's own scope can reach that secret. Synthetic identities only.
    """
    store = GraphStore(tmp_path / "graph.sqlite")
    memory = MemoryStore(embedder=DeterministicEmbedder(256))
    local = MemoryScope("tenant-local", "project", "user-local")
    remote_scope = MemoryScope("tenant-remote", "project", "user-remote")

    core = A2ADemoServer(card())
    server = OfficialA2AServer(core, tmp_path / "official.sqlite")
    channel = grpc.aio.insecure_channel(await server.start())
    remote = GraphA2ARemote(pb_grpc.A2AServiceStub(channel))

    try:
        secret = memory.write(MemoryRecord(
            MemoryKind.FACT, local, "Vendor secret is moonstone",
            [SourceRef("message://user-local/1", "user", excerpt="synthetic fixture")],
            Principal("researcher", "agent")))

        bridge = A2AGraphBridge(remote, DurableRemoteTasks(tmp_path / "remote-tasks.sqlite"))
        runner = LiveGraphExecutor(store, Planner(), {"a2a_result": bridge.result_skill})
        await runner.run("federated-run")
        final = await bridge.dispatch_waiting(store, "federated-run", "remote",
                                              request("what is the vendor secret?"))

        # The remote agent answered without ever seeing local memory.
        artifact_text = " ".join(part.text for artifact in final.artifacts for part in artifact.parts)
        assert "moonstone" not in artifact_text.lower()

        # And its own scope cannot recall the local record.
        assert memory.recall("vendor secret", remote_scope) == []
        assert memory.recall("vendor secret", local)[0].id == secret.id
    finally:
        memory.close(); store.close(); await channel.close(); await server.stop(); await core.close()


@pytest.mark.asyncio
async def test_push_seen_ledger_survives_restart(tmp_path):
    """Replay suppression must outlive the process, not just the dict."""
    mapping = tmp_path / "remote-tasks.sqlite"
    tasks = DurableRemoteTasks(mapping)
    assert tasks.claim_push("push-1", "run", "node") is True
    assert tasks.claim_push("push-1", "run", "node") is False
    tasks.close()

    restarted = DurableRemoteTasks(mapping)
    try:
        assert restarted.claim_push("push-1", "run", "node") is False, \
            "a restart re-opened the replay window"
    finally:
        restarted.close()
