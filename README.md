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

### Live graph track: a retry policy that distinguishes transient from permanent failure

**Capability.** The live graph's `DeterministicPlanner` previously treated every `task_failed` outcome as terminal: once a frontier's nodes all reached a terminal state, the planner added `answer` and reported the failure honestly, with no distinction between a flaky, retryable error (a dropped connection, a request timeout) and a permanent one (an invalid input, a rejected path, an unknown skill). `s13code/core/live_graph/retry.py` adds `classify_failure` and `build_retry_patch`: a `task_failed` outcome on a transient error now *earns* one more piece of graph — a deterministically-named retry node (`<id>__retry<n>`) connected from the same parents as the original — up to `S13_MAX_TRANSIENT_RETRIES` (default `2`) attempts. A permanent error, or a retry budget that is already exhausted, falls through unchanged to the existing honest-failure path. The retry's own attempt count is read from the failed node's stored metadata, never from the worker's error payload, so the cap cannot be bypassed by replay or by a worker that returns no bookkeeping at all.

**Exact prompt / API request.**

```bash
curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "course",
    "project_id": "s13-retry",
    "user_id": "student-01",
    "prompt": "Fetch https://example.com and tell me what it says."
  }'
```

run against a `S13Code` process started with `S13_FAULT_INJECT_URL=example.com` and `S13_FAULT_INJECT_COUNT=1` set, which makes the *first* `fetch_url` call to a matching URL raise a genuine `httpx.ConnectTimeout` (the fault injector in `s13code/tools.py` is otherwise a no-op — unset by default, so it cannot affect any other run or test).

**Graph and ordered event trace** (from `S13Proof/run_retry_proof.py`, which reproduces this exact scenario in-process, no running server required):

```
run_started
  graph_patched: add [fetch_1]                                   reason: first frontier selected for fetch
    task_started: fetch_1
    task_failed: fetch_1                                          error: ConnectTimeout: synthetic fault injected for proof (1/1)
  graph_patched: add [fetch_1__retry1]                            reason: transient failure on fetch_1; retrying attempt 1/2
    task_started: fetch_1__retry1
    task_succeeded: fetch_1__retry1
  graph_patched: add [distill]  connect [fetch_1__retry1 -> distill]
    task_started: distill (agent: distiller, provider: fake/fake)
    task_succeeded: distill
  graph_patched: add [answer]  connect [distill -> answer, fetch_1__retry1 -> answer]
    task_started: answer (agent: answer_with_evidence)
    task_succeeded: answer
  graph_patched: finish=true                                      reason: grounded answer produced
```

**Final result.** `status: "completed"`; `fetch_1` is left `failed` in the durable trace (the honest record of the transient error is preserved, not erased), `fetch_1__retry1` is `succeeded`, and the answer worker's evidence includes both the retry's fetched content and, separately, the original failure — so the run is both successful and fully auditable.

**Evidence and provider/agent assignments.** `fetch_1` / `fetch_1__retry1` → skill `fetch_url` (no LLM); `distill` → agent `distiller`; `answer` → agent `answer_with_evidence`. In the proof script both LLM-backed nodes use a fake deterministic provider (`fake/fake`); against a live `glc_v3` they route through whichever Gemini slot `S13_GATEWAY_PROVIDER`/the router assigns.

**The adversarial failure and its fix.** `s13code/core/live_graph/tests/test_retry.py` contains `_buggy_build_retry_patch`, a reproduction of the design that was rejected: it computes the attempt counter from `event.payload.get("attempt", 0)` — the worker's *error dict*, which never carries retry bookkeeping — instead of from the failed node's own stored metadata. `test_before_fix_naive_attempt_counting_retries_forever` shows the consequence directly: a node that keeps failing transiently is retried past `max_retries` indefinitely (10 iterations asserted, all non-`None`), because `attempt` is always computed as `0 + 1 = 1` no matter how many retries already happened — the cap never trips. `test_after_fix_attempt_is_read_from_node_metadata_and_cap_holds` runs the identical scenario against the real `build_retry_patch` and shows it returns `None` once the budget is spent, because attempt is read from the node's own metadata (which the *previous* retry patch correctly incremented). This is exactly the failure mode the assignment's "an outcome earns the next piece of graph" invariant is meant to prevent: an unbounded, unjustified retry loop is as much a violation of that invariant as a planner that draws the whole graph up front.

**Commands that reproduce everything from a fresh checkout.**

```bash
# Unit-level: classify_failure, build_retry_patch, and the before/after adversarial pair
cd S13Code
uv sync
uv run pytest -q s13code/core/live_graph/tests/test_retry.py

# HTTP-level: full /v1/agent/runs prompt through the real live graph
uv run pytest -q tests/test_retry_policy.py

# Full regression floor (unaffected by this change)
uv run pytest -q

# Standalone, self-contained end-to-end proof (no server required)
cd ../S13Proof
uv sync
uv run python run_retry_proof.py --output retry-proof.json
```


## License

MIT. See `LICENSE`.
