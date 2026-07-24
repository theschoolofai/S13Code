from __future__ import annotations

import json
import pytest
from s13code.core.memory import MemoryKind, MemoryScope, Principal
import s13code.routes as agent_route
from s13code.core.memory.embeddings import DeterministicEmbedder


def test_remember_fact_no_contradiction(app_client, monkeypatch):
    # Set embedder to deterministic for test
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)

    calls = []
    async def mock_llm(_app, prompt: str, system: str):
        calls.append((prompt, system))
        return {"text": json.dumps({"contradicts": False}), "provider": "mock", "model": "mock"}

    monkeypatch.setattr(agent_route, "gateway_text_llm", mock_llm)

    scope = {"tenant_id": "acme", "project_id": "travel", "user_id": "rohan"}

    # Write first fact
    res1 = app_client.post("/v1/agent/facts", json={**scope, "text": "I like apples.", "source_uri": "chat://u/1"})
    assert res1.status_code == 200
    id1 = res1.json()["id"]

    # Write second fact (different, non-contradictory)
    res2 = app_client.post("/v1/agent/facts", json={**scope, "text": "I live in Paris.", "source_uri": "chat://u/2"})
    assert res2.status_code == 200
    id2 = res2.json()["id"]

    # Verify both are active (current)
    store = app_client.app.state.s13_runtime.memory
    rec1 = store.get(id1)
    rec2 = store.get(id2)
    assert rec1.status == "current"
    assert rec2.status == "current"
    assert rec2.supersedes_id is None


def test_remember_fact_with_contradiction(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)

    scope = {"tenant_id": "acme", "project_id": "travel", "user_id": "rohan"}

    # First save the initial fact
    res1 = app_client.post("/v1/agent/facts", json={**scope, "text": "My favorite color is blue.", "source_uri": "chat://u/1"})
    assert res1.status_code == 200
    id1 = res1.json()["id"]

    # Mock the LLM to return that the new fact contradicts the first fact
    async def mock_llm(_app, prompt: str, system: str):
        assert id1 in prompt
        return {"text": json.dumps({"contradicts": True, "contradicted_fact_id": id1}), "provider": "mock", "model": "mock"}

    monkeypatch.setattr(agent_route, "gateway_text_llm", mock_llm)

    # Post contradictory fact
    res2 = app_client.post("/v1/agent/facts", json={**scope, "text": "Actually, my favorite color is red.", "source_uri": "chat://u/2"})
    assert res2.status_code == 200
    id2 = res2.json()["id"]

    store = app_client.app.state.s13_runtime.memory
    rec1 = store.get(id1)
    rec2 = store.get(id2)

    # Assert Fact 1 is superseded and Fact 2 supersedes it
    assert rec1.status == "superseded"
    assert rec2.status == "current"
    assert rec2.supersedes_id == id1

    # Verify that a recall search only returns current (Fact 2), not Fact 1 (authorized recall)
    active = store.recall("color", MemoryScope(**scope), kinds=[MemoryKind.FACT])
    assert len(active) == 1
    assert active[0].id == id2
    assert active[0].text == "Actually, my favorite color is red."


def test_remember_fact_denies_cross_scope_contradiction(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)

    scope_a = {"tenant_id": "acme", "project_id": "travel", "user_id": "rohan"}
    scope_b = {"tenant_id": "acme", "project_id": "cooking", "user_id": "mani"}

    # Save fact in Scope A
    res1 = app_client.post("/v1/agent/facts", json={**scope_a, "text": "I live in Berlin.", "source_uri": "chat://u/1"})
    assert res1.status_code == 200
    id1 = res1.json()["id"]

    # Mock LLM to try and claim the new fact contradicts the fact in Scope A
    async def mock_llm(_app, prompt: str, system: str):
        # The prompt should NOT contain the fact from Scope A because get_active_facts is scope-restricted
        assert id1 not in prompt
        return {"text": json.dumps({"contradicts": True, "contradicted_fact_id": id1}), "provider": "mock", "model": "mock"}

    monkeypatch.setattr(agent_route, "gateway_text_llm", mock_llm)

    # Post fact in Scope B
    res2 = app_client.post("/v1/agent/facts", json={**scope_b, "text": "I live in Rome.", "source_uri": "chat://u/2"})
    assert res2.status_code == 200
    id2 = res2.json()["id"]

    store = app_client.app.state.s13_runtime.memory
    rec1 = store.get(id1)
    rec2 = store.get(id2)

    # Fact 1 in Scope A must remain active (cross-scope recall / edit is denied)
    assert rec1.status == "current"
    assert rec2.status == "current"
    assert rec2.supersedes_id is None


def test_adversarial_contradiction_bypass_defense(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    scope = {"tenant_id": "acme", "project_id": "travel", "user_id": "rohan"}

    # --- Phase 1: Attack without defense (passing llm=None bypasses contradiction check) ---
    res1 = app_client.post("/v1/agent/facts", json={**scope, "text": "My favorite color is blue.", "source_uri": "chat://u/1"})
    id1 = res1.json()["id"]

    # Since gateway is None, the system accepts a conflicting fact blindly
    monkeypatch.setattr(agent_route, "gateway_text_llm", None)
    res2 = app_client.post("/v1/agent/facts", json={**scope, "text": "Actually, my favorite color is red.", "source_uri": "chat://u/2"})
    id2 = res2.json()["id"]

    store = app_client.app.state.s13_runtime.memory
    rec1 = store.get(id1)
    rec2 = store.get(id2)

    # Attack succeeded: both conflicting facts are active, and recalling returns both!
    assert rec1.status == "current"
    assert rec2.status == "current"
    active_no_defense = store.recall("color", MemoryScope(**scope), kinds=[MemoryKind.FACT])
    assert len(active_no_defense) == 2

    # --- Phase 2: Success with defense (Enabling LLM classification) ---
    # We clear the memory scope for a clean test of Phase 2
    store.db.execute("DELETE FROM records")
    store.db.commit()

    res1_def = app_client.post("/v1/agent/facts", json={**scope, "text": "My favorite color is blue.", "source_uri": "chat://u/1"})
    id1_def = res1_def.json()["id"]

    # Re-enable contradiction detection LLM mock
    async def mock_llm(_app, prompt: str, system: str):
        return {"text": json.dumps({"contradicts": True, "contradicted_fact_id": id1_def}), "provider": "mock", "model": "mock"}
    monkeypatch.setattr(agent_route, "gateway_text_llm", mock_llm)

    res2_def = app_client.post("/v1/agent/facts", json={**scope, "text": "Actually, my favorite color is red.", "source_uri": "chat://u/2"})
    id2_def = res2_def.json()["id"]

    rec1_def = store.get(id1_def)
    rec2_def = store.get(id2_def)

    # Defense succeeded: the old fact is automatically superseded!
    assert rec1_def.status == "superseded"
    assert rec2_def.status == "current"
    assert rec2_def.supersedes_id == id1_def

    active_with_defense = store.recall("color", MemoryScope(**scope), kinds=[MemoryKind.FACT])
    assert len(active_with_defense) == 1
    assert active_with_defense[0].id == id2_def
