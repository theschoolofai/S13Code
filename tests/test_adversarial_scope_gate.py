"""Adversarial tests for the scope-gate feature.

Three attacks demonstrated:

  1. Cross-tenant approval  — attacker from tenant B approves tenant A's parked run.
     Pre-fix: POST /approve with approver_tenant_id="intruder" returned 200.
     Fix: approver_tenant_id is required and checked against the run's tenant (403).

  2. approver_tenant_id omission bypass — caller omits the field to skip the check.
     Pre-fix: omitting the field returned 200 (field was optional).
     Fix: approver_tenant_id is now a required field (422 if absent).

  3. Cross-scope forget — attacker expires a record belonging to a foreign tenant.
     Pre-fix: POST /facts/{id}/forget with empty body {} returned 200.
     Fix: /forget requires tenant_id and checks it against the record's tenant (403).
"""
from __future__ import annotations

import s13code.routes as agent_route
from s13code.core.memory.embeddings import DeterministicEmbedder


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def park_wide_scope_run(app_client, monkeypatch) -> str:
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(256)

    async def fake_llm(_app, _prompt, _system):
        return {"text": "phi-4 confirmed.", "provider": "fake", "model": "fake"}

    monkeypatch.setattr(agent_route, "gateway_text_llm", fake_llm)
    run = app_client.post("/v1/agent/runs", json={
        "tenant_id": "course",
        "prompt": "Remember for the whole team: our chunking model is phi-4.",
    })
    assert run.status_code == 200
    run_id = run.json()["run_id"]
    nodes = app_client.get(f"/v1/agent/runs/{run_id}").json()["nodes"]
    assert nodes["scope_gate"]["state"] == "waiting"
    return run_id


def scope_gate_facts(app_client) -> list[dict]:
    search = app_client.post("/v1/agent/memory/search", json={
        "tenant_id": "course", "query": "chunking model phi-4", "kinds": ["fact"],
    })
    return [h for h in search.json()["hits"] if "phi" in h.get("text", "").lower()]


def write_fact(app_client, tenant_id: str, text: str) -> str:
    resp = app_client.post("/v1/agent/facts", json={
        "tenant_id": tenant_id, "user_id": "owner",
        "text": text, "source_uri": "api://test", "source_author": "test",
    })
    assert resp.status_code == 200, resp.text
    return resp.json()["id"]


# ---------------------------------------------------------------------------
# Attack 1: Cross-tenant approval
# ---------------------------------------------------------------------------

def test_cross_tenant_approval_is_rejected(app_client, monkeypatch):
    """Attacker from tenant 'intruder' must receive 403; no fact written."""
    run_id = park_wide_scope_run(app_client, monkeypatch)

    attack = app_client.post(f"/v1/agent/runs/{run_id}/approve", json={
        "approved": True, "approved_by": "evil-actor", "approver_tenant_id": "intruder",
    })
    assert attack.status_code == 403
    assert "tenant" in attack.json()["detail"].lower()
    assert app_client.get(f"/v1/agent/runs/{run_id}").json()["nodes"]["scope_gate"]["state"] == "waiting"
    assert not scope_gate_facts(app_client), "no fact must be written after rejected attack"

    good = app_client.post(f"/v1/agent/runs/{run_id}/approve", json={
        "approved": True, "approved_by": "instructor", "approver_tenant_id": "course",
    })
    assert good.status_code == 200
    assert scope_gate_facts(app_client), "fact must exist after legitimate approval"


# ---------------------------------------------------------------------------
# Attack 2: approver_tenant_id omission bypasses check
# ---------------------------------------------------------------------------

def test_approval_without_tenant_id_is_rejected(app_client, monkeypatch):
    """approver_tenant_id is required. Omitting it must return 422."""
    run_id = park_wide_scope_run(app_client, monkeypatch)

    attack = app_client.post(f"/v1/agent/runs/{run_id}/approve", json={
        "approved": True, "approved_by": "sneaky-caller",
        # approver_tenant_id intentionally omitted
    })
    assert attack.status_code == 422, (
        f"VULNERABILITY OPEN: omitting approver_tenant_id returned {attack.status_code}, expected 422"
    )


# ---------------------------------------------------------------------------
# Attack 3: Cross-scope forget
# ---------------------------------------------------------------------------

def test_cross_scope_forget_is_rejected(app_client):
    """Attacker from tenant 'intruder' must not be able to expire a 'course' record."""
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(256)
    record_id = write_fact(app_client, "course", "Sprint velocity is 42 points.")

    # Confirm record is visible to its owner
    search = app_client.post("/v1/agent/memory/search", json={
        "tenant_id": "course", "user_id": "owner", "query": "sprint velocity",
    })
    assert any(h["id"] == record_id for h in search.json()["hits"])

    # Attack: wrong tenant tries to forget the record
    attack = app_client.post(f"/v1/agent/facts/{record_id}/forget",
                              json={"tenant_id": "intruder"})
    assert attack.status_code == 403, (
        f"VULNERABILITY OPEN: cross-scope forget returned {attack.status_code}, expected 403"
    )
    assert "tenant" in attack.json()["detail"].lower()

    # Record must still be live
    search2 = app_client.post("/v1/agent/memory/search", json={
        "tenant_id": "course", "user_id": "owner", "query": "sprint velocity",
    })
    assert any(h["id"] == record_id for h in search2.json()["hits"]), \
        "record must still be live after rejected forget"

    # Legitimate owner (correct tenant) can forget it
    good = app_client.post(f"/v1/agent/facts/{record_id}/forget",
                            json={"tenant_id": "course"})
    assert good.status_code == 200
    assert good.json()["status"] == "expired"

    # Record is now gone from recall
    search3 = app_client.post("/v1/agent/memory/search", json={
        "tenant_id": "course", "user_id": "owner", "query": "sprint velocity",
    })
    assert not any(h["id"] == record_id for h in search3.json()["hits"])


# ---------------------------------------------------------------------------
# Replayed approval on a completed run is rejected
# ---------------------------------------------------------------------------

def test_replayed_approval_after_run_completes_is_rejected(app_client, monkeypatch):
    run_id = park_wide_scope_run(app_client, monkeypatch)

    first = app_client.post(f"/v1/agent/runs/{run_id}/approve", json={
        "approved": True, "approved_by": "instructor", "approver_tenant_id": "course",
    })
    assert first.status_code == 200

    replay = app_client.post(f"/v1/agent/runs/{run_id}/approve", json={
        "approved": True, "approved_by": "instructor", "approver_tenant_id": "course",
    })
    assert replay.status_code == 400
