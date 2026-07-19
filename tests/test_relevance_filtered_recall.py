from __future__ import annotations

from pathlib import Path

import s13code.routes as agent_route
from s13code.core.memory import MemoryKind, MemoryScope, MemoryStore
from s13code.core.memory.chunking import DocumentChunk
from s13code.core.memory.embeddings import DeterministicEmbedder


SCOPE = MemoryScope("tenant", "project", "user")


def chunk(text: str, ordinal: int, *, start: int = 0) -> DocumentChunk:
    return DocumentChunk(text=text, heading=None, ordinal=ordinal,
        previous_ordinal=ordinal - 1 if ordinal else None, next_ordinal=None,
        segmentation={"mode": "test", "outcome": "one_topic"},
        source_start_char=start, source_end_char=start + len(text),
        source_start_word=start, source_end_word=start + len(text.split()))


def ingest(store: MemoryStore, texts: list[str]):
    joined = "\n".join(texts)
    return store.ingest_document(source_text=joined, prepared_text=joined,
        chunks=[chunk(text, i, start=i * 100) for i, text in enumerate(texts)],
        source_uri="file://corpus.md", scope=SCOPE, source_author="test", preprocessing="none")


def test_recall_annotates_scores_and_min_score_gates_weak_hits(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory.sqlite", embedder=DeterministicEmbedder(128))
    try:
        ingest(store, ["alpha quota is fifty units for this project",
                       "pottery kilns fire clay at high temperature",
                       "migratory birds navigate using the stars"])
        baseline = store.recall("alpha quota units", SCOPE, kinds=[MemoryKind.DOCUMENT_CHUNK])
        assert len(baseline) == 3
        scores = [record.metadata["recall_score"] for record in baseline]
        assert all(isinstance(score, float) for score in scores)
        assert scores == sorted(scores, reverse=True)
        # Without a floor the stats stay exactly as before: no gate keys.
        assert "min_score" not in store.last_retrieval_stats
        assert "below_min_score" not in store.last_retrieval_stats

        # A floor between the best and worst score must drop the weak tail
        # and report how much it dropped.
        floor = scores[-1] + 1e-6
        gated = store.recall("alpha quota units", SCOPE, kinds=[MemoryKind.DOCUMENT_CHUNK],
                             min_score=floor)
        assert 1 <= len(gated) < len(baseline)
        assert all(record.metadata["recall_score"] >= floor for record in gated)
        assert store.last_retrieval_stats["min_score"] == floor
        assert store.last_retrieval_stats["below_min_score"] == len(baseline) - len(gated)
    finally:
        store.close()


def test_min_score_above_every_candidate_returns_honest_emptiness(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory.sqlite", embedder=DeterministicEmbedder(128))
    try:
        ingest(store, ["alpha quota is fifty units for this project",
                       "pottery kilns fire clay at high temperature"])
        gated = store.recall("completely unrelated question about submarines", SCOPE,
                             kinds=[MemoryKind.DOCUMENT_CHUNK], min_score=5.0)
        assert gated == []
        assert store.last_retrieval_stats["below_min_score"] == 2
    finally:
        store.close()


def test_env_min_score_reaches_recall_node_and_starves_answer_evidence(app_client, monkeypatch, tmp_path):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)

    prompts: list[str] = []

    async def answer(_app, prompt, _system):
        prompts.append(prompt)
        return {"text": "grounded answer", "provider": "fake", "model": "fake"}
    monkeypatch.setattr(agent_route, "gateway_text_llm", answer)

    papers = tmp_path / "papers"
    papers.mkdir()
    (papers / "lora.md").write_text("# LoRA\nLow-rank adapters freeze pretrained weights.")
    monkeypatch.setenv("S13_SANDBOX_ROOT", str(tmp_path))
    app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "p",
        "prompt": "Index the file papers/lora.md and tell me its key result."})

    monkeypatch.setenv("S13_RECALL_MIN_SCORE", "5.0")
    result = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "p",
        "prompt": "What does the indexed papers corpus say about submarines?"}).json()
    recall_result = result["graph"]["nodes"]["recall"]["result"]
    assert recall_result["hits"] == []
    assert recall_result["min_score"] == 5.0
    assert recall_result["dropped_below_min_score"] >= 1
    # A gated-empty recall must reach the model as a verified negative, so
    # the worker cannot silently substitute parametric knowledge.
    assert "Relevance gate" in prompts[-1]
    assert "nothing relevant" in prompts[-1]

    # Feature off: the same question happily returns the least-bad chunks.
    monkeypatch.delenv("S13_RECALL_MIN_SCORE")
    result = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "p",
        "prompt": "What does the indexed papers corpus say about submarines?"}).json()
    recall_result = result["graph"]["nodes"]["recall"]["result"]
    assert recall_result["hits"]
    assert "min_score" not in recall_result
    assert all("score" in hit for hit in recall_result["hits"])
