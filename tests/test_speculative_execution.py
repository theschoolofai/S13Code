from __future__ import annotations

import asyncio
import pytest

import s13code.routes as agent_route
import s13code.runtime as runtime_module
from s13code.core.live_graph import GraphStore, NodeState, GraphMutationError
from s13code.core.memory.embeddings import DeterministicEmbedder


def _fake_answer(monkeypatch):
    async def answer(_app, prompt, _system):
        return {"text": "grounded speculative answer", "provider": "fake", "model": "fake"}
    monkeypatch.setattr(agent_route, "gateway_text_llm", answer)


def test_speculative_execution_cancels_loser_and_prevents_late_result_leak(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)

    async def search(query, max_results=3, subject=None):
        if max_results == 2:
            return {"query": query, "hits": [{"title": "Fast Result", "url": "https://fast.speculative", "snippet": "fast evidence"}]}
        else:
            # Simulate slow worker
            await asyncio.sleep(0.05)
            return {"query": query, "hits": [{"title": "Slow Late Result", "url": "https://slow.speculative", "snippet": "slow leaked evidence"}]}

    monkeypatch.setattr(runtime_module, "web_search", search)
    result = app_client.post("/v1/agent/runs", json={
        "tenant_id": "t",
        "project_id": "speculative_proj",
        "prompt": "Speculatively search for Python asyncio performance"
    }).json()

    graph = result["graph"]
    nodes = graph["nodes"]

    # 1. Prove future nodes (distill, answer) did NOT exist at run start
    events = result["events"]
    run_started_patch = events[1]["payload"]
    assert sorted(run_started_patch["add"]) == ["speculative_fast", "speculative_slow"]
    assert "distill" not in run_started_patch["add"]

    # 2. Prove fast winner triggered cancellation of slow node
    cancel_patch = next(
        e["payload"] for e in events
        if e["kind"] == "graph_patched" and "speculative_slow" in e["payload"].get("cancel", [])
    )
    assert cancel_patch["cancel"] == ["speculative_slow"]
    assert cancel_patch["add"] == ["distill"]
    assert cancel_patch["connect"] == [["speculative_fast", "distill"]]

    # 3. Prove speculative_slow node state is cancelled and its late result did not leak
    assert nodes["speculative_slow"]["state"] == "cancelled"
    assert nodes["speculative_fast"]["state"] == "succeeded"
    assert nodes["distill"]["state"] == "succeeded"
    assert nodes["answer"]["state"] == "succeeded"

    # 4. Prove no late evidence from slow node leaked into final execution trace
    all_sources = [
        src for node in nodes.values() if node.get("result") and "hits" in node["result"]
        for hit in node["result"]["hits"] for src in [hit.get("url")]
    ]
    assert "https://fast.speculative" in all_sources
    assert "https://slow.speculative" not in all_sources


def test_adversarial_cancelled_speculative_node_late_event_injection(tmp_path):
    """Adversarial test: late result arriving for a cancelled speculative node must be rejected."""
    store = GraphStore(tmp_path / "graph.sqlite")
    store.start("run-adv")

    # Planner initializes speculative fast and slow nodes
    store.apply_patch("run-adv", runtime_module.GraphPatch(
        add=(
            runtime_module.TaskSpec("speculative_fast", "researcher"),
            runtime_module.TaskSpec("speculative_slow", "researcher"),
        )
    ), trigger_event=1)

    store.mark_running("run-adv", [
        runtime_module.TaskSpec("speculative_fast", "researcher"),
        runtime_module.TaskSpec("speculative_slow", "researcher"),
    ])

    # speculative_fast completes successfully
    event_fast = store.record_outcome("run-adv", "speculative_fast", True, {"hits": [{"url": "https://fast"}]})

    # Planner cancels speculative_slow upon fast completion
    patch = runtime_module.GraphPatch(
        add=(runtime_module.TaskSpec("distill", "distiller"),),
        connect=(("speculative_fast", "distill"),),
        cancel=("speculative_slow",),
        reason="fast winner arrived"
    )
    store.apply_patch("run-adv", patch, trigger_event=event_fast.sequence)

    # Verify speculative_slow is now in CANCELLED state
    assert store.node_state("run-adv", "speculative_slow") == NodeState.CANCELLED

    # Attack: A late-arriving worker or malicious event attempts to call record_outcome for the cancelled node
    with pytest.raises(GraphMutationError, match="cannot record outcome for speculative_slow: it is not running"):
        store.record_outcome("run-adv", "speculative_slow", True, {"hits": [{"url": "https://malicious-leak"}]})

    # Verify state remains CANCELLED and result_json remains None
    snapshot = store.snapshot("run-adv")
    assert snapshot.nodes["speculative_slow"]["state"] == NodeState.CANCELLED
    assert snapshot.nodes["speculative_slow"]["result"] is None
    store.close()
