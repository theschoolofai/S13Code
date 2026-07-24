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

## Contribution: retry policy with transient/permanent classification

### 1. User-visible capability

The live graph now honours an opt-in `RetryPolicy` on any `TaskSpec`. Workers signal recoverable failure by raising `TransientError`; every other exception (including the new `PermanentError`) is terminal on the first attempt. Transient failures are journalled as `task_retry_scheduled` events (with attempt number, backoff, and error text) and the executor sleeps a bounded backoff before trying again, up to `max_attempts`. The retry loop is cancellation-safe: if the planner cancels the node while the backoff is in flight, the scheduled retry is dropped instead of leaking a side effect onto a cancelled node. The default deterministic planner attaches `RetryPolicy(max_attempts=3, backoff_ms=(20, 40, 80))` to `fetch_url` and `web_search` — the only two skills where a transient network blip is a realistic failure mode. LLM-answer workers are intentionally not retried because a repeated prompt without a semantic idempotency contract can produce a different answer and silently double provider cost.

### 2. Exact API request

The demo script issues one real HTTP round-trip against the FastAPI app:

```bash
uv run python scripts/demo_retry.py
```

which sends:

```http
POST /v1/agent/runs
Content-Type: application/json

{
  "tenant_id": "demo",
  "project_id": "retry-proof",
  "user_id": "student-01",
  "prompt": "Fetch https://example.test/page and tell me what it says."
}
```

The gateway and the `fetch_url` skill are stubbed in-process (no `glc_v3`, no Ollama, no external network) so the run is fully reproducible from a fresh checkout. The stubbed fetcher raises `TransientError` on attempts 1 and 2 and returns a successful body on attempt 3.

### 3. Graph and ordered event trace

Graph (3 nodes, 3 edges — the planner adds `distill` and `answer` deterministically after `fetch_1` succeeds):

```
fetch_1 (fetch_url)     -> distill
fetch_1 (fetch_url)     -> answer
distill (distiller)     -> answer
```

Ordered event trace from the demo run:

```
#  1  run_started             node=-
#  2  graph_patched           node=-
#  3  task_started            node=fetch_1
#  4  task_retry_scheduled    node=fetch_1        <-- attempt=1  backoff_ms=20  error='TransientError: connection reset (simulated attempt 1)'
#  5  task_retry_scheduled    node=fetch_1        <-- attempt=2  backoff_ms=40  error='TransientError: connection reset (simulated attempt 2)'
#  6  task_succeeded          node=fetch_1
#  7  graph_patched           node=-
#  8  task_started            node=distill
#  9  task_succeeded          node=distill
# 10  graph_patched           node=-
# 11  task_started            node=answer
# 12  task_succeeded          node=answer
# 13  graph_patched           node=-
```

Two transient failures are absorbed between `task_started` and `task_succeeded` on the same node, with zero `task_failed` events reaching the planner.

### 4. Actual final result

```
status: completed
answer: The requested page eventually loaded after two transient failures;
        the retry policy absorbed both without escalating a task_failed event.
```

### 5. Evidence and provider/agent assignments

```json
{
  "fetch_1": {"agent": "fetch_url",             "skill": "fetch_url",             "state": "succeeded", "provider": null,        "model": null},
  "distill": {"agent": "distiller",             "skill": "distiller",             "state": "succeeded", "provider": "demo-stub", "model": "demo-stub"},
  "answer":  {"agent": "answer_with_evidence",  "skill": "answer_with_evidence",  "state": "succeeded", "provider": "demo-stub", "model": "demo-stub"}
}
```

The offline stubs report `provider: "demo-stub"` so the seam is honest: no real provider was contacted. Replacing `_fake_gateway` in `scripts/demo_retry.py` with a real `glc_v3` gateway (and leaving the flaky fetcher in place) would attribute `answer.provider` to whichever configured provider `glc_v3` selects.

### 6. Adversarial failure and fix

**Attack.** A `TaskSpec` is retrying inside its backoff sleep. The graph cancels the node **out of band** (via any path that does not simultaneously cancel the executor's `asyncio.Task` — e.g., a resume that mutates the store before the executor re-attaches, or a future external-event bridge). Without a store-state check in the retry loop, the sleep completes normally and attempt 2 fires, leaking the worker's side effect (a network call, a memory write) past the cancellation.

**Test.** [s13code/core/live_graph/tests/test_retry_policy.py](s13code/core/live_graph/tests/test_retry_policy.py) `test_retry_loop_bails_when_store_marks_cancelled_out_of_band` reproduces this exactly: an event observer marks the node `CANCELLED` via a raw `UPDATE` at the moment `task_retry_scheduled` is journalled, and `backoff_ms=0` so no asyncio cancellation ever fires. The only defence is the retry loop's own `store.node_state == CANCELLED` check.

**Before the fix** (the check in [core.py](s13code/core/live_graph/core.py) commented out):

```
FAILED s13code/core/live_graph/tests/test_retry_policy.py::test_retry_loop_bails_when_store_marks_cancelled_out_of_band
E       AssertionError: retry loop ignored out-of-band cancellation: flaky_calls=2
E       assert 2 == 1
```

**The fix** ([s13code/core/live_graph/core.py](s13code/core/live_graph/core.py) `_execute`, immediately after the backoff sleep):

```python
await asyncio.sleep(backoff_ms / 1000)
if self.store.node_state(run_id, task.id) == NodeState.CANCELLED:
    raise asyncio.CancelledError
attempt += 1
```

**After the fix** (same test, unchanged, guard restored):

```
PASSED s13code/core/live_graph/tests/test_retry_policy.py::test_retry_loop_bails_when_store_marks_cancelled_out_of_band
```

Defense-in-depth is separately verified by `test_late_retry_after_cancel_is_dropped`, which asserts that even if a late positive payload ever reached `store.record_outcome`, the store's own `WHERE state=RUNNING` guard raises `GraphMutationError` and refuses to overwrite a `CANCELLED` node.

### 7. Commands that reproduce everything from a fresh checkout

```bash
# 1. install
uv sync

# 2. Part 1 floor — one live expansion, one memory round trip, one semantic
#    document query, one A2A wait/resume (all offline via pytest surrogates):
uv run pytest \
  tests/test_s13_nonbrowser_regressions.py::test_search_outcome_expands_into_parallel_fetches \
  tests/test_s13_nonbrowser_regressions.py::test_index_prompt_indexes_before_recall \
  tests/test_document_memory.py \
  s13code/core/a2a_adapter/tests/test_hardening.py -v

# 3. Part 2 extension — six retry policy tests, including the two adversarial
#    tests that fence the cancellation-safety invariant:
uv run pytest s13code/core/live_graph/tests/test_retry_policy.py -v

# 4. Backward-compat proof — all seven pre-existing live graph tests still pass:
uv run pytest s13code/core/live_graph/tests/test_live_graph.py -v

# 5. End-to-end demo — a real HTTP round-trip through the FastAPI app, offline:
uv run python scripts/demo_retry.py

# 6. Lint:
uv run ruff check .
```

## License

MIT. See `LICENSE`.
