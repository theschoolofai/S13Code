# S13Code

`S13Code` is the standalone Session 13 agent runtime. It implements a live task graph, scoped and provenance-bearing memory, Rohan's semantic chunking V2, and Agent2Agent interoperability. It asks `glc_v3` for model completions over HTTP and never owns provider credentials.

## What runs where

| Service | Default address | Responsibility |
|---|---|---|
| `glc_v3` | `http://127.0.0.1:8111` | Models, keys, routing and channels |
| `S13Code` HTTP | `http://127.0.0.1:8113` | Graph, memory, documents and JSON-RPC A2A |
| `S13Code` gRPC | `127.0.0.1:8114` | Official A2A gRPC service |
| Ollama | `http://127.0.0.1:11434` | Phi-4 segmentation and Nomic embeddings |

## Requirements

- Python 3.11 or newer
- [`uv`](https://docs.astral.sh/uv/)
- A running `glc_v3`
- A running Ollama with `phi4` and `nomic-embed-text`

```bash
ollama pull phi4
ollama pull nomic-embed-text
ollama serve
```

## Install and run

Unzip `glc_v3`, `S13Code`, and `S13Proof` beside one another. Start `glc_v3` first. Then, from this directory:

```bash
uv sync

export GLC_BASE_URL=http://127.0.0.1:8111
export S13_GATEWAY_PROVIDER=gemini
export S13_SANDBOX_ROOT="$PWD/sandbox"
export S13_CHUNK_MODEL=phi4:latest
export S13_LIVE_SEMANTIC_CHUNKING=1

uv run s13code serve
```

State is written under `~/.s13code` by default. Set `S13_DATA_DIR` to use another directory.

Check both services:

```bash
curl http://127.0.0.1:8111/healthz
curl http://127.0.0.1:8113/healthz
curl http://127.0.0.1:8113/readyz
curl http://127.0.0.1:8113/.well-known/agent-card.json
```

## Run a prompt

```bash
curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "course",
    "project_id": "s13",
    "user_id": "student-01",
    "agent_id": "assistant",
    "prompt": "Say hello."
  }'
```

The response contains the final answer, graph nodes and edges, ordered graph events, and provider/agent assignments. Inspect a persisted run with:

```bash
curl http://127.0.0.1:8113/v1/agent/runs/<run-id>
```

## Index the sample corpus

The five files under `sandbox/papers/` are fixed `.txt` fixtures for semantic chunking and retrieval proofs.

```bash
curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "course",
    "project_id": "papers",
    "user_id": "student-01",
    "prompt": "Index every .txt file under papers/. Confirm how many chunks were indexed in total."
  }'
```

Document ingestion is versioned and atomic: source preparation, semantic boundaries, exact spans, Nomic embeddings, and visibility succeed together or roll back together.

## Architecture

- `s13code/core/live_graph/`: durable graph state, patches, event replay and bounded parallel execution
- `s13code/core/memory/`: scope checks, provenance, contradiction history, semantic chunking and FAISS retrieval
- `s13code/core/a2a_adapter/`: Agent Cards, JSON-RPC, SSE/push, official gRPC and trust checks
- `s13code/gateway.py`: the only `S13Code → glc_v3` seam
- `s13code/runtime.py`: joins graph, memory, tools and model calls into an inspectable run
- `tests/`: executable invariants and regression cases

## Test before opening a pull request

```bash
uv run ruff check .
uv run pytest -q

cd ../S13Proof
uv sync
uv run pytest -q
```

## Student contribution

Fork the official [`theschoolofai/S13Code`](https://github.com/theschoolofai/S13Code) repository linked from Axiom, create a branch, implement one meaningful extension, and open one pull request against that repository. Do not open the Session 13 pull request against [`theschoolofai/glc_v3`](https://github.com/theschoolofai/glc_v3).

Add one subsection to this README in the same pull request. It must contain:

1. the user-visible capability,
2. the exact prompt or API request,
3. the graph and ordered event trace,
4. the actual final result,
5. evidence and provider/agent assignments,
6. the adversarial failure and its fix,
7. commands that reproduce the result from a fresh checkout.

Do not commit `.env`, credentials, personal memory, generated databases, unrestricted local paths, benchmark output containing private data, or provider responses containing secrets. Use synthetic identities in every proof.

## Contribution: LaTeX (`.tex`) and Jupyter (`.ipynb`) extraction for Rohan V2

### 1. User-visible capability

Before this change, `prepare_markdown` in `s13code/core/memory/chunking.py` recognised exactly one document wrapper — the arXiv **abstract page** — and every other input passed through byte-for-byte. That meant two real research-corpus document types silently poisoned the embedder:

- **arXiv LaTeX source** (`.tex`) — the actual distribution format of every paper. A raw `.tex` file drops `\documentclass`, `\usepackage`, `\label`, display math, the `thebibliography` environment, figure/table captions and hundreds of `%` comments into the token stream. Rohan V2 spends its 512-word budget on markup that is not the argument.
- **Jupyter notebooks** (`.ipynb`) — a JSON envelope where a single plot cell can carry a multi-megabyte base64 PNG. A notebook with three prose paragraphs and one figure balloons into a document the embedder cannot search meaningfully.

This PR adds `s13code/core/memory/extraction.py` — content-only detection (`sniff_document_type`) plus two preparers (`prepare_latex`, `prepare_ipynb`) — and adds a three-line dispatch to `prepare_markdown`. **`semantic_chunks()` is untouched;** the Rohan V2 suffix-rollover invariant is byte-identical for every non-LaTeX / non-Jupyter input, verified by `test_prepare_markdown_leaves_prose_markdown_byte_identical` and `test_semantic_chunks_boundary_logic_unchanged_for_prose`.

### 2. Exact prompt / API request

Ingest through the runtime's normal `POST /v1/agent/runs`. `list_directory` discovers concrete files, then `index_file` runs the extractor+chunker+embedder per file in parallel — no separate API surface was added.

```bash
# Index every .tex file (the four fixtures under sandbox/papers_tex/):
curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id":"proof","project_id":"floor-tex","user_id":"student-01","agent_id":"assistant",
    "prompt":"Index every .tex file under papers_tex/. Confirm how many chunks were indexed in total."
  }'

# Ask a question that must retrieve from the indexed corpus:
curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id":"proof","project_id":"floor-tex","user_id":"student-01","agent_id":"assistant",
    "prompt":"From the indexed papers, explain scaled dot-product attention and why it is scaled by sqrt(d_k). Cite the source."
  }'
```

The Jupyter path is identical with `.ipynb` and `papers_ipynb/` substituted.

### 3. Graph and ordered event trace (LaTeX ingest, `run-b1b88998bcdc`)

```
run_started
└── graph_patched: add [list_directory]                     (frontier: index_directory)
    └── task_started: list_directory
        └── task_succeeded: list_directory   (paths = 4 .tex files)
            └── graph_patched: add [index_1, index_2, index_3, index_4]
                                connect list_directory → each
                ├── task_started: index_1  (adversarial_section_in_verbatim.tex)
                ├── task_started: index_2  (attention.tex)
                ├── task_started: index_3  (dpo.tex)
                └── task_started: index_4  (lora.tex)   ← all four run in parallel
                    └── task_succeeded × 4               ← FIRST_COMPLETED, not a wave barrier
                        └── graph_patched × 4
                └── graph_patched: add [answer]
                    └── task_started: answer
                        └── task_succeeded: answer
                            └── graph_patched: finish=True
```

Query round-trip (`run-963409d01622`) is the smaller shape: `run_started → recall → graph_patched → answer (with retrieved evidence) → finish`.

### 4. Actual final result

**Ingest step** — `preprocessing` field on every `index_file` node confirms the shipped extractor was invoked, and `provenance.excluded_words` reports exactly how many source words the extractor stripped as LaTeX markup / notebook noise:

| Node | Source | Preprocessing | Chunks | Excluded words |
|---|---|---|---:|---:|
| `index_1` | `sandbox/papers_tex/adversarial_section_in_verbatim.tex` | `latex_source` | 2 | 145 |
| `index_2` | `sandbox/papers_tex/attention.tex` | `latex_source` | 2 | 90 |
| `index_3` | `sandbox/papers_tex/dpo.tex` | `latex_source` | 2 | 19 |
| `index_4` | `sandbox/papers_tex/lora.tex` | `latex_source` | 2 | 17 |
| `index_1` | `sandbox/papers_ipynb/attention_walkthrough.ipynb` | `jupyter_notebook` | 3 | 122 |
| `index_2` | `sandbox/papers_ipynb/dpo_walkthrough.ipynb` | `jupyter_notebook` | 2 | 78 |
| `index_3` | `sandbox/papers_ipynb/lora_walkthrough.ipynb` | `jupyter_notebook` | 3 | 88 |

**LaTeX query** (`run-963409d01622`) — top-1 recall hit is a chunk from `attention.tex`:

> "Attention computes a weighted sum of values, where the weight for each value comes from a compatibility function of the query with the corresponding key. We use scaled dot-product attention…"

The answer worker on `gemini_2 / gemini-3.5-flash` returns:

> Based on the provided document, **scaled dot-product attention** is an attention mechanism that computes a weighted sum of values, where the weight assigned to each value is determined by a compatibility function of the query with its corresponding key (`file:///…/papers_tex/attention.tex`). ### Why it is scaled by $\sqrt{d_k}$…

**Jupyter query** (`run-4f2a7a1afef6`) — top-1 recall hit is the "## Multi-Head Attention" chunk from `attention_walkthrough.ipynb`. Answer worker cites that same source URI.

### 5. Evidence and provider / agent assignments

All runs above are journalled under `S13_DATA_DIR/graph.sqlite`; the captured JSON traces are under `proofs/` in this PR (`A_live_expansion.json`, `B1_remember.json`, `B2_recall.json`, `C1_tex_index.json`, `C2_tex_query.json`, `C3_ipynb_index.json`, `C4_ipynb_query.json`, and the `D_*.json` A2A round-trip). Provider assignments summarised from `trace.agents` on each run:

| Run | Nodes | Agent → Provider / Model |
|---|---|---|
| A (live expansion) | `search, fetch_1..3, distill, answer` | `distill` and `answer` → `gemini_1` / `gemini-3.5-flash`; tool nodes provider-less. |
| B1 (remember)      | `remember, recall, answer` | `answer` → `gemini_1` / `gemini-3.5-flash`. |
| B2 (recall)        | `recall, answer` | `answer` → `gemini_1` / `gemini-3.5-flash`, cites the FACT written by B1. |
| C1 (`.tex` ingest) | `list_directory, index_1..4, answer` | `answer` → `gemini_1` / `gemini-3.5-flash`; every `index_i` reports `preprocessing=latex_source`. |
| C2 (`.tex` query)  | `recall, answer` | `answer` → `gemini_1` / `gemini-3.5-flash`, cites `attention.tex`. |
| C3 (`.ipynb` ingest) | `list_directory, index_1..3, answer` | `answer` → `gemini_1` / `gemini-3.5-flash`; every `index_i` reports `preprocessing=jupyter_notebook`. |
| C4 (`.ipynb` query)  | `recall, answer` | `answer` → `gemini_2` / `gemini-3.5-flash` (gateway failed over from `gemini_1` when its daily key cap was hit), cites `attention_walkthrough.ipynb`. |
| D (A2A wait/resume) | JSON-RPC task `aaaa2de7-3195-4ada-9d56-a1dc803d8f9b` | Submitted → `working` → polled `working` → completed after 5 s with an artifact. |

**Retrieval benchmark** (`s13code/core/memory/retrieval_benchmark_extraction.py`, real `nomic-embed-text` embeddings, 12 chunk-level labelled queries per format):

```
=== LaTeX (.tex) — 12 labelled queries (embedder: OllamaNomicEmbedder) ===
strategy                                     chunks  mean_words  recall@1  recall@3     MRR
--------------------------------------------------------------------------------------------
rohan_v2 + extraction                            19        55.3      0.50      0.92   0.705
fixed_40_words + extraction                      27        38.9      0.42      0.58   0.557
fixed_55_words + extraction (size-matched)       21        50.0      0.42      0.67   0.593
fixed_40_words + RAW SOURCE (no extraction)      31        38.0      0.50      0.75   0.630

=== Jupyter (.ipynb) — 12 labelled queries (embedder: OllamaNomicEmbedder) ===
strategy                                     chunks  mean_words  recall@1  recall@3     MRR
--------------------------------------------------------------------------------------------
rohan_v2 + extraction                            12        49.7      0.83      1.00   0.917
fixed_40_words + extraction                      16        37.2      0.58      0.92   0.739
fixed_50_words + extraction (size-matched)       13        45.8      0.58      0.83   0.729
fixed_40_words + RAW SOURCE (no extraction)      23        38.4      0.75      0.92   0.806
```

The shipped path (rohan_v2 + extraction) beats every fixed-word baseline — including the raw-source control that shows what a naive ingest without the extractor would score — on **recall@3 and MRR for both formats**. Scoring is chunk-level: a query counts only when the winning chunk actually contains the labelled substring, so a strategy that dilutes the answering sentence with wrapper markup loses even if it retrieves the right document.

**Semantic-track proof items** are covered as unit tests in `tests/test_latex_and_jupyter_extraction.py`:

- **Exact source coverage** — every prepared character between the first and last chunk is claimed by some chunk (`test_latex_ingest_gives_exact_source_coverage`, `test_jupyter_ingest_gives_exact_source_coverage`).
- **No overlap** — chunk spans are strictly non-overlapping (`test_latex_and_jupyter_chunk_spans_do_not_overlap`).
- **Idempotent re-indexing** — second ingest of the identical source returns `idempotent: True` and reuses the same `record_ids` (`test_reindex_is_idempotent_for_latex_and_jupyter`).
- **Rollback on injected failure** — a raised exception mid-ingest leaves the store byte-identical: no new document rows, no new chunk records, the prior version stays active (`test_ingest_rolls_back_on_injected_failure_for_latex_and_jupyter`).

### 6. Adversarial failure and fix

The natural attack on a LaTeX preparer is a **fake `\section{}` command inside a `verbatim` environment**. A first-cut extractor that only rewrites `\section{...}` → Markdown heading (without first stripping verbatim) treats the fake heading as a real topic boundary and lets Rohan V2 split the document there. `sandbox/papers_tex/adversarial_section_in_verbatim.tex` is the fixture.

**Before-fix strategy is written inline in the test file so it cannot rot** — a plausible reviewer-shipped preparer that strips comments and rewrites section commands, nothing else:

```python
def _naive_prepare_latex(source: str) -> str:
    body = re.sub(r"(?<!\\)%[^\n]*", "", source)
    body = re.sub(r"\\section\*?\s*\{([^}]*)\}", r"# \1", body)
    return body
```

The two paired tests in `tests/test_adversarial_latex_and_jupyter.py` prove the transition in the same commit:

- `test_naive_latex_extractor_is_fooled_by_section_inside_verbatim` — same fixture, naive strategy: **three Markdown headings emerge**, including `# Fake Boundary The Extractor Must Not Rewrite`.
- `test_shipped_latex_extractor_defeats_section_inside_verbatim` — same fixture, `prepare_latex`: **exactly two Markdown headings emerge**, and neither the fake title nor its body appears anywhere in the prepared output. The fix is structural: verbatim environments are stripped as a whole *before* the section-command rewrite pass runs.

The Jupyter analogue is a **base64 image blob in cell outputs**. The paired tests (`test_naive_jupyter_extractor_lets_base64_image_reach_the_embedder` / `test_shipped_jupyter_extractor_drops_base64_image`) synthesise a notebook whose sole output is a ~120 KB base64 blob; the naive extractor concatenates it with the real prose (output > 100 KB, indistinguishable to the chunker), the shipped extractor never touches `cell.outputs` at all (output < 500 bytes).

### 7. Reproduce from a fresh checkout

```bash
# 0. Ollama with the two models used by S13Code
ollama pull phi4
ollama pull nomic-embed-text
ollama serve &

# 1. glc_v3 (owns keys; needs Gemini keys in glc_v3/.env)
cd ../glc_v3
uv sync
uv run glc serve &

# 2. S13Code
cd ../S13Code
uv sync
export GLC_BASE_URL=http://127.0.0.1:8111
export S13_GATEWAY_PROVIDER=gemini
export S13_SANDBOX_ROOT="$PWD/sandbox"
export S13_CHUNK_MODEL=phi4:latest
export S13_LIVE_SEMANTIC_CHUNKING=1
uv run s13code serve &

# 3. Unit tests + adversarial tests (offline, no Gemini needed)
uv run ruff check .
uv run pytest -q                                              # 71 tests
uv run pytest tests/test_latex_and_jupyter_extraction.py -v   # 21 extraction proofs
uv run pytest tests/test_adversarial_latex_and_jupyter.py -v  # 6 adversarial proofs

# 4. Labeled retrieval benchmark
S13_EMBEDDER=ollama uv run python -m \
    s13code.core.memory.retrieval_benchmark_extraction
# → the table shown under §5. Runs offline with DeterministicEmbedder if
#   S13_EMBEDDER is unset (weaker signal but no network cost).

# 5. End-to-end ingest + query (needs glc_v3 + Ollama up):
curl -s http://127.0.0.1:8113/v1/agent/runs -H 'Content-Type: application/json' -d '{
  "tenant_id":"proof","project_id":"floor-tex","user_id":"student-01","agent_id":"assistant",
  "prompt":"Index every .tex file under papers_tex/. Confirm how many chunks were indexed in total."
}'
curl -s http://127.0.0.1:8113/v1/agent/runs -H 'Content-Type: application/json' -d '{
  "tenant_id":"proof","project_id":"floor-tex","user_id":"student-01","agent_id":"assistant",
  "prompt":"From the indexed papers, explain scaled dot-product attention and why it is scaled by sqrt(d_k). Cite the source."
}'
```

### Honest limitation (Part 1 observation)

Case C run against the shipped `sandbox/papers/*.txt` fixtures returned `insufficient evidence to define scaled dot-product attention` — because those `.txt` fixtures are saved arXiv **abstract pages**, not full papers, so the equation the query asks for is not in the retrievable text at all. Retrieval was working; the corpus simply does not contain the answer. This is the sort of trace-reading that the assignment asks for: an honest recall system reports absence rather than fabricating from parametric knowledge, and Rohan V2 + extraction on a proper full-source corpus (the `.tex` fixtures added in this PR) does return the equation-body chunk on the same query.

## License

MIT. See `LICENSE`.
