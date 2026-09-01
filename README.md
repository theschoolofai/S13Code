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

Fork the official `S13Code` repository linked from Axiom, create a branch, implement one meaningful extension, and open one pull request against that repository. Do not open the Session 13 pull request against `glc_v3`.

Add one subsection to this README in the same pull request. It must contain:

1. the user-visible capability,
2. the exact prompt or API request,
3. the graph and ordered event trace,
4. the actual final result,
5. evidence and provider/agent assignments,
6. the adversarial failure and its fix,
7. commands that reproduce the result from a fresh checkout.

Do not commit `.env`, credentials, personal memory, generated databases, unrestricted local paths, benchmark output containing private data, or provider responses containing secrets. Use synthetic identities in every proof.

### Scope-Safe Diverse Retrieval (Memory track)

Cross-document questions used to return several chunks from the same aliased source before complementary papers appeared. The memory store now applies **scope-first maximal marginal relevance (MMR)** after authorization: tenant/project/user/agent/run filtering happens first, then an opt-in `diversify=true` pass penalizes near-duplicate embeddings and repeated source identities. Corpus recall in the live graph enables this automatically; direct memory search exposes it explicitly.

#### 1. User-visible capability

A caller can request diversified recall so near-identical document aliases no longer crowd out complementary sources. Authorization still precedes diversification — a foreign tenant’s records never enter the candidate pool.

#### 2. Exact API request

```bash
curl -s http://127.0.0.1:8113/v1/agent/memory/search \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "course",
    "project_id": "mmr-proof",
    "user_id": "student-01",
    "query": "credit assignment chain of thought reasoning",
    "limit": 3,
    "kinds": ["document_chunk"],
    "diversify": true
  }'
```

Corpus agent run (diversification enabled inside `memory_recall`):

```bash
curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "course",
    "project_id": "papers",
    "user_id": "student-01",
    "prompt": "Across the papers I have indexed, what do they say about chain-of-thought reasoning?"
  }'
```

#### 3. Graph and ordered event trace

Corpus query run (`run-*`):

```
run_started
graph_patched: add [recall]
task_started: recall
task_succeeded: recall
graph_patched: add [answer]
task_started: answer
task_succeeded: answer
graph_patched: finish
```

Live expansion floor (asyncio prompt, `run-f906d4c798ca`):

```
run_started → graph_patched add [search] → task_started search → task_succeeded search
→ graph_patched add [fetch_1, fetch_2, fetch_3] → parallel fetch_* → distill (failed)
→ answer succeeded
```

Fetch nodes appeared **only after** search returned URLs.

A2A waiting/resume floor (`run_a2a_proof.py`):

```
run_started → graph_patched wait [remote_specialist] → a2a_task_completed
→ graph_patched resume [remote_specialist] → task_succeeded remote_specialist → finish
```

#### 4. Actual final result

Memory search with `diversify=true` returned three distinct source URIs from the indexed alias/complementary fixture (`cot.txt` plus two DPO alias copies). Corpus query answer (Ollama provider):

> Across the indexed papers, chain-of-thought reasoning is discussed in several contexts: improving model performance on GSM8K via intermediate reasoning steps, emergence in large models, …

Birthday cross-run recall:

> Mom's birthday is on 15 May 2026. … [source: api://agent/runs fact]

#### 5. Evidence and provider/agent assignments

| node | agent | provider | evidence |
|---|---|---|---|
| `recall` (corpus) | memory_recall | — | 8 hits spanning cot, react, attention, dpo, lora sources |
| `answer` (corpus) | answer_with_evidence | ollama | grounded synthesis from diversified recall hits |
| `remember` (birthday) | remember_explicit_fact | — | fact `Mom's birthday is 15 May 2026.` source `api://agent/runs` |
| `remote_specialist` (A2A) | remote-a2a-architecture-specialist | — | artifact: Agent Card grants no local-memory authority |

#### 6. Adversarial failure and fix

**Before:** six identical alias chunks indexed under different URIs filled every recall slot; a complementary ReAct chunk was excluded from the top-2 plain ranking (see `tests/test_scope_safe_diverse_recall.py::test_adversarial_alias_flood_blocked_only_when_diversify_enabled`).

**After:** the same query with `diversify=true` returns the complementary `file:///papers/react.txt` chunk alongside one alias copy. Wrong-tenant records with higher novelty scores never appear because scope authorization filters them before MMR runs.

#### 7. Reproduce from a fresh checkout

```bash
# Terminal 1 — gateway (Ollama provider, no Gemini keys required)
cd glc_v3 && uv sync && cp .env.example .env
# set OLLAMA_MODEL to a local tag, e.g. qwen2.5:7b
uv run glc serve

# Terminal 2 — S13Code
cd ../S13Code && uv sync
export GLC_BASE_URL=http://127.0.0.1:8111
export S13_GATEWAY_PROVIDER=ollama
export S13_SANDBOX_ROOT="$PWD/sandbox"
export S13_CHUNK_MODEL=phi4-mini:latest
export S13_LIVE_SEMANTIC_CHUNKING=1
uv run s13code serve

# Deterministic proofs (no provider quota)
uv run ruff check .
uv run pytest -q
uv run pytest tests/test_scope_safe_diverse_recall.py -q

cd ../S13Proof && uv sync && uv run pytest -q
uv run python run_a2a_proof.py --output a2a-proof.json

# Live memory diversification API (after indexing six alias docs + one complementary doc)
curl -s http://127.0.0.1:8113/v1/agent/memory/search \
  -H 'Content-Type: application/json' \
  -d '{"tenant_id":"course","project_id":"mmr-proof","user_id":"student-01","query":"credit assignment chain of thought reasoning","limit":3,"kinds":["document_chunk"],"diversify":true}'
```

**Honest limitation:** with live Nomic embeddings, a genuinely top-ranked complementary chunk may already appear in plain recall; MMR’s value shows most clearly when many near-duplicate alias chunks would otherwise occupy every slot. The asyncio live run also exposed a `distill` worker failure (`RuntimeError` from the gateway) — the graph still finished with an `answer` node reporting fetched evidence, but specialist synthesis did not run.

## License

MIT. See `LICENSE`.
