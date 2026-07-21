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

## Live Graph Extension: Human Approval & Transient Retry Policy

### 1. User-Visible Capability
This extension adds Human-in-the-Loop (HITL) approval wait states and transient vs. permanent error retry policies to the `S13Code` live task graph:
- **Human Approval Wait State**: High-stakes tasks park in `WAITING` state without consuming worker threads. External approval (`human_approval_granted`) resumes the task, while rejection (`human_approval_denied`) cancels the task and its downstream speculative branches.
- **Transient vs. Permanent Retry Policy**: Automatically classifies errors (e.g. `RateLimitError` vs `PermissionError`) and schedules retries up to a configured budget for transient failures. Permanent failures cancel dependent nodes immediately.

### 2. Exact API Request / Test Invocation
```python
# Create run with human approval requirement
store.record_approval_decision(run_id, "approval_task", approved=True, payload={"approver": "admin"})

# Run with RetryPolicy for transient 429 errors
policy = RetryPolicy(max_retries=3)
executor = LiveGraphExecutor(store, planner, skills, retry_policy=policy)
```

### 3. Graph & Ordered Event Trace
```text
run_started
  └── graph_patched: add [approval_task], state=WAITING
  └── human_approval_granted: node=approval_task, approver=admin
  └── task_started: approval_task
  └── task_succeeded: approval_task
  └── graph_patched: add [action_task]
  └── task_started: action_task
  └── task_succeeded: action_task
```

### 4. Actual Final Result
- `approval_task`: state = `SUCCEEDED`
- `action_task`: state = `SUCCEEDED`
- `flaky_task`: retried after transient `429 Too Many Requests` failure and succeeded on attempt 2.

### 5. Evidence & Provider/Agent Assignments
- `approval_task` -> assigned agent `approval_skill`
- `action_task` -> assigned agent `action_skill`
- `flaky_task` -> assigned agent `flaky_skill` (attempt 2 succeeded)

### 6. Adversarial Failure & Fix
- **Attack**: Submitting a late approval decision or duplicate approval event on a non-waiting task or a finished graph.
- **Fix**: `GraphStore.record_approval_decision` checks that the node state is strictly `WAITING` and the graph is not finished, raising a `GraphMutationError` on invalid transitions.

### 7. Commands to Reproduce
```bash
cd S13Code
uv sync
uv run pytest tests/test_live_graph_extension.py
```

## License

MIT. See `LICENSE`.

