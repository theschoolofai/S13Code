"""Step 5: Go peer SQLite durability and process restart."""
from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from go_peer_util import running_go_peer
from s13code.core.a2a_adapter.client import A2AClient
from s13code.core.a2a_adapter.trust import AgentCardTrustPolicy


@pytest.mark.go_peer
@pytest.mark.asyncio
async def test_go_peer_in_flight_task_recovers_after_process_restart(tmp_path):
    db = tmp_path / "recover.sqlite"
    trust = AgentCardTrustPolicy(key_resolver=lambda _kid: None, require_signature=False)

    with running_go_peer(GO_PEER_DB=str(db)) as base:
        async with httpx.AsyncClient(timeout=10) as http:
            client = A2AClient(http, trust)
            agent = await client.discover(base)
            pending = await client.send(agent, "slow 5s durable work")
            assert pending["status"]["state"] == "working"
            task_id = pending["id"]

    with running_go_peer(GO_PEER_DB=str(db)) as base:
        async with httpx.AsyncClient(timeout=10) as http:
            client = A2AClient(http, trust)
            agent = await client.discover(base)
            deadline = time.time() + 3
            while time.time() < deadline:
                snap = await client.get(agent, task_id)
                if snap["status"]["state"] == "completed":
                    assert "slow 5s durable work" in snap["artifacts"][0]["parts"][0]["text"]
                    return
                await asyncio.sleep(0.05)
            raise AssertionError(f"task {task_id} did not recover to completed")


@pytest.mark.go_peer
@pytest.mark.asyncio
async def test_go_peer_completed_snapshot_survives_restart(tmp_path):
    db = tmp_path / "snap.sqlite"
    trust = AgentCardTrustPolicy(key_resolver=lambda _kid: None, require_signature=False)

    with running_go_peer(GO_PEER_DB=str(db)) as base:
        async with httpx.AsyncClient(timeout=10) as http:
            client = A2AClient(http, trust)
            agent = await client.discover(base)
            done = await client.send(agent, "hello durable")
            assert done["status"]["state"] == "completed"
            task_id = done["id"]

    with running_go_peer(GO_PEER_DB=str(db)) as base:
        async with httpx.AsyncClient(timeout=10) as http:
            client = A2AClient(http, trust)
            agent = await client.discover(base)
            snap = await client.get(agent, task_id)
            assert snap["status"]["state"] == "completed"
            assert snap["artifacts"][0]["parts"][0]["text"] == "done: hello durable"
