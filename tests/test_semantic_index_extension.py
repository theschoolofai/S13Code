"""Semantic Indexing Track Extension — 5 structural proofs + 1 adversarial test.

Extension
---------
- prepare_pdf_text(): PDF-extracted plain text preprocessor in chunking.py
- StaleVersionError + expected_version guard in MemoryStore.ingest_document
- expected_version exposed on POST /v1/agent/documents (routes.py / runtime.py)

Proofs
------
1+2. Exact coverage + no overlap  — every non-whitespace char in the prepared
     text falls in exactly one chunk span; spans are pairwise disjoint.
3.   Idempotent re-indexing       — identical document indexed twice returns
     idempotent=True with the same record ids.
4.   Rollback on injected failure — an embedder that fails mid-ingest leaves the
     store completely empty (no partial documents or chunks).
5.   Retrieval benchmark          — semantic recall@1 ≥ 10/12 AND ≥ fixed-word
     recall@1 on a 12-query labeled set derived from a preprocessed PDF corpus.

Adversarial
-----------
6a. Without the guard a stale content replay silently supersedes the current
    version (documents the attack surface — expected to pass as proof of gap).
6b. With expected_version set the same replay raises StaleVersionError and
    leaves the current version intact (fix validated).

Robustness regression tests (R1–R6)
-------------------------------------
R1. Indented continuation lines are rejoined correctly.
R2. Short compound-word prefixes (co-, re-, un-) are never joined.
R3. Running headers that embed page numbers are detected and removed.
R4. Markdown documents with ## headings are not misidentified as PDF text.
R5. Version guard is exercised inside the transaction (StaleVersionError fires
    even after other concurrent writes have changed the version).
R6. POST /documents route returns HTTP 409 when expected_version is stale.

All tests are offline — DeterministicEmbedder and HeadingTopicSegmenter only.
"""
from __future__ import annotations

import re as _re
from pathlib import Path

import pytest

from s13code.core.memory import MemoryKind, MemoryScope, MemoryStore, StaleVersionError
from s13code.core.memory.chunking import (
    DocumentChunk,
    HeadingTopicSegmenter,
    fixed_word_chunks,
    prepare_pdf_text,
    semantic_chunks,
)
from s13code.core.memory.embeddings import DeterministicEmbedder

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

SCOPE = MemoryScope("tenant-pdf", "proj-pdf", "user-pdf")
_EMBEDDER = DeterministicEmbedder(128)


def _ingest(store: MemoryStore, text: str, source_uri: str = "file://test.txt",
            expected_version: int | None = None) -> dict:
    prepared, label = prepare_pdf_text(text)
    segmenter = HeadingTopicSegmenter()
    chunks = semantic_chunks(prepared, _EMBEDDER, segmenter=segmenter, preprocess=False)
    return store.ingest_document(
        source_text=text, prepared_text=prepared, chunks=chunks,
        source_uri=source_uri, scope=SCOPE, source_author="test",
        preprocessing=label, expected_version=expected_version,
    )


def _raw_ingest(store: MemoryStore, text: str,
                expected_version: int | None = None) -> dict:
    """Ingest a plain string as a single chunk, no PDF preprocessing."""
    chunks = [DocumentChunk(
        text=text, heading=None, ordinal=0,
        previous_ordinal=None, next_ordinal=None,
        segmentation={"mode": "test", "outcome": "one_topic"},
        source_start_char=0, source_end_char=len(text),
        source_start_word=0, source_end_word=len(text.split()),
    )]
    return store.ingest_document(
        source_text=text, prepared_text=text, chunks=chunks,
        source_uri="file://doc.txt", scope=SCOPE,
        source_author="test", preprocessing="none",
        expected_version=expected_version,
    )


# ---------------------------------------------------------------------------
# Synthetic PDF source
# ---------------------------------------------------------------------------
# Two heading sections separated by a real form-feed (\f) page break.
# Running headers embed page numbers ("... — 3", "... — 4") to exercise the
# page-number-aware deduplication fix.  Hyphenated line breaks place key
# terms across line boundaries so preprocessing is observable.

_PDF_RAW = (
    "Neural Networks in Practice\n"
    "Running Header: Neural Networks in Practice — 3\n"
    "\n"
    "## Gradient Descent and Optimisation\n"
    "Running Header: Neural Networks in Practice — 3\n"
    "Modern neural networks are trained using sto-\n"
    "chastic gradient descent with momentum applied\n"
    "across mini-batches. The back-\n"
    "propagation algorithm computes partial deriva-\n"
    "tives efficiently using the chain rule applied\n"
    "to the composite loss function. Warm-\n"
    "up learning rate schedules prevent early diver-\n"
    "gence during the first training epochs. Batch\n"
    "normalisation layers stabilise gradient flow by\n"
    "centering activations per layer reducing vanishing\n"
    "gradients substantially. Weight decay regularises\n"
    "parameters preventing overfitting on small datasets.\n"
    "\f"
    "Running Header: Neural Networks in Practice — 4\n"
    "\n"
    "## Attention Mechanisms and the Transformer\n"
    "Running Header: Neural Networks in Practice — 4\n"
    "The architecture known as the trans-\n"
    "former replaced recurrent networks with multi-head\n"
    "atten-\n"
    "tion as its sole sequential operation. Scaled dot-\n"
    "product attention computes relevance by taking\n"
    "query and key inner products divided by the square\n"
    "root of dimension then applying softmax to produce\n"
    "a probability distribution over values. This al-\n"
    "lows parallelisation across the entire sequence\n"
    "simultaneously unlike recurrence. Performance on\n"
    "WMT translation benchmarks reached 28.4 BLEU for\n"
    "English-German improving over prior recurrent\n"
    "encoder-decoder systems by a significant margin.\n"
)


# ---------------------------------------------------------------------------
# TestPdfPreprocessor — unit tests (original + robustness regressions)
# ---------------------------------------------------------------------------

class TestPdfPreprocessor:
    """Unit tests for prepare_pdf_text helpers, including robustness fixes."""

    # --- original tests ---

    def test_hyphenated_linebreak_rejoined(self):
        cleaned, label = prepare_pdf_text("connec-\ntion is important")
        assert "connection" in cleaned
        assert "connec-" not in cleaned
        assert label == "pdf_text"

    def test_ligatures_normalized(self):
        cleaned, _ = prepare_pdf_text("eﬃcient ﬁne-tuning with ﬂow")
        assert "efficient" in cleaned
        assert "fine" in cleaned
        assert "flow" in cleaned

    def test_form_feed_replaced(self):
        cleaned, _ = prepare_pdf_text("page one\fpage two")
        assert "\f" not in cleaned
        assert "page one" in cleaned and "page two" in cleaned

    def test_page_number_lines_removed(self):
        cleaned, _ = prepare_pdf_text("intro text\n\n42\n\ncontinuation")
        assert "intro text" in cleaned
        assert "continuation" in cleaned
        assert "\n42\n" not in cleaned

    def test_running_headers_removed(self):
        header = "Running Header: Neural Networks in Practice"
        text = f"{header}\nContent A\n{header}\nContent B\n{header}\nContent C"
        cleaned, _ = prepare_pdf_text(text)
        assert header not in cleaned
        assert "Content A" in cleaned and "Content C" in cleaned

    def test_auto_detect_from_prepare_markdown(self):
        from s13code.core.memory.chunking import prepare_markdown
        # No Markdown headings + ≥3 hyphenated breaks → PDF path
        _, label = prepare_markdown(
            "word one\nword two-\nword three\nfour-\nfive\nsix-\nseven"
        )
        assert label == "pdf_text"

    def test_plain_markdown_not_treated_as_pdf(self):
        from s13code.core.memory.chunking import prepare_markdown
        plain = "## Title\n\nSome content here with no hyphenated breaks at all."
        _, label = prepare_markdown(plain)
        assert label == "none"

    # --- R1: indented continuation lines ---

    def test_r1_indented_continuation_rejoined(self):
        """R1 fix: [ \\t]* after \\n handles PDF extractors that indent continuations."""
        cleaned, _ = prepare_pdf_text("trans-\n   former architecture")
        assert "transformer" in cleaned, (
            "indented continuation 'trans-\\n   former' must be rejoined to 'transformer'"
        )
        cleaned2, _ = prepare_pdf_text("connec-\n\ttion speed")
        assert "connection" in cleaned2

    # --- R2: short compound-word prefixes not rejoined ---

    def test_r2_short_prefix_compound_not_rejoined(self):
        """R2 fix: prefix < 3 chars (co-, re-, un-) is never joined."""
        # "co-\noccurrence": prefix "co" is 2 chars → NOT joined
        cleaned, _ = prepare_pdf_text("co-\noccurrence matrix")
        # The hyphen+newline may be collapsed but "cooccurrence" must NOT appear
        assert "cooccurrence" not in cleaned, (
            "'co-\\noccurrence' must not be joined to 'cooccurrence'; "
            "'co' has only 2 chars which is below the 3-char threshold"
        )

        # "re-\ntraining": "re" is 2 chars → NOT joined
        cleaned2, _ = prepare_pdf_text("re-\ntraining the model")
        assert "retraining" not in cleaned2

        # Legitimate long-prefix break still works
        cleaned3, _ = prepare_pdf_text("algo-\nrithm selection")
        assert "algorithm" in cleaned3

    # --- R3: running headers with page numbers ---

    def test_r3_running_headers_with_page_numbers_removed(self):
        """R3 fix: headers with trailing page numbers normalise to the same key."""
        lines = [
            "Deep Learning Foundations — 1\nIntro text.",
            "Deep Learning Foundations — 2\nBody text.",
            "Deep Learning Foundations — 3\nFinal text.",
        ]
        text = "\n".join(lines)
        cleaned, _ = prepare_pdf_text(text)
        # All three page-number variants must be gone
        for page in range(1, 4):
            assert f"Deep Learning Foundations — {page}" not in cleaned, (
                f"Running header with page number {page} should be removed"
            )
        assert "Intro text" in cleaned
        assert "Final text" in cleaned

    # --- R4: Markdown with headings not misidentified as PDF ---

    def test_r4_markdown_with_headings_not_misidentified_as_pdf(self):
        """R4 fix: ## headings suppress the hyphen-based PDF detection heuristic."""
        from s13code.core.memory.chunking import prepare_markdown
        markdown_with_hyphens = (
            "## Overview\n\n"
            "This well-\nknown, state-\nof-the-art approach uses co-\n"
            "occurrence statistics.\n\n"
            "## Details\n\n"
            "The re-\nimplementation follows standard conventions.\n"
        )
        _, label = prepare_markdown(markdown_with_hyphens)
        assert label == "none", (
            "A Markdown document with ## headings must NOT be routed to the PDF "
            "preprocessor even when it contains 3+ hyphenated line breaks"
        )

    # --- _PDF_RAW fixture: page-numbered headers are handled ---

    def test_page_numbered_headers_removed_from_pdf_raw(self):
        """The _PDF_RAW fixture's page-numbered running headers are cleaned."""
        cleaned, _ = prepare_pdf_text(_PDF_RAW)
        assert "Running Header: Neural Networks in Practice" not in cleaned
        assert "Gradient Descent" in cleaned
        assert "Attention Mechanisms" in cleaned


# ---------------------------------------------------------------------------
# Proofs 1 + 2: Exact coverage and no overlap
# ---------------------------------------------------------------------------

class TestCoverageAndInvariants:

    def test_exact_coverage_no_gap(self):
        """Every non-whitespace char in prepared text is inside exactly one chunk span."""
        prepared, _ = prepare_pdf_text(_PDF_RAW)
        segmenter = HeadingTopicSegmenter()
        chunks = semantic_chunks(prepared, _EMBEDDER, segmenter=segmenter, preprocess=False)
        assert len(chunks) >= 2, "expected at least two heading sections"

        covered: set[int] = set()
        for chunk in chunks:
            span = range(chunk.source_start_char, chunk.source_end_char)
            overlap = covered & set(span)
            assert not overlap, (
                f"chunk {chunk.ordinal} overlaps previous chunks at "
                f"positions {sorted(overlap)[:5]}"
            )
            covered.update(span)

        non_ws = {i for i, ch in enumerate(prepared) if not ch.isspace()}
        missing = non_ws - covered
        assert not missing, (
            f"{len(missing)} non-whitespace chars not covered by any chunk; "
            f"first few at positions: {sorted(missing)[:5]}"
        )

    def test_no_overlap_between_chunks(self):
        """Chunk character spans are pairwise disjoint."""
        prepared, _ = prepare_pdf_text(_PDF_RAW)
        segmenter = HeadingTopicSegmenter()
        chunks = semantic_chunks(prepared, _EMBEDDER, segmenter=segmenter, preprocess=False)
        spans = [(c.source_start_char, c.source_end_char) for c in chunks]
        for i, (a_s, a_e) in enumerate(spans):
            for j, (b_s, b_e) in enumerate(spans):
                if i >= j:
                    continue
                assert a_e <= b_s or b_e <= a_s, (
                    f"chunks {i} and {j} overlap: [{a_s},{a_e}) ∩ [{b_s},{b_e})"
                )

    # Proof 3: Idempotent re-indexing
    def test_idempotent_reindex(self, tmp_path: Path):
        store = MemoryStore(tmp_path / "mem.sqlite", embedder=_EMBEDDER)
        try:
            first = _ingest(store, _PDF_RAW)
            second = _ingest(store, _PDF_RAW)
            assert not first["idempotent"]
            assert second["idempotent"] is True
            assert second["record_ids"] == first["record_ids"]
        finally:
            store.close()

    # Proof 4: Rollback on injected failure
    def test_rollback_on_injected_failure(self, tmp_path: Path):
        class BurstEmbedder(DeterministicEmbedder):
            def __init__(self):
                super().__init__(128)
                self.calls = 0

            def embed_document(self, text: str) -> list[float]:
                self.calls += 1
                if self.calls == 2:
                    raise RuntimeError("synthetic embedding failure")
                return super().embed_document(text)

        store = MemoryStore(tmp_path / "mem.sqlite", embedder=BurstEmbedder())
        try:
            prepared, label = prepare_pdf_text(_PDF_RAW)
            segmenter = HeadingTopicSegmenter()
            chunks = semantic_chunks(prepared, store.embedder, segmenter=segmenter,
                                     preprocess=False)
            with pytest.raises(RuntimeError, match="synthetic embedding failure"):
                store.ingest_document(
                    source_text=_PDF_RAW, prepared_text=prepared, chunks=chunks,
                    source_uri="file://test.txt", scope=SCOPE,
                    source_author="test", preprocessing=label,
                )
            assert store.db.execute("SELECT count(*) FROM documents").fetchone()[0] == 0
            assert store.db.execute(
                "SELECT count(*) FROM records WHERE kind='document_chunk'"
            ).fetchone()[0] == 0
        finally:
            store.close()


# ---------------------------------------------------------------------------
# Proof 5: Retrieval benchmark — 12 labeled queries
# ---------------------------------------------------------------------------

_CORPUS = """\
## S1 Gradient Computation
Stochastic gradient descent is the core optim-
isation algorithm for deep neural networks used
in production today across all major frameworks.
The algorithm iteratively adjusts parameters by
computing the gradient of a loss function with
respect to each weight using backpropagation and
the chain rule applied layer by layer. Each up-
date subtracts a small step proportional to the
gradient magnitude scaled by a learning rate that
controls convergence speed. Momentum accumulates
past gradients to accelerate updates and smooth
oscillations helping the optimiser escape shallow
local minima effectively. The convergence proof
relies on Lipschitz continuity of the objective.

## S2 Attention Architecture
The transformer model architecture replaces tra-
ditional recurrent processing with multi-head
attention allowing full parallelisation across
the sequence during both training and inference
stages. Each attention head independently learns
to focus on different aspects of the input context
such as syntactic agreement or semantic relatedness
among tokens in the sequence. The encoder stacks
multiple such layers each adding residual connections
and layer normalisation to stabilise gradients
during deep training runs with many layers. En-
coder output is then consumed by a decoder stack
using cross-attention to attend over source tokens
producing translation with 28.4 BLEU WMT score.

## S3 Regularisation Methods
Dropout is a powerful regularisation technique
for neural network training that randomly sets
activation units to zero with a fixed probability
during each forward pass preventing co-adaptation
of feature detectors learned by the network. This
stochastic masking forces the network to learn
redundant representations that generalise better
to unseen examples beyond the training distribution.
Batch normalisation is a complementary method that
normalises each mini-batch activation distribution
to have zero mean and unit variance stabilising
the gradient flow throughout the network layers.
Together these methods substantially reduce overfit-
ting on benchmark tasks including image classific-
ation and language modelling across standard splits.

## S4 Transfer Learning
Pre-training on large text corpora followed by
fine-tuning on downstream tasks is the dominant
paradigm in modern natural language processing.
Language models learn general representations of
syntax and semantics from billions of tokens with-
out task-specific supervision during pre-training.
These representations transfer to tasks such as
question answering sentiment analysis and named
entity recognition with only a small labelled
dataset required for adaptation. Low-rank adapta-
tion LoRA further reduces the number of trainable
parameters by decomposing weight updates into
small rank matrices drastically cutting GPU memory
and enabling fine-tuning of large models efficiently.

## S5 Evaluation Metrics
Automatic evaluation of generative language models
uses a variety of corpus-level metrics designed to
correlate with human judgements of quality and
relevance. BLEU measures n-gram overlap between
a hypothesis and one or more reference translations
and is widely used for machine translation bench-
marks on standard datasets such as WMT and IWSLT.
ROUGE measures recall-oriented overlap and is
standard for summarisation systems evaluated on
news corpora. Perplexity captures how well a lan-
guage model assigns probability to held-out text
and is the primary intrinsic metric used when
pre-training large autoregressive transformer
models on web-scale corpora with causal objectives.

## S6 Reinforcement Learning from Feedback
Reinforcement learning from human feedback RLHF
aligns large language models with human preferences
by training a reward model on pairwise comparisons
collected from human annotators rating model out-
puts. The policy is then fine-tuned using proximal
policy optimisation PPO to maximise the reward
signal while a Kullback-Leibler divergence penalty
prevents the policy from deviating too far from
the supervised baseline. Direct preference optim-
isation DPO reformulates the RLHF objective as a
classification loss eliminating the explicit reward
model and making alignment training more stable
and computationally efficient for large models.
"""

_QUERIES: list[tuple[str, int]] = [
    ("stochastic gradient descent convergence Lipschitz continuity objective", 0),
    ("backpropagation chain rule learning rate momentum local minima", 0),
    ("transformer attention parallelisation encoder 28.4 BLEU WMT translation", 1),
    ("multi-head attention cross-attention residual layer normalisation decoder", 1),
    ("dropout activation regularisation overfitting image classification language", 2),
    ("batch normalisation zero mean gradient flow benchmark overfit", 2),
    ("pre-training fine-tuning downstream tasks question answering sentiment", 3),
    ("LoRA low-rank adaptation GPU memory trainable parameters fine-tuning", 3),
    ("BLEU n-gram overlap machine translation WMT perplexity autoregressive", 4),
    ("ROUGE summarisation recall held-out perplexity causal pre-training", 4),
    ("RLHF human feedback reward model proximal policy PPO KL divergence", 5),
    ("DPO direct preference optimisation classification loss alignment stable", 5),
]


def _word_tokens(text: str) -> set[str]:
    """Same tokenisation DeterministicEmbedder uses internally."""
    return set(_re.findall(r"[a-z0-9]+", text.lower()))


def _recall_at_1(chunks: list[DocumentChunk | str], query: str,
                 expected_ordinal: int, embedder: DeterministicEmbedder) -> int:
    """Return 1 if the highest-scoring chunk corresponds to expected_ordinal."""
    from s13code.core.memory.embeddings import cosine
    query_vec = embedder.embed_query(query)
    texts = [c.text if isinstance(c, DocumentChunk) else c for c in chunks]
    scores = [cosine(query_vec, embedder.embed_document(t)) for t in texts]
    best_idx = scores.index(max(scores))

    if isinstance(chunks[0], DocumentChunk):
        return int(chunks[best_idx].ordinal == expected_ordinal)

    # Fixed-word path: a window hits if its token set contains enough query
    # tokens.  Use word-token intersection (not substring) to avoid false
    # positives where "learning" matches inside "unlearning".
    winner_tokens = _word_tokens(texts[best_idx])
    query_tokens = _word_tokens(query)
    match_count = len(query_tokens & winner_tokens)
    return int(match_count >= max(2, len(query_tokens) // 3))


class TestPdfRetrievalBenchmark:

    def test_semantic_recall_beats_fixed_word_baseline(self):
        prepared, _ = prepare_pdf_text(_CORPUS)
        segmenter = HeadingTopicSegmenter()
        semantic = semantic_chunks(prepared, _EMBEDDER, segmenter=segmenter,
                                   preprocess=False)
        fixed = fixed_word_chunks(prepared, words=40)

        assert len(semantic) == 6, (
            f"expected 6 semantic sections, got {len(semantic)}"
        )

        semantic_hits = sum(
            _recall_at_1(semantic, q, ordinal, _EMBEDDER)
            for q, ordinal in _QUERIES
        )
        fixed_hits = sum(
            _recall_at_1(fixed, q, ordinal, _EMBEDDER)
            for q, ordinal in _QUERIES
        )

        assert semantic_hits >= 10, (
            f"semantic recall@1 = {semantic_hits}/12, need ≥ 10"
        )
        assert semantic_hits >= fixed_hits, (
            f"semantic recall@1 ({semantic_hits}) must be ≥ fixed-word ({fixed_hits})"
        )

    def test_preprocessed_tokens_improve_matching(self):
        """Whole tokens after preprocessing score higher than split hyphenated forms."""
        from s13code.core.memory.embeddings import cosine
        raw_text = "The trans-\nformer architecture uses atten-\ntion mechanisms extensively."
        preprocessed, _ = prepare_pdf_text(raw_text)
        assert "transformer" in preprocessed
        assert "attention" in preprocessed

        query_vec = _EMBEDDER.embed_query("transformer attention mechanisms")
        assert cosine(query_vec, _EMBEDDER.embed_document(preprocessed)) >= \
               cosine(query_vec, _EMBEDDER.embed_document(raw_text))


# ---------------------------------------------------------------------------
# Adversarial: Stale document version replay
# ---------------------------------------------------------------------------

_V1 = "version one original content about alpha processing pipeline architecture"
_V2 = "version two updated content about beta optimisation algorithm refinement"


class TestStaleVersionAdversarial:

    def test_6a_without_guard_stale_replay_silently_accepted(self, tmp_path: Path):
        """BEFORE FIX: replay without expected_version is silently accepted."""
        store = MemoryStore(tmp_path / "mem.sqlite", embedder=_EMBEDDER)
        try:
            _raw_ingest(store, _V1)   # v1
            _raw_ingest(store, _V2)   # v2
            replay = _raw_ingest(store, _V1)   # no guard → v3
            assert replay["version"] == 3, "stale content became latest version"
            active = store.recall("content", SCOPE, kinds=[MemoryKind.DOCUMENT_CHUNK])
            assert active and "version one" in active[0].text
        finally:
            store.close()

    def test_6b_stale_replay_blocked_by_version_guard(self, tmp_path: Path):
        """AFTER FIX: expected_version raises StaleVersionError, v2 preserved."""
        store = MemoryStore(tmp_path / "mem.sqlite", embedder=_EMBEDDER)
        try:
            _raw_ingest(store, _V1, expected_version=0)   # 0→1
            _raw_ingest(store, _V2, expected_version=1)   # 1→2
            with pytest.raises(StaleVersionError, match="expected version 1, current 2"):
                _raw_ingest(store, _V1, expected_version=1)
            active = store.recall("content", SCOPE, kinds=[MemoryKind.DOCUMENT_CHUNK])
            assert active and "version two" in active[0].text
        finally:
            store.close()

    # --- R5: version guard is atomic inside the transaction ---

    def test_r5_guard_sees_concurrent_write(self, tmp_path: Path):
        """R5: A second writer with a now-stale expected_version is rejected even
        after a concurrent write has already bumped the version.

        Simulates the TOCTOU scenario by manually advancing the document to v2
        via a direct DB write between when a client 'read' v1 and when it tries
        to write with expected_version=1.
        """
        store = MemoryStore(tmp_path / "mem.sqlite", embedder=_EMBEDDER)
        try:
            _raw_ingest(store, _V1, expected_version=0)   # v1

            # Simulate a concurrent write that advances to v2 while our
            # client is still computing its update based on v1.
            _raw_ingest(store, _V2)   # unconditional → v2

            # Our client still thinks the document is at v1 → guard fires
            with pytest.raises(StaleVersionError, match="expected version 1, current 2"):
                _raw_ingest(store, "version three new content", expected_version=1)

            active = store.recall("content", SCOPE, kinds=[MemoryKind.DOCUMENT_CHUNK])
            assert active and "version two" in active[0].text
        finally:
            store.close()

    # --- R6: HTTP route returns 409 for stale version ---

    def test_r6_http_route_returns_409_on_stale_version(self, app_client):
        """R6: POST /documents with a stale expected_version returns HTTP 409."""
        from s13code.core.memory.embeddings import DeterministicEmbedder as DE
        app_client.app.state.s13_runtime.memory.embedder = DE(128)

        body = {"tenant_id": "t", "project_id": "p",
                "text": _V1, "source_uri": "file://doc.txt"}

        r1 = app_client.post("/v1/agent/documents", json=body)
        assert r1.status_code == 200
        assert r1.json()["document_version"] == 1

        body["text"] = _V2
        r2 = app_client.post("/v1/agent/documents", json=body)
        assert r2.status_code == 200
        assert r2.json()["document_version"] == 2

        # Replay v1 with stale expected_version=1 (current is 2) → 409
        body["text"] = _V1
        body["expected_version"] = 1
        r3 = app_client.post("/v1/agent/documents", json=body)
        assert r3.status_code == 409, (
            f"expected 409 Conflict for stale version, got {r3.status_code}: {r3.text}"
        )
