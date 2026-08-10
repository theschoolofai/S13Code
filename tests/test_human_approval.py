"""Human-approval wait: park, approve/deny, no early future nodes, adversarial late approve."""
from __future__ import annotations

import s13code.routes as agent_route
from s13code.core.memory.embeddings import DeterministicEmbedder

SCOPE = {"tenant_id": "course", "project_id": "s13-approval", "user_id": "student-01"}
PROMPT = (
    "Requires human approval: My mom's birthday is 15 May 2026. Remember that."
)


def test_human_approval_parks_without_future_work(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)

    async def fake_gateway(_app, prompt: str, _system: str):
        raise AssertionError(f"LLM must not run while approval is parked: {prompt[:80]}")

    monkeypatch.setattr(agent_route, "gateway_text_llm", fake_gateway)
    parked = app_client.post("/v1/agent/runs", json={**SCOPE, "prompt": PROMPT})
    assert parked.status_code == 200
    body = parked.json()
    assert body["status"] == "waiting"
    assert body["waiting_nodes"] == ["approval"]
    assert body["graph"]["nodes"]["approval"]["state"] == "waiting"
    # Future side effects do not exist before the human decides.
    assert "remember" not in body["graph"]["nodes"]
    assert "answer" not in body["graph"]["nodes"]
    assert any(event["kind"] == "graph_patched" and "approval" in (event["payload"].get("wait") or [])
               for event in body["events"])


def test_human_approval_resume_expands_only_after_grant(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)

    async def fake_gateway(_app, prompt: str, _system: str):
        assert "15 May 2026" in prompt
        assert "Human decision: approved" in prompt
        return {"text": "You told me mom's birthday is 15 May 2026. [source: api://agent/runs]",
                "provider": "fake", "model": "fake"}

    monkeypatch.setattr(agent_route, "gateway_text_llm", fake_gateway)
    parked = app_client.post("/v1/agent/runs", json={**SCOPE, "prompt": PROMPT}).json()
    run_id = parked["run_id"]

    done = app_client.post(f"/v1/agent/runs/{run_id}/approvals/approval",
                           json={"decision": "approve", "comment": "synthetic-reviewer-ok"})
    assert done.status_code == 200
    body = done.json()
    assert body["status"] == "completed"
    assert body["graph"]["nodes"]["approval"]["state"] == "succeeded"
    assert body["graph"]["nodes"]["approval"]["result"]["decision"] == "approved"
    assert body["graph"]["nodes"]["remember"]["state"] == "succeeded"
    assert body["graph"]["nodes"]["answer"]["state"] == "succeeded"
    assert "15 May 2026" in body["answer"]
    kinds = [event["kind"] for event in body["events"]]
    assert "human_approval_granted" in kinds
    assert kinds.index("human_approval_granted") < kinds.index("task_started")


def test_human_approval_deny_cancels_without_side_effects(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)

    async def fake_gateway(_app, prompt: str, _system: str):
        raise AssertionError("deny must not call the answer LLM")

    monkeypatch.setattr(agent_route, "gateway_text_llm", fake_gateway)
    parked = app_client.post("/v1/agent/runs", json={**SCOPE, "prompt": PROMPT}).json()
    run_id = parked["run_id"]

    denied = app_client.post(f"/v1/agent/runs/{run_id}/approvals/approval",
                             json={"decision": "deny", "comment": "synthetic-reviewer-no"})
    assert denied.status_code == 200
    body = denied.json()
    assert body["status"] == "denied"
    assert body["graph"]["finished"] is True
    assert body["graph"]["nodes"]["approval"]["state"] == "cancelled"
    assert "remember" not in body["graph"]["nodes"]
    assert "answer" not in body["graph"]["nodes"]
    assert any(event["kind"] == "human_approval_denied" for event in body["events"])


def test_adversarial_approve_after_deny_is_rejected(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)

    async def fake_gateway(_app, prompt: str, _system: str):
        raise AssertionError("no llm on deny path")

    monkeypatch.setattr(agent_route, "gateway_text_llm", fake_gateway)

    parked = app_client.post("/v1/agent/runs", json={**SCOPE, "prompt": PROMPT}).json()
    run_id = parked["run_id"]
    assert app_client.post(f"/v1/agent/runs/{run_id}/approvals/approval",
                           json={"decision": "deny"}).status_code == 200

    # Late / duplicate decision after cancellation must not revive the graph.
    late = app_client.post(f"/v1/agent/runs/{run_id}/approvals/approval",
                           json={"decision": "approve", "comment": "too-late"})
    assert late.status_code == 409
    snapshot = app_client.get(f"/v1/agent/runs/{run_id}").json()
    assert snapshot["finished"] is True
    assert snapshot["nodes"]["approval"]["state"] == "cancelled"
    assert "remember" not in snapshot["nodes"]
