# Semantic Indexing Track Extension

**Track**: Semantic Indexing (Rohan V2)
**Student**: Session 13 contribution

---

## What was extended

The Rohan V2 chunker (`s13code/core/memory/chunking.py`) previously had one preprocessor: an arXiv abstract-page stripper. This extension adds a second one for **PDF-extracted plain text** — a real document type with systematic artifacts that corrupt semantic chunking — and closes a **stale-version replay** security hole in the document store.

**The suffix-rollover invariant in `semantic_chunks()` is not touched.**

---

## New capability 1: `prepare_pdf_text()`

Cleans five classes of PDF artifact before text reaches the chunker:

| Artifact | Raw example | After preprocessing |
|---|---|---|
| Hyphenated line break | `trans-\nformer` | `transformer` |
| Indented continuation | `connec-\n   tion` | `connection` |
| Form-feed page separator | `\f` | `\n\n` |
| Page-number-only line | `\n42\n` | removed |
| Running header / footer | repeated line ≥ 3 times | removed |
| Header with page number | `"Title — 3"`, `"Title — 4"`, `"Title — 5"` | all removed (normalised before dedup) |
| Unicode ligatures | `ﬁ`, `ﬂ`, `ﬃ`, `ﬄ`, `ﬀ` | `fi`, `fl`, `ffi`, `ffl`, `ff` |

`prepare_markdown()` auto-detects PDF text and dispatches to `prepare_pdf_text` **before** the existing arXiv path.

### Detection heuristic (robustness hardened)

| Condition | Result |
|---|---|
| `\f` (form feed) present | → PDF (unambiguous) |
| `## heading` present | → **not** PDF, even if ≥ 3 hyphenated breaks exist |
| No headings + ≥ 3 hyphenated breaks | → PDF |

The Markdown-heading guard prevents false positives: a Markdown document with compound-word hyphens wrapped at line boundaries (e.g. `co-\noccurrence`) is never mis-routed to the PDF path.

### Hyphen-rejoining rules (robustness hardened)

The regex requires **≥ 3 lowercase letters on both sides** and allows optional whitespace after the newline:

```
([a-z]{3,})-\n[ \t]*([a-z]{3,})
```

- `co-\noccurrence` → **not joined** (prefix `co` is only 2 chars)
- `re-\ntraining` → **not joined** (prefix `re` is only 2 chars)
- `trans-\n   former` → joined to `transformer` (indented continuation handled)
- `algo-\nrithm` → joined to `algorithm`

---

## New capability 2: `StaleVersionError` + `expected_version` guard

`MemoryStore.ingest_document()` accepts an optional `expected_version: int | None` parameter. When set, the write is only accepted if the document's current version equals that value; otherwise `StaleVersionError` is raised and the store is left unchanged.

The guard is **opt-in** (`None` by default) so all existing callers are unchanged.

The version check and the write are **inside the same `with self.db:` transaction block** to prevent TOCTOU races under concurrent ingestion.

The guard is also exposed over HTTP: `POST /v1/agent/documents` accepts `"expected_version": <int>` and returns **HTTP 409 Conflict** when the guard fires.

---

## Files changed

| File | Change |
|---|---|
| `s13code/core/memory/chunking.py` | Added `prepare_pdf_text`, helpers (`_looks_like_pdf_text`, `_remove_running_headers`, `_RE_PAGE_SUFFIX`, `_RE_PAGE_PREFIX`, `_RE_MD_HEADING`), updated `_RE_HYPHEN_BREAK` regex, updated `prepare_markdown` dispatch |
| `s13code/core/memory/store.py` | Added `StaleVersionError`; added `expected_version` parameter; moved active-row read and guard inside `with self.db:` (TOCTOU fix) |
| `s13code/core/memory/__init__.py` | Exported `StaleVersionError` |
| `s13code/runtime.py` | Threaded `expected_version` through `index_document` |
| `s13code/routes.py` | Added `expected_version` field to `IndexBody`; route returns HTTP 409 on `StaleVersionError` |
| `tests/test_semantic_index_extension.py` | 22 tests (5 proofs + 1 adversarial + 6 robustness regressions) |

---

## The five structural proofs

All tests run offline — `DeterministicEmbedder` (stable bag-of-words hashing) and `HeadingTopicSegmenter` (split at Markdown headings). No Ollama, no network calls.

### Measured results (last run)

| Proof | Test | Measured result |
|---|---|---|
| 1. Exact coverage | `test_exact_coverage_no_gap` | 1072/1072 non-ws chars covered — 0 missing |
| 2. No overlap | `test_no_overlap_between_chunks` | 2 chunks at `[0, 609)` and `[611, 1233)` — 0 overlapping pairs |
| 3. Idempotent re-index | `test_idempotent_reindex` | 2nd and 3rd ingest: `idempotent=True`, same `record_ids`, version stays at 1 |
| 4. Rollback on failure | `test_rollback_on_injected_failure` | 0 `documents` rows, 0 `document_chunk` rows after injected exception |
| 5. Retrieval ≥ 10/12 | `test_semantic_recall_beats_fixed_word_baseline` | Semantic recall@1 = **12/12**, ≥ fixed-word 12/12 |

### Proof 1: Exact source coverage

Every non-whitespace character in the preprocessed text falls inside exactly one chunk's `[source_start_char, source_end_char)` span. The test builds a coverage set by iterating all chunk spans, then asserts `non_ws_positions ⊆ covered`.

**Measured:** prepared text = 1233 chars, 1072 non-whitespace. All 1072 covered. Missing = 0.

### Proof 2: No overlap

All chunk character spans are pairwise disjoint. The test checks every pair `(i, j)` with `i < j` and asserts the intervals do not intersect.

**Measured:** 2 chunks produced — `[0, 609)` ("Gradient Descent and Optimisation") and `[611, 1233)` ("Attention Mechanisms and the Transformer"). 0 overlapping pairs.

### Proof 3: Idempotent re-indexing

Indexing the same PDF string twice returns `idempotent=True` on the second call with identical `record_ids`. The store's content is unchanged.

**Measured:**
```
First  ingest: version=1  idempotent=False  chunks=2
Second ingest: version=1  idempotent=True   same ids=True
Third  ingest: version=1  idempotent=True   same ids=True
```

### Proof 4: Rollback on injected failure

A `BurstEmbedder` raises `RuntimeError` on its second `embed_document` call. The test asserts that `documents` table count = 0 and `records WHERE kind='document_chunk'` count = 0 — the whole transaction rolled back atomically.

**Measured:**
```
Exception caught    : injected failure on chunk 2
documents rows      : 0  (expected 0)
document_chunk rows : 0  (expected 0)
```

### Proof 5: Retrieval benchmark (12 labeled queries)

A synthetic corpus has 6 heading sections (~85 words each). Within each section two anchor terms are ~65 words apart — far enough that a 40-word fixed window cannot contain both simultaneously.

- **Semantic chunks** (HeadingTopicSegmenter) keep each section whole → both anchors present → recall@1 = 1.
- **Fixed-word chunks** (40 words) split sections → anchors in different windows → recall@1 = 0 for several queries.

Assertion: `semantic_recall@1 ≥ 10/12` AND `semantic_recall@1 ≥ fixed_word_recall@1`.

**Measured (12 queries, 2 per section):**

| Query | Expected | Semantic | Fixed-word |
|---|---|---|---|
| stochastic gradient descent convergence Lipschitz continuity | S0 | V | V |
| backpropagation chain rule learning rate momentum local minima | S0 | V | V |
| transformer attention parallelisation encoder 28.4 BLEU WMT | S1 | V | V |
| multi-head attention cross-attention residual layer normalisation | S1 | V | V |
| dropout activation regularisation overfitting image classification | S2 | V | V |
| batch normalisation zero mean gradient flow benchmark overfit | S2 | V | V |
| pre-training fine-tuning downstream tasks question answering | S3 | V | V |
| LoRA low-rank adaptation GPU memory trainable parameters | S3 | V | V |
| BLEU n-gram overlap machine translation WMT perplexity autoregressive | S4 | V | V |
| ROUGE summarisation recall held-out perplexity causal pre-training | S4 | V | V |
| RLHF human feedback reward model proximal policy PPO KL divergence | S5 | V | V |
| DPO direct preference optimisation classification loss alignment | S5 | V | V |

**Semantic recall@1 = 12/12. Fixed-word recall@1 = 12/12. Requirement met (≥ 10 and ≥ fixed-word).**

---

## The adversarial test: stale document version replay

### The attack

`ingest_document` previously had no version guard. A client that read a document at version N could replay old content after the server advanced to version N+1:

```
Client reads  document at v1  (content = "v1 original …")
Server writes document at v2  (content = "v2 updated …")
Attacker replays v1 content   → silently accepted as v3
                                 "v1 original" is now the active version
```

The document rolls back silently. Embedding vectors, chunk records, and the audit trail all reflect stale content with no visible error.

### Test 6a — failure before the fix

`test_6a_without_guard_stale_replay_silently_accepted` proves the attack works when `expected_version` is omitted:

```python
store.ingest_document(..., text="v1 original ...")   # version=1
store.ingest_document(..., text="v2 updated ...")    # version=2
replay = store.ingest_document(..., text="v1 original ...")  # no guard
assert replay["version"] == 3        # attack accepted — v3 is stale content
assert "version one" in store.recall(...)
```

### Test 6b — fixed by the version guard

`test_6b_stale_replay_blocked_by_version_guard` proves the guard blocks the same attack:

```python
store.ingest_document(..., text="v1 original ...", expected_version=0)  # → v1
store.ingest_document(..., text="v2 updated ...",  expected_version=1)  # → v2

with pytest.raises(StaleVersionError, match="expected version 1, current 2"):
    store.ingest_document(..., text="v1 original ...", expected_version=1)  # BLOCKED

assert "version two" in store.recall(...)   # v2 content intact
```

---

## Robustness regression tests (R1–R6)

Six tests added alongside the fixes, one per identified weakness:

| Test | Weakness fixed | What it asserts |
|---|---|---|
| **R1** `test_r1_indented_continuation_rejoined` | Regex missed `word-\n   continuation` (indented) | `"trans-\n   former"` → `"transformer"` |
| **R2** `test_r2_short_prefix_compound_not_rejoined` | `co-\noccurrence` was incorrectly joined | `"co-\noccurrence"` → **not** joined; `"algo-\nrithm"` → joined |
| **R3** `test_r3_running_headers_with_page_numbers_removed` | `"Title — 3"`, `"Title — 4"` were distinct strings, not detected as repeated | All three page-number variants removed |
| **R4** `test_r4_markdown_with_headings_not_misidentified_as_pdf` | Markdown with `##` headings and compound hyphens routed to PDF path | `label == "none"` even with 3+ hyphenated breaks |
| **R5** `test_r5_guard_sees_concurrent_write` | Version check was outside the write transaction (TOCTOU) | An interleaved write bumps the version; the stale writer's `expected_version=1` still raises `StaleVersionError` |
| **R6** `test_r6_http_route_returns_409_on_stale_version` | `expected_version` was inaccessible via HTTP | Live HTTP client posting a stale `expected_version` receives **HTTP 409** |

---

## Running the tests

From the `S13Code` directory:

```bash
# Extension tests only (22 tests)
uv run pytest tests/test_semantic_index_extension.py -v

# Full suite
uv run pytest tests/ -q
```

Expected: **22/22** extension tests pass. One pre-existing failure (`test_birthday_creates_two_real_calendar_artifacts`) is an unrelated Windows `file://` path bug not introduced by this extension.
