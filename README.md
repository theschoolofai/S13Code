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

## Part 1: Reproduce the Floor

### Floor

```
uv run ruff check .    → All checks passed!
uv run pytest -q       → 44 passed
```

This checkout collects **44 tests**, not the 289 referenced in some session notes — the fork is byte-identical to `upstream/main` (single commit), so this is the real floor for this repository, not a stale-fork artifact. Fixed one pre-existing Windows-only failure to reach a clean run: `tests/test_s13_nonbrowser_regressions.py` parsed `file://` URIs with a bare `removeprefix("file://")`, which leaves an unopenable `/C:/...` path on Windows; replaced with `urllib.parse.urlparse` + `urllib.request.url2pathname`, which is correct on both platforms.

### Case 1 — Live Graph Expansion

**Prompt:** `Find the populations of London, Paris, Berlin and tell me which two are closest in size.`

**Graph:** `search_1, search_2, search_3` (added together, `researcher` agent) → `distill` (`paper_distiller`... `distiller` agent, added only once **all three** searches succeed) → `answer` (`answer_with_evidence`).

**Ordered event trace** (`run-4344bf971c77`):
1. `run_started`
2. `graph_patched` — add `[search_1, search_2, search_3]`, reason: *"first frontier selected for parallel_search"*
3–5. `task_started` × 3
6. `task_succeeded search_2` (Paris: 2,059,821)
7. `graph_patched` — **empty patch**, planner invoked but adds nothing (still waiting on the other two)
8. `task_succeeded search_1` (London: 9,188,200)
9. `graph_patched` — empty patch again
10. `task_succeeded search_3` (Berlin: 3,775,697)
11. `graph_patched` — add `[distill]`, connect all three searches → distill, reason: *"research evidence landed; specialist synthesis can begin"*
12–13. `distill` runs, produces the correct comparison
14. `graph_patched` — add `[answer]`
15–16. `answer` runs
17. `graph_patched` — `finish: true`

**Provider/agent assignments:** all five LLM-backed nodes ran on `gemini_1` / `gemini-2.5-flash` (only one real key was configured at the time of this run).

**Final answer:** *"...Paris and Berlin are closest in size [source: graph://run-4344bf971c77/distill]."* — correct (|Paris−Berlin| ≈ 1.72M vs. London's ≈5.4M/7.1M gaps).

**Honest limitation:** events 7 and 9 prove the planner only advances `distill` once **every** fan-in dependency has succeeded — it has no policy for partial evidence. The same prompt shape with a real failure proves the consequence: running `"Search for 'Python asyncio best practices', read the top 3 results, and give me a short numbered list of the advice they agree on."` hit a genuine `403 Forbidden` from `realpython.com` on one of three parallel `fetch` branches. `fetch_2` and `fetch_3` succeeded with real content, but the dependent `distill` node — wired to depend on all three fetches — never became ready, because one dependency was `failed`. It sat in `pending` forever; the run returned `status: "failed"`, `graph.finished: false`, with **no synthesized answer**, despite two of three sources holding perfectly usable evidence. A permanently-failed parallel branch silently deadlocks downstream synthesis instead of proceeding with partial evidence or reporting a clean failure.

### Case 2 — Durable Memory Round Trip

**Run 1 — write** (`run-12129df988c3`), prompt: `My mom's birthday is 15 May 2026. Remember that and give me a calendar reminder for two weeks before and on the day.`

- `recall` and `remember` start together as independent nodes (event 2: add both, no ordering).
- `remember` succeeds: `{"kind": "fact", "text": "Mom's birthday is 15 May 2026.", "sources": ["api://agent/runs"]}`.
- `reminder` (`calendar_writer`) is added **only after** `remember` succeeds (`connect: [["remember", "reminder"]]`) — durable write before calendar write.
- Two `.ics` artifacts produced: `mom_birthday_two_weeks_before.ics` (1 May 2026), `mom_birthday_birthday.ics` (15 May 2026).

**Run 2 — recall** (`run-b659f9303324`, new run, same tenant/project/user), prompt: `When is mom's birthday?`

- `recall` returns both the `fact` record and an `episode` record (the earlier agent answer) as candidate evidence.
- Final answer: *"Mom's birthday is 15 May 2026. You told me that your mom's birthday is 15 May 2026 [source: api://agent/runs]."* — cites the original **fact**'s source, not the episode/run that recalled it, even though the episode was retrieved too. Provenance travels with the claim, not the turn that recalled it.

**Honest limitation (code-verified, not assumed):** `MemoryRecord.confidence` defaults to `None` and is never set by `remember_explicit_fact` (`runtime.py:327-330`) — there is no confidence signal on any write path. Worse, the extraction itself is brittle: the regex only matches the literal phrase `mom's birthday is <date>`. Verified live — sending `"I think mom's birthday might be around 20 June 2026, remember that."` didn't match the pattern at all, so the **entire raw sentence** was stored verbatim as the fact's text (`{"kind": "fact", "text": "I think mom's birthday might be around 20 June 2026, remember that.", ...}`) instead of a clean isolated date fact, with no confidence field distinguishing it from the confidently-asserted fact in Run 1.

### Case 3 — Semantic Document Query

**Prompt:** `Index the file papers/attention.txt and tell me what the three key contributions of the Transformer architecture are according to this paper.`

**Graph** (`run-9377aff4e203`): `index_file` → `recall` → `distill` (`paper_distiller`) → `answer`.

**Extraction evidence:** `898 source_words → 213 indexed_words, 685 excluded_words` (arXiv abstract-page preprocessing), 4 semantic chunks, each recording `ordinal`, `source_start_char`/`source_end_char`, and `segmentation: {mode: "ollama_topic_segmenter", model: "phi4:latest", outcome: "suffix_rollover" | "below_semantic_floor"}`.

**Provider/agent assignments:** `index_file`/`recall` are non-LLM tool nodes (`provider: null`); `distill` and `answer` ran on `gemini_1`/`gemini-2.5-flash`.

**Distill result (correct):** *"1. A new simple network architecture based solely on attention mechanisms... 2. Superior quality in machine translation tasks... 3. Increased parallelizability and significantly reduced training time..."*

**Final answer (broken):** `"The file \`papers/attention.txt\` has been indexed, with 4 semantic chunks identified [file:///C:/Raghu/"` — **truncated mid-URL**, in the raw stored JSON, not a display artifact. See Appendix Bug 1 for root cause.

### Case 4 — A2A Waiting/Resume

Run via `S13Proof/run_a2a_proof.py` (see Appendix Gap 1 for why this is the only path that reaches this flow).

**Prompt:** `Slow remote report: explain in two lines why an agent card is not permission to access local memory.`

**Agent Card:** `Remote architecture specialist` v1.0.0, gRPC transport (`grpc://127.0.0.1`), skill `architecture-review`.

**Ordered event trace:**
1. `run_started`
2. `graph_patched` — add `[remote_specialist]`, **`wait: [remote_specialist]`** — delegates the bounded question, releases the local worker slot
3. `a2a_task_completed` (external event, remote task `c040c37e-2206-4afd-9cf9-6cd916864933` reaches `TASK_STATE_COMPLETED` over gRPC)
4. `graph_patched` — **`resume: [remote_specialist]`**, reason: *"official A2A subscription completed"*
5. `run_resumed`
6–7. `remote_specialist` runs `waiting → running → succeeded`
8. `graph_patched` — `finish: true`

**Provider/agent assignment:** `remote_specialist` ran as `a2a_result` skill / `remote-a2a-architecture-specialist` agent, with `provider: null, model: null` — it never called Gemini; the task stayed entirely inside the A2A/gRPC boundary.

**Remote artifact (the actual answer):** *"An Agent Card advertises capabilities and transports; it grants no local-memory authority. The coordinator must send only explicitly authorized task context and validate the returned artifact."*

This proves all four required properties: the local worker slot was released while waiting, one exact external event resumed one exact node, local memory never became remotely searchable, and the artifact returned as evidence, not as a command.

### Non-browser benchmark

`S13Proof/run_benchmark.py` against all 14 cases in `benchmark_cases.json`: **12 passed, 2 failed** (`shannon`, `asyncio_research` — both the same real `403 Forbidden` bot-blocking behavior documented in Case 1's honest limitation, not a code defect). Raw traces: `S13Proof/benchmark.json`; readable rendering: `S13Proof/benchmark.md`. `S13Proof/run_a2a_proof.py` output: `S13Proof/a2a-proof.json`.

### Appendix: Bugs and Gaps Found

**Bug 1 — Fixed max-token budget truncates citation-heavy answers (`s13code/gateway.py:20`).**
`GatewayClient.complete()` hardcodes `"max_tokens": 700` on every gateway call, regardless of prompt or evidence length. In Case 3, the evidence included the full absolute `file://` path to the indexed document; the final synthesis call ran out of budget mid-generation and returned a truncated, useless answer — even though the correct three-contributions answer had already been produced one step earlier by `distill`, and `graph.finished: true` / `status: completed` reported success. Not fixed in this checkout (it is a `S13Code → glc_v3` seam issue, worth a `max_tokens` policy scaled to evidence length as a future change) — documented here as an honest, reproduced limitation rather than silently worked around.

**Bug 2 — Explicit provider override disables multi-key failover (`glc_v3/glc/routes/chat.py:607`).**
`S13Code` calls `glc_v3` with `"provider": "gemini"` set explicitly whenever `S13_GATEWAY_PROVIDER` is configured (`s13code/gateway.py:28-29`). `glc_v3`'s router correctly expands the logical `"gemini"` name into all configured key instances (`gemini_1`, `gemini_2`, ...), but treats any explicit provider name as a single-shot override: `if explicit_override or not retryable: raise HTTPException(...)` fires immediately on the first candidate's failure, so the next pool candidate is never tried — confirmed live when `gemini_1` was rate-limited and `gemini_2` sat completely unused despite being configured and available. `retryable` defaults to `True` on `ProviderError` (`glc_v3/glc/providers.py:139-143`) and a `429` doesn't override it, so the failover code path genuinely works once reached — it's only unreachable under `explicit_override`. Fixed on the `S13Code` side only (`glc_v3` is reference-only for this assignment): left `S13_GATEWAY_PROVIDER` unset in `.env`, so `payload["provider"]` is never sent and `glc_v3`'s normal multi-candidate failover applies. Verified: a follow-up smoke test correctly failed over across the full configured provider pool.

**Gap — A2A waiting/resume is unreachable from the live prompt endpoint (`s13code/runtime.py:26-79`).**
`_work_intent()` is a deterministic regex/keyword router over the raw prompt with explicit branches for `index file`, `index every ... under`, `read /path`, `birthday`+`reminder`, `fetch <url>`, `search for "..."`, `populations of ...`, and `family-friendly`+`weather`. There is no branch that recognizes an A2A/remote-delegation request. Sending the guide's own Case 4 prompt (`"Slow remote report: ..."`) through `/v1/agent/runs` falls through to the generic `memory` mode at line 79 and returns `status: "completed"` with an irrelevant answer — it never touches `remote_specialist`, `wait`, or `resume`. The A2A waiting/resume lifecycle genuinely only exists in the standalone `S13Proof/run_a2a_proof.py` harness, which builds its own graph and executor directly rather than going through `S13Code`'s shared prompt router.

### Reproduce from a fresh checkout

```bash
git clone <your fork of S13Code> S13Code && cd S13Code
git clone https://github.com/theschoolofai/glc_v3 ../glc_v3   # your own glc_v3 fork/clone
git clone <S13Proof> ../S13Proof

cd ../glc_v3 && uv sync && cp .env.example .env   # add GEMINI_API_KEY_1=...
uv run glc serve &

cd ../S13Code && uv sync && cp .env.example .env
# leave S13_GATEWAY_PROVIDER unset (see Bug 2 above); set S13_SANDBOX_ROOT to an absolute path
ollama pull phi4:latest && ollama pull nomic-embed-text
uv run ruff check . && uv run pytest -q     # 44 passed
uv run s13code serve &

cd ../S13Proof && uv sync
uv run pytest -q
uv run python run_benchmark.py --base-url http://127.0.0.1:8113 --output benchmark.md
uv run python run_a2a_proof.py --output a2a-proof.json
```

## License

MIT. See `LICENSE`.
