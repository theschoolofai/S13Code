from __future__ import annotations

from s13code.core.memory.embeddings import DeterministicEmbedder

SCOPE = {"tenant_id": "course", "project_id": "s13-proof", "user_id": "student-01"}


def test_forget_endpoint_removes_evidence_and_records_provenance(app_client):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    written = app_client.post("/v1/agent/facts", json={**SCOPE,
        "text": "Locker combination is 41-19-07", "source_uri": "message://u1/9", "source_author": "student-01"}).json()
    before = app_client.post("/v1/agent/memory/search", json={**SCOPE, "query": "locker combination"}).json()
    assert before["hits"][0]["id"] == written["id"]

    forgotten = app_client.post("/v1/agent/memory/forget", json={**SCOPE, "record_id": written["id"],
        "principal_id": "student-01", "principal_role": "agent", "reason": "no longer relevant"})
    assert forgotten.status_code == 200
    assert forgotten.json()["status"] == "forgotten"

    after = app_client.post("/v1/agent/memory/search", json={**SCOPE, "query": "locker combination"}).json()
    assert after["hits"] == []


def test_forget_endpoint_denies_a_different_tenant(app_client):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    written = app_client.post("/v1/agent/facts", json={**SCOPE,
        "text": "Vendor contract number is VC-9921", "source_uri": "message://u1/10", "source_author": "student-01"}).json()
    other_tenant = {**SCOPE, "tenant_id": "other-tenant"}
    denied = app_client.post("/v1/agent/memory/forget", json={**other_tenant, "record_id": written["id"],
        "principal_id": "someone-else", "principal_role": "agent", "reason": "attempted sweep"})
    assert denied.status_code == 403
    still_there = app_client.post("/v1/agent/memory/search", json={**SCOPE, "query": "vendor contract"}).json()
    assert still_there["hits"][0]["id"] == written["id"]
