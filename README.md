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

### Extension: Live Task Graph Speculative Execution & Deterministic Cancellation

#### 1. User-Visible Capability
This extension enables speculative execution with deterministic cancellation in the live task graph. When a prompt requests speculative research (e.g. `Speculatively search for "Python asyncio performance"`), the live planner launches parallel speculative workers (`speculative_fast` and `speculative_slow`) at run start. As soon as the first speculative worker succeeds (e.g. `speculative_fast`), the planner emits a `GraphPatch` that adds the downstream `distill` node, connects `speculative_fast -> distill`, and deterministically cancels the slower worker (`speculative_slow`). `LiveGraphExecutor` enforces late result suppression: if `speculative_slow` completes after cancellation, its result is discarded and never allowed to leak into the graph nodes, event journal, downstream nodes, or memory context.

#### 2. Exact Prompt and API Request
```json
POST /v1/agent/runs
Content-Type: application/json

{
  "tenant_id": "course",
  "project_id": "s13_speculative",
  "user_id": "student-01",
  "agent_id": "assistant",
  "prompt": "Speculatively search for Python asyncio performance"
}
```

#### 3. Graph & Ordered Event Trace
```
Graph Structure:
  speculative_fast (succeeded) ──> distill (succeeded) ──> answer (succeeded)
  speculative_slow (cancelled)

Ordered Event Trace:
1. run_started
   └── graph_patched: add [speculative_fast, speculative_slow] (reason: launch speculative fast and thorough workers in parallel)
2. task_started: speculative_fast
3. task_started: speculative_slow
4. task_succeeded: speculative_fast (hits: 2 URLs discovered)
   └── graph_patched: add [distill], connect [[speculative_fast, distill]], cancel [speculative_slow] (reason: speculative winner speculative_fast succeeded; cancel speculative_slow and distill evidence)
5. task_cancelled: speculative_slow (state transition: running -> cancelled; late result discarded)
6. task_started: distill
7. task_succeeded: distill (synthesis complete)
   └── graph_patched: add [answer], connect [[distill, answer]] (reason: specialist synthesis completed)
8. task_started: answer
9. task_succeeded: answer (grounded response produced)
   └── graph_patched: finish=True
```

#### 4. Actual Final Result
```json
{
  "run_id": "run-speculative-01",
  "finished": true,
  "executed": ["speculative_fast", "distill", "answer"],
  "answer": "Python asyncio delivers high concurrency for I/O-bound workloads by utilizing a single-threaded event loop with non-blocking coroutines."
}
```

#### 5. Evidence & Provider/Agent Assignments
```json
{
  "agents": {
    "speculative_fast": {"agent": "fast_researcher", "provider": "gemini_1"},
    "speculative_slow": {"agent": "thorough_researcher", "provider": "gemini_2"},
    "distill": {"agent": "distiller", "provider": "gemini_3"},
    "answer": {"agent": "answer_worker", "provider": "gemini_4"}
  },
  "evidence": [
    {
      "kind": "research",
      "text": "Fast Result: asyncio performance evidence",
      "sources": ["https://fast.speculative"]
    },
    {
      "kind": "role_output",
      "text": "Distilled synthesis of asyncio performance",
      "sources": ["graph://run-speculative-01/distill"]
    }
  ]
}
```

#### 6. Adversarial Failure & Its Fix
- **Adversarial Failure (Before Fix)**: An attacker or late-arriving async worker for `speculative_slow` emits a completion payload after `speculative_slow` was cancelled. Without state guards, an un-guarded runner records `task_succeeded` for `speculative_slow`, persisting its payload to `graph.nodes["speculative_slow"]["result"]` and leaking late or corrupted evidence into the downstream `distill` and `answer` workers.
- **Fix & Defense**:
  1. `LiveGraphExecutor` inspects node state before recording outcomes; if `node_state == CANCELLED`, the late result is dropped without mutating graph state or recording a `task_succeeded` event.
  2. `GraphStore.record_outcome` enforces `WHERE state = 'running'`. Attempting to record an outcome directly on a cancelled node raises `GraphMutationError: cannot record outcome for speculative_slow: it is not running`.
  3. Verified by `tests/test_speculative_execution.py::test_adversarial_cancelled_speculative_node_late_event_injection`.

#### 7. Commands to Reproduce Everything from a Fresh Checkout
```bash
git clone https://github.com/theschoolofai/S13Code.git
cd S13Code
uv sync
uv run ruff check .
uv run pytest -q
```

## License

MIT. See `LICENSE`.
