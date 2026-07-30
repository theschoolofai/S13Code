"""End-to-end proof: HTTP request -> durable scoped memory -> live graph -> answer."""
from __future__ import annotations

import s13code.routes as agent_route
from s13code.core.memory.embeddings import DeterministicEmbedder


def test_agent_run_uses_memory_then_expands_to_a_grounded_answer(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(256)

    async def fake_gateway(_app, prompt: str, _system: str):
        assert "Authorized memory evidence" in prompt
        assert "Budget is ₹75,000." in prompt
        return {"text": "Your current budget is ₹75,000. [source: chat://u/2]", "provider": "fake", "model": "fake"}

    monkeypatch.setattr(agent_route, "gateway_text_llm", fake_gateway)
    scope = {"tenant_id": "acme", "project_id": "travel", "user_id": "rohan"}
    fact = app_client.post("/v1/agent/facts", json={**scope, "text": "Budget is ₹75,000.",
                           "source_uri": "chat://u/2"})
    assert fact.status_code == 200

    response = app_client.post("/v1/agent/runs", json={**scope, "prompt": "What is my budget?"})
    assert response.status_code == 200
    body = response.json()
    assert body["answer"] == "Your current budget is ₹75,000. [source: chat://u/2]"
    assert [event["kind"] for event in body["events"]] == [
        "run_started", "graph_patched", "task_started", "task_succeeded", "graph_patched",
        "task_started", "task_succeeded", "graph_patched",
    ]
    assert body["graph"]["nodes"]["recall"]["state"] == "succeeded"
    assert body["graph"]["nodes"]["answer"]["state"] == "succeeded"


def test_document_index_is_semantic_and_persistent_for_the_scope(app_client):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(256)
    body = {"tenant_id": "acme", "project_id": "gateway", "user_id": "rohan",
            "source_uri": "file://capacity.md",
            "text": "# Capacity\nEach Gemini key has separate quota. A second key permits parallel workers."}
    indexed = app_client.post("/v1/agent/documents", json=body)
    assert indexed.status_code == 200
    assert indexed.json()["chunks"] == 1
    chunk = indexed.json()["manifest"][0]
    assert chunk["text"] == body["text"]
    assert chunk["segmentation"]["outcome"] == "below_semantic_floor"
    assert indexed.json()["provenance"]["source_sha256"]


def test_explicit_remember_promotes_a_sourced_fact_and_recall_uses_it(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(256)

    async def fake_gateway(_app, prompt: str, _system: str):
        if "When is mom's birthday?" in prompt:
            assert "15 May 2026" in prompt
            return {"text": "You told me it is 15 May 2026. [source: chat://birthday/1]",
                    "provider": "fake", "model": "fake"}
        return {"text": "Remembered.", "provider": "fake", "model": "fake"}

    monkeypatch.setattr(agent_route, "gateway_text_llm", fake_gateway)
    scope = {"tenant_id": "acme", "project_id": "family", "user_id": "rohan"}
    first = app_client.post("/v1/agent/runs", json={**scope,
        "prompt": "My mom's birthday is 15 May 2026. Remember that."})
    assert first.status_code == 200
    assert first.json()["graph"]["nodes"]["remember"]["state"] == "succeeded"

    second = app_client.post("/v1/agent/runs", json={**scope, "prompt": "When is mom's birthday?"})
    assert second.json()["answer"].startswith("You told me it is 15 May 2026")
    hits = second.json()["graph"]["nodes"]["recall"]["result"]["hits"]
    assert any(hit["kind"] == "fact" and "15 May 2026" in hit["text"] for hit in hits)


def test_explicit_correction_supersedes_matching_fact_and_preserves_history(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(256)

    async def fake_gateway(_app, prompt: str, _system: str):
        if "When is mom's birthday?" in prompt:
            assert "16 May 2026" in prompt
            assert "15 May 2026" not in prompt
            return {"text": "You told me it is 16 May 2026. [source: chat://birthday/2]",
                    "provider": "fake", "model": "fake"}
        return {"text": "Updated.", "provider": "fake", "model": "fake"}

    monkeypatch.setattr(agent_route, "gateway_text_llm", fake_gateway)
    scope = {"tenant_id": "acme", "project_id": "family", "user_id": "rohan"}

    first = app_client.post("/v1/agent/runs", json={**scope,
        "prompt": "My mom's birthday is 15 May 2026. Remember that."})
    assert first.status_code == 200
    old_id = first.json()["graph"]["nodes"]["remember"]["result"]["fact"]["id"]

    correction = app_client.post("/v1/agent/runs", json={**scope,
        "prompt": "Correction: my mom's birthday is 16 May 2026. Remember that."})
    assert correction.status_code == 200
    corrected = correction.json()["graph"]["nodes"]["remember"]["result"]["fact"]
    assert corrected["supersedes_id"] == old_id

    answer = app_client.post("/v1/agent/runs", json={**scope, "prompt": "When is mom's birthday?"})
    assert answer.json()["answer"].startswith("You told me it is 16 May 2026")

    history = app_client.post("/v1/agent/memory/search", json={**scope,
        "query": "mom birthday", "include_history": True, "kinds": ["fact"], "limit": 10})
    assert history.status_code == 200
    statuses = {record["id"]: record["status"] for record in history.json()["hits"]}
    assert statuses[old_id] == "superseded"
    assert statuses[corrected["id"]] == "current"


def test_correction_cannot_supersede_a_different_tenant_fact(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(256)

    async def fake_gateway(_app, _prompt: str, _system: str):
        return {"text": "ok", "provider": "fake", "model": "fake"}

    monkeypatch.setattr(agent_route, "gateway_text_llm", fake_gateway)
    acme = {"tenant_id": "acme", "project_id": "family", "user_id": "rohan"}
    beta = {"tenant_id": "beta", "project_id": "family", "user_id": "rohan"}

    first = app_client.post("/v1/agent/runs", json={**acme,
        "prompt": "My mom's birthday is 15 May 2026. Remember that."})
    old_id = first.json()["graph"]["nodes"]["remember"]["result"]["fact"]["id"]

    correction = app_client.post("/v1/agent/runs", json={**beta,
        "prompt": "Correction: my mom's birthday is 16 May 2026. Remember that."})
    assert correction.status_code == 200
    corrected = correction.json()["graph"]["nodes"]["remember"]["result"]["fact"]
    assert corrected["supersedes_id"] is None

    acme_history = app_client.post("/v1/agent/memory/search", json={**acme,
        "query": "mom birthday", "include_history": True, "kinds": ["fact"], "limit": 10})
    records = {record["id"]: record for record in acme_history.json()["hits"]}
    assert records[old_id]["status"] == "current"


def test_ambiguous_correction_requires_review_and_does_not_write_memory(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(256)

    async def fake_gateway(_app, prompt: str, _system: str):
        assert "replace it with next Friday" not in prompt
        return {"text": "No authorized durable memory matched.", "provider": "fake", "model": "fake"}

    monkeypatch.setattr(agent_route, "gateway_text_llm", fake_gateway)
    scope = {"tenant_id": "acme", "project_id": "family", "user_id": "rohan"}
    before = app_client.post("/v1/agent/memory/search", json={**scope,
        "query": "replace Friday", "include_history": True, "kinds": ["fact"], "limit": 10})
    assert before.status_code == 200

    response = app_client.post("/v1/agent/runs", json={**scope,
        "prompt": "Correction: replace it with next Friday. Remember that."})
    assert response.status_code == 200
    remember = response.json()["graph"]["nodes"]["remember"]["result"]
    assert remember["fact"] is None
    assert remember["review_required"] is True
    assert "ambiguous_correction" in remember["reason"]
    after = app_client.post("/v1/agent/memory/search", json={**scope,
        "query": "replace Friday", "include_history": True, "kinds": ["fact"], "limit": 10})
    assert after.json()["hits"] == before.json()["hits"]


def test_http_resume_replays_persisted_run_context(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)

    async def fake_gateway(_app, prompt: str, _system: str):
        return {"text": "resumed answer", "provider": "gemini_2", "model": "fake-gemini"}

    monkeypatch.setattr(agent_route, "gateway_text_llm", fake_gateway)
    runtime = app_client.app.state.s13_runtime
    run_id = "recover-http"
    runtime.graph.start(run_id, context={"prompt": "What is my budget?", "scope": {
        "tenant_id": "t", "project_id": "p", "user_id": "u", "agent_id": None, "run_id": None},
        "source_uri": "api://agent/runs", "source_author": "u", "inbound_id": None})

    response = app_client.post(f"/v1/agent/runs/{run_id}/resume")
    assert response.status_code == 200
    body = response.json()
    assert body["answer"] == "resumed answer"
    assert body["trace"]["agents"]["answer"]["provider"] == "gemini_2"
