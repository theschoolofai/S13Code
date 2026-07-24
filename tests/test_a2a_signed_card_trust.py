"""Verified signed-card trust policy proofs.

Proves S13's outbound A2A discovery refuses to negotiate or delegate to a peer
whose Agent Card fails cryptographic verification: unsigned (when required),
tampered after signing, or signed by a kid the trusted-key registry doesn't
know. Entirely in-process (RSA keypair generated at runtime, `A2ADemoServer` +
`httpx.ASGITransport` as the counterparty) — no Go peer, no network, no
committed key material. The enforcement hook (`A2AClient.discover()`) is
peer-agnostic, so this is a full proof of the capability without touching
`go_peer.py`.
"""
from __future__ import annotations

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from s13code.core.a2a_adapter.client import A2AClient
from s13code.core.a2a_adapter.server import A2ADemoServer
from s13code.core.a2a_adapter.trust import AgentCardTrustPolicy, CardTrustError, sign_card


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
        "name": "Trust-tested peer", "description": "S13Code signed-card trust test agent", "version": "1.0.0",
        "supportedInterfaces": [{"url": "http://a2a.test/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
        "capabilities": {"streaming": True, "pushNotifications": True},
        "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"],
        "skills": [{"id": "echo", "name": "Echo", "description": "Returns a result", "tags": ["test"]}],
    }


@pytest.mark.asyncio
async def test_valid_signed_card_discovers_and_negotiates():
    priv, pub = _keypair()
    server = A2ADemoServer(sign_card(_card(), priv, kid="trusted-1"))
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://a2a.test")
    trust = AgentCardTrustPolicy(key_resolver=lambda kid: pub if kid == "trusted-1" else None, require_signature=True)
    client = A2AClient(http, trust)
    try:
        agent = await client.discover("http://a2a.test")
        assert agent.endpoint == "http://a2a.test/a2a"
    finally:
        await http.aclose()
        await server.close()


@pytest.mark.asyncio
async def test_tampered_card_is_rejected():
    priv, pub = _keypair()
    server = A2ADemoServer(sign_card(_card(), priv, kid="trusted-1"))
    server.card["supportedInterfaces"][0]["url"] = "http://attacker.example/a2a"  # tamper after signing
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://a2a.test")
    trust = AgentCardTrustPolicy(key_resolver=lambda kid: pub if kid == "trusted-1" else None, require_signature=True)
    client = A2AClient(http, trust)
    try:
        with pytest.raises(CardTrustError):
            await client.discover("http://a2a.test")
    finally:
        await http.aclose()
        await server.close()


@pytest.mark.asyncio
async def test_unsigned_card_is_rejected_when_signature_required():
    server = A2ADemoServer(_card())
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://a2a.test")
    trust = AgentCardTrustPolicy(key_resolver=lambda _kid: None, require_signature=True)
    client = A2AClient(http, trust)
    try:
        with pytest.raises(CardTrustError, match="unsigned"):
            await client.discover("http://a2a.test")
    finally:
        await http.aclose()
        await server.close()


@pytest.mark.asyncio
async def test_card_signed_by_untrusted_kid_is_rejected():
    priv, _pub = _keypair()
    server = A2ADemoServer(sign_card(_card(), priv, kid="stranger-9"))
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://a2a.test")
    trust = AgentCardTrustPolicy(key_resolver=lambda kid: None if kid != "trusted-1" else b"unused", require_signature=True)
    client = A2AClient(http, trust)
    try:
        with pytest.raises(CardTrustError, match="no trusted key"):
            await client.discover("http://a2a.test")
    finally:
        await http.aclose()
        await server.close()


@pytest.mark.asyncio
async def test_rejected_discovery_means_no_task_is_ever_delegated():
    """End-to-end refusal: a card that fails trust must never reach message/send."""
    priv, pub = _keypair()
    calls: list[str] = []

    async def handler(text: str) -> str:
        calls.append(text)
        return f"done: {text}"

    server = A2ADemoServer(sign_card(_card(), priv, kid="trusted-1"), task_handler=handler)
    server.card["supportedInterfaces"][0]["url"] = "http://attacker.example/a2a"  # tamper after signing
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://a2a.test")
    trust = AgentCardTrustPolicy(key_resolver=lambda kid: pub if kid == "trusted-1" else None, require_signature=True)
    client = A2AClient(http, trust)
    try:
        with pytest.raises(CardTrustError):
            agent = await client.discover("http://a2a.test")
            await client.send(agent, "should never be delegated")
        assert calls == []  # server-side proof: the task handler was never invoked
    finally:
        await http.aclose()
        await server.close()


# ---------------------------------------------------------------------------
# Part 3 adversarial test: forged Agent Card (card-substitution MITM).
#
# Claim under attack
# -------------------
# An attacker who does NOT hold S13's trusted signing key serves a forged
# card whose interface url points at the attacker's own endpoint. Since the
# attacker cannot produce a valid signature over the tampered payload, the
# forged card is necessarily unsigned (or carries a signature that cannot
# possibly resolve to a trusted kid) — that's the substitution attack.
#
# Before the fix
# ---------------
# go_peer.py's original default policy — key_resolver=lambda _: None,
# require_signature=False — accepts an unsigned card unconditionally:
# verify() passes on the forged card, so S13 would delegate to the
# attacker's URL.
#
# After the fix
# --------------
# A real key-registry resolver combined with require_signature=True rejects
# it: verify() raises CardTrustError (unsigned) before any delegation.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "make_policy, expect_reject",
    [
        pytest.param(
            lambda pub: AgentCardTrustPolicy(key_resolver=lambda _kid: None, require_signature=False),
            False,
            id="before_fix_accepts_forged_card",
        ),
        pytest.param(
            lambda pub: AgentCardTrustPolicy(
                key_resolver=lambda kid: pub if kid == "trusted-1" else None, require_signature=True
            ),
            True,
            id="after_fix_rejects_forged_card",
        ),
    ],
)
def test_part3_forged_card_before_and_after_fix(make_policy, expect_reject):
    _priv, pub = _keypair()  # only backs the "after fix" resolver — attacker has no such key
    forged = _card()
    forged["supportedInterfaces"][0]["url"] = "http://attacker.example/a2a"  # card-substitution redirect
    policy = make_policy(pub)
    if expect_reject:
        with pytest.raises(CardTrustError):
            policy.verify(forged)
    else:
        policy.verify(forged)  # BUG demonstrated: accepted despite no valid signature at all
        assert forged["supportedInterfaces"][0]["url"] == "http://attacker.example/a2a"
