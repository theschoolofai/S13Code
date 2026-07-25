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

## Student contribution — Live Graph Speculative Work with Deterministic Cancellation

### 1. User-visible capability

The task graph planner supports launching speculative parallel strategies when multiple plausible execution paths exist (such as fast-path vs. slow-path execution or parallel research queries). As soon as one speculative sibling succeeds and produces a valid outcome, the planner patches the graph with a `cancel` mutation targeting losing speculative siblings. The executor cancels in-flight coroutines and enforces a strict discard-guard: any late completion from a cancelled node is discarded and prevented from writing to the durable store or triggering subsequent `graph_patched` events.

### 2. Exact prompt / API request

```bash
curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "course",
    "project_id": "s13",
    "user_id": "student-01",
    "prompt": "Run speculative fast and slow strategy tasks."
  }'
```

### 3. Graph and ordered event trace

- **Nodes**: `spec_fast` (state: `succeeded`), `spec_slow` (state: `cancelled`, marked `speculative: true`)
- **Ordered Event Trace**:
  1. `run_started`: Run initialized
  2. `graph_patched`: Frontier added (`spec_fast`, `spec_slow` both marked `speculative`)
  3. `task_started` (`spec_fast`) & `task_started` (`spec_slow`)
  4. `task_succeeded` (`spec_fast`): Fast speculative worker finished
  5. `task_cancelled` (`spec_slow`): Patch emitted `cancel` for losing sibling `spec_slow`
  6. `graph_patched`: losing sibling cancelled; graph marked finished

### 4. Actual final result

The winning speculative node `spec_fast` completed successfully with state `succeeded`. The losing sibling node `spec_slow` transitioned to state `cancelled`. Late execution from `spec_slow` was discarded and did not record any outcome event in the journal.

### 5. Evidence and provider/agent assignments

- `spec_fast`: Assigned worker `worker`, state `succeeded`, payload `{"result": "fast_win"}`
- `spec_slow`: Assigned worker `worker`, state `cancelled`, payload `{"reason": "fast speculative path won"}`

### 6. The adversarial failure and fix

- **Adversarial scenario**: A worker coroutine for `spec_slow` finishes after the node has already been transitioned to `cancelled` by the winning sibling's completion patch (or a duplicate cancel event is replayed).
- **Failure without guard**: Without checking `node_state(run_id, task.id) == NodeState.CANCELLED`, the executor invoked `store.record_outcome(...)`, raising `GraphMutationError` or leaking a late result into the store and emitting an invalid downstream `graph_patched` event.
- **Fix**: The executor checks `node_state == NodeState.CANCELLED` prior to calling `store.record_outcome()`. Late outcomes from cancelled tasks are discarded cleanly without mutating graph state or corrupting the event journal.

### 7. Commands to reproduce

```bash
git checkout s13-live-graph-speculative-cancel
uv sync
uv run pytest -q s13code/core/live_graph/tests/test_live_graph.py
uv run pytest -q
```

## License

MIT. See `LICENSE`.

