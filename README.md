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

## Extension: transient vs permanent retry on the live graph

The planner can now re-arm the **same** failed task id when the outcome is classified as `transient` and `metadata.attempts < metadata.max_attempts`. Permanent failures cannot be retried; speculative siblings are cancelled so a late result cannot re-enter the journal. Unclassified exceptions default to permanent.

### Exact prompt / API request

```bash
curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "course",
    "project_id": "vendor-retry",
    "user_id": "student-01",
    "agent_id": "assistant",
    "prompt": "Get a vendor quote for SKU-FRAME-13; hold inventory speculatively while quoting. If the network blips, retry the same quote task."
  }'
```

The deterministic proof (no live vendor network) uses the same prompt through `tests/test_vendor_quote_retry.py` and `s13code/core/live_graph/tests/test_retry_policy.py`.

### Graph and ordered event trace

First frontier: `quote` (`vendor_quote`, `max_attempts=3`) + speculative `hold_inventory`. `recommend` does **not** exist until `quote` succeeds.

| seq | kind | node | notes |
|---|---|---|---|
| 1 | `run_started` | — | |
| 2 | `graph_patched` | — | add `[quote, hold_inventory]` |
| 3 | `task_started` | `hold_inventory` | agent `inventory_hold` |
| 4 | `task_started` | `quote` | agent `vendor_quote` |
| 5 | `task_failed` | `quote` | `failure_class=transient` |
| 6 | `task_retried` | `quote` | same task id re-armed |
| 7 | `graph_patched` | — | `retry: [quote]` |
| 8 | `task_started` | `quote` | attempt 2 |
| 9 | `task_succeeded` | `quote` | ₹72,000 / Framework |
| 10 | `task_cancelled` | `hold_inventory` | speculative hold dropped |
| 11 | `graph_patched` | — | add `recommend`, edge `quote→recommend` |
| 12 | `task_started` | `recommend` | agent `quote_recommender` |
| 13 | `task_succeeded` | `recommend` | grounded answer |
| 14 | `graph_patched` | — | `finish=true` |

### Final result

`Recommend Framework SKU-FRAME-13 at ₹72,000; quote recovered on attempt 2 after one transient blip.`

### Evidence and provider/agent assignments

| node | agent | skill | provider / model | evidence |
|---|---|---|---|---|
| `quote` | `vendor_quote` | `vendor_quote` | synthetic skill (no gateway call) | `price_inr=72000`, `vendor=Framework`, attempt 2 |
| `hold_inventory` | `inventory_hold` | `hold_inventory` | — | state `cancelled`, `result=null` (no late success) |
| `recommend` | `quote_recommender` | `answer_with_evidence` / proof `recommend` | HTTP test: `fake`/`fake`; proof fixture: `deterministic`/`proof-fixture` | cites recovered quote text |

### Adversarial failure and fix

**Attack:** after a permanent failure (`failure_class=permanent`), emit `GraphPatch(retry=("quote",))` (or blind-reset the node to `pending`).

**Before the fix:** a raw SQL / blind `pending` reset could re-arm the node; a second attempt could succeed and let cancelled speculative work race back into the graph.

**After the fix:** `GraphStore.apply_patch` raises `GraphMutationError` (`can only retry transient failures…`). The node stays `failed`. Covered by `test_adversarial_permanent_retry_rejected_after_fix` and `test_adversarial_retry_after_max_attempts_rejected`. Late results after cancellation remain discarded (`test_cancelled_hold_late_result_does_not_enter_graph`).

### Reproduce from a fresh checkout

```bash
cd S13Code
uv sync
uv run ruff check .
uv run pytest -q
uv run pytest -q s13code/core/live_graph/tests/test_retry_policy.py tests/test_vendor_quote_retry.py
```

Companion harness (optional, beside this checkout):

```bash
cd ../S13Proof
uv sync
uv run pytest -q
uv run python -c "import asyncio, json; from s13proof.core_scenarios.scenarios import retry_vendor_quote_prompt; print(json.dumps(asyncio.run(retry_vendor_quote_prompt()), indent=2))"
```

## License

MIT. See `LICENSE`.
