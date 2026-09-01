"""Scope-safe diversified recall: MMR after authorization, not before."""
from __future__ import annotations

from pathlib import Path

from s13code.core.memory import MemoryKind, MemoryRecord, MemoryScope, MemoryStore, Principal, SourceRef
from s13code.core.memory.chunking import DocumentChunk
from s13code.core.memory.embeddings import DeterministicEmbedder


class MappedEmbedder:
    """Test-only vectors so alias floods and complementary sources are controllable."""

    def __init__(self, table: dict[str, list[float]], *, fingerprint: str = "mapped:test"):
        self.table = table
        self._fingerprint = fingerprint

    @property
    def fingerprint(self) -> str:
        return self._fingerprint

    def embed(self, text: str) -> list[float]:
        return self.embed_document(text)

    def embed_document(self, text: str) -> list[float]:
        return list(self.table.get(text, self.table.get("alias", [0.0, 0.0, 1.0])))

    def embed_query(self, text: str) -> list[float]:
        return list(self.table["__query__"])


def _alias_vectors() -> MappedEmbedder:
    alias = [1.0, 0.0, 0.0]
    complementary = [0.55, 0.84, 0.0]
    query = [0.95, 0.31, 0.0]
    return MappedEmbedder({
        "__query__": query,
        "alias": alias,
        "complementary": complementary,
    })


SCOPE_A = MemoryScope("tenant-a", "papers", "student-01")
SCOPE_B = MemoryScope("tenant-b", "papers", "student-01")
AGENT = Principal("gateway", "gateway")


def chunk(text: str, ordinal: int, *, start: int = 0) -> DocumentChunk:
    return DocumentChunk(
        text=text, heading=None, ordinal=ordinal,
        previous_ordinal=ordinal - 1 if ordinal else None, next_ordinal=None,
        segmentation={"mode": "test", "outcome": "one_topic"},
        source_start_char=start, source_end_char=start + len(text),
        source_start_word=start, source_end_word=start + len(text.split()),
    )


def ingest(store: MemoryStore, scope: MemoryScope, source_uri: str, text: str,
           chunks: list[DocumentChunk]) -> dict:
    return store.ingest_document(
        source_text=text, prepared_text=text, chunks=chunks,
        source_uri=source_uri, scope=scope, source_author="proof-indexer",
        preprocessing="none",
    )


def test_recall_without_diversify_preserves_pure_relevance_ranking(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory.sqlite", embedder=DeterministicEmbedder(128))
    try:
        ingest(store, SCOPE_A, "file:///papers/alpha.txt",
               "alpha transformer attention parallel training",
               [chunk("alpha transformer attention parallel training", 0)])
        ingest(store, SCOPE_A, "file:///papers/beta.txt",
               "beta unrelated gardening soil compost",
               [chunk("beta unrelated gardening soil compost", 0)])
        hits = store.recall("transformer attention training", SCOPE_A,
                            kinds=[MemoryKind.DOCUMENT_CHUNK], limit=1)
        assert "transformer" in hits[0].text
        assert store.last_retrieval_stats["diversified"] is False
    finally:
        store.close()


def test_diversify_surfaces_complementary_source_when_aliases_crowd_it_out(tmp_path: Path):
    embedder = _alias_vectors()
    store = MemoryStore(tmp_path / "memory.sqlite", embedder=embedder)
    try:
        for index in range(6):
            ingest(store, SCOPE_A, f"file:///papers/dpo-copy-{index}.txt", "alias", [chunk("alias", 0)])
        ingest(store, SCOPE_A, "file:///papers/cot.txt", "complementary", [chunk("complementary", 0)])

        plain = store.recall("ignored", SCOPE_A, kinds=[MemoryKind.DOCUMENT_CHUNK], limit=3, diversify=False)
        diverse = store.recall("ignored", SCOPE_A, kinds=[MemoryKind.DOCUMENT_CHUNK], limit=3, diversify=True)
        plain_sources = {hit.sources[0].uri for hit in plain}
        diverse_sources = {hit.sources[0].uri for hit in diverse}

        assert len(plain_sources) == 3
        assert all(uri.startswith("file:///papers/dpo-copy-") for uri in plain_sources)
        assert "file:///papers/cot.txt" in diverse_sources
        assert len(diverse_sources) >= 2
    finally:
        store.close()


def test_diversify_is_deterministic_for_the_same_store(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory.sqlite", embedder=DeterministicEmbedder(96))
    try:
        for index in range(3):
            ingest(store, SCOPE_A, f"file:///papers/paper-{index}.txt",
                   f"topic {index} evidence about retrieval diversification",
                   [chunk(f"topic {index} evidence about retrieval diversification", 0)])
        first = store.recall("retrieval diversification", SCOPE_A,
                             kinds=[MemoryKind.DOCUMENT_CHUNK], limit=2, diversify=True)
        second = store.recall("retrieval diversification", SCOPE_A,
                              kinds=[MemoryKind.DOCUMENT_CHUNK], limit=2, diversify=True)
        assert [record.id for record in first] == [record.id for record in second]
    finally:
        store.close()


def test_wrong_tenant_record_never_enters_diversified_results(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory.sqlite", embedder=DeterministicEmbedder(128))
    try:
        ingest(store, SCOPE_A, "file:///papers/local.txt",
               "authorized tenant retrieval diversification evidence",
               [chunk("authorized tenant retrieval diversification evidence", 0)])
        ingest(store, SCOPE_B, "file:///papers/foreign.txt",
               "foreign tenant highly novel secret diversification evidence",
               [chunk("foreign tenant highly novel secret diversification evidence", 0)])

        hits = store.recall("diversification evidence", SCOPE_A,
                            kinds=[MemoryKind.DOCUMENT_CHUNK], limit=3, diversify=True)
        assert all(hit.scope.tenant_id == "tenant-a" for hit in hits)
        assert all("foreign tenant" not in hit.text for hit in hits)
    finally:
        store.close()


def test_fact_lifecycle_correction_and_cross_scope_denial(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory.sqlite", embedder=DeterministicEmbedder(64))
    try:
        first = store.write(MemoryRecord(
            MemoryKind.FACT, SCOPE_A, "Mom's birthday is 15 May 2026.",
            [SourceRef("api://agent/runs", "student-01")], AGENT,
        ))
        corrected = store.write(MemoryRecord(
            MemoryKind.FACT, SCOPE_A, "Mom's birthday is 16 May 2026.",
            [SourceRef("api://agent/runs", "student-01")], AGENT,
            supersedes_id=first.id,
        ))
        authorized = store.recall("mom birthday", SCOPE_A, kinds=[MemoryKind.FACT], limit=3)
        denied = store.recall("mom birthday", SCOPE_B, kinds=[MemoryKind.FACT], limit=3)
        history = store.recall("mom birthday", SCOPE_A, kinds=[MemoryKind.FACT],
                               limit=3, include_history=True)

        assert [hit.text for hit in authorized] == ["Mom's birthday is 16 May 2026."]
        assert authorized[0].sources[0].uri == "api://agent/runs"
        assert denied == []
        assert store.get(first.id).status == "superseded"
        assert corrected.supersedes_id == first.id
        assert any(hit.id == first.id and hit.status == "superseded" for hit in history)
    finally:
        store.close()


def test_memory_search_route_exposes_diversify_flag(app_client):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(96)
    scope = {"tenant_id": "course", "project_id": "papers", "user_id": "student-01"}
    indexed = app_client.post("/v1/agent/documents", json={
        **scope,
        "source_uri": "file:///course/example-a.md",
        "text": "retrieval diversification alpha evidence",
    })
    assert indexed.status_code == 200
    app_client.post("/v1/agent/documents", json={
        **scope,
        "source_uri": "file:///course/example-b.md",
        "text": "retrieval diversification beta evidence",
    })
    response = app_client.post("/v1/agent/memory/search", json={
        **scope,
        "query": "retrieval diversification evidence",
        "limit": 2,
        "diversify": True,
        "kinds": ["document_chunk"],
    })
    assert response.status_code == 200
    body = response.json()
    assert body["diversified"] is True
    assert body["retrieval_stats"]["diversified"] is True
    assert len(body["hits"]) <= 2


def test_adversarial_alias_flood_blocked_only_when_diversify_enabled(tmp_path: Path):
    """Before: alias copies fill every slot. After: MMR keeps a complementary source."""
    embedder = _alias_vectors()
    store = MemoryStore(tmp_path / "memory.sqlite", embedder=embedder)
    try:
        for index in range(6):
            ingest(store, SCOPE_A, f"file:///mirror/{index}.txt", "alias", [chunk("alias", 0)])
        ingest(store, SCOPE_A, "file:///papers/react.txt", "complementary",
               [chunk("complementary", 0)])

        before = store.recall("ignored", SCOPE_A, kinds=[MemoryKind.DOCUMENT_CHUNK], limit=2, diversify=False)
        after = store.recall("ignored", SCOPE_A, kinds=[MemoryKind.DOCUMENT_CHUNK], limit=2, diversify=True)

        assert all(hit.sources[0].uri.startswith("file:///mirror/") for hit in before)
        assert any(hit.sources[0].uri == "file:///papers/react.txt" for hit in after)
    finally:
        store.close()
