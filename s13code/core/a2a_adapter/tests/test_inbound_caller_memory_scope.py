"""Inbound A2A tasks are confined to a memory scope derived from the authenticated caller."""
from __future__ import annotations

import httpx
import pytest

from s13code.core.a2a_adapter.server import A2ADemoServer, caller_identity
from s13code.core.memory.embeddings import DeterministicEmbedder
from s13code.core.memory.models import MemoryKind, MemoryRecord, MemoryScope, Principal, SourceRef
from s13code.core.memory.store import MemoryStore


def card() -> dict:
    return {
        "name": "S13 inbound", "description": "inbound task test agent", "version": "1.0.0",
        "supportedInterfaces": [{"url": "http://a2a.test/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
        "capabilities": {"streaming": True, "pushNotifications": True},
        "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"],
        "skills": [{"id": "echo", "name": "Echo", "description": "returns a result", "tags": ["test"]}],
    }


def send(text: str) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": "message/send",
            "params": {"message": {"messageId": "m", "role": "user", "parts": [{"kind": "text", "text": text}]}}}


def inbound_scope(principal: str | None) -> MemoryScope:
    return MemoryScope("a2a", "inbound", principal or "remote-agent", "s13code")


@pytest.mark.asyncio
async def test_authenticated_send_reaches_handler_with_caller_principal():
    seen: list[tuple[str, str | None]] = []

    async def handler(text: str, principal: str | None) -> str:
        seen.append((text, principal))
        return "ok"

    server = A2ADemoServer(card(), task_handler=handler, bearer_tokens={"tok-A", "tok-B"})
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://a2a.test")
    try:
        await http.post("/a2a", json=send("hi A"), headers={"Authorization": "Bearer tok-A"})
        await http.post("/a2a", json=send("hi B"), headers={"Authorization": "Bearer tok-B"})
    finally:
        await http.aclose()
        await server.close()

    assert [text for text, _ in seen] == ["hi A", "hi B"]
    principal_a, principal_b = seen[0][1], seen[1][1]
    assert principal_a == caller_identity("tok-A") and principal_a.startswith("caller-")
    assert principal_b == caller_identity("tok-B")
    assert principal_a != principal_b


def test_caller_identity_is_stable_and_hides_the_raw_token():
    assert caller_identity("tok-A") == caller_identity("tok-A")
    assert caller_identity("tok-A") != caller_identity("tok-B")
    assert "tok-A" not in caller_identity("tok-A")


async def _mem_op(store: MemoryStore, text: str, user: str) -> str:
    """Minimal stand-in for handle_a2a_task: write/recall FACTs under the inbound caller scope."""
    scope = inbound_scope(user)
    if text.startswith("remember:"):
        fact = text.split("remember:", 1)[1].strip()
        store.write(MemoryRecord(MemoryKind.FACT, scope, fact, [SourceRef("a2a://inbound/task", "remote-agent")],
                                 Principal(user, "agent")))
        return "stored"
    hits = store.recall(text, scope, kinds=[MemoryKind.FACT])
    return " | ".join(h.text for h in hits) if hits else "(no memory)"


def _memory_server(store: MemoryStore, *, use_principal: bool) -> A2ADemoServer:
    if use_principal:
        async def handler(text: str, principal: str | None) -> str:
            return await _mem_op(store, text, principal or "remote-agent")
    else:  # pre-fix behaviour: one fixed scope for every caller
        async def handler(text: str) -> str:  # type: ignore[misc]
            return await _mem_op(store, text, "remote-agent")
    return A2ADemoServer(card(), task_handler=handler, bearer_tokens={"tok-A", "tok-B"})


async def _rpc(server: A2ADemoServer, text: str, token: str, *, context_id: str | None = None) -> str:
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://a2a.test")
    body = send(text)
    if context_id is not None:
        body["params"]["message"]["contextId"] = context_id
    try:
        response = await http.post("/a2a", json=body, headers={"Authorization": f"Bearer {token}"})
        return response.json()["result"]["artifacts"][0]["parts"][0]["text"]
    finally:
        await http.aclose()


@pytest.mark.asyncio
async def test_caller_scope_isolates_recall_across_callers_and_from_the_human_user():
    store = MemoryStore(embedder=DeterministicEmbedder(128))
    server = _memory_server(store, use_principal=True)
    try:
        assert await _rpc(server, "remember: launch code is 4827", "tok-A") == "stored"
        assert "4827" in await _rpc(server, "launch code", "tok-A")          # owner recalls
        assert await _rpc(server, "launch code", "tok-B") == "(no memory)"    # other caller denied
    finally:
        await server.close()
    # the human user's own scope never sees an inbound A2A caller's memory either
    human = store.recall("launch code", MemoryScope("course", "s13", "student-01"), kinds=[MemoryKind.FACT])
    assert human == []


@pytest.mark.asyncio
async def test_before_fix_shared_scope_leaks_between_callers():
    store = MemoryStore(embedder=DeterministicEmbedder(128))
    server = _memory_server(store, use_principal=False)  # the old text->str handler
    try:
        await _rpc(server, "remember: launch code is 4827", "tok-A")
        leaked = await _rpc(server, "launch code", "tok-B")
    finally:
        await server.close()
    assert "4827" in leaked  # the attack lands: caller B reads caller A's memory


@pytest.mark.asyncio
async def test_after_fix_context_id_spoofing_does_not_cross_the_caller_boundary():
    store = MemoryStore(embedder=DeterministicEmbedder(128))
    server = _memory_server(store, use_principal=True)
    try:
        await _rpc(server, "remember: launch code is 4827", "tok-A", context_id="ctx-A")
        # caller B replays caller A's context id, but scope is bound to B's authenticated token
        spoofed = await _rpc(server, "launch code", "tok-B", context_id="ctx-A")
    finally:
        await server.close()
    assert spoofed == "(no memory)"
