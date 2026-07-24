from __future__ import annotations

from pathlib import Path

import pytest

from s13code.core.memory import MemoryKind, MemoryScope, MemoryStore
from s13code.core.memory.chunking import DocumentChunk, semantic_chunks
from s13code.core.memory.embeddings import DeterministicEmbedder

CODE_FIXTURES = Path(__file__).resolve().parent.parent / "sandbox" / "code"

SCOPE = MemoryScope("tenant", "project", "user")


def chunk(text: str, ordinal: int, *, start: int = 0) -> DocumentChunk:
    return DocumentChunk(text=text, heading=None, ordinal=ordinal,
        previous_ordinal=ordinal - 1 if ordinal else None, next_ordinal=None,
        segmentation={"mode": "test", "outcome": "one_topic"},
        source_start_char=start, source_end_char=start + len(text),
        source_start_word=start, source_end_word=start + len(text.split()))


def ingest(store: MemoryStore, text: str, chunks: list[DocumentChunk]):
    return store.ingest_document(source_text=text, prepared_text=text, chunks=chunks,
        source_uri="file://manual.md", scope=SCOPE, source_author="test", preprocessing="none")


def test_reindex_versions_supersede_old_chunks_and_preserve_spans(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory.sqlite", embedder=DeterministicEmbedder(128))
    try:
        first = ingest(store, "old quota is 50", [chunk("old quota is 50", 0)])
        second = ingest(store, "new quota is 75", [chunk("new quota is 75", 0)])
        again = ingest(store, "new quota is 75", [chunk("new quota is 75", 0)])
        assert first["version"] == 1 and second["version"] == 2
        assert again["idempotent"] is True and again["record_ids"] == second["record_ids"]
        assert store.get(first["record_ids"][0]).status == "superseded"
        active = store.recall("quota", SCOPE, kinds=[MemoryKind.DOCUMENT_CHUNK])
        assert [record.text for record in active] == ["new quota is 75"]
        metadata = active[0].metadata
        assert metadata["document_version"] == 2
        assert (metadata["source_start_char"], metadata["source_end_char"]) == (0, len("new quota is 75"))
    finally:
        store.close()


def test_document_ingestion_rolls_back_everything_on_embedding_failure(tmp_path: Path):
    class FailingEmbedder(DeterministicEmbedder):
        def __init__(self):
            super().__init__(64); self.calls = 0
        def embed_document(self, text: str) -> list[float]:
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("embedding failed")
            return super().embed_document(text)

    store = MemoryStore(tmp_path / "memory.sqlite", embedder=FailingEmbedder())
    try:
        with pytest.raises(RuntimeError, match="embedding failed"):
            ingest(store, "one two", [chunk("one", 0), chunk("two", 1, start=4)])
        assert store.db.execute("SELECT count(*) FROM documents").fetchone()[0] == 0
        assert store.db.execute("SELECT count(*) FROM records WHERE kind='document_chunk'").fetchone()[0] == 0
    finally:
        store.close()


def test_reindexing_an_unchanged_python_file_is_idempotent(tmp_path: Path):
    """The code-aware chunker is just a new `TopicSegmenter`; it flows
    through `MemoryStore.ingest_document()`'s existing idempotency
    (`store.py:144-150`) unmodified -- proving that guarantee for the new
    document type needs no new store-level code.
    """
    text = (CODE_FIXTURES / "queue_service.py").read_text(encoding="utf-8")
    chunks = semantic_chunks(text, DeterministicEmbedder(128), preprocess=False)
    assert len(chunks) > 1, "fixture should produce more than one chunk"
    store = MemoryStore(tmp_path / "memory.sqlite", embedder=DeterministicEmbedder(128))
    try:
        first = ingest(store, text, chunks)
        again = ingest(store, text, chunks)
        assert first["version"] == 1
        assert again["idempotent"] is True
        assert again["record_ids"] == first["record_ids"]
        assert store.db.execute("SELECT count(*) FROM documents WHERE state='active'").fetchone()[0] == 1
    finally:
        store.close()


def test_python_file_ingestion_rolls_back_everything_on_injected_failure(tmp_path: Path):
    """Same rollback guarantee as
    `test_document_ingestion_rolls_back_everything_on_embedding_failure`,
    now against a real chunked `.py` document -- `ingest_document()`'s
    transaction (`store.py:153-182`) is untouched by this feature.
    """
    class FailingEmbedder(DeterministicEmbedder):
        def __init__(self):
            super().__init__(64); self.calls = 0
        def embed_document(self, text: str) -> list[float]:
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("embedding failed")
            return super().embed_document(text)

    text = (CODE_FIXTURES / "auth_service.py").read_text(encoding="utf-8")
    embedder = FailingEmbedder()
    chunks = semantic_chunks(text, DeterministicEmbedder(64), preprocess=False)
    assert len(chunks) > 1, "fixture should produce more than one chunk"
    store = MemoryStore(tmp_path / "memory.sqlite", embedder=embedder)
    try:
        with pytest.raises(RuntimeError, match="embedding failed"):
            ingest(store, text, chunks)
        assert store.db.execute("SELECT count(*) FROM documents").fetchone()[0] == 0
        assert store.db.execute("SELECT count(*) FROM records WHERE kind='document_chunk'").fetchone()[0] == 0
    finally:
        store.close()


def test_neighbour_expansion_and_persistent_faiss_scale(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory.sqlite", embedder=DeterministicEmbedder(128))
    try:
        texts = [f"topic {i} evidence alpha" for i in range(200)]
        result = ingest(store, "\n".join(texts), [chunk(text, i, start=i * 30) for i, text in enumerate(texts)])
        assert store.vectors.size == 200
        hits = store.recall("topic 100 evidence", SCOPE, kinds=[MemoryKind.DOCUMENT_CHUNK], limit=1,
                            expand_neighbors=1)
        assert hits[0].metadata["document_id"] == result["document_id"]
        assert len(hits) >= 2
        assert store.last_retrieval_stats == {"index_candidates": 128, "authorized_records": 200}
    finally:
        store.close()
