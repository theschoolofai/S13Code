"""Step 2: bearer auth on the Go peer JSON-RPC surface."""
from __future__ import annotations

import httpx
import pytest

from s13code.core.a2a_adapter.client import A2AClient
from s13code.core.a2a_adapter.trust import AgentCardTrustPolicy


@pytest.mark.go_peer
def test_go_peer_rpc_rejects_missing_and_wrong_bearer(go_peer_authed_base_url):
    base = go_peer_authed_base_url
    payload = {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "message/send",
        "params": {
            "message": {
                "kind": "message",
                "messageId": "m",
                "role": "user",
                "parts": [{"kind": "text", "text": "hello"}],
            }
        },
    }
    missing = httpx.post(f"{base}/a2a", json=payload, timeout=5)
    assert missing.status_code == 401
    assert missing.headers.get("www-authenticate", "").lower().startswith("bearer")
    assert missing.json()["error"]["message"] == "A2A transport authentication required"

    wrong = httpx.post(
        f"{base}/a2a",
        json=payload,
        headers={"Authorization": "Bearer wrong-token"},
        timeout=5,
    )
    assert wrong.status_code == 401


@pytest.mark.go_peer
@pytest.mark.asyncio
async def test_a2a_client_auth_failure_then_success(go_peer_authed_base_url):
    base = go_peer_authed_base_url
    token = "go-peer-test-token"
    trust = AgentCardTrustPolicy(key_resolver=lambda _kid: None, require_signature=False)

    async with httpx.AsyncClient(timeout=10) as http:
        denied = A2AClient(http, trust)
        agent = await denied.discover(base)
        with pytest.raises(httpx.HTTPStatusError) as raised:
            await denied.send(agent, "should fail")
        assert raised.value.response.status_code == 401

        allowed = A2AClient(http, trust, auth_headers={"Authorization": f"Bearer {token}"})
        agent = await allowed.discover(base)
        result = await allowed.send(agent, "hello from s13")
        assert result["status"]["state"] == "completed"
        text = result["artifacts"][0]["parts"][0]["text"]
        assert "hello from s13" in text


@pytest.mark.go_peer
def test_go_peer_card_stays_public_when_rpc_requires_auth(go_peer_authed_base_url):
    response = httpx.get(f"{go_peer_authed_base_url}/.well-known/agent-card.json", timeout=5)
    assert response.status_code == 200
    assert response.json()["name"] == "S13 Go A2A peer"
