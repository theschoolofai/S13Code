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

## Extension: Retry policy with transient vs permanent failure classification

The live graph planner now distinguishes transient failures (timeouts, rate limits, connection drops) from permanent failures (bad input, auth errors, missing resources) and automatically retries transient failures up to a configurable bound. Previously, any task failure immediately ended that branch of the graph — a single network timeout during a multi-step research pipeline would abandon all upstream work and produce a degraded answer. With this extension, the planner transparently retries transient failures while letting permanent failures fail fast, and every retry is tracked with provenance metadata (attempt number, error class, original node ID) in the graph journal.

### Exact prompt / API request

```bash
curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "bench",
    "project_id": "retry-proof",
    "user_id": "student-01",
    "prompt": "Search for \"Python asyncio best practices\", read the top 3 results, and summarize."
  }'
```

When fetch_1 fails with `TimeoutError: connection timed out`, the retry policy classifies it as transient and creates `fetch_retry_1` with the same skill and input.

### Graph and ordered event trace

**Transient failure with successful retry (from test_transient_failure_retries_and_succeeds):**

```
Nodes: fetch (failed), fetch_retry_1 (succeeded)
Edges: []

seq= 1  kind=run_started           node=-
seq= 2  kind=graph_patched         node=-          add=[fetch]
seq= 3  kind=task_started          node=fetch
seq= 4  kind=task_failed           node=fetch      error=TimeoutError
seq= 5  kind=graph_patched         node=-          add=[fetch_retry_1]  reason="transient failure, retry 1/2"
seq= 6  kind=task_started          node=fetch_retry_1
seq= 7  kind=task_succeeded        node=fetch_retry_1
seq= 8  kind=graph_patched         node=-          finish=true
```

**Permanent failure — no retry (from test_permanent_failure_does_not_retry):**

```
Nodes: parse (failed)

seq= 1  kind=run_started           node=-
seq= 2  kind=graph_patched         node=-          add=[parse]
seq= 3  kind=task_started          node=parse
seq= 4  kind=task_failed           node=parse      error=ValueError
seq= 5  kind=graph_patched         node=-          finish=true  reason="permanent failure, no retry"
```

### Actual final result

- Transient failure: the retry node succeeds, downstream nodes run normally, and the answer is produced from evidence gathered by the retry.
- Permanent failure: the graph finishes immediately without retry, and the answer worker receives the failure as evidence to explain it to the user.
- Max retries exhausted: after `max_retries` transient failures, the final failure falls through to the inner planner, which decides how to proceed (typically finish with an error explanation).

### Evidence and provider/agent assignments

```
fetch:         agent=fetch_url  skill=fetch_url  state=failed   provider=None   error_class=transient
fetch_retry_1: agent=fetch_url  skill=fetch_url  state=succeeded provider=None  retry_attempt=1  retry_of=fetch
answer:        agent=answer     skill=answer     state=succeeded provider=gemini_1
```

Retry metadata in the graph journal:
- `retry_attempt`: integer attempt number (1-indexed)
- `retry_of`: the node ID that failed
- `error_class`: "transient" (classified by RetryPolicy pattern matching)

### Adversarial failure and fix

**Attack:** A worker completes *after* the graph cancelled it (race condition). The late result could corrupt the graph by overwriting the cancelled state with a stale success.

**Before the fix:** Without the cancellation guard in `LiveGraphExecutor.run()`, the executor would call `store.record_outcome()` for the late result, recording it as `succeeded` and potentially feeding stale data to downstream nodes.

**The fix:** The executor checks `store.node_state(run_id, task.id) == NodeState.CANCELLED` before recording any outcome (line ~153 in `core.py`). A cancelled node's late result is silently discarded — no `task_succeeded` event is journalled, no result is stored, and downstream nodes never see it.

**Test proving the fix works:** `test_adversarial_result_after_cancellation_is_discarded` in `tests/test_retry_policy.py` launches two parallel workers. The "decider" finishes first and cancels the "target". The target's worker deliberately returns a result after receiving `CancelledError`. The test asserts:
1. The target node remains in `cancelled` state (not `succeeded`)
2. The target has no stored result (`result is None`)
3. No `task_succeeded` event exists for the target in the journal
4. A `task_cancelled` event exists for the target

### Commands to reproduce from a fresh checkout

```bash
git clone https://github.com/AvinashAnad/S13Code.git
cd S13Code
git checkout retry-policy
uv sync

# Run all tests (original 44 + 15 new)
uv run ruff check .
uv run pytest -q

# Run only the retry policy tests
uv run pytest tests/test_retry_policy.py -v

# Run the Part 1 benchmark (4 cases with full traces)
uv run python part1_proof.py
```

## License

MIT. See `LICENSE`.
