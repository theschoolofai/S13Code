from __future__ import annotations


def test_s13code_advertises_an_a2a_agent_card(app_client):
    response = app_client.get("/.well-known/agent-card.json")
    assert response.status_code == 200
    card = response.json()
    assert card["name"] == "S13 live-agent runtime"
    assert card["supportedInterfaces"][0]["protocolBinding"] == "JSONRPC"
    assert card["capabilities"] == {"streaming": True, "pushNotifications": True}


def test_s13code_exposes_durable_push_receiver(app_client):
    response = app_client.post("/a2a/push", json={"jsonrpc": "2.0", "method": "tasks/statusUpdate", "params": {}})
    assert response.status_code == 400
