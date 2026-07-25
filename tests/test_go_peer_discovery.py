"""Step 1: discover the Go A2A peer Agent Card (golden + live)."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from s13code.core.a2a_adapter.schema import negotiate_interface, validate_agent_card

ROOT = Path(__file__).resolve().parents[1]
GOLDEN_CARD = ROOT / "examples" / "a2a-peer-go" / "testdata" / "agent-card.json"


def test_golden_go_peer_agent_card_validates_and_negotiates_jsonrpc_10():
    card = json.loads(GOLDEN_CARD.read_text())
    validate_agent_card(card)
    interface = negotiate_interface(card, bindings=("JSONRPC",), versions=("1.0",))
    assert interface["protocolBinding"] == "JSONRPC"
    assert interface["protocolVersion"] == "1.0"
    assert interface["url"].endswith("/a2a")


@pytest.mark.go_peer
def test_live_go_peer_agent_card_discovery(go_peer_base_url):
    response = httpx.get(f"{go_peer_base_url}/.well-known/agent-card.json", timeout=5)
    assert response.status_code == 200
    card = response.json()
    validate_agent_card(card)
    interface = negotiate_interface(card, bindings=("JSONRPC",), versions=("1.0",))
    assert interface["protocolVersion"] == "1.0"
    assert interface["protocolBinding"] == "JSONRPC"
    assert interface["url"] == f"{go_peer_base_url}/a2a"
    assert card["name"] == "S13 Go A2A peer"
    assert {skill["id"] for skill in card["skills"]} >= {"echo", "slow"}


@pytest.mark.go_peer
def test_live_go_peer_healthz(go_peer_base_url):
    response = httpx.get(f"{go_peer_base_url}/healthz", timeout=5)
    assert response.status_code == 200
    body = response.json()
    assert body == {"ok": True, "service": "a2a-peer-go"}
