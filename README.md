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

### Evidence: speculative completion quorum with evidence isolation

**Capability.** A user can ask the runtime to triple-check one objective. The graph launches three redundant
researchers, accepts the first two successful completions, durably cancels the remaining worker, and only then
creates a synthesis node. This is a completion quorum, not a claim that the two results agree. The synthesis and
answer tasks can consume only their graph ancestors, so an unrelated or late result cannot enter their evidence.

**Exact request.** This synthetic request was run against the local service on 18 July 2026:

```json
{
  "tenant_id": "readme-proof",
  "project_id": "speculative-quorum",
  "user_id": "synthetic-user",
  "agent_id": "assistant",
  "prompt": "Triple-check the population of Pune."
}
```

**Graph and ordered event trace.** The completed graph contained `spec_1 → distill`, `spec_2 → distill`,
and `distill → answer`. `spec_3` had state `cancelled` and `result=null`. The complete ordered trace was:

```text
1  run_started
2  graph_patched(add=[spec_1, spec_2, spec_3], reason="first frontier selected for speculative_quorum")
3  task_started(spec_1, researcher)
4  task_started(spec_2, researcher)
5  task_started(spec_3, researcher)
6  task_succeeded(spec_1)
7  graph_patched(add=[], connect=[], cancel=[])
8  task_succeeded(spec_2)
9  task_cancelled(spec_3, was_running=true)
10 graph_patched(add=[distill], connect=[spec_1→distill, spec_2→distill], cancel=[spec_3])
11 task_started(distill, distiller)
12 task_succeeded(distill)
13 graph_patched(add=[answer], connect=[distill→answer])
14 task_started(answer, answer_with_evidence)
15 task_succeeded(answer)
16 graph_patched(finish=true, reason="grounded answer produced")
```

The first event that mentions `distill` is sequence 10, after both winner outcomes. There is no
`task_succeeded(spec_3)` event after its durable cancellation.

**Actual final result.** The live answer was:

> The population of Pune for 2026 has conflicting estimates.
>
> - One estimate for Pune's 2026 population is 7,888,467. This estimate is based on India census city
>   counts via CityPopulation fallback access and World Population Review Internal Projections. In 1991,
>   the population was 2,493,987. Pune has experienced a growth of 230,326 in the last year, representing
>   a 3.01% annual change [https://worldpopulationreview.com/cities/india/pune].
> - Another estimate for Pune's 2026 population is 5,945,000
>   [https://citypopulationdata.com/city/pune-india].

**Evidence and assignments.** `spec_1` and `spec_2` used agent/skill `researcher`; `distill` used
agent/skill `distiller`; and `answer` used `answer_with_evidence`. All four completed nodes used provider
`gemini_1` and model `gemini-2.5-flash`. `spec_3` was cancelled with no result, provider, or model. The answer
reported seven bounded evidence items and honestly retained the two conflicting population estimates.

**Adversarial failure and fix.** The Part 3 attack targets the new evidence-isolation claim. It constructs the
exact quorum lineage with `spec_1` and `spec_2` connected as winners while a succeeded, unconnected `spec_3`
contains `POISONED successful non-winner evidence`. With `_scoped_result_nodes` temporarily reduced to the
legacy `return graph.nodes` aggregation, the exact adversarial test produced this red result (key output shown
verbatim):

```text
$ uv run pytest -q tests/test_s13_nonbrowser_regressions.py::test_speculative_quorum_successful_non_winner_is_excluded_from_downstream_evidence
F                                                                        [100%]
E       AssertionError: assert {'distill', '..._2', 'spec_3'} == {'spec_1', 'spec_2'}
E         Extra items in the left set:
E         'spec_3'
E         'distill'
E         Use -v to get more diff
FAILED tests/test_s13_nonbrowser_regressions.py::test_speculative_quorum_successful_non_winner_is_excluded_from_downstream_evidence
1 failed in 0.22s
```

The failure proves that graph edges alone did not isolate evidence: the poisoned non-winner reached the
distiller's input set. Restoring ancestor-scoped aggregation and running the identical attack produced:

```text
$ uv run pytest -q tests/test_s13_nonbrowser_regressions.py::test_speculative_quorum_successful_non_winner_is_excluded_from_downstream_evidence
.                                                                        [100%]
1 passed in 0.21s
```

The fixed test also verifies that `answer` receives only transitive ancestors: `spec_1`, `spec_2`, and
`distill`. Separately, `test_same_tick_poisoned_loser_result_never_enters_durable_graph` makes all workers
finish in one event-loop turn and proves the cancelled `spec_3` payload is absent from node state, planner calls,
and the SQLite journal. That late-result rejection is an existing executor safety primitive used by this
extension; the red/green Part 3 fix is the new ancestor-scoped evidence contract. The HTTP regression proves
both protections hold together and that poison is absent from the distiller and answer prompts.

**Fresh-checkout reproduction.** Start Ollama and a configured sibling `glc_v3`, then run S13Code and submit
the request:

```bash
# Terminal 1:
ollama serve

# Terminal 2:
ollama pull nomic-embed-text
cd ../glc_v3
uv sync --locked --dev
set -a
source .env
set +a
uv run glc serve

# Terminal 3, from S13Code:
uv sync --locked --dev
export GLC_BASE_URL=http://127.0.0.1:8111
export S13_GATEWAY_PROVIDER=gemini
export S13_SANDBOX_ROOT="$PWD/sandbox"
export S13_MAX_WORKERS=4
uv run s13code serve

curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{"tenant_id":"readme-proof","project_id":"speculative-quorum","user_id":"synthetic-user","agent_id":"assistant","prompt":"Triple-check the population of Pune."}'

uv run pytest -q s13code/core/live_graph/tests/test_quorum.py \
  tests/test_s13_nonbrowser_regressions.py -k 'quorum or ancestor'
uv run ruff check .
uv run pytest -q
```

## License

MIT. See `LICENSE`.
