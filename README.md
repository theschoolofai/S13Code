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

**Capability.** The graph now plans from the prompt instead of from a table of regexes.
`ConstrainedGraphPatchPlanner` shipped complete but unreachable: with `S13_PLANNER_LLM=1`
every planning event fell back to `DeterministicPlanner`, so every run was routed by
`_work_intent`, whose branches match fixed keywords. One branch hardcodes a city, so asking
about Paris searched Tokyo and the run still reported success. Four defects were stacked,
each hidden by the one above it: the model returns JSON inside a markdown fence and the
parser called `json.loads` on the raw reply; the shared 700 token budget is too small for a
patch and a reasoning model bills thinking against it, so replies arrived cut in half; a
well formed but illegal patch raised `GraphMutationError` inside the executor, past the
fallback's reach; and no rule told the model how a run ends. You can now ask something the
skill registry never anticipated and get a graph built for that question, with every
planning decision recorded in the trace.

**Exact request.** Synthetic identities only.

```bash
export GLC_BASE_URL=http://127.0.0.1:8111
export S13_GATEWAY_PROVIDER=gemini
export S13_SANDBOX_ROOT="$PWD/sandbox"
export S13_PLANNER_LLM=1          # off by default, previously undocumented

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

**Graph and ordered event trace.** Same prompt, same build, planner off then on. Both runs
completed. The prompt matches no `_work_intent` branch, so the router falls through to
memory and never researches anything.

| | before | after |
|---|---|---|
| planner | `deterministic` every event | `llm` every event, no fallback |
| nodes | `recall`, `answer` | `search_dates`, `answer` |
| edges | `[["recall","answer"]]` | `[["search_dates","answer"]]` |

```
run_started -> graph_patched -> task_started -> task_succeeded
            -> graph_patched -> task_started answer -> task_succeeded answer -> graph_patched
```

Both runs share that shape. What differs is who chose the nodes, which the patch reasons
show. Before they are string constants from the if/elif chain, after the model writes them:

```
before  "first frontier selected for memory"
after   "Search for the completion dates of both the Eiffel Tower and the Statue of Liberty."
```

**Actual final result.** Before, answered from unsourced recall and cut off mid year by the
token budget: `"The Statue of Liberty is older than the Eiffel Tower. Completed in France in 1"`.

After, researched first and complete: the Statue of Liberty was dedicated 28 October 1886,
the Eiffel Tower completed in 1889, and Gustave Eiffel built the statue's frame before
starting the tower.

**Evidence and provider/agent assignments.** The model chose the query
`"completion date Eiffel Tower vs Statue of Liberty"` and the researcher retrieved
`en.wikipedia.org/wiki/Statue_of_Liberty` plus two comparison pages.

| node | agent | provider / model |
|---|---|---|
| `search_dates` | `researcher` | `gemini_4` / `gemini-flash-latest` |
| `answer` | `formatter` | `gemini_4` / `gemini-flash-latest` |

Planning is attributed too. `trace.planner_decisions` holds one entry per event, so a run
that silently degraded is visible instead of inferred.

**The adversarial failure and its fix.** The attack is the brief's malformed model patch,
and the boundary failed it twice.

First, a reply that is not JSON. Every event raised
`JSONDecodeError: Expecting value: line 1 column 1 (char 0)` because the reply starts with a
backtick. The fallback caught it, so the degradation was invisible: the answer looked fine,
it was just about the wrong city. The fix asks the gateway for
`response_format={"type": "json_object"}`, which `glc_v3` already supported and `S13Code`
never used, and tolerates a fence anyway.

Second, a patch that parses but is illegal. The model proposed `wait` on a running node.
The shape was valid so the parser passed it, then `GraphStore.apply_patch` raised inside the
executor where no fallback can catch it and the run died with a 500. `_check_against` now
mirrors the store's rules against the live snapshot first, so an illegal patch degrades
instead of ending the run.

`tests/test_adaptive_planner.py` has 21 tests. The `test_before_fix_*` cases drive the
original parsing path so the defect stays reproducible. Also refused: a forbidden tool role,
a filesystem path as a node id, a shell command in an extra key, a research node with no
search string, and a truncated reply.

**Track invariants.** Both are proved for nodes the model names, which is the path this
change adds.

- *Future nodes do not exist before their inputs.* The test snapshots the graph from inside
  the running `search` worker and asserts `answer` is absent, then present with its edge
  once the outcome lands.
- *Cancelled work does not leak a late result.* The test cancels a model proposed branch
  mid flight and offers its result a moment later. `record_outcome` only updates rows still
  running, so it is refused and the node keeps no result.

**Reproduce from a fresh checkout.**

```bash
uv sync
uv run ruff check .
uv run pytest -q                          # 65 passed

# live: start glc_v3 on 8111 and Ollama, then run the request above
uv run s13code serve                      # planner off
S13_PLANNER_LLM=1 uv run s13code serve    # planner on
```

Compare `trace.planner` and `trace.planner_decisions` between the two.

**Honest limitations.** On broad multi part prompts the planner still proposes overlapping
research, because it judges sufficiency from a 240 character excerpt per node. A Paris run
produced four similar weather searches before settling and could not be finished end to end
once the provider's daily free tier cap was reached. Node `input` is not schema constrained,
since task input is free form by contract, so the strict parser stays the only authority on
shape.

## License

MIT. See `LICENSE`.
