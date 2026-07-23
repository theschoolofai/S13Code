"""End-to-end proof that the durable federation boundary works as a service.

The unit proofs in ``s13code/core/a2a_adapter/tests/test_durable_bridge.py``
exercise the bridge directly. This file runs the same capability the way a user
meets it: a real uvicorn process on a real port, a run posted over HTTP that
returns while its node is parked, and a signed webhook arriving later over a
loopback TCP socket to finish the run.

Nothing here needs Ollama, Gemini keys, or a network: the embedder is
deterministic, the gateway LLM is a stub, and every identity is synthetic.
"""
from __future__ import annotations

import asyncio
import json
import socket
import threading
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
import uvicorn

RECEIVER_TOKEN = "synthetic-receiver-token"  # noqa: S105 — test fixture, not a credential
SIGNING_SECRET = "synthetic-push-secret"  # noqa: S105 — test fixture, not a credential
PROMPT = "Slow remote report: explain in two lines why an agent card is not permission to access local memory."


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def _stub_complete(self, prompt: str, system: str, *, session: str | None = None) -> dict[str, Any]:
    """Stand in for glc_v3 so the proof needs no provider keys.

    It answers from the supplied evidence only, which is enough to show that the
    remote artifact arrived as evidence and that nothing else leaked into it.
    """
    return {"text": f"Answered from supplied evidence.\n{prompt[-400:]}",
            "provider": "stub", "model": "stub-1"}


def _configure(monkeypatch, tmp_path, port: int) -> None:
    """Everything the service reads from the environment, with no real secrets."""
    from s13code.core.memory.embeddings import DeterministicEmbedder
    from s13code.gateway import GatewayClient

    monkeypatch.setenv("S13_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("S13_A2A_GRPC_ENABLED", "1")
    monkeypatch.setenv("S13_A2A_GRPC_PORT", "0")
    monkeypatch.setenv("S13_BASE_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("S13_A2A_PUSH_RECEIVER_TOKEN", RECEIVER_TOKEN)
    monkeypatch.setenv("S13_A2A_PUSH_SIGNING_SECRET", SIGNING_SECRET)
    monkeypatch.setattr(GatewayClient, "complete", _stub_complete)

    import s13code.runtime as runtime_module
    monkeypatch.setattr(runtime_module, "OllamaNomicEmbedder", lambda *a, **k: DeterministicEmbedder(256))


@asynccontextmanager
async def _serving(port: int):
    """Run the real ASGI app under uvicorn on a real port, then stop it."""
    from s13code.main import app

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.05)
    assert server.started, "the service under test did not come up"
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
            yield client, app
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
async def federated_service(monkeypatch, tmp_path):
    """A live S13Code service whose A2A peer is its own official gRPC surface."""
    port = _free_port()
    _configure(monkeypatch, tmp_path, port)
    async with _serving(port) as running:
        yield running


async def _await_finished(client: httpx.AsyncClient, run_id: str, *, tries: int = 200) -> dict[str, Any]:
    for _ in range(tries):
        run = (await client.get(f"/v1/agent/runs/{run_id}")).json()
        if run["finished"]:
            return run
        await asyncio.sleep(0.05)
    raise AssertionError(f"run {run_id} never finished: {run['nodes']}")


@pytest.mark.asyncio
async def test_a_delegated_run_parks_over_http_and_a_signed_webhook_finishes_it(federated_service):
    """The whole capability, over the wire, in the order a user meets it."""
    client, _ = federated_service

    started = (await client.post("/v1/agent/runs", json={
        "prompt": PROMPT, "tenant_id": "course", "project_id": "s13",
        "user_id": "student-synthetic", "agent_id": "assistant"})).json()

    # 1. The HTTP request returns while the node is parked: no worker, no
    #    stream, and no coroutine is held for the remote task.
    assert started["status"] == "waiting"
    assert started["waiting"] == ["remote_specialist"]
    remote_task_id = started["remote_task_ids"]["remote_specialist"]
    assert started["graph"]["nodes"]["remote_specialist"]["state"] == "waiting"

    # 2. The remote completes and its signed webhook resumes the exact node.
    run = await _await_finished(client, started["run_id"])
    remote = run["nodes"]["remote_specialist"]
    assert remote["state"] == "succeeded"
    assert remote["result"]["remote_task_id"] == remote_task_id
    # 3 is TASK_STATE_COMPLETED. Asserting it matters: a *failed* remote task
    # also resumes the node, so "succeeded" alone would hide a broken peer —
    # which is exactly how a self-delegation loop first went unnoticed here.
    assert remote["result"]["state"] == 3, remote["result"]["text"]
    assert remote["result"]["artifacts"][0].startswith("result-")
    assert run["nodes"]["answer"]["state"] == "succeeded"

    kinds = [event["kind"] for event in run["events"]]
    assert "a2a_task_dispatched" in kinds
    assert "a2a_task_progress" in kinds, "the pre-terminal push was not recorded as progress"
    assert kinds.count("a2a_task_completed") == 1

    # 3. The artifact entered as evidence carrying remote provenance.
    assert f"a2a://{remote_task_id}" in run["nodes"]["answer"]["result"]["answer"]


@pytest.mark.asyncio
async def test_a_replayed_webhook_is_refused_by_the_live_endpoint(federated_service):
    """Part 3, against the deployed surface rather than the library.

    The captured delivery is replayed byte for byte with its original
    idempotency key and a valid signature — the strongest form of the attack,
    since everything the receiver checks is genuine except the fact that it has
    already been applied.
    """
    import hashlib
    import hmac

    client, app = federated_service
    started = (await client.post("/v1/agent/runs", json={
        "prompt": PROMPT, "tenant_id": "course", "project_id": "s13",
        "user_id": "student-synthetic", "agent_id": "assistant"})).json()
    run_id = started["run_id"]
    remote_task_id = started["remote_task_ids"]["remote_specialist"]
    run = await _await_finished(client, run_id)
    assert [event["kind"] for event in run["events"]].count("a2a_task_completed") == 1

    task = app.state.s13_a2a.tasks[remote_task_id]
    body = json.dumps({"jsonrpc": "2.0", "method": "tasks/statusUpdate", "params": task.wire()},
                      separators=(",", ":")).encode()
    event_id = hashlib.sha256(f"{task.id}:{task.state.value}:{task.updated_at}".encode()).hexdigest()
    headers = {"Content-Type": "application/json", "Idempotency-Key": event_id, "A2A-Task-ID": task.id,
               "Authorization": f"Bearer {RECEIVER_TOKEN}",
               "A2A-Signature": "sha256=" + hmac.new(SIGNING_SECRET.encode(), body, hashlib.sha256).hexdigest()}

    replayed = await client.post("/v1/a2a/push", content=body, headers=headers)
    assert replayed.status_code == 200
    assert replayed.json()["status"] == "duplicate"

    after = (await client.get(f"/v1/agent/runs/{run_id}")).json()
    kinds = [event["kind"] for event in after["events"]]
    assert kinds.count("a2a_task_completed") == 1, "the replay resumed the node a second time"
    assert kinds.count("a2a_push_replayed") == 1


@pytest.mark.asyncio
async def test_an_unauthenticated_or_unsigned_push_cannot_resume_anything(federated_service):
    """Authentication failure, on the endpoint that actually mutates the graph."""
    client, app = federated_service
    started = (await client.post("/v1/agent/runs", json={
        "prompt": PROMPT, "tenant_id": "course", "project_id": "s13",
        "user_id": "student-synthetic", "agent_id": "assistant"})).json()
    remote_task_id = started["remote_task_ids"]["remote_specialist"]

    body = json.dumps({"jsonrpc": "2.0", "method": "tasks/statusUpdate",
                       "params": {"kind": "task", "id": remote_task_id, "contextId": "forged",
                                  "status": {"state": "completed"},
                                  "artifacts": [{"artifactId": "forged", "parts": [{"text": "attacker text"}]}]}},
                      separators=(",", ":")).encode()

    no_token = await client.post("/v1/a2a/push", content=body, headers={"Content-Type": "application/json"})
    assert no_token.status_code == 401

    import hashlib
    import hmac
    wrong_secret = "sha256=" + hmac.new(b"not-the-secret", body, hashlib.sha256).hexdigest()
    bad_signature = await client.post("/v1/a2a/push", content=body, headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {RECEIVER_TOKEN}",
        "A2A-Signature": wrong_secret})
    assert bad_signature.status_code == 401

    # Neither rejected delivery touched the graph.
    run = (await client.get(f"/v1/agent/runs/{started['run_id']}")).json()
    assert run["nodes"]["remote_specialist"]["state"] == "waiting"


@pytest.mark.asyncio
async def test_an_inbound_delegated_task_does_not_delegate_it_straight_back(federated_service):
    """A delegated task must be answered, not forwarded.

    The inbound A2A leg runs the same runtime with the same planner, so a
    delegating prompt would otherwise park a second node and hand the task
    back to the peer — a federation loop that only shows up once the peer is
    real. The inbound leg therefore runs with delegation switched off.
    """
    client, app = federated_service
    started = (await client.post("/v1/agent/runs", json={
        "prompt": PROMPT, "tenant_id": "course", "project_id": "s13",
        "user_id": "student-synthetic", "agent_id": "assistant"})).json()
    await _await_finished(client, started["run_id"])

    remote_task_id = started["remote_task_ids"]["remote_specialist"]
    assert app.state.s13_a2a.tasks[remote_task_id].state == "completed"
    # Exactly one delegation exists: the outbound one. The inbound leg answered.
    parked = [task for task in app.state.s13_a2a.tasks.values()]
    assert len(parked) == 1, "the inbound leg delegated the task onward"


@pytest.mark.asyncio
async def test_a_run_parked_by_one_process_is_finished_by_another(monkeypatch, tmp_path):
    """Process restart, at service level rather than library level.

    The first service parks the node and is then shut down entirely. A second
    service starts over the same data directory, inherits a graph node that is
    durably WAITING plus a mapping row naming the remote task, and carries the
    run to a finished answer. Nothing in the first process survives.
    """
    from s13code.core.a2a_adapter.server import A2ADemoServer
    from s13code.core.live_graph import GraphStore

    port = _free_port()
    _configure(monkeypatch, tmp_path, port)

    # Hold the remote task open for the whole of the first process, so the run
    # provably cannot be finished by the process that started it.
    complete_later = A2ADemoServer._complete_later
    monkeypatch.setattr(A2ADemoServer, "_complete_later",
                        lambda self, task, delay: complete_later(self, task, 30))

    async with _serving(port) as (client, _):
        started = (await client.post("/v1/agent/runs", json={
            "prompt": PROMPT, "tenant_id": "course", "project_id": "s13",
            "user_id": "student-synthetic", "agent_id": "assistant"})).json()
        run_id, remote_task_id = started["run_id"], started["remote_task_ids"]["remote_specialist"]
        assert started["status"] == "waiting"

    # --- the process is gone; only SQLite on disk carries the delegation ---
    mapping = tmp_path / "state" / "a2a-remote-tasks.sqlite"
    assert mapping.exists(), "the node↔remote-task mapping was never persisted"
    dead = GraphStore(tmp_path / "state" / "graph.sqlite")
    try:
        assert dead.node_state(run_id, "remote_specialist") == "waiting", \
            "the first process finished the run, so this proves nothing about restart"
    finally:
        dead.close()
    monkeypatch.setattr(A2ADemoServer, "_complete_later", complete_later)

    async with _serving(port) as (client, _):
        run = await _await_finished(client, run_id)
        assert run["nodes"]["remote_specialist"]["state"] == "succeeded"
        assert run["nodes"]["remote_specialist"]["result"]["remote_task_id"] == remote_task_id
        assert run["nodes"]["answer"]["state"] == "succeeded"
        assert [event["kind"] for event in run["events"]].count("a2a_task_completed") == 1


@pytest.mark.asyncio
async def test_a_push_for_a_task_this_service_never_delegated_is_refused(federated_service):
    """A correctly signed push cannot invent work the local graph never sent."""
    import hashlib
    import hmac

    client, _ = federated_service
    body = json.dumps({"jsonrpc": "2.0", "method": "tasks/statusUpdate",
                       "params": {"kind": "task", "id": "task-we-never-delegated", "contextId": "x",
                                  "status": {"state": "completed"}}}, separators=(",", ":")).encode()
    response = await client.post("/v1/a2a/push", content=body, headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {RECEIVER_TOKEN}",
        "A2A-Signature": "sha256=" + hmac.new(SIGNING_SECRET.encode(), body, hashlib.sha256).hexdigest()})
    assert response.status_code == 404
    assert response.json()["status"] == "unknown_task"
