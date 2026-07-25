"""GoPeerClient wiring for the trusted-key registry (S13_A2A_TRUSTED_KEYS).

Proves the resolver added in trust.py actually gates the one production
delegation path (`GoPeerClient.from_env()`, used by `run_go_peer()` in
runtime.py): unchanged/permissive when no registry is configured, and a real
refusal — no `message/send` ever reaches the peer's task handler — when a
forged card fails verification. In-process (`A2ADemoServer` + `httpx.ASGITransport`
injected as `GoPeerClient`'s http client), no live Go subprocess needed.
"""
from __future__ import annotations

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from s13code.core.a2a_adapter.server import A2ADemoServer
from s13code.core.a2a_adapter.trust import CardTrustError, sign_card
from s13code.go_peer import GoPeerClient


def _keypair() -> tuple[bytes, bytes]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    pub = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return priv, pub


def _card() -> dict:
    return {
        "name": "Go peer (test double)", "description": "Signed-card trust test double", "version": "1.0.0",
        "supportedInterfaces": [{"url": "http://a2a.test/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
        "capabilities": {"streaming": True, "pushNotifications": True},
        "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"],
        "skills": [{"id": "echo", "name": "Echo", "description": "Returns a result", "tags": ["test"]}],
    }


def test_from_env_stays_permissive_when_no_registry_configured(monkeypatch):
    """Regression: unchanged behavior when S13_A2A_TRUSTED_KEYS is unset."""
    monkeypatch.setenv("S13_A2A_GO_PEER", "http://127.0.0.1:8200")
    monkeypatch.delenv("S13_A2A_TRUSTED_KEYS", raising=False)
    peer = GoPeerClient.from_env()
    assert peer is not None
    assert peer._trust.require_signature is False
    assert peer._trust.key_resolver("anything") is None


def test_from_env_wires_real_registry_when_configured(monkeypatch, tmp_path):
    monkeypatch.setenv("S13_A2A_GO_PEER", "http://127.0.0.1:8200")
    key_path = tmp_path / "pub.pem"
    key_path.write_bytes(b"fake-pem-bytes")
    monkeypatch.setenv("S13_A2A_TRUSTED_KEYS", f"go-peer-1={key_path}")
    peer = GoPeerClient.from_env()
    assert peer is not None
    assert peer._trust.require_signature is True
    assert peer._trust.key_resolver("go-peer-1") == b"fake-pem-bytes"
    assert peer._trust.key_resolver("unknown-kid") is None


@pytest.mark.asyncio
async def test_go_peer_refuses_to_delegate_on_forged_card():
    """End-to-end refusal through the real production wiring: no message/send."""
    calls: list[str] = []

    async def handler(text: str) -> str:
        calls.append(text)
        return f"done: {text}"

    # Attacker has no trusted signing key, so the forged card is unsigned.
    server = A2ADemoServer(_card(), task_handler=handler)
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://a2a.test")
    _priv, pub = _keypair()
    peer = GoPeerClient(
        "http://a2a.test", http=http,
        key_resolver=lambda kid: pub if kid == "go-peer-1" else None,
        require_signature=True,
    )
    try:
        with pytest.raises(CardTrustError):
            await peer.run("should never be delegated")
        assert calls == []  # server-side proof: the task handler was never invoked
    finally:
        await http.aclose()
        await server.close()


@pytest.mark.asyncio
async def test_go_peer_delegates_when_card_is_validly_signed():
    """Sanity: a genuinely trusted card still delegates normally through GoPeerClient."""
    priv, pub = _keypair()
    server = A2ADemoServer(sign_card(_card(), priv, kid="go-peer-1"))
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://a2a.test")
    peer = GoPeerClient(
        "http://a2a.test", http=http,
        key_resolver=lambda kid: pub if kid == "go-peer-1" else None,
        require_signature=True,
    )
    try:
        result = await peer.run("hello from graph")
        assert result["status"]["state"] == "completed"
        assert "hello from graph" in result["text"]
    finally:
        await http.aclose()
        await server.close()
