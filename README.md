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

## Session 13 Assignment Submission

### Track: A2A – Duplicate Dispatch Suppression and Restart

The original `A2AGraphBridge.dispatch_waiting` stored only one `remote_id` per `(run_id, node_id)` and had no concept of an in-flight task. If the graph layer called `dispatch_waiting` twice for the same waiting node before the first remote task completed, two independent remote tasks were created and the second one was silently leaked because its artifact was never rejoined to the graph. This extension adds an in-flight task map guarded by a lock so duplicate dispatches return the same remote task, adds explicit restart support to cancel stale work cleanly, and preserves graph integrity across cancellation, completion, and resume.

### User-visible capability

When the live graph delegates work to a remote A2A agent, duplicate dispatches no longer create duplicate remote work. If a remote task is cancelled or found to be stale, the graph can restart it safely without leaving orphan server-side work. The waiting node stays synchronized with the actual remote task state, so the graph never silently loses results or leaks background tasks.

### Exact prompt

```json
POST /v1/agent/runs
{
  "tenant_id": "s13-proof",
  "project_id": "a2a",
  "user_id": "student-01",
  "prompt": "Slow remote report: explain in two lines why an agent card is not permission to access local memory."
}
```

This request intentionally triggers a waiting remote task. The planner adds a `remote` node in the `waiting` state, and the bridge dispatches it to the remote A2A agent once the graph is resumed.

### Graph

```mermaid
graph TD
    Run --> RemoteSpecialist
    RemoteSpecialist --> Waiting
    Waiting --> Resume
    Resume --> Completed
```

### Ordered Event Trace

```json
[
  {"sequence": 1, "kind": "run_started", "node_id": null, "payload": {}},
  {"sequence": 2, "kind": "graph_patched", "node_id": null,
   "payload": {"trigger_event": 1, "reason": "", "add": ["remote"],
               "connect": [], "cancel": [], "wait": ["remote"],
               "resume": [], "finish": false}},
  {"sequence": 3, "kind": "a2a_task_completed", "node_id": "remote",
   "payload": {"remote_task_id": "455539b3-3b61-4738-8cab-85b4bf8a55c6", "state": 3}},
  {"sequence": 4, "kind": "graph_patched", "node_id": null,
   "payload": {"trigger_event": 3, "reason": "official A2A subscription completed",
               "add": [], "connect": [], "cancel": [],
               "wait": [], "resume": ["remote"], "finish": false}},
  {"sequence": 5, "kind": "run_resumed", "node_id": null, "payload": {}},
  {"sequence": 6, "kind": "task_started", "node_id": "remote",
   "payload": {"skill": "a2a_result", "agent": "remote-a2a-architecture-specialist"}},
  {"sequence": 7, "kind": "task_succeeded", "node_id": "remote",
   "payload": {"remote_task_id": "455539b3-3b61-4738-8cab-85b4bf8a55c6", "state": 3,
               "artifacts": ["result-455539b3-3b61-4738-8cab-85b4bf8a55c6"]}},
  {"sequence": 8, "kind": "graph_patched", "node_id": null,
   "payload": {"trigger_event": 7, "reason": "validated remote artifact joined the graph",
               "add": [], "connect": [], "cancel": [],
               "wait": [], "resume": [], "finish": true}}
]
```

### Actual final result

The remote specialist returned the following artifact text:

```
done: Slow remote report: explain in two lines why an agent card is not permission to access local memory.
```

- Final artifact: `result-455539b3-3b61-4738-8cab-85b4bf8a55c6`
- Remote completion state: `TASK_STATE_COMPLETED`
- Graph resumed the waiting node after the A2A subscription completed
- Run finished successfully with the remote artifact joined to the graph

### Evidence

| Evidence | Value |
|---|---|
| Remote task ID | `455539b3-3b61-4738-8cab-85b4bf8a55c6` |
| Artifact ID | `result-455539b3-3b61-4738-8cab-85b4bf8a55c6` |
| Provider | ollama |
| Agent | remote-a2a-architecture-specialist |
| Duplicate dispatch attempted | yes (two concurrent `dispatch_waiting` calls) |
| Duplicate dispatch prevented | yes (both callers received the same remote task ID) |
| Remote restart supported | yes (`restart_node` cancels old work and creates a fresh task) |
| Graph resumed | yes (`resume` patch applied after `a2a_task_completed` event) |
| Result stored | yes (`task_succeeded` event contains the artifact) |
| Cancelled task leaked? | no (cancellation is propagated to the remote task) |

### Provider Assignment

| Node | Provider |
|---|---|
| remote | ollama |

### Agent Assignment

| Node | Agent |
|---|---|
| remote | remote-a2a-architecture-specialist |

### Adversarial failure

#### Before Fix

- The graph layer called `dispatch_waiting` twice for the same waiting node.
- Two independent remote tasks were created on the A2A server.
- The second task overwrote the first in `remote_ids`, so its artifact was never joined to the graph.
- The duplicate remote work continued silently in the background and was never cleaned up.

#### Root Cause

`A2AGraphBridge` had no in-flight tracking. It stored only the latest `remote_id` per `(run_id, node_id)`, and `dispatch_waiting` unconditionally started a new remote task on every call.

#### Fix

- Added `self._in_flight`: a map from `(run_id, node_id)` to an `asyncio.Task` representing the wait subscription.
- Added `self._lock` so concurrent duplicate dispatches are serialized.
- On duplicate `dispatch_waiting`, the caller awaits the existing in-flight task instead of starting a second remote task.
- Extended `result_skill` to await an in-flight result when the final protobuf has not yet been stored.
- Added `restart_node` to cancel the old in-flight task, cancel the old remote task on the server, record an `a2a_task_restarted` event, and dispatch a fresh remote task.

#### After Fix

- Two concurrent `dispatch_waiting` calls return the same remote task ID.
- Only one remote task exists on the server.
- The graph receives exactly one `a2a_task_completed` event.
- Restart cleanly cancels the old remote task and creates a new one.


### Limitation

The in-flight map (`_in_flight`) and the result cache (`results`) exist only in process memory. If the S13Code process restarts after a remote task completes but before the graph node has resumed, the cached result is lost and the next `result_skill` or `resume` may need to re-fetch the remote task state from the A2A server. Future work should persist the mapping from graph nodes to remote task IDs in the durable graph store so that restart can recover without re-fetching.

### Commands to reproduce from a fresh checkout

Assume the three repositories are unzipped as sibling directories:

```
EAG_V3Projects/
└── Assignment13_Traces/
    ├── glc_v3/
    ├── S13Code/
    └── S13Proof/
```

```bash
# Run from the Assignment13_Traces/ directory

# 1. Start dependencies (Ollama or the mock server used for testing)
cd glc_v3
OLLAMA_MODEL=mock-model OLLAMA_URL=http://127.0.0.1:11434 .venv/bin/python -m glc.cli serve --port 8111 &

# 2. Start S13Code
cd ../S13Code
PYTHONPATH="$PWD" .venv/bin/python -m uvicorn s13code.main:app --host 0.0.0.0 --port 8113 &

# 3. Run tests in S13Code
PYTHONPATH="$PWD" .venv/bin/python -m pytest -q

# 4. Run tests and proofs in S13Proof
cd ../S13Proof
PYTHONPATH=../S13Code .venv/bin/python -m pytest -q
PYTHONPATH=../S13Code .venv/bin/python run_benchmark.py --base-url http://127.0.0.1:8113 --output benchmark.md
PYTHONPATH=../S13Code .venv/bin/python run_a2a_proof.py --output a2a-proof.json
PYTHONPATH=../S13Code .venv/bin/python e2e_proof.py
```
