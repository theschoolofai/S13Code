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

### Evidence: four live capabilities and one honest limitation

**Capability and verification.** A user can drive four distinct runtime behaviours and inspect each
prompt, graph, complete ordered event trace, provider/agent assignment, evidence, and final answer: live
graph expansion, a durable-memory round trip, a semantic document query, and an A2A waiting/resume handoff.
Verified 18 July 2026 against a live `glc_v3` gateway with `S13_EMBEDDER=gateway` and synthetic identities
(`tenant_id=s13-proof`, `user_id=rohan-proof`). `uv run pytest -q` produced `60 passed, 1 warning`. The
non-browser harness received 14 completed HTTP runs out of 14; it does not score answer correctness or
completeness. Every model-backed node in the four retained cases used provider `gemini_1` and model
`gemini-2.5-flash`.

**1 — Live expansion.** Exact request:

```json
{"tenant_id": "s13-proof", "project_id": "parallel-research", "user_id": "rohan-proof",
 "prompt": "Find the populations of London, Paris, Berlin and tell me which two are closest in size."}
```

Graph nodes were `search_1`, `search_2`, `search_3`, `distill`, and `answer`. Edges were each search to
`distill`, each search to `answer`, and `distill → answer`. The graph expanded from the three parallel
search outcomes after all three arrived; `search_3` still completed first, demonstrating out-of-launch-order
execution. Complete ordered trace:

```text
337 run_started
338 graph_patched(add=[search_1, search_2, search_3], reason="first frontier selected for parallel_search")
339 task_started(search_1, researcher)
340 task_started(search_2, researcher)
341 task_started(search_3, researcher)
342 task_succeeded(search_3)
343 graph_patched(add=[], connect=[], reason="")
344 task_succeeded(search_1)
345 graph_patched(add=[], connect=[], reason="")
346 task_succeeded(search_2)
347 graph_patched(add=[distill], connect=[search_1→distill, search_2→distill, search_3→distill])
348 task_started(distill, distiller)
349 task_succeeded(distill)
350 graph_patched(add=[answer], connect=[distill→answer, search_1→answer, search_2→answer, search_3→answer])
351 task_started(answer, answer_with_evidence)
352 task_succeeded(answer)
353 graph_patched(finish=true, reason="grounded answer produced")
```

Assignments: `search_1/2/3` = agent/skill `researcher`, `distill` = agent/skill `distiller`, and `answer` =
agent/skill `answer_with_evidence`; all five used `gemini_1` / `gemini-2.5-flash`. Evidence: `distill`
produced `London 9,800,000; Paris 2,059,821; Berlin 3,775,697; Paris and Berlin are closest in size`, while
`answer` reported `evidence_count=10`. Final answer exactly as delivered:

```text
The populations of the cities are:
*   **London:** 9,800,000 (as of September
```

**2 — Durable-memory round trip.** The write and read were separate runs in the same persisted SQLite
scope (`project_id=birthday`). Exact write prompt:

```text
My mom's birthday is 15 May 2026. Remember that and give me a calendar reminder for two weeks before and on the day.
```

Write graph nodes were `recall`, `remember`, `reminder`, and `answer`; edges were `recall → answer`,
`remember → reminder`, `remember → answer`, and `reminder → answer`. Complete ordered write trace:

```text
234 run_started
235 graph_patched(add=[recall, remember], reason="first frontier selected for birthday_reminder")
236 task_started(recall, memory_recall)
237 task_started(remember, remember_explicit_fact)
238 task_succeeded(recall)
239 graph_patched(add=[], connect=[], reason="")
240 task_succeeded(remember, record_id=mem_437c9ea74b62449faa223979ebbad88e)
241 graph_patched(add=[reminder], connect=[remember→reminder], reason="explicit fact is durable; create calendar artifacts")
242 task_started(reminder, calendar_writer/create_reminder)
243 task_succeeded(reminder)
244 graph_patched(add=[answer], connect=[recall→answer, remember→answer, reminder→answer])
245 task_started(answer, answer_with_evidence)
246 task_succeeded(answer)
247 graph_patched(finish=true, reason="grounded answer produced")
```

Safe rendering of the write final answer (the provider response stopped inside a machine-local artifact URI,
which is redacted rather than committed):

```text
You told me that your mom's birthday is 15 May 2026 [api://agent/runs].

I have created calendar reminders for two weeks before (May 1, 2026) and on the day of her birthday
(May 15, 2026) [run://run-0ad50a4fc102/answer, <machine-local file URI redacted; response truncated here>
```

Exact read prompt in the later run: `When is mom's birthday?` The read graph contained `recall → answer`.
Complete ordered read trace:

```text
248 run_started
249 graph_patched(add=[recall], reason="first frontier selected for memory")
250 task_started(recall, memory_recall)
251 task_succeeded(recall, includes_record_id=mem_437c9ea74b62449faa223979ebbad88e)
252 graph_patched(add=[answer], connect=[recall→answer], reason="authorized retrieval completed")
253 task_started(answer, answer_with_evidence)
254 task_succeeded(answer)
255 graph_patched(finish=true, reason="grounded answer produced")
```

Assignments in the write run: `recall` = agent/skill `memory_recall`, `remember` = agent/skill
`remember_explicit_fact`, and `reminder` = agent `calendar_writer` / skill `create_reminder`, all with no
model provider; `answer` = `answer_with_evidence` on `gemini_1` / `gemini-2.5-flash`. The read used
`memory_recall` with no provider and `answer_with_evidence` on the same Gemini route. The reused scope already
contained an older duplicate fact (`mem_c68a2ac41a2f460baa6f4d93b6139da7`), so scope cleanliness is not the
proof. The round trip is established by the newly written record ID
`mem_437c9ea74b62449faa223979ebbad88e` reappearing in the later run's recall results. Read final answer:

```text
Mom's birthday is 15 May 2026 [api://agent/runs].
```

**3 — Semantic document query (gateway embeddings).** Exact prompt:

```text
Index the file papers/attention.txt and tell me what the three key contributions of the Transformer architecture are according to this paper.
```

Graph nodes were `index_file`, `recall`, `distill`, and `answer`; edges were `index_file → recall`,
`recall → distill`, `distill → answer`, `index_file → answer`, and `recall → answer`. Complete ordered trace:

```text
276 run_started
277 graph_patched(add=[index_file], reason="first frontier selected for index_file")
278 task_started(index_file, index_file)
279 task_succeeded(index_file)
280 graph_patched(add=[recall], connect=[index_file→recall], reason="file is indexed; retrieval can now inspect it")
281 task_started(recall, memory_recall)
282 task_succeeded(recall)
283 graph_patched(add=[distill], connect=[recall→distill], reason="retrieved paper evidence is ready for extraction")
284 task_started(distill, paper_distiller/distiller)
285 task_succeeded(distill)
286 graph_patched(add=[answer], connect=[distill→answer, index_file→answer, recall→answer])
287 task_started(answer, answer_with_evidence)
288 task_succeeded(answer)
289 graph_patched(finish=true, reason="grounded answer produced")
```

Assignments: `index_file` = agent/skill `index_file` and `recall` = agent/skill `memory_recall`, both
deterministic graph nodes with no node-level provider; `distill` = agent `paper_distiller` / skill
`distiller`, and `answer` = agent/skill `answer_with_evidence`, both on `gemini_1` /
`gemini-2.5-flash`. Separately, `index_file` used gateway-backed Gemini embedding and segmentation calls
because `S13_EMBEDDER=gateway`, `S13_EMBED_PROVIDER=gemini`, and `S13_SEGMENTER=gateway`; no local Ollama
backend was used. Evidence: the index manifest recorded `chunks=2`, `preprocessing=arxiv_abstract_page`,
`source_words=898`, `indexed_words=213`, and `excluded_words=685`; recall returned the Abstract chunk from
`file://…/sandbox/papers/attention.txt`. Complete final answer, with only the machine-specific source prefix
normalized:

> According to the paper "Attention Is All You Need" (`file://…/sandbox/papers/attention.txt`), the three
> key contributions of the Transformer architecture are:
>
> 1. **Superior in quality**: The models are shown to be superior in quality on machine translation tasks.
> 2. **More parallelizable**: The architecture is more parallelizable.
> 3. **Requires significantly less time to train**: The models require significantly less time to train.

**4 — A2A waiting/resume.** Exact prompt: `Slow remote report: explain in two lines why an agent card is
not permission to access local memory.` The graph had one node, `remote_specialist`, and no edges. It parked
the node on Agent Card *Remote architecture specialist* v1.0.0 (`GRPC grpc://127.0.0.1`) and resumed it only
after the trusted transport event. Complete ordered trace:

```text
9  run_started
10 graph_patched(add=[remote_specialist], wait=[remote_specialist], reason="delegate only the bounded architecture question")
11 a2a_task_completed(remote_specialist, state=COMPLETED)
12 graph_patched(resume=[remote_specialist], reason="official A2A subscription completed")
13 run_resumed
14 task_started(remote_specialist, remote-a2a-architecture-specialist/a2a_result)
15 task_succeeded(remote_specialist)
16 graph_patched(finish=true, reason="validated remote artifact joined the graph")
```

Assignment: `remote_specialist` = agent `remote-a2a-architecture-specialist`, skill `a2a_result`, over
official gRPC from the `a2a` SDK; it had no local model provider because the validated remote artifact was
the result. Evidence: `initial_graph.finished=false`, `waiting=[remote_specialist]`, then
`resumed_graph.finished=true`, `executed=[remote_specialist]`. Final answer:

```text
An Agent Card advertises capabilities and transports; it grants no local-memory authority.
The coordinator must send only explicitly authorized task context and validate the returned artifact.
```

**Honest limitation the trace exposed.** The runtime has **no answer-completeness gate**: `finish=true`
means the graph terminated, not that the delivered answer answered the question. In the live-expansion run,
the final `answer` string stopped after 77 characters and never stated which cities were closest, yet the run
emitted `graph_patched(finish=true, reason="grounded answer produced")` with `status=completed`. The complete
comparison existed in `distill` but was not carried into the final answer. Re-runs reproduced intermittent
mid-answer truncation, so the executor validates graph structure and evidence grounding but not whether the
synthesized answer is complete.

**Fresh-checkout reproduction.** Start a configured sibling `glc_v3` on `:8111`. Then, in an S13Code
terminal:

```bash
uv sync --locked --dev
uv run pytest -q
export GLC_BASE_URL=http://127.0.0.1:8111 S13_GATEWAY_PROVIDER=gemini
export S13_EMBEDDER=gateway S13_EMBED_PROVIDER=gemini S13_SEGMENTER=gateway
export S13_LIVE_SEMANTIC_CHUNKING=1 S13_SANDBOX_ROOT="$PWD/sandbox"
uv run s13code serve                       # serves :8113
```

In a separate terminal, use the sibling S13Proof checkout against the running service:

```bash
cd ../S13Proof
uv sync --locked
uv run python run_benchmark.py --base-url http://127.0.0.1:8113 --output benchmark.md
uv run python run_a2a_proof.py --output a2a-proof.json
```

`benchmark.json` and `benchmark.md` retain all 14 non-browser responses, including `populations`,
`birthday_write`, `birthday_read`, and `attention_index`; `a2a-proof.json` retains the waiting/resume case.
These generated evidence files may contain provider responses or local paths and must be reviewed and kept
out of commits, as required above.

## License

MIT. See `LICENSE`.
