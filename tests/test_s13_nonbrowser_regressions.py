from __future__ import annotations

import asyncio
from pathlib import Path

import s13code.routes as agent_route
import s13code.runtime as runtime_module
from s13code.core.live_graph import GraphSnapshot, TaskSpec
from s13code.core.memory import MemoryScope
from s13code.core.memory.embeddings import DeterministicEmbedder


def _fake_answer(monkeypatch):
    async def answer(_app, prompt, _system):
        return {"text": "grounded answer", "provider": "fake", "model": "fake"}
    monkeypatch.setattr(agent_route, "gateway_text_llm", answer)


def test_search_outcome_expands_into_parallel_fetches(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)

    async def search(query, max_results=3):
        return {"query": query, "hits": [{"title": f"result {i}", "url": f"https://source/{i}",
                                           "snippet": "async advice"} for i in range(max_results)]}

    async def fetch(url):
        return {"url": url, "status": 200, "content_type": "text/plain", "text": f"content from {url}"}

    monkeypatch.setattr(runtime_module, "web_search", search)
    monkeypatch.setattr(runtime_module, "fetch_url", fetch)
    result = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "p",
        "prompt": 'Search for "Python asyncio best practices", read the top 3 results, and summarize.'}).json()
    assert result["events"][1]["payload"]["add"] == ["search"]
    expansion = next(event for event in result["events"]
                     if event["kind"] == "graph_patched" and event["payload"]["add"] == ["fetch_1", "fetch_2", "fetch_3"])
    assert expansion["payload"]["connect"] == [["search", "fetch_1"], ["search", "fetch_2"], ["search", "fetch_3"]]
    starts = [event["node_id"] for event in result["events"] if event["kind"] == "task_started"]
    assert starts[1:4] == ["fetch_1", "fetch_2", "fetch_3"]


def test_index_prompt_indexes_before_recall(app_client, monkeypatch, tmp_path):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)
    paper = tmp_path / "paper.md"
    paper.write_text("# Result\nThe Transformer uses attention and parallel computation.")
    monkeypatch.setenv("S13_SANDBOX_ROOT", str(tmp_path))
    result = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "p",
        "prompt": "Index the file paper.md and tell me its key result."}).json()
    assert result["events"][1]["payload"]["add"] == ["index_file"]
    assert [event["node_id"] for event in result["events"] if event["kind"] == "task_started"] == [
        "index_file", "recall", "distill", "answer"]
    assert result["graph"]["nodes"]["recall"]["result"]["hits"][0]["sources"][0] == paper.as_uri()


def test_directory_discovery_expands_into_parallel_indexing(app_client, monkeypatch, tmp_path):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)
    papers = tmp_path / "papers"
    papers.mkdir()
    for name in ("a.md", "b.md", "c.md"):
        (papers / name).write_text(f"# {name}\nA distinct paper about {name}.")
    monkeypatch.setenv("S13_SANDBOX_ROOT", str(tmp_path))
    result = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "p",
        "prompt": "Index every .md file under papers/. Confirm how many chunks were indexed in total."}).json()
    starts = [event["node_id"] for event in result["events"] if event["kind"] == "task_started"]
    assert starts[:4] == ["list_directory", "index_1", "index_2", "index_3"]
    expansion = next(event for event in result["events"]
                     if event["kind"] == "graph_patched" and event["payload"]["add"] == ["index_1", "index_2", "index_3"])
    assert expansion["payload"]["connect"] == [
        ["list_directory", "index_1"], ["list_directory", "index_2"], ["list_directory", "index_3"]]
    assert starts[-1] == "answer"


def test_population_prompt_launches_independent_city_searches_together(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)

    async def search(query, max_results=3):
        return {"query": query, "hits": [{"title": query, "url": "https://population.test", "snippet": "1m"}]}

    monkeypatch.setattr(runtime_module, "web_search", search)
    result = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "p",
        "prompt": "Find the populations of London, Paris, Berlin and tell me which two are closest in size."}).json()
    assert result["events"][1]["payload"]["add"] == ["search_1", "search_2", "search_3"]
    starts = [event["node_id"] for event in result["events"] if event["kind"] == "task_started"]
    assert starts[:3] == ["search_1", "search_2", "search_3"]


def test_birthday_creates_two_real_calendar_artifacts(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)
    body = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "birthday",
        "prompt": "My mom's birthday is 15 May 2026. Remember that and give me a calendar reminder for two weeks before and on the day."}).json()
    artifacts = body["graph"]["nodes"]["reminder"]["result"]["artifacts"]
    assert len(artifacts) == 2
    assert all(Path(uri.removeprefix("file://")).read_text().startswith("BEGIN:VCALENDAR") for uri in artifacts)


def test_missing_file_is_safely_attempted_and_failure_reaches_answer(app_client, monkeypatch, tmp_path):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    captured = {}
    async def answer(_app, prompt, _system):
        captured["prompt"] = prompt
        return {"text": "The file could not be found.", "provider": "fake", "model": "fake"}
    monkeypatch.setattr(agent_route, "gateway_text_llm", answer)
    monkeypatch.setenv("S13_SANDBOX_ROOT", str(tmp_path))
    body = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "failure",
        "prompt": "Read /nonexistent/path.txt and tell me what's in it."}).json()
    assert body["graph"]["nodes"]["read_file"]["state"] == "failed"
    assert "PermissionError" in captured["prompt"]


def test_structured_population_uses_distiller_then_validator(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    async def answer(_app, prompt, _system):
        return {"text": "structured result", "provider": "gemini_1", "model": "fake"}
    monkeypatch.setattr(agent_route, "gateway_text_llm", answer)
    async def search(query, max_results=3):
        return {"query": query, "hits": [{"title": query, "url": "https://population.test", "snippet": "population evidence"}]}
    monkeypatch.setattr(runtime_module, "web_search", search)
    body = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "parallel",
        "prompt": "Compare the populations of Mumbai, Cairo, and Lagos and identify which is growing fastest. Return structured fields per city."}).json()
    assert body["graph"]["nodes"]["distill"]["state"] == "succeeded"
    assert body["graph"]["nodes"]["validate"]["state"] == "succeeded"
    assert body["trace"]["agents"]["distill"]["agent"] == "distiller"
    assert body["trace"]["agents"]["validate"]["agent"] == "structured_validator"


def test_speculative_quorum_successful_non_winner_is_excluded_from_downstream_evidence():
    def node(node_id, *, skill="researcher", state="succeeded", text="safe evidence"):
        return {
            "id": node_id,
            "skill": skill,
            "input": {},
            "metadata": {},
            "state": state,
            "result": {"text": text} if state == "succeeded" else None,
        }

    speculative = {
        "spec_1": node("spec_1"),
        "spec_2": node("spec_2"),
        "spec_3": node("spec_3", text="POISONED successful non-winner evidence"),
    }
    winner_edges = (("spec_1", "distill"), ("spec_2", "distill"))
    distill_graph = GraphSnapshot(
        "quorum-distill",
        False,
        {**speculative, "distill": node("distill", skill="distiller", state="running")},
        winner_edges,
    )
    answer_graph = GraphSnapshot(
        "quorum-answer",
        False,
        {
            **speculative,
            "distill": node("distill", skill="distiller", text="safe synthesis"),
            "answer": node("answer", skill="answer_with_evidence", state="running"),
        },
        (*winner_edges, ("distill", "answer")),
    )

    distill_nodes = runtime_module._scoped_result_nodes(
        distill_graph,
        TaskSpec("distill", "distiller", metadata={"evidence_scope": "ancestors"}),
    )
    answer_nodes = runtime_module._scoped_result_nodes(
        answer_graph,
        TaskSpec("answer", "answer_with_evidence", metadata={"evidence_scope": "ancestors"}),
    )

    assert set(distill_nodes) == {"spec_1", "spec_2"}
    assert set(answer_nodes) == {"spec_1", "spec_2", "distill"}
    assert "POISONED" not in repr(distill_nodes)
    assert "POISONED" not in repr(answer_nodes)


def test_speculative_quorum_cancels_poisoned_loser_and_scopes_evidence(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    search_calls = 0
    model_calls: list[tuple[str, str]] = []

    async def search(query, max_results=3):
        nonlocal search_calls
        search_calls += 1
        snippet = "POISONED late evidence" if search_calls == 3 else f"safe population evidence {search_calls}"
        return {
            "query": query,
            "hits": [{"title": "Pune population", "url": f"https://source/{search_calls}", "snippet": snippet}],
        }

    async def answer(_app, prompt, system):
        model_calls.append((prompt, system))
        if "researcher role" in system:
            text = "POISONED late synthesis" if "POISONED" in prompt else "safe researcher synthesis"
        elif "distiller role" in system:
            text = "Two successful researchers supplied population evidence."
        else:
            text = "The triple-check completed from two successful researchers."
        return {"text": text, "provider": "fake", "model": "fake"}

    monkeypatch.setattr(runtime_module, "web_search", search)
    monkeypatch.setattr(agent_route, "gateway_text_llm", answer)
    body = app_client.post("/v1/agent/runs", json={
        "tenant_id": "synthetic-tenant",
        "project_id": "speculative-quorum",
        "user_id": "synthetic-user",
        "prompt": "Triple-check the population of Pune.",
    }).json()

    speculative = {node_id: node for node_id, node in body["graph"]["nodes"].items()
                   if node_id.startswith("spec_")}
    winners = tuple(node_id for node_id, node in speculative.items() if node["state"] == "succeeded")
    losers = tuple(node_id for node_id, node in speculative.items() if node["state"] == "cancelled")
    assert body["status"] == "completed"
    assert winners == ("spec_1", "spec_2")
    assert losers == ("spec_3",)
    assert speculative["spec_3"]["result"] is None
    assert body["graph"]["nodes"]["distill"]["state"] == "succeeded"
    assert body["graph"]["nodes"]["answer"]["state"] == "succeeded"
    assert tuple(edge for edge in body["graph"]["edges"] if edge[1] == "distill") == (
        ["spec_1", "distill"],
        ["spec_2", "distill"],
    )

    events = body["events"]
    winner_sequences = [event["sequence"] for event in events
                        if event["kind"] == "task_succeeded" and event["node_id"] in winners]
    join_patch = next(event for event in events
                      if event["kind"] == "graph_patched" and event["payload"]["add"] == ["distill"])
    cancellation = next(event for event in events
                        if event["kind"] == "task_cancelled" and event["node_id"] == "spec_3")
    distill_start = next(event for event in events
                         if event["kind"] == "task_started" and event["node_id"] == "distill")
    assert join_patch["sequence"] > max(winner_sequences)
    assert cancellation["sequence"] < distill_start["sequence"]
    assert not any(event["kind"] == "task_succeeded" and event["node_id"] == "spec_3" for event in events)
    assert "POISONED" not in repr(events)

    downstream_prompts = [prompt for prompt, system in model_calls
                          if "distiller role" in system or "answer worker" in system]
    assert len(downstream_prompts) == 2
    assert all("POISONED" not in prompt for prompt in downstream_prompts)


async def test_speculative_quorum_exhaustion_returns_explicit_answer(tmp_path, monkeypatch):
    runtime = runtime_module.S13Runtime(tmp_path / "runtime")
    runtime.memory.embedder = DeterministicEmbedder(128)
    all_started = asyncio.Event()
    remaining_cancelled = asyncio.Event()
    search_calls = 0
    cancellation_was_durable = False
    run_id = "runtime-early-exhaustion"

    async def failed_search(query, max_results=3):
        nonlocal search_calls, cancellation_was_durable
        search_calls += 1
        call = search_calls
        if call == 3:
            all_started.set()
        await all_started.wait()
        if call < 3:
            raise RuntimeError(f"search unavailable for {query}")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellation_was_durable = runtime.graph.node_state(run_id, "spec_3") == "cancelled"
            remaining_cancelled.set()
            raise

    async def unused_llm(prompt, system):
        raise AssertionError(f"failure answer must not call the model: {prompt!r} {system!r}")

    monkeypatch.setattr(runtime_module, "web_search", failed_search)
    try:
        body = await asyncio.wait_for(
            runtime.run(
                prompt="Triple-check the population of Pune.",
                scope=MemoryScope("synthetic-tenant", "speculative-quorum-failure", "synthetic-user"),
                llm=unused_llm,
                source_uri="api://agent/runs",
                source_author="synthetic-user",
                run_id=run_id,
            ),
            timeout=2,
        )
    finally:
        runtime.close()

    nodes = body["graph"]["nodes"]
    events = body["events"]
    exhaustion_patch = next(
        event
        for event in events
        if event["kind"] == "graph_patched"
        and event["payload"]["reason"] == "speculative work exhausted before the completion quorum"
    )
    cancellation = next(
        event
        for event in events
        if event["kind"] == "task_cancelled" and event["node_id"] == "spec_3"
    )
    answer_start = next(
        event for event in events if event["kind"] == "task_started" and event["node_id"] == "answer"
    )

    assert body["status"] == "completed"
    assert "distill" not in nodes
    assert nodes["spec_1"]["state"] == nodes["spec_2"]["state"] == "failed"
    assert nodes["spec_3"]["state"] == "cancelled"
    assert nodes["spec_3"]["result"] is None
    assert remaining_cancelled.is_set()
    assert cancellation_was_durable
    assert exhaustion_patch["payload"]["cancel"] == ["spec_3"]
    assert cancellation["sequence"] < answer_start["sequence"]
    assert body["answer"] == (
        "I could not complete the triple-check because fewer than two of the three speculative researchers "
        "succeeded."
    )
