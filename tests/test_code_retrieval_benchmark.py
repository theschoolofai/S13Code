"""Retrieval benchmark: code-aware chunking vs. the fixed-word control.

This uses **real** `nomic-embed-text` embeddings via Ollama, the same
embedder the live gateway uses, rather than the crude hashed-bag-of-words
`DeterministicEmbedder` -- a quick offline check showed the deterministic
embedder is too noisy (heavy hash collisions at its default 96-128
dimensions) to make either strategy's ranking meaningful. This mirrors
PR #8's own retrieval proof, which measured "real nomic-embed-text
embeddings" rather than an offline substitute.

Structural proofs (exact coverage, no overlap, idempotent re-index,
rollback) do not need real embeddings -- they are about text spans and
store transactions -- and stay fully offline in
`tests/test_python_code_chunking.py` / `tests/test_document_memory.py`.

This test is skipped (not failed) when Ollama is not reachable, so it does
not block a checkout that has not started the local model server; the
project's own setup instructions already require Ollama running for every
other live semantic-indexing demonstration.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from s13code.core.memory.chunking import fixed_word_chunks, semantic_chunks
from s13code.core.memory.embeddings import OllamaNomicEmbedder, cosine

FIXTURES = Path(__file__).resolve().parent.parent / "sandbox" / "code"
CORPUS_FILES = ("queue_service.py", "auth_service.py", "cache_service.py")

# (query, marker) -- marker is a substring that must appear in the chunk
# that actually answers the query. 12 queries, comfortably over the
# assignment's required minimum of 10.
LABELLED_QUERIES = [
    ("How do I add a new task to the back of the queue?", "def enqueue"),
    ("What error is raised when the queue already has the maximum number of items?", "class QueueFullError"),
    ("How do I remove every task from the queue at once?", "def drain_queue"),
    ("How do I look at the next task without removing it from the queue?", "def peek"),
    ("How does a user get a new session token when they log in?", "def login"),
    ("How do I invalidate someone's session token?", "def logout"),
    ("Which function checks whether a token is still active and not expired?", "def verify_token"),
    ("What error class represents an expired authentication token?", "class TokenExpiredError"),
    ("How do I read a value out of the cache?", "def get"),
    ("What happens when the cache is full and a new value needs to be stored?", "def set"),
    ("Which function is decorated with functools.lru_cache to memoize its result?", "def expensive_hash"),
    ("How do I get a summary of how many entries are currently in the cache?", "def cache_stats"),
]


def _ollama_reachable() -> bool:
    try:
        OllamaNomicEmbedder().embed_query("healthcheck")
        return True
    except Exception:
        return False


def _chunks_for(strategy: str, embedder: OllamaNomicEmbedder) -> list[str]:
    texts = []
    for name in CORPUS_FILES:
        text = (FIXTURES / name).read_text(encoding="utf-8")
        if strategy == "semantic":
            texts.extend(chunk.text for chunk in semantic_chunks(text, embedder, preprocess=False))
        else:
            texts.extend(fixed_word_chunks(text, words=40))
    return texts


def _recall(chunks: list[str], vectors: list[list[float]], embedder: OllamaNomicEmbedder, *, k: int) -> int:
    hits = 0
    for query, marker in LABELLED_QUERIES:
        query_vector = embedder.embed_query(query)
        ranked = sorted(range(len(chunks)), key=lambda i: -cosine(query_vector, vectors[i]))
        if any(marker in chunks[i] for i in ranked[:k]):
            hits += 1
    return hits


@pytest.mark.skipif(not _ollama_reachable(), reason="Ollama/nomic-embed-text not reachable on localhost:11434")
def test_code_aware_chunking_beats_the_fixed_word_baseline_on_labelled_queries():
    embedder = OllamaNomicEmbedder()
    results: dict[str, tuple[int, int, int]] = {}
    for strategy in ("semantic", "fixed"):
        chunks = _chunks_for(strategy, embedder)
        vectors = [embedder.embed_document(text) for text in chunks]
        recall_at_1 = _recall(chunks, vectors, embedder, k=1)
        recall_at_3 = _recall(chunks, vectors, embedder, k=3)
        results[strategy] = (len(chunks), recall_at_1, recall_at_3)

    semantic_chunk_count, semantic_r1, semantic_r3 = results["semantic"]
    fixed_chunk_count, fixed_r1, fixed_r3 = results["fixed"]
    print(f"\nsemantic (code-aware): {semantic_chunk_count} chunks, "
          f"recall@1={semantic_r1}/{len(LABELLED_QUERIES)}, recall@3={semantic_r3}/{len(LABELLED_QUERIES)}")
    print(f"fixed_word (40-word control): {fixed_chunk_count} chunks, "
          f"recall@1={fixed_r1}/{len(LABELLED_QUERIES)}, recall@3={fixed_r3}/{len(LABELLED_QUERIES)}")

    assert semantic_r1 >= fixed_r1
    assert semantic_r3 >= fixed_r3
    assert semantic_r1 >= len(LABELLED_QUERIES) * 0.6, "code-aware recall@1 should clear a real, not token, bar"
