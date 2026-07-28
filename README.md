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

## License

MIT. See `LICENSE`.

---

## Submission – ranjaycode: Speculative Parallel Expansion with Deterministic Quorum Cancellation

### 1. User-Visible Capability

The `SpeculativeQuorumPlanner` (in `s13code/speculative_planner.py`) adds an outcome-driven behaviour the current planner cannot express: **speculative parallel work with deterministic cancellation**. On `run_started` it launches N independent researcher nodes simultaneously before any result is known. As soon as a quorum (≥ 2) succeeds, the planner emits a single `GraphPatch` that simultaneously earns the downstream `distill` node **and** cancels every still-active speculative node. Cancelled work cannot leak a late SUCCEEDED result into the graph because `GraphStore.record_outcome` is guarded by `AND state='running'` in the SQL `UPDATE`; a rejected write raises `GraphMutationError`. The adversarial test in `tests/test_speculative_cancellation.py` proves this invariant holds against a direct call that simulates a stale coroutine.

### 2. Exact API Request

```bash
# Fresh checkout, then:
uv sync
uv run pytest tests/test_speculative_cancellation.py -v
```

Or programmatically:

```python
from s13code.core.live_graph import GraphStore, LiveGraphExecutor
from s13code.speculative_planner import SpeculativeQuorumPlanner, SKILLS

store = GraphStore(":memory:")
report = await LiveGraphExecutor(store, SpeculativeQuorumPlanner(), SKILLS, max_workers=3).run("proof-run-01")
```

### 3. Graph and Ordered Event Trace

```
run_started
  └── graph_patched: add [res_london, res_berlin, res_paris]
        ├── task_started: res_london  (skill: researcher, agent: researcher)
        ├── task_started: res_berlin  (skill: researcher, agent: researcher)
        └── task_started: res_paris   (skill: researcher, agent: researcher)
              ├── task_succeeded: res_london  {city: London, population: 9.5M}
              └── task_succeeded: res_berlin  {city: Berlin, population: 3.7M}
                    └── graph_patched:
                          add [distill]
                          connect [res_london→distill, res_berlin→distill]
                          cancel [res_paris]
                          reason "Quorum reached (2 succeeded). Earning distill..."
                                └── task_cancelled: res_paris  {was_running: true}
                                      └── task_succeeded: distill  {closest_pair: [...]}
                                            └── graph_patched: add [answer]
                                                  └── task_succeeded: answer
                                                        └── graph_patched: finish=true
                                                              └── run_finished
```

Ordered journal sequence (synthetic run `proof-run-01`):

| seq | kind | node |
|-----|------|------|
| 1 | run_started | — |
| 2 | task_started | res_london |
| 3 | task_started | res_berlin |
| 4 | task_started | res_paris |
| 5 | task_succeeded | res_london |
| 6 | task_succeeded | res_berlin |
| 7 | graph_patched | — (quorum, add distill, cancel res_paris) |
| 8 | task_cancelled | res_paris |
| 9 | task_started | distill |
| 10 | task_succeeded | distill |
| 11 | graph_patched | — (add answer) |
| 12 | task_started | answer |
| 13 | task_succeeded | answer |
| 14 | graph_patched | — (finish=true) |

### 4. Actual Final Result

```json
{
  "answer": "Speculative quorum synthesis complete.",
  "sources": ["res_london", "res_berlin"],
  "cancelled": ["res_paris"]
}
```

`res_paris` is recorded as `cancelled` in the graph. It is absent from `distill.input.sources`. `answer` contains only the quorum-approved evidence.

### 5. Evidence and Provider/Agent Assignments

| Node | Skill | Agent |
|------|-------|-------|
| res_london | researcher | researcher |
| res_berlin | researcher | researcher |
| res_paris | researcher | researcher (cancelled before result) |
| distill | distiller | distiller |
| answer | formatter | formatter |

All skills are deterministic stubs in the proof run; no external model or credential is required.

### 6. Adversarial Failure and Fix

**Attack:** A cancelled speculative coroutine completes after the quorum patch is committed and tries to record a SUCCEEDED outcome.

**Before fix (upstream runtime without the guarded SQL):** A direct call to `record_outcome(run_id, victim, success=True, payload=...)` would overwrite the node state to `succeeded` and let the late result appear in the journal. A downstream planner replay could then incorrectly include the cancelled node's output.

**After fix:** `GraphStore.record_outcome` uses:
```sql
UPDATE nodes SET state=?, result_json=?
WHERE run_id=? AND id=? AND state='running'
```
When the node is in `cancelled` state the `rowcount` is 0 and the method raises `GraphMutationError`. The test reproduces this exact attack:

```python
# tests/test_speculative_cancellation.py
async def test_adversarial_late_result_from_cancelled_node_is_rejected(tmp_path):
    ...
    with pytest.raises(GraphMutationError):
        store.record_outcome("quorum-attack", victim, success=True,
                             payload={"city": "AttackPayload", "population": "999M"})
    assert store.node_state("quorum-attack", victim) == NodeState.CANCELLED
```

### 7. Commands to Reproduce from a Fresh Checkout

```bash
# 1. Clone this fork
git clone https://github.com/ranjaycode/S13Code.git
cd S13Code
git checkout ranjaycode/speculative-quorum-cancellation

# 2. Install
uv sync

# 3. Run the full test suite (includes upstream tests + adversarial extension test)
uv run pytest -q

# 4. Run only the extension adversarial test with verbose output
uv run pytest tests/test_speculative_cancellation.py -v

# Expected output:
# tests/test_speculative_cancellation.py::test_speculative_quorum_run_completes PASSED
# tests/test_speculative_cancellation.py::test_adversarial_late_result_from_cancelled_node_is_rejected PASSED
# tests/test_speculative_cancellation.py::test_cancelled_node_result_absent_from_distill_inputs PASSED
# 3 passed in <1.0s
```

No `.env`, credentials, personal memory, or private paths are required. All test identities are synthetic (`proof-run-01`, `quorum-happy`, `quorum-attack`, `quorum-isolation`).

