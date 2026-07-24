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

### Evidence: four baseline capabilities (Part 1) and one honest limitation

**Capability and verification.** Part 1 reproduces the floor: four baseline runtime behaviours — live graph
expansion, a durable-memory round trip, a semantic document query, and an A2A waiting/resume handoff — each
with its prompt, complete ordered event trace, provider/agent assignments, evidence, and final answer.
Reproduced 18 July 2026 on this branch (`feat/speculative-completion-quorum`) against a live `glc_v3` gateway
on `:8111`, using the branch's local backend: `OllamaNomicEmbedder` (`nomic-embed-text`) for memory embeddings
and heading-fallback segmentation (`S13_LIVE_SEMANTIC_CHUNKING=0`). Synthetic identities `tenant_id=s13-proof`,
`user_id=rohan-proof`. `uv run pytest -q` produced `57 passed, 1 warning`. The non-browser benchmark completed
12 of 14 HTTP runs; it does not score answer correctness or completeness. Cases 1, 2, and 4 reproduce fully on
this backend; **case 3's semantic indexing is blocked in this environment by an Ollama runner bug** (documented
in case 3), which is exactly why the sibling gateway-embedding backend exists. Every model-backed node used
provider `gemini_1` and model `gemini-2.5-flash`.

**1 — Live expansion.** Exact request:

```json
{"tenant_id": "s13-proof", "project_id": "parallel-research", "user_id": "rohan-proof",
 "prompt": "Find the populations of London, Paris, Berlin and tell me which two are closest in size."}
```

Graph nodes were `search_1`, `search_2`, `search_3`, `distill`, and `answer`. Edges were each search to
`distill`, each search to `answer`, and `distill → answer`. The graph expanded to `distill` only after all
three parallel searches landed; `search_1` completed first here, demonstrating out-of-launch-order execution.
Complete ordered trace:

```text
1  run_started
2  graph_patched(add=[search_1, search_2, search_3], reason="first frontier selected for parallel_search")
3  task_started(search_1, researcher)
4  task_started(search_2, researcher)
5  task_started(search_3, researcher)
6  task_succeeded(search_1)
7  graph_patched(add=[], connect=[])
8  task_succeeded(search_3)
9  graph_patched(add=[], connect=[])
10 task_succeeded(search_2)
11 graph_patched(add=[distill], connect=[search_1→distill, search_2→distill, search_3→distill], reason="research evidence landed; specialist synthesis can begin")
12 task_started(distill, distiller)
13 task_succeeded(distill)
14 graph_patched(add=[answer], connect=[distill→answer, search_1→answer, search_2→answer, search_3→answer], reason="specialist synthesis completed")
15 task_started(answer, answer_with_evidence)
16 task_succeeded(answer)
17 graph_patched(finish=true, reason="grounded answer produced")
```

Assignments: `search_1/2/3` = agent/skill `researcher`, `distill` = agent/skill `distiller`, and `answer` =
agent/skill `answer_with_evidence`; all five used `gemini_1` / `gemini-2.5-flash`. Evidence: `distill`
produced `London 9,188,200; Paris 2,059,821; Berlin 3,775,697; Berlin and Paris are closest in size`, while
`answer` reported `evidence_count=10`. Final answer exactly as delivered:

```text
The populations of the cities, estimated for 2026, are:
*   **London:** 9,188,200 [https://worldpopulationreview.com/cities/united-kingdom/london]
*   **Paris:** 2,059,821 [https://worldpopulationreview.com/cities/france/paris]
*   **Berlin:** 3,775,697 [https://worldpopulationreview.com/cities/germany/berlin]

Berlin and Paris are closest in size [graph://run-0f056eecbf9c/distill].
```

**2 — Durable-memory round trip.** The write and read were separate runs in the same persisted SQLite
scope (`project_id=birthday`). Exact write prompt:

```text
My mom's birthday is 15 May 2026. Remember that and give me a calendar reminder for two weeks before and on the day.
```

Write graph nodes were `recall`, `remember`, `reminder`, and `answer`; edges were `recall → answer`,
`remember → reminder`, `remember → answer`, and `reminder → answer`. Complete ordered write trace:

```text
18 run_started
19 graph_patched(add=[recall, remember], reason="first frontier selected for birthday_reminder")
20 task_started(recall, memory_recall)
21 task_started(remember, remember_explicit_fact)
22 task_succeeded(recall)          # hits=[] — the scope was empty before this write
23 graph_patched(add=[], connect=[])
24 task_succeeded(remember)        # record_id=mem_9736af468652404a80e4e18830f6efad
25 graph_patched(add=[reminder], connect=[remember→reminder], reason="explicit fact is durable; create calendar artifacts")
26 task_started(reminder, calendar_writer/create_reminder)
27 task_succeeded(reminder)
28 graph_patched(add=[answer], connect=[recall→answer, remember→answer, reminder→answer], reason="calendar reminder artifacts are ready")
29 task_started(answer, answer_with_evidence)
30 task_succeeded(answer)
31 graph_patched(finish=true, reason="grounded answer produced")
```

Safe rendering of the write final answer (the two calendar artifacts are machine-local `.ics` file URIs,
redacted rather than committed):

```text
You told me that your mom's birthday is 15 May 2026 [api://agent/runs].

I have created calendar reminders for you:
*   One for two weeks before her birthday (May 1, 2026)
*   One for her birthday (May 15, 2026)
[<machine-local .ics artifact URIs redacted>]
```

Exact read prompt in the later run: `When is mom's birthday?` The read graph contained `recall → answer`.
Complete ordered read trace:

```text
32 run_started
33 graph_patched(add=[recall], reason="first frontier selected for memory")
34 task_started(recall, memory_recall)
35 task_succeeded(recall)          # returns mem_9736af468652404a80e4e18830f6efad and its episode mem_99793be6c51745f89aefb1397e179354
36 graph_patched(add=[answer], connect=[recall→answer], reason="authorized retrieval completed")
37 task_started(answer, answer_with_evidence)
38 task_succeeded(answer)
39 graph_patched(finish=true, reason="grounded answer produced")
```

Assignments in the write run: `recall` = agent/skill `memory_recall`, `remember` = agent/skill
`remember_explicit_fact`, and `reminder` = agent `calendar_writer` / skill `create_reminder`, all with no
model provider; `answer` = `answer_with_evidence` on `gemini_1` / `gemini-2.5-flash`. The read used
`memory_recall` with no provider and `answer_with_evidence` on the same Gemini route. This run used a fresh
scope: the write-run recall returned `hits=[]`, so the round trip is established unambiguously by the newly
written fact record `mem_9736af468652404a80e4e18830f6efad` reappearing in the later run's recall results. Read
final answer (artifact URIs redacted):

```text
Mom's birthday is 15 May 2026 [api://agent/runs].
```

**3 — Semantic document query (blocked in this environment).** Exact prompt:

```text
Index the file papers/attention.txt and tell me what the three key contributions of the Transformer architecture are according to this paper.
```

On this branch's local backend the run terminates with `status=completed`, but the semantic index does **not**
build: `index_file` fails while embedding the prepared abstract, so no `recall`/`distill` stage is reached.
Complete ordered trace:

```text
40 run_started
41 graph_patched(add=[index_file], reason="first frontier selected for index_file")
42 task_started(index_file, index_file)
43 task_failed(index_file)   # error: "HTTPError: HTTP Error 500: Internal Server Error"
44 graph_patched(add=[answer], reason="work ended with a visible failure; explain it")
45 task_started(answer, answer_with_evidence)
46 task_succeeded(answer)
47 graph_patched(finish=true, reason="grounded answer produced")
```

Assignments: `index_file` = agent/skill `index_file` (deterministic node, no provider, state `failed`);
`answer` = agent/skill `answer_with_evidence` on `gemini_1` / `gemini-2.5-flash`. Root cause (reproducible,
not intermittent): Ollama 0.13.0's `nomic-embed-text` runner returns `500 {"error":"do embedding request: …
EOF"}` when embedding a chunk above ~130 words of varied text; embedding ≤120-word text and the short facts of
case 2 succeed. Heading-fallback segmentation (`S13_LIVE_SEMANTIC_CHUNKING=0`) emits each arxiv abstract as a
single ~180–290-word chunk, so every corpus file trips the crash. The floor's default `phi4` topic segmenter
(`S13_LIVE_SEMANTIC_CHUNKING=1`, a ~9 GB pull) splits abstracts into smaller chunks, and the sibling
`feature/gemini-gateway-backends` backend (Gemini embeddings via glc_v3) sidesteps the local runner entirely —
either makes this case pass. `answer` honestly reported the failure rather than fabricating contributions:

```text
I was unable to access or process the file `papers/attention.txt` due to an internal server error
(HTTP Error 500). Therefore, I cannot tell you what the three key contributions of the Transformer
architecture are according to this paper.
```

**4 — A2A waiting/resume.** Exact prompt: `Slow remote report: explain in two lines why an agent card is
not permission to access local memory.` The graph had one node, `remote_specialist`, and no edges. It parked
the node on Agent Card *Remote architecture specialist* v1.0.0 (`GRPC grpc://127.0.0.1`) and resumed it only
after the trusted transport event. Complete ordered trace:

```text
1 run_started
2 graph_patched(add=[remote_specialist], wait=[remote_specialist], reason="delegate only the bounded architecture question")
3 a2a_task_completed(remote_specialist, state=COMPLETED)
4 graph_patched(resume=[remote_specialist], reason="official A2A subscription completed")
5 run_resumed
6 task_started(remote_specialist, remote-a2a-architecture-specialist/a2a_result)
7 task_succeeded(remote_specialist)
8 graph_patched(finish=true, reason="validated remote artifact joined the graph")
```

Assignment: `remote_specialist` = agent `remote-a2a-architecture-specialist`, skill `a2a_result`, over
official gRPC from the `a2a` SDK; it had no local model provider because the validated remote artifact was
the result. Evidence: `initial_graph.finished=false`, `waiting=[remote_specialist]`; the remote task returned
state `TASK_STATE_COMPLETED` with artifact `result-273db90e-980d-42f2-a533-77ba91a5b811`; then
`resumed_graph.finished=true`, `executed=[remote_specialist]`. Final answer:

```text
An Agent Card advertises capabilities and transports; it grants no local-memory authority.
The coordinator must send only explicitly authorized task context and validate the returned artifact.
```

**Honest limitation the trace exposed.** `status=completed` / `finish=true` means the graph terminated,
**not** that the objective was met. Case 3 above reports `status=completed` even though `index_file` failed
and the question was never answered; the non-browser benchmark likewise counted 12 of 14 runs as "completed",
including runs whose `index_file` or `fetch_1` nodes failed and whose answer is only a graceful apology.
Separately, the expansion answer is non-deterministic: one earlier run truncated mid-sentence after
`**London:** 9,138,835 (estimated for 2025` and never named the closest pair, while the trace still emitted
`finish=true`. So the executor validates graph structure and evidence grounding, but has no answer-completeness
or task-success gate — a terminated graph is not a solved task.

**Fresh-checkout reproduction.** Start Ollama and a configured sibling `glc_v3` on `:8111`, then serve
S13Code:

```bash
# Terminal 1
ollama serve
ollama pull nomic-embed-text

# Terminal 2 (S13Code)
uv sync --locked --dev
uv run pytest -q                              # 57 passed, 1 warning
export GLC_BASE_URL=http://127.0.0.1:8111 S13_GATEWAY_PROVIDER=gemini
export S13_LIVE_SEMANTIC_CHUNKING=0 S13_SANDBOX_ROOT="$PWD/sandbox"
uv run s13code serve                          # serves :8113
```

In a separate terminal, drive the sibling S13Proof harness against the running service:

```bash
cd ../S13Proof
uv sync --locked
uv run python run_benchmark.py --base-url http://127.0.0.1:8113 --output benchmark.md
uv run python run_a2a_proof.py --output a2a-proof.json
```

Cases 1, 2, and 4 complete on this local backend. Case 3's corpus-indexing cases fail on the Ollama runner bug
described above; to make them pass, use a newer Ollama, or `ollama pull phi4` with
`S13_LIVE_SEMANTIC_CHUNKING=1`, or the sibling gateway-embedding backend. `benchmark.json`/`benchmark.md` and
`a2a-proof.json` retain the raw responses, may contain provider text or machine-local paths, and must be
reviewed and kept out of commits, as required above.

## License

MIT. See `LICENSE`.
