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

### Relevance-filtered recall with score provenance (`S13_RECALL_MIN_SCORE`)

**1. User-visible capability.** Recall previously returned the top-k *least-bad* memories no matter how weak they were: an out-of-corpus question still shipped eight irrelevant chunks to the model as "evidence", and the persisted run recorded `evidence_count: 8` — a fabricated grounding trail that depended entirely on the answer model's own restraint. This extension makes every recall hit carry its retrieval score (`score` on each hit, `recall_score` in record metadata), and adds an opt-in relevance floor. With `S13_RECALL_MIN_SCORE` set, hits below the floor are dropped and *counted*, so a run's evidence trail shows the gate working (`min_score`, `dropped_below_min_score` on the recall node). The feature is off by default; existing behaviour and stats are byte-identical without the variable.

**2. Exact request.** With the five fixture papers indexed under project `papers` (see step 7) and `S13_RECALL_MIN_SCORE=0.82` exported before `uv run s13code serve`:

```bash
curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "course",
    "project_id": "papers",
    "user_id": "student-01",
    "prompt": "According to the indexed papers, what does the QLoRA paper conclude about 4-bit quantization?"
  }'
```

QLoRA is deliberately *not* in the corpus.

**3. Graph and ordered events** (run `run-9d5a00c92353`): nodes `recall → answer`, edge `("recall","answer")`.

```text
1. run_started
2. graph_patched   reason="first frontier selected for memory"   add=[recall]
3. task_started    recall
4. task_succeeded  recall   hits=0  min_score=0.82  dropped_below_min_score=19
5. graph_patched   reason="authorized retrieval completed"        add=[answer] connect=[recall→answer]
6. task_started    answer
7. task_succeeded  answer   evidence_count=0
8. graph_patched   reason="grounded answer produced"              finish=true
```

**4. Actual final result.**

```text
Memory verifiably contains nothing relevant to this request.
```

**5. Evidence and assignments.** `recall` ran with no provider (`memory_recall`, provider `null`); `answer` ran as `answer_with_evidence` on `gemini_1` / `gemini-2.5-flash` via `glc_v3`. The recall node result records the gate: 19 candidates considered, all below 0.82, zero forwarded, `evidence_count: 0`. The control question "What problem does LoRA solve, and how?" (run `run-1664fc46dc99`) still succeeds through the gate: 2 chunks kept (scores 0.9136 and 0.8337, both from `sandbox/papers/lora.txt` and the RLHF-adjacent `dpo.txt`), 17 dropped, same provider assignment — so the floor removes noise without starving legitimate questions.

**6. Adversarial failure and fix.** Adding the floor alone made the failure *worse*: with every candidate gated out, the answer worker received an empty evidence block and answered the QLoRA question from parametric knowledge — a fluent, fabricated "according to the indexed papers" summary of a paper the corpus does not contain (`evidence_count: 0`, truthful trail, lying prose). The fix treats a gated-empty recall as a verified negative rather than a gap: when `min_score` was active and zero hits survived, the evidence block sent to the model states that all candidates fell below the relevance floor and forbids answering the requested topic from general knowledge. `tests/test_relevance_filtered_recall.py` pins both layers: the store-level gate and drop accounting, honest emptiness above every score, and the verified-negative note reaching the model prompt.

**7. Reproduce from a fresh checkout.**

```bash
uv sync
uv run ruff check . && uv run pytest -q     # 47 passed

export GLC_BASE_URL=http://127.0.0.1:8111
export S13_GATEWAY_PROVIDER=gemini
export S13_SANDBOX_ROOT="$PWD/sandbox"
export S13_CHUNK_MODEL=phi4:latest
export S13_LIVE_SEMANTIC_CHUNKING=1
export S13_RECALL_MIN_SCORE=0.82
uv run s13code serve

# index the fixture corpus, then run the two prompts above
curl -s http://127.0.0.1:8113/v1/agent/runs -H 'Content-Type: application/json' \
  -d '{"tenant_id":"course","project_id":"papers","user_id":"student-01",
       "prompt":"Index every .txt file under papers/. Confirm how many chunks were indexed in total."}'
```

The threshold 0.82 was read off the observed score separation on this corpus (genuine sources 0.83–0.97, noise floor 0.72–0.79 with `nomic-embed-text`); unset the variable to restore stock behaviour.

## License

MIT. See `LICENSE`.
