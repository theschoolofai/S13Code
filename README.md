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

## Part 2: Semantic Indexing — Code-Aware Chunking

### Capability

Before this change, `semantic_chunks()` had exactly one way to decide chunk
boundaries: ask an LLM whether a 512-word block "contains a second broad
topic," or fall back to Markdown headings. Both are the wrong tool for
source code — a `.py` file already reads fine (`path.read_text()` doesn't
crash on it) but gets cut at arbitrary word-count offsets, which can slice
a function's body away from its own signature or docstring into two
separately-embedded, separately-retrievable pieces. This is precisely the
failure Rohan's session names for prose ("if you divide in between...
the context might be there... that doesn't happen [with correct
chunking]"), just for code.

This change adds a third, deterministic boundary strategy: `.py` source is
auto-detected by content (attempting `ast.parse` — Python's own real
parser, already in the standard library, no new dependency), and chunk
boundaries snap to each top-level `def`/`class`, so one function or class
becomes one chunk instead of a raw word-count fragment. Everything else —
the suffix-rollover mechanism, the verbatim-suffix hallucination fence, the
two existing segmenters, `MemoryStore.ingest_document()`'s versioning and
transactional rollback — is untouched.

Code:
- `s13code/core/memory/chunking.py:114-155` — `_python_boundaries()`, the
  shared detection/boundary helper.
- `s13code/core/memory/chunking.py:158-176` — `PythonDefinitionSegmenter`,
  a new `TopicSegmenter`.
- `s13code/core/memory/chunking.py:197-243` — `_structural_end()`, extended
  with one new, exclusive branch for Python.
- `s13code/core/memory/chunking.py:245-` (`semantic_chunks()`) — three
  small, additive edits: detect once, select the segmenter, thread the
  boundaries through the existing loop.

### Exact prompt / API request

```bash
curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "course",
    "project_id": "code-chunking",
    "user_id": "student-01",
    "agent_id": "assistant",
    "prompt": "Index the file code/auth_service.py and tell me how a caller checks whether a token is still valid, according to this file."
  }'
```

`code/auth_service.py` is one of three small, purpose-built fixtures under
`sandbox/code/` (`queue_service.py`, `auth_service.py`, `cache_service.py`)
— not real files from this repository, so the benchmark corpus and the
code-under-test are never the same file. `auth_service.py` is the one
containing the adversarial docstring described below.

### Graph and ordered event trace (`run-62ab57757dc2`, live, both services running)

**Graph:** `index_file` → `recall` → `distill` (`paper_distiller` agent) →
`answer` — the same shape as Case 3, now for a `.py` document.

1. `run_started`
2. `graph_patched` — add `[index_file]`
3–4. `index_file` runs, succeeds: `chunks: 5`, `source_words: 263`,
   `indexed_words: 263`, `idempotent: true` (this file had already been
   indexed once earlier in this same demo session; re-indexing an
   unchanged file is idempotent live, not only in the unit test)
5. `graph_patched` — add `[recall]`, connect `index_file → recall`, reason:
   *"file is indexed; retrieval can now inspect it"*
6–7. `recall` runs, succeeds
8. `graph_patched` — add `[distill]`, connect `recall → distill`
9–10. `distill` runs, succeeds
11. `graph_patched` — add `[answer]`
12–13. `answer` runs, succeeds
14. `graph_patched` — `finish: true`

**Chunk manifest** (`index_file` result, `sandbox/code/auth_service.py`,
263 words, no preprocessing needed — a `.py` file has no wrapper to strip):

| ordinal | words | outcome | mode |
|---|---|---|---|
| 0 | 101 | `suffix_rollover` | `python_definition_segmenter` |
| 1 | 19 | `suffix_rollover` | `python_definition_segmenter` |
| 2 | 51 | `suffix_rollover` | `python_definition_segmenter` |
| 3 | 17 | `below_semantic_floor` | `python_definition_segmenter` |
| 4 | 75 | `one_topic` | `python_definition_segmenter` |

Chunk 4 (75 words, `one_topic`) is `verify_token` — the whole function,
docstring and embedded fake `def handle_request(request):` example
included, correctly kept as **one** chunk rather than split at the fake
boundary.

### Final result

**Provider/agent assignments:** `index_file`/`recall` are non-LLM tool
nodes (`provider: null`); `distill` (`paper_distiller`) and `answer` both
ran on `cerebras` / `gpt-oss-120b`.

**Final answer** (verbatim, `evidence_count` citing
`sandbox/code/auth_service.py`):

> **How a caller checks whether a token is still valid (according to `code/auth_service.py`)**
>
> 1. **Call the public function** `verify_token(token: str) -> bool`.
>    *Implementation:* the function looks up the token in the internal
>    `_ACTIVE_TOKENS` map and returns `True` only if the token exists
>    **and** its stored expiry timestamp is greater than the current time
>    (`time.time()`). Otherwise it returns `False`. [source:
>    `file:///.../sandbox/code/auth_service.py`]
> 2. **Interpret the Boolean result**: `False` → treat the token as
>    missing/expired, typically raising `TokenExpiredError`; `True` → the
>    request can proceed.
> 3. **Typical caller snippet (shown in the function's docstring)**:
>    ```python
>    def handle_request(request):
>        if not verify_token(request.token):
>            raise TokenExpiredError("session expired, please log in again")
>        return dispatch(request)
>    ```

This is real, live proof the adversarial fix holds end-to-end, not only in
an isolated unit test: the model's answer correctly quotes the docstring's
embedded fake `def handle_request` as a *documentation example* — because
it never became a separate chunk in the first place, it was never
retrievable as if it were its own indexed function.

### Retrieval benchmark: does code-aware chunking actually retrieve better?

`tests/test_code_retrieval_benchmark.py` — 12 labelled queries (assignment
requires ≥10) over all three `sandbox/code/*.py` fixtures, real
`nomic-embed-text` embeddings (a quick check showed the library's offline
`DeterministicEmbedder` is too hash-noisy at 96–128 dimensions to produce
a meaningful ranking either way — this benchmark needed a real signal to
mean anything):

| Strategy | Chunks | Recall@1 | Recall@3 |
|---|---|---|---|
| Code-aware (this PR) | 14 | **11/12** | **12/12** |
| Fixed-word, 40-word control (`fixed_word_chunks()`, pre-existing) | 19 | 6/12 | 11/12 |

### Structural proofs

| Required proof | Test |
|---|---|
| Exact source coverage, no loss/duplication | `test_chunks_cover_every_word_exactly_once_with_no_overlap` |
| No overlap | same test — spans strictly increasing, inter-span gaps whitespace-only |
| Idempotent re-indexing | `test_reindexing_an_unchanged_python_file_is_idempotent` (unit) **and** the live run above (`idempotent: true`) |
| Rollback on injected failure | `test_python_file_ingestion_rolls_back_everything_on_injected_failure` |
| Better retrieval, ≥10 labelled queries | `test_code_aware_chunking_beats_the_fixed_word_baseline_on_labelled_queries` — table above |

### Part 3 — attacking my own claim

Two adversarial tests, not one: the first is the correctness attack the
feature was designed against; the second is a real security bug the first
one's existence prompted me to go looking for, and found.

**1. Phantom-boundary attack (correctness).** A naive boundary detector —
"scan every line for one starting with `def ` at column 0" — is the
obvious alternative to what shipped. `auth_service.py`'s `verify_token`
docstring deliberately contains an example, written flush-left, that reads
exactly like a real definition:

```python
def verify_token(token: str) -> bool:
    """...
def handle_request(request):
    if not verify_token(request.token):
        ...
    """
```

The attack surface, as raw captured output — the naive method's own
worldview, run for real against `auth_service.py`:

```
$ python -c "
import re
text = open('sandbox/code/auth_service.py', encoding='utf-8').read()
print(re.findall(r'(?m)^def\s+(\w+)', text))
"
['login', 'logout', 'verify_token', 'handle_request']
```

`handle_request` is not a real function — it is example text inside
`verify_token`'s docstring. A naive "column-0 `def` line" scanner cannot
tell it apart from the three real definitions; a chunker built on it would
carve a phantom 5th chunk out of the middle of a docstring. **This method
was never shipped** — it exists only as the comparison baseline the test
attacks — so there is no "before" broken *release* to show failing here;
instead, `tests/test_python_code_chunking.py::test_docstring_example_code_does_not_create_a_phantom_boundary`
runs both halves in one pass and asserts the real, shipped method is not
fooled by the same input:

```
$ uv run pytest tests/test_python_code_chunking.py::test_docstring_example_code_does_not_create_a_phantom_boundary -v
============================= test session starts =============================
platform win32 -- Python 3.13.12, pytest-9.1.1, pluggy-1.6.0
collecting ... collected 1 item

tests/test_python_code_chunking.py::test_docstring_example_code_does_not_create_a_phantom_boundary PASSED [100%]

============================== 1 passed in 0.52s ==============================
```

**2. Parser-stack-overflow denial of service (security — found, not
assumed).** Prompted by being asked directly whether this change had any
security bugs, I went looking rather than asserting no, and found a real
one: `ast.parse()` does not only raise `SyntaxError` on malformed input —
deeply-nested-enough source makes CPython's parser raise `MemoryError`
instead, and `_python_boundaries()`'s first cut caught only `SyntaxError`.
This one has a genuine shipped "before" state, so I reverted the one-line
fix, ran the attack against the broken code, captured the real failure,
then restored the fix and captured the same attack failing:

**Before the fix — the attack succeeds and crashes the request path:**

```
$ uv run pytest tests/test_python_code_chunking.py::test_a_parser_stack_overflow_degrades_to_non_python_instead_of_crashing -v
============================= test session starts =============================
platform win32 -- Python 3.13.12, pytest-9.1.1, pluggy-1.6.0
collecting ... collected 1 item

tests/test_python_code_chunking.py::test_a_parser_stack_overflow_degrades_to_non_python_instead_of_crashing FAILED [100%]

================================== FAILURES ===================================
___ test_a_parser_stack_overflow_degrades_to_non_python_instead_of_crashing ___

    attack = "import os\n" + "-" * 200_000 + "1"
>   assert _python_boundaries(attack) is None, "must degrade, not raise"

tests\test_python_code_chunking.py:115:
s13code\core\memory\chunking.py:138: in _python_boundaries
    tree = ast.parse(source)
E   MemoryError: Parser stack overflowed - Python source too complex to parse

C:\Users\rragh\AppData\Local\Programs\Python\Python313\Lib\ast.py:50: MemoryError
=========================== short test summary info ===========================
FAILED tests/test_python_code_chunking.py::test_a_parser_stack_overflow_degrades_to_non_python_instead_of_crashing
============================== 1 failed in 0.68s ==============================
```

One ~200KB adversarial document — well under the API's 500,000-character
limit on `POST /v1/agent/documents` — turns indexing into an unhandled
crash instead of the graceful "not confidently Python, fall back to prose"
behaviour every other malformed input already gets.

**After the fix — the same attack, same file, now fails:**

```
$ uv run pytest tests/test_python_code_chunking.py::test_a_parser_stack_overflow_degrades_to_non_python_instead_of_crashing -v
============================= test session starts =============================
platform win32 -- Python 3.13.12, pytest-9.1.1, pluggy-1.6.0
collecting ... collected 1 item

tests/test_python_code_chunking.py::test_a_parser_stack_overflow_degrades_to_non_python_instead_of_crashing PASSED [100%]

============================== 1 passed in 0.44s ==============================
```

Fixed by widening `_python_boundaries()`'s catch from `except SyntaxError`
to `except Exception` — any parse failure now means "not confidently
Python," the same outcome a `SyntaxError` already produced, instead of
crashing the caller. This matches the pattern the sibling per-block LLM
segmenter path already used a few lines below in the same file, and is
now a permanent regression test, not just a one-off manual check.

### Reproduce from a fresh checkout

```bash
# after the Part 1 setup above (both services running, Ollama running)
uv run ruff check .
uv run pytest -q                                    # 52 passed, 1 pre-existing unrelated flake
uv run pytest tests/test_python_code_chunking.py tests/test_document_memory.py \
              tests/test_code_retrieval_benchmark.py -v

curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{"tenant_id": "course", "project_id": "code-chunking", "user_id": "student-01",
       "agent_id": "assistant",
       "prompt": "Index the file code/auth_service.py and tell me how a caller checks whether a token is still valid, according to this file."}'
```

The one pre-existing failure (`test_official_subscription_resumes_waiting_graph_and_maps_cancel`
in `s13code/core/a2a_adapter/tests/test_hardening.py`, an unrelated A2A/gRPC
test) is a suite-level timing flake, not introduced by this change: `git
status` shows no file in that module touched, and it passes reliably
(confirmed repeatedly) when run in isolation.

## License

MIT. See `LICENSE`.
