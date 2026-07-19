"""HTTP-level proof that the runtime retries a transient vendor quote."""

from __future__ import annotations

import s13code.routes as agent_route
from s13code.core.memory.embeddings import DeterministicEmbedder


def test_vendor_quote_retries_transient_blip_and_cancels_hold(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(256)

    async def fake_gateway(_app, prompt: str, _system: str):
        return {
            "text": "Recommend Framework SKU-FRAME-13 at ₹72,000 after the quote recovered from one blip.",
            "provider": "fake",
            "model": "fake",
        }

    monkeypatch.setattr(agent_route, "gateway_text_llm", fake_gateway)
    prompt = (
        "Get a vendor quote for SKU-FRAME-13; hold inventory speculatively while quoting. "
        "If the network blips, retry the same quote task."
    )
    response = app_client.post("/v1/agent/runs", json={
        "tenant_id": "course",
        "project_id": "vendor-retry",
        "user_id": "student-01",
        "agent_id": "assistant",
        "prompt": prompt,
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "completed"
    assert "72,000" in body["answer"] or "72000" in body["answer"].replace(",", "")
    nodes = body["graph"]["nodes"]
    assert nodes["quote"]["state"] == "succeeded"
    assert nodes["quote"]["result"]["price_inr"] == 72000
    assert nodes["hold_inventory"]["state"] == "cancelled"
    assert nodes["hold_inventory"]["result"] is None
    assert "recommend" in nodes
    kinds = [event["kind"] for event in body["events"]]
    assert "task_retried" in kinds
    assert kinds.count("task_failed") >= 1
    first_add = next(
        event["payload"]["add"] for event in body["events"] if event["kind"] == "graph_patched"
    )
    assert first_add == ["quote", "hold_inventory"]
    assert body["trace"]["agents"]["quote"]["agent"] == "vendor_quote"
    assert body["trace"]["agents"]["recommend"]["agent"] == "quote_recommender"
