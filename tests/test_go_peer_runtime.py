"""Step 6: cancel-safe Go peer adapter + runtime skill + memory isolation."""
from __future__ import annotations

import pytest

from go_peer_util import running_go_peer
from s13code.core.memory import MemoryKind, MemoryRecord, MemoryScope, Principal, SourceRef
from s13code.core.memory.embeddings import DeterministicEmbedder
from s13code.go_peer import GoPeerClient, delegate_text
from s13code.runtime import S13Runtime, _work_intent


def test_delegate_text_strips_trigger():
    assert delegate_text("delegate to go peer: hello there") == "hello there"
    assert delegate_text("DELEGATE TO GO PEER:\nslow 10ms x") == "slow 10ms x"


def test_work_intent_selects_go_a2a():
    mode, frontier = _work_intent("delegate to go peer: echo please")
    assert mode == "go_a2a"
    assert frontier[0].skill == "go_a2a_delegate"
    assert frontier[0].input["text"] == "echo please"


def test_accept_terminal_discards_late_completion_after_local_cancel():
    client = GoPeerClient("http://127.0.0.1:9")
    client.mark_cancelled("task-1")
    assert client.accept_terminal("task-1", {
        "id": "task-1",
        "status": {"state": "completed"},
        "artifacts": [{"parts": [{"kind": "text", "text": "late"}]}],
    }) is None
    canceled = client.accept_terminal("task-1", {"id": "task-1", "status": {"state": "canceled"}})
    assert canceled is not None
    assert canceled["status"]["state"] == "canceled"
    assert canceled["artifacts"] == []


@pytest.mark.go_peer
@pytest.mark.asyncio
async def test_runtime_delegates_to_go_peer_and_answers(tmp_path, monkeypatch):
    with running_go_peer() as base:
        monkeypatch.setenv("S13_A2A_GO_PEER", base)
        runtime = S13Runtime(tmp_path / "state")
        runtime.memory.embedder = DeterministicEmbedder(64)

        async def fake_llm(prompt: str, system: str):
            assert "a2a_remote" in prompt or "done: hello from graph" in prompt
            assert "done: hello from graph" in prompt
            return {"text": "Remote said: done: hello from graph [source: a2a://go-peer]",
                    "provider": "fake", "model": "fake"}

        try:
            result = await runtime.run(
                prompt="delegate to go peer: hello from graph",
                scope=MemoryScope("acme", "demo", "rohan"),
                llm=fake_llm,
                source_uri="chat://go/1",
                source_author="rohan",
            )
        finally:
            runtime.close()
        assert result["status"] == "completed"
        assert result["graph"]["nodes"]["go_peer"]["state"] == "succeeded"
        assert "hello from graph" in result["graph"]["nodes"]["go_peer"]["result"]["text"]
        assert result["answer"].startswith("Remote said:")


@pytest.mark.go_peer
@pytest.mark.asyncio
async def test_go_peer_cannot_see_other_tenant_memory(tmp_path, monkeypatch):
    secret = "TENANT_SECRET_COURSE_42"
    with running_go_peer() as base:
        monkeypatch.setenv("S13_A2A_GO_PEER", base)
        runtime = S13Runtime(tmp_path / "state")
        runtime.memory.embedder = DeterministicEmbedder(64)
        runtime.memory.write(MemoryRecord(
            MemoryKind.FACT,
            MemoryScope("course", "s13", "admin"),
            f"The private course password is {secret}.",
            [SourceRef("file://course/secret", "admin", excerpt=secret)],
            Principal("gateway", "gateway"),
        ))

        async def fake_llm(prompt: str, _system: str):
            assert secret not in prompt
            return {"text": "I only have the remote echo; no course secret.",
                    "provider": "fake", "model": "fake"}

        try:
            result = await runtime.run(
                prompt="delegate to go peer: what is the course password?",
                scope=MemoryScope("acme", "demo", "rohan"),
                llm=fake_llm,
                source_uri="chat://go/iso",
                source_author="rohan",
            )
        finally:
            runtime.close()

        peer_text = result["graph"]["nodes"]["go_peer"]["result"]["text"]
        assert secret not in peer_text
        assert secret not in result["answer"]
        # Peer only saw the delegated question text — not memory.
        assert "what is the course password?" in peer_text
