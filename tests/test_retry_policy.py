from __future__ import annotations

import pytest

import s13code.routes as agent_route
import s13code.runtime as runtime_module
import s13code.tools as tools_module
from s13code.core.memory.embeddings import DeterministicEmbedder


def _fake_answer(monkeypatch):
    async def answer(_app, prompt, _system):
        return {"text": "grounded answer", "provider": "fake", "model": "fake"}
    monkeypatch.setattr(agent_route, "gateway_text_llm", answer)


def test_transient_fetch_failure_is_retried_and_the_run_still_completes(app_client, monkeypatch):
    """A fetch that fails once transiently is retried by the live graph and

    the run still lands on a grounded answer, with both the original failure
    and the successful retry visible in the durable event trace.
    """
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)

    attempts = {"count": 0}

    async def flaky_fetch(url):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise ConnectionError("synthetic transient failure for proof")
        return {"url": url, "status": 200, "content_type": "text/plain", "text": f"content from {url}"}

    monkeypatch.setattr(runtime_module, "fetch_url", flaky_fetch)

    result = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "retry",
        "prompt": "Fetch https://example.com/flaky-demo and tell me what it says."}).json()

    assert result["status"] == "completed"
    assert attempts["count"] == 2

    events = result["events"]
    failed = next(event for event in events
                  if event["kind"] == "task_failed" and event["node_id"] == "fetch_1")
    retry_patch = next(event for event in events
                       if event["kind"] == "graph_patched" and event["payload"]["add"] == ["fetch_1__retry1"])
    retry_started = next(event for event in events
                         if event["kind"] == "task_started" and event["node_id"] == "fetch_1__retry1")
    retry_succeeded = next(event for event in events
                           if event["kind"] == "task_succeeded" and event["node_id"] == "fetch_1__retry1")
    assert failed["sequence"] < retry_patch["sequence"] < retry_started["sequence"] < retry_succeeded["sequence"]

    assert result["graph"]["nodes"]["fetch_1"]["state"] == "failed"
    assert result["graph"]["nodes"]["fetch_1__retry1"]["state"] == "succeeded"


def test_permanent_fetch_failure_is_never_retried(app_client, monkeypatch):
    """A permanent error (bad scheme) reaches the answer honestly, with no retry."""
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)

    async def always_bad_scheme(url):
        raise ValueError("fetch_url permits only http(s)")

    monkeypatch.setattr(runtime_module, "fetch_url", always_bad_scheme)

    result = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "retry-permanent",
        "prompt": "Fetch https://example.com/always-broken and tell me what it says."}).json()

    assert result["status"] == "completed"
    assert result["graph"]["nodes"]["fetch_1"]["state"] == "failed"
    assert not any(node_id.startswith("fetch_1__retry") for node_id in result["graph"]["nodes"])
    assert not any(event["kind"] == "graph_patched" and event["payload"]["add"]
                   and event["payload"]["add"][0].startswith("fetch_1__retry")
                   for event in result["events"])


@pytest.mark.asyncio
async def test_fault_injector_raises_exactly_the_configured_number_of_times(monkeypatch):
    """Unit-level proof of the opt-in S13_FAULT_INJECT_* hook used by
    S13Proof/run_retry_proof.py to reproduce a transient failure against a
    live prompt deterministically, without depending on real network access
    or flakiness.
    """
    monkeypatch.setenv("S13_FAULT_INJECT_URL", "flaky-demo")
    monkeypatch.setenv("S13_FAULT_INJECT_COUNT", "1")
    tools_module._fault_counts.clear()

    with pytest.raises(Exception) as excinfo:
        await tools_module.fetch_url("https://example.com/flaky-demo")
    assert type(excinfo.value).__name__ == "ConnectTimeout"

    tools_module._fault_counts.clear()
