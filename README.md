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

### Live graph track: an adaptive planner that had never run

**Capability.** The live graph now plans from the prompt instead of from a table of
regexes. `ConstrainedGraphPatchPlanner` shipped complete but unreachable: enabling
`S13_PLANNER_LLM=1` made every planning event fall back to `DeterministicPlanner`, so
every run was routed by `_work_intent`, whose branches match fixed keywords — one of them
hardcodes the benchmark's own city, so asking about Paris searched Tokyo. Four defects
were stacked, each hidden by the one above it: the model returns JSON inside a markdown
fence and the parser called `json.loads` on the raw reply; the shared 700-token budget is
too small for a patch, and a reasoning model spends part of it thinking, so replies
arrived cut in half; a well-formed but illegal patch raised `GraphMutationError` inside
the executor, past the fallback's reach, ending the run; and no rule told the model how a
run terminates, so it researched forever and returned nothing. A user can now ask a
question the skill registry never anticipated and get a graph built for that question,
with each planning decision — model-authored or fallen back, and why — recorded in the
run trace.

**Exact request.** Synthetic identities only.

```bash
export GLC_BASE_URL=http://127.0.0.1:8111
export S13_GATEWAY_PROVIDER=gemini
export S13_SANDBOX_ROOT="$PWD/sandbox"
export S13_PLANNER_LLM=1          # off by default; previously undocumented

curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "course",
    "project_id": "s13",
    "user_id": "student-01",
    "agent_id": "assistant",
    "prompt": "Which is older, the Eiffel Tower or the Statue of Liberty?"
  }'
```

**Graph and ordered event trace.** Same prompt, same build, planner off then on. The
prompt matches no `_work_intent` branch, so the deterministic router falls through to
memory recall and never researches anything.

| | before (`S13_PLANNER_LLM` unset) | after (`S13_PLANNER_LLM=1`) |
|---|---|---|
| run | `run-e9b59e94f6fb` | `run-45fe78786078` |
| planner | `deterministic` on every event | **`llm` on every event, no fallback** |
| nodes | `recall` → `answer` | `search_dates` → `answer` |
| edges | `[["recall","answer"]]` | `[["search_dates","answer"]]` |

```
before                                  after
 337 run_started      -                  329 run_started      -
 338 graph_patched    -                  330 graph_patched    -
 339 task_started     recall              331 task_started     search_dates
 340 task_succeeded   recall              332 task_succeeded   search_dates
 341 graph_patched    -                  333 graph_patched    -
 342 task_started     answer              334 task_started     answer
 343 task_succeeded   answer              335 task_succeeded   answer
 344 graph_patched    -                  336 graph_patched    -
```

The `graph_patched` reasons show what changed. Before, they are string constants compiled
into the if/elif chain; after, they are written by the model about this question:

```
before  'first frontier selected for memory'  /  'authorized retrieval completed'
after   'Search for the completion dates of both the Eiffel Tower and the Statue of Liberty.'
```

**Actual final result.** Before, the runtime answered from unsourced model recall and the
reply was cut off mid-year by the token budget:

```
The **Statue of Liberty** is older than the Eiffel Tower.
* **Statue of Liberty:** Completed in France in 1
```

After, the planner commissioned a search first and the answer is complete and dated:

```
Based on the provided information, **the Statue of Liberty is older than the Eiffel Tower**.
* Statue of Liberty: internal construction completed late 1883; dedicated October 28, 1886
* Eiffel Tower: completed 1889 for the Exposition Universelle
Gustave Eiffel supervised the internal metal framework for the Statue of Liberty prior to
beginning construction on the Eiffel Tower.
```

**Evidence and provider/agent assignments.** The model chose the query
`"completion date Eiffel Tower vs Statue of Liberty"`; the researcher role retrieved:

- `https://en.wikipedia.org/wiki/Statue_of_Liberty`
- `https://kidadl.com/facts/history-geography-social-studies/eiffel-tower-vs-statue-of-liberty-must-read-facts`
- `https://www.citizendailypost.com/faq/which-is-older-eiffel-tower-or-statue-of-liberty`

| node | agent | provider / model |
|---|---|---|
| `search_dates` | `researcher` | `gemini_4` / `gemini-flash-latest` |
| `answer` | `formatter` | `gemini_4` / `gemini-flash-latest` |

Planning itself is now attributed too. `trace.planner_decisions` carries one entry per
event, so a run that silently degraded is visible rather than inferred:

```json
[{"mode": "llm", "provider": "gemini_4", "model": "gemini-flash-latest", "event": 329},
 {"mode": "llm", "provider": "gemini_4", "model": "gemini-flash-latest", "event": 332},
 {"mode": "llm", "provider": "gemini_4", "model": "gemini-flash-latest", "event": 335}]
```

**The adversarial failure and its fix.** The attack is the brief's *malformed model patch*,
and the boundary failed it in two distinct ways.

*Failure one — a well-formed reply that is not JSON.* Every planning event raised
`JSONDecodeError: Expecting value: line 1 column 1 (char 0)`, because the reply begins with
a backtick. The fallback caught it and the run continued on the fixed frontier, so the
degradation was invisible: the answer looked fine, it was simply about the wrong city.
`test_before_fix_a_fenced_reply_is_not_json` and
`test_before_fix_fenced_reply_would_fall_back_without_fence_handling` drive the original
bare-`json.loads` path and reproduce it. The fix asks the gateway for
`response_format={"type": "json_object"}` — a capability `glc_v3` already exposed and
`S13Code` never used — and tolerates a fence if one arrives anyway.

*Failure two — a patch that parses but is illegal.* Once patches arrived intact, the model
proposed `wait` on a node that was already running. The shape was valid, so the strict
parser passed it; `GraphStore.apply_patch` then raised `GraphMutationError` **inside the
executor**, where no fallback can catch it, and the run died with a 500. Shape is not
legality. `_check_against` now mirrors the store's mutation rules against the live snapshot
before the executor sees the patch, so an illegal proposal degrades to the deterministic
frontier instead of ending the run.

`tests/test_adaptive_planner.py` covers both, plus a forbidden tool role, a filesystem path
used as a node id, a shell command smuggled in an extra key, a research node with no search
string (which would have raised `KeyError` inside the worker), and a truncated reply, which
is now refused rather than half-planned because `stop_reason` finally reaches the caller.

**Track invariants, proved on the adaptively planned path.** The graph already guards both;
what was untested is the new path, where nodes are named by a model rather than by the
id-prefixed rules.

*Future nodes do not exist before their inputs.*
`test_a_planned_node_does_not_exist_before_the_outcome_that_earns_it` snapshots the graph
from inside the running `search` worker and asserts `answer` is absent, then asserts it
exists with the edge `search -> answer` once the outcome has landed. The model proposes
`answer` in response to `task_succeeded`, so it cannot precede the evidence that earns it.

*Cancelled work does not leak a late result.*
`test_a_late_result_from_a_cancelled_planned_node_never_lands` cancels a model-proposed
branch while it is running, then offers the outcome it would have produced a moment later.
`GraphStore.record_outcome` updates only rows still in `running`, so the write affects no
rows and raises `GraphMutationError`. The node stays `cancelled` and carries no result.

**Reproduce from a fresh checkout.**

```bash
# 1. deterministic proofs, no provider quota spent
uv sync
uv run ruff check .
uv run pytest -q                     # 65 passed (44 baseline + 21 new)
uv run pytest -q tests/test_adaptive_planner.py

# 2. live run: start glc_v3 on 8111 and Ollama first, then
export GLC_BASE_URL=http://127.0.0.1:8111
export S13_GATEWAY_PROVIDER=gemini
export S13_SANDBOX_ROOT="$PWD/sandbox"
uv run s13code serve                 # planner off: the baseline above

S13_PLANNER_LLM=1 uv run s13code serve   # planner on: the adaptive graph
```

Compare `trace.planner` and `trace.planner_decisions` between the two runs.

**Honest limitations.** The planner still proposes redundant research on broad multi-part
prompts — a Paris run produced four overlapping weather searches before converging — because
sufficiency is judged from a 240-character excerpt per node. Node `input` is not schema
constrained, since task input is free-form by contract; the strict parser remains the only
authority on shape. And because `DeterministicPlanner`'s closing rules match hardcoded node
id prefixes, they cannot recognise an adaptively named frontier; a terminal rule now answers
once every planned task has landed, gated on `S13_PLANNER_LLM` so it cannot alter the
deterministic path, but the two planners remain only loosely joined.

## License

MIT. See `LICENSE`.
