"""Step 3: Go peer task lifecycle via S13 A2AClient."""
from __future__ import annotations

import asyncio

import httpx
import pytest

from s13code.core.a2a_adapter.client import A2AClient
from s13code.core.a2a_adapter.trust import AgentCardTrustPolicy


def _client(http: httpx.AsyncClient) -> A2AClient:
    trust = AgentCardTrustPolicy(key_resolver=lambda _kid: None, require_signature=False)
    return A2AClient(http, trust)


@pytest.mark.go_peer
@pytest.mark.asyncio
async def test_go_peer_echo_completion_artifact(go_peer_base_url):
    async with httpx.AsyncClient(timeout=10) as http:
        client = _client(http)
        agent = await client.discover(go_peer_base_url)
        assert agent.endpoint.endswith("/a2a")
        done = await client.send(agent, "hello from s13")
        assert done["status"]["state"] == "completed"
        assert done["artifacts"][0]["parts"][0]["text"] == "done: hello from s13"
        again = await client.get(agent, done["id"])
        assert again["status"]["state"] == "completed"


@pytest.mark.go_peer
@pytest.mark.asyncio
async def test_go_peer_slow_progress_then_complete(go_peer_base_url):
    async with httpx.AsyncClient(timeout=10) as http:
        client = _client(http)
        agent = await client.discover(go_peer_base_url)
        pending = await client.send(agent, "slow 120ms progress check")
        assert pending["status"]["state"] == "working"
        task_id = pending["id"]
        for _ in range(50):
            snap = await client.get(agent, task_id)
            if snap["status"]["state"] == "completed":
                assert "slow 120ms progress check" in snap["artifacts"][0]["parts"][0]["text"]
                return
            await asyncio.sleep(0.05)
        raise AssertionError("slow task never completed")


@pytest.mark.go_peer
@pytest.mark.asyncio
async def test_go_peer_cancel_blocks_late_completion(go_peer_base_url):
    async with httpx.AsyncClient(timeout=10) as http:
        client = _client(http)
        agent = await client.discover(go_peer_base_url)
        pending = await client.send(agent, "slow 400ms should cancel")
        assert pending["status"]["state"] == "working"
        canceled = await client.cancel(agent, pending["id"])
        assert canceled["status"]["state"] == "canceled"
        await asyncio.sleep(0.5)
        final = await client.get(agent, pending["id"])
        assert final["status"]["state"] == "canceled"
        assert "artifacts" not in final


@pytest.mark.go_peer
@pytest.mark.asyncio
async def test_go_peer_get_unknown_task(go_peer_base_url):
    async with httpx.AsyncClient(timeout=10) as http:
        client = _client(http)
        agent = await client.discover(go_peer_base_url)
        with pytest.raises(httpx.HTTPStatusError) as raised:
            await client.get(agent, "missing-task-id")
        assert raised.value.response.status_code == 404
