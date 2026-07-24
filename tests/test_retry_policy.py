from __future__ import annotations

import httpx

import s13code.routes as agent_route
import s13code.runtime as runtime_module
from s13code.core.memory.embeddings import DeterministicEmbedder


def _fake_answer(monkeypatch):
    async def answer(_app, prompt, _system):
        return {"text": "grounded answer", "provider": "fake", "model": "fake"}
    monkeypatch.setattr(agent_route, "gateway_text_llm", answer)


def test_transient_failure_retries_up_to_the_bound_then_succeeds(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)
    calls = {"n": 0}

    async def flaky_fetch(url):
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ConnectError("simulated transient failure")
        return {"url": url, "status": 200, "content_type": "text/html", "text": "ok", "truncated": False}
    monkeypatch.setattr(runtime_module, "fetch_url", flaky_fetch)

    body = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "retry",
        "prompt": "Fetch https://example.test/page and tell me what it says."}).json()

    nodes = body["graph"]["nodes"]
    retry_ids = sorted(nid for nid in nodes if nid.startswith("fetch_1_retry"))
    assert retry_ids == ["fetch_1_retry1", "fetch_1_retry2"]
    assert nodes["fetch_1"]["state"] == "failed"
    assert nodes["fetch_1_retry1"]["state"] == "failed"
    assert nodes["fetch_1_retry2"]["state"] == "succeeded"
    assert calls["n"] == 3


def test_permanent_failure_never_retries(app_client, monkeypatch, tmp_path):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)
    monkeypatch.setenv("S13_SANDBOX_ROOT", str(tmp_path))
    body = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "permanent",
        "prompt": "Read /nonexistent/path.txt and tell me what's in it."}).json()

    nodes = body["graph"]["nodes"]
    assert nodes["read_file"]["state"] == "failed"
    assert not any(nid.startswith("read_file_retry") for nid in nodes)


def test_transient_failure_exhausts_retry_budget_then_falls_through(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)
    calls = {"n": 0}

    async def always_flaky_fetch(url):
        calls["n"] += 1
        raise httpx.ConnectError("simulated transient failure")
    monkeypatch.setattr(runtime_module, "fetch_url", always_flaky_fetch)

    body = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "retry-exhaust",
        "prompt": "Fetch https://example.test/page and tell me what it says."}).json()

    nodes = body["graph"]["nodes"]
    retry_ids = sorted(nid for nid in nodes if nid.startswith("fetch_1_retry"))
    assert retry_ids == ["fetch_1_retry1", "fetch_1_retry2"]  # bounded: not fetch_1_retry3
    assert all(nodes[nid]["state"] == "failed" for nid in ("fetch_1", *retry_ids))
    assert calls["n"] == 3  # original attempt + 2 retries, then stop
    assert "answer" in nodes
    assert body["status"] == "completed"


def test_permanent_failure_via_fetch_is_never_retried(app_client, monkeypatch):
    """Adversarial: if ValueError were missing from RETRY_PERMANENT_ERRORS (or
    the classification were inverted), this failure would get retried twice
    before reaching a terminal answer — doomed, wasted work the 'outcome earns
    the next node' principle forbids, since a non-http(s) URL fails identically
    on every attempt. Distinct from test_permanent_failure_never_retries above
    (PermissionError via the sandbox path) — this exercises ValueError via the
    fetch_ pathway instead, so both permanent-error branches get real coverage.
    """
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)
    calls = {"n": 0}

    async def bad_scheme_fetch(url):
        calls["n"] += 1
        raise ValueError("fetch_url permits only http(s)")
    monkeypatch.setattr(runtime_module, "fetch_url", bad_scheme_fetch)

    body = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "permanent-fetch",
        "prompt": "Fetch https://example.test/page and tell me what it says."}).json()

    nodes = body["graph"]["nodes"]
    assert nodes["fetch_1"]["state"] == "failed"
    assert not any(nid.startswith("fetch_1_retry") for nid in nodes)
    assert calls["n"] == 1
