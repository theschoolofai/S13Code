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

## Part 1 — Reproduce the floor

### Test suite

```
cd ../S13Proof
uv run pytest -q
→ 3 passed in 0.16s
```

All three `s13proof/core_scenarios` acceptance replays pass:
- `test_live_procurement_prompt` — conditional graph growth (`legal` added only after `market` returns data)
- `test_user_correction_changes_the_real_answer_not_just_the_index` — durable memory correction with provenance
- `test_semantic_document_prompt` — semantic chunking beats fixed-width chunking on an evidence span

### Benchmark run

```
uv run python run_benchmark.py --base-url http://127.0.0.1:8113 --output benchmark.md
```

Run against a live stack (Ollama + `glc_v3`:8111 + `S13Code`:8113), 15 cases from `benchmark_cases.json`. Raw output in `benchmark.json`, readable render in `benchmark.md`. Four cases below, one per required category, plus the dedicated A2A proof script.

#### Case A — Live expansion: `tokyo_weather`

**Prompt:** *"Find 3 family-friendly things to do in Tokyo this weekend. Check Saturday's weather forecast there and tell me which one is most appropriate."*

**Graph:**
```
search_activities ─┐
                    ├──→ distill ──→ answer
search_weather ─────┘  (search_activities, search_weather also connect directly to answer)
```

**Ordered event trace:**
| seq | kind | node | reason |
|---|---|---|---|
| n | run_started | — | — |
| n+1 | graph_patched | — | "first frontier selected for parallel_search" → add `search_activities`, `search_weather` |
| n+2..5 | task_started / task_succeeded | both | run in parallel |
| n+6 | graph_patched | — | "research evidence landed; specialist synthesis can begin" → add `distill`, connect both searches to it |
| n+7..8 | task_started / task_succeeded | distill | — |
| n+9 | graph_patched | — | "specialist synthesis completed" → add `answer`, connect distill + both searches to it |
| n+10..11 | task_started / task_succeeded | answer | — |
| n+12 | graph_patched | — | "grounded answer produced" → finish: true |

**Provider/agent assignments:**
| node | agent | skill | provider |
|---|---|---|---|
| search_activities | activity_researcher | researcher | gemini_3 |
| search_weather | weather_researcher | researcher | gemini_2 |
| distill | distiller | distiller | gemini_1 |
| answer | answer_with_evidence | answer_with_evidence | gemini_2 |

**Evidence:** search hits from planmyjapan.com, weather.com, accuweather.com, tokyotourism.org.

**Final answer:**
> Here are three family-friendly activities in Tokyo: teamLab, themed entertainment (cat cafes, robot displays), zoos/museums. *"The provided evidence does not contain the specific weather forecast for this coming Saturday... Because the weather is unknown, I cannot definitively rank these activities."* Falls back to citing teamLab/museums as generic "rainy-day picks."

#### Case B — Durable-memory round trip: `birthday_write` → `birthday_read`

**Write prompt:** *"My mom's birthday is 15 May 2026. Remember that and give me a calendar reminder for two weeks before and on the day."*

**Graph:** `recall`, `remember` (parallel) → `reminder` → `answer`; `recall`/`remember`/`reminder` all feed `answer`.

**Ordered event trace:** `first frontier selected for birthday_reminder` (add `recall`, `remember`) → both succeed → `"explicit fact is durable; create calendar artifacts"` (add `reminder`) → succeeds → `"calendar reminder artifacts are ready"` (add `answer`) → succeeds → `"grounded answer produced"` (finish).

**Provider/agent:** `remember_explicit_fact` (deterministic, no LLM), `create_reminder`/`calendar_writer` (deterministic, no LLM), `answer_with_evidence` → **gemini_1**.

**Evidence written:** `mem_693123e975fc4e68bb5c27a1d4117a89` = `{kind: fact, text: "Mom's birthday is 15 May 2026.", sources: ["api://agent/runs"]}`, plus two generated `.ics` artifacts.

**Final answer:**
> "You told me your mom's birthday is 15 May 2026. I have created two calendar reminders for you: Two weeks before / On the day" (links to both `.ics` files).

**Read prompt (separate later run):** *"When is mom's birthday?"*

**Graph:** `recall` → `answer`.

**Ordered event trace:** `first frontier selected for memory` (add `recall`) → `recall` **succeeds**, returning 3 hits including the exact fact record `mem_693123e975fc4e68bb5c27a1d4117a89` written by the prior run — proving the fact persisted across runs with provenance intact → `"authorized retrieval completed"` (add `answer`) → `answer` **fails** → run ends failed.

**Provider/agent:** `memory_recall` (deterministic, succeeded); `answer_with_evidence` → **gemini_2, failed**: `RuntimeError: GLC /v1/chat returned 502: gemini HTTP 429 — quota exceeded`.

**Evidence retrieved:** the original fact plus both prior episode records (the write prompt itself and the write run's own answer), all correctly scoped and sourced.

**Final answer:** none — `status: "failed"`, `answer: ""`.

This pair is the clean proof of durability (the memory mechanism itself worked perfectly across two independent runs) and simultaneously the source of limitation 4 below.

#### Case C — Semantic document query: `attention_index`

**Prompt:** *"Index the file papers/attention.txt and tell me what the three key contributions of the Transformer architecture are according to this paper."*

**Graph:** `index_file` → `recall` → `distill` → `answer` (linear).

**Ordered event trace:**
```
run_started
graph_patched  "first frontier selected for index_file"           add: index_file
task_started/succeeded index_file
graph_patched  "file is indexed; retrieval can now inspect it"    add: recall
task_started/succeeded recall
graph_patched  "retrieved paper evidence is ready for extraction" add: distill
task_started/succeeded distill
graph_patched  "specialist synthesis completed"                   add: answer
task_started/succeeded answer
graph_patched  "grounded answer produced"                         finish: true
```

**Provider/agent:** `index_file` (deterministic), `memory_recall` (deterministic), `paper_distiller`/distiller → gemini_1, `answer_with_evidence` → gemini_2.

**Evidence:** `index_file` reports `source_words: 898`, `indexed_words: 213`, `preprocessing: "arxiv_abstract_page"`, 4 chunks. `recall` returns 3 of those chunks, all drawn from the abstract.

**Final answer:**
> "The file `papers/attention.txt` has been indexed, resulting in 4 semantic chunks... the three key contributions of the Transformer architecture are: (1) Attention-only Architecture, (2) Improved Efficiency and Quality, (3) Generalization" — each line individually cited to `papers/attention.txt`.

#### Case D — A2A waiting/resume: `run_a2a_proof.py` → `a2a-proof.json`

```
uv run python run_a2a_proof.py --output a2a-proof.json
```

**Prompt (delegated task):** *"Slow remote report: explain in two lines why an agent card is not permission to access local memory."*

**Agent card:** "Remote architecture specialist" — gRPC transport, skill `architecture-review`.

**Graph/ordered event trace:**
```
run_started
graph_patched  add: remote_specialist, wait: [remote_specialist]   "delegate only the bounded architecture question"
a2a_task_completed  remote_task_id=af6797e5..., state=TASK_STATE_COMPLETED
graph_patched  resume: [remote_specialist]                          "official A2A subscription completed"
run_resumed
task_started   remote_specialist (skill: a2a_result, agent: remote-a2a-architecture-specialist)
task_succeeded remote_specialist  artifacts: [result-af6797e5...]
graph_patched  finish: true                                         "validated remote artifact joined the graph"
```

**Provider/agent:** no local LLM on this node — a real gRPC delegation to `remote-a2a-architecture-specialist`, distinct from the gemini-backed nodes in the other three cases.

**Evidence/artifact:**
> "An Agent Card advertises capabilities and transports; it grants no local-memory authority. The coordinator must send only explicitly authorized task context and validate the returned artifact."

**Final state:** `finished: true`, single executed node `remote_specialist`; initial graph correctly reported `waiting: ["remote_specialist"]` before the remote task completed.

### Honest limitations the traces expose

#### 1. Primary — the first planning step is hardcoded keyword dispatch, not reasoning (provable from the trace alone, no source reading required)

Four independent signals, all present in `benchmark.json`:

1. **Self-declared.** Every one of the 15 cases carries `trace.planner.mode == "deterministic"` — not an inference, a field the system writes about itself.
2. **No execution footprint.** In all 15 cases, the event sequence goes `run_started` (seq *n*) → `graph_patched` (seq *n+1*) with a gap of exactly 1. There is no `task_started`/`task_succeeded` pair in between — no node, no `provider`, no `model`, no latency. Every other decision that involves real reasoning (`distill`, `answer`, `researcher`) shows up as its own node with a provider/model and measurable work; the first-frontier choice never does.
3. **Small closed vocabulary, and unrelated prompts collide on it.** Only 10 distinct `mode` labels cover all 15 cases. *"Say hello."*, *"When is mom's birthday?"*, *"what do the papers say about chain-of-thought"*, *"how do the papers handle credit assignment"*, and *"compare ReAct vs CoT"* — five prompts sharing nothing semantically — all produce the byte-identical mode `memory` and the byte-identical single-node frontier `[recall]`. A reasoning planner would be expected to shape the first step differently for "say hello" than for "compare two papers"; identical output for non-identical input is the fingerprint of an `else` branch in an enumerated classifier.
4. **Inductively reconstructible.** From the prompt→mode table alone, a simple keyword-rule hypothesis — "`weather` + `family-friendly` → parallel_search," "starts with `redact` → pii_redact," "`index the file` vs `index every … file under …` → index_file vs index_directory," "`birthday` + a reminder phrase → birthday_reminder," else → `memory` — reproduces all 15 labels exactly.

Confirmed by source (`s13code/runtime.py:27-89`, `_work_intent`): the first frontier is chosen by a `re.search`/keyword cascade over the raw prompt text with zero model or embedding involvement, feeding a `DeterministicPlanner` (`runtime.py:139`) whose entire branch structure — not just the first step — is a hardcoded `if mode == X and event.node_id == Y` chain. The claim that "conditional graph growth is driven by actual data, not pre-planned" holds for *fan-out width within a mode* (e.g. `index_directory` spawning exactly as many `index_i` tasks as `list_directory` returns paths, `search_fetch` spawning fetch tasks only for URLs a live search actually returned) — but the *routing decision itself*, and the overall shape of the graph, is pre-planned by keyword matching before any worker runs. A prompt that matches none of the anticipated patterns (`birthday_read`, `corpus_cot`, `credit_assignment`, `react_vs_cot`) silently falls into the same generic `memory` catch-all regardless of what it's actually asking.

#### 2. `attention_index` — grounded citations don't guarantee the evidence supports the claim's scope

`index_file`'s own metadata (`preprocessing: "arxiv_abstract_page"`, `source_words: 898`, `indexed_words: 213`) shows `papers/attention.txt` is a scraped arXiv **abstract landing page**, not the paper — confirmed by reading the file directly (nav boilerplate + title/authors + a four-sentence abstract, nothing else). Yet the final answer confidently lists "the three key contributions of the Transformer architecture" with per-line citations back to that file. Every citation is technically real; none of them come anywhere near the paper's actual content (multi-head attention design, positional encoding, encoder/decoder architecture). `distill` and `answer` did exactly what they should with the evidence handed to them — the gap is that nothing in the pipeline checks whether the indexed source actually contains what the question presupposes, so "grounded" silently degraded to "grounded in whatever happened to be on disk," reported with full confidence either way.

#### 3. `tokyo_weather` — evidence-gated fan-in looks like conditional planning but isn't; the comparison the prompt asked for never happens

The graph waits for both `search_activities` and `search_weather` before advancing (real dependency gating), which superficially resembles the "add a task only after real data makes it necessary" pattern from `live_procurement_prompt`. But `search_weather` never actually retrieves a forecast — it returns search-result snippets/links to weather sites, not weather data — so the answer step has nothing to condition on. The final answer explicitly says *"the provided evidence does not contain the specific weather forecast... I cannot definitively rank these activities,"* then hedges with a generic "rainy-day picks" line. The graph *structure* looks conditional; the actual *decision* the user asked for (pick the most weather-appropriate activity) is never made — the system produced a well-cited non-answer to the one question that mattered.

#### 4. `birthday_read` — durable memory works perfectly, but one upstream 429 discards a fully-assembled correct answer with no fallback

`recall` succeeded and returned the exact fact written by an earlier, independent run (`mem_693123e975fc4e68bb5c27a1d4117a89`, "Mom's birthday is 15 May 2026.") plus supporting episode records — the durability and provenance mechanics are proven correct. The run still ends in `status: "failed"` with an empty answer because the single downstream `answer_with_evidence` call hit `gemini HTTP 429` (free-tier quota exhausted) and the graph has no retry and no fallback provider for a transient upstream error. All the correct evidence was already sitting in the graph when the run died; nothing about the failure reflects on memory or retrieval, but the system had no way to survive a routine rate limit and still surface the answer it already knew.

## Extension: non-Python Go A2A peer (Part 2 + Part 3)

> **Scope note.** This peer exists to demonstrate the A2A 1.0 properties the
> assignment asks for — discovery, version/binding negotiation, auth failure,
> task progress, completion artifacts, cancellation, duplicate push
> suppression, process restart, memory isolation, and (see below) signed-card
> trust. Its `redact` skill (structured-PII regex masking, no NER) exists to
> give the adversarial proof a concrete target to attack. The contributor is
> aware it is not a genuine capability substantial enough to merit merging
> into S13 on its own — it is a vehicle for proving the A2A properties above,
> not a proposed production feature.

### 1. User-visible capability

S13 discovers and delegates work to a foreign **Go** A2A 1.0 JSON-RPC peer
(`examples/a2a-peer-go`). The peer never receives `MemoryStore`, gateway
credentials, or cross-tenant scope — only the explicit task text.

### 2. Exact prompt / API

```bash
# Terminal A — Go peer
cd examples/a2a-peer-go
GO_PEER_DB=/tmp/go-peer.sqlite go run ./cmd/peer

# Terminal B — S13 (after glc_v3 is up)
export S13_A2A_GO_PEER=http://127.0.0.1:8200
uv run s13code serve
```

```bash
curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "acme",
    "project_id": "demo",
    "user_id": "rohan",
    "prompt": "delegate to go peer: hello from graph"
  }'
```

### 3. Graph and ordered event trace

A successful delegation run looks like:

```text
events: run_started → graph_patched → task_started(go_peer) → task_succeeded(go_peer)
        → graph_patched → task_started(answer) → task_succeeded(answer) → graph_patched(finish)
nodes:  go_peer=succeeded, answer=succeeded
```

### 4–5. Final result, evidence, agents

- `go_peer` result text: `done: hello from graph` with source `a2a://go-peer/<task-id>`
- Answer worker cites that remote evidence (`kind=a2a_remote`)
- Agent assignment: `go_peer` skill / `go_a2a_delegate`; answer via gateway LLM

### 6. Adversarial failure and fix

**Attack:** local cancel fence without notifying the peer; peer still completes with an artifact.

| Mode | Flag | Outcome |
|---|---|---|
| Before fix | `accept_late_completions=True` | leaks `completed` + artifact |
| After fix | default | `discarded_late_completion`, empty text, `canceled` |

### 7. Reproduce from a fresh checkout

```bash
uv sync --dev
cd examples/a2a-peer-go && go test ./... && cd ../..
S13_REQUIRE_GO_PEER=1 uv run pytest -m go_peer -q
S13_REQUIRE_GO_PEER=1 uv run python scripts/prove_go_a2a_peer.py
```

Proof checklist covered by the script and `-m go_peer` tests: discovery, JSONRPC/1.0
negotiation, auth failure, progress, completion artifact, cancellation, duplicate push
suppression, process restart, memory isolation, Part 3 late-completion discard.

Without Go on `PATH`, `-m go_peer` tests **skip** unless `S13_REQUIRE_GO_PEER=1`
(then they fail). CI runs a dedicated `go-peer` job with Go installed.

See [`examples/a2a-peer-go/README.md`](examples/a2a-peer-go/README.md) for peer env vars and surface.

## Extension: signed Agent Card trust (verified outbound delegation)

### 1. User-visible capability

> S13 cryptographically verifies a peer's Agent Card against a trusted key before
> delegating, rejecting tampered, unsigned, or untrusted-key cards — closing the
> card-substitution attack where a forged card redirects delegated tasks.

Threat model, precisely: this closes the **card-substitution / tampering MITM**,
where an attacker serves or alters a card (e.g. rewrites the task `url`) to redirect
S13's delegated tasks to itself. It authenticates *card integrity + agent identity*
against a pre-shared key registry. It does **not** encrypt the task channel — that's
TLS's job, a separate layer.

### 2. Exact code path

```python
from s13code.go_peer import GoPeerClient

peer = GoPeerClient.from_env()  # wires key_resolver_from_env() when S13_A2A_TRUSTED_KEYS is set
result = await peer.run("hello from graph")  # CardTrustError before message/send if the card fails trust
```

`key_resolver_from_env()` parses `S13_A2A_TRUSTED_KEYS=kid=/path/to/pub.pem[,kid2=/path2]`
(see `.env.example`); `require_signature` is `True` iff at least one key is
configured, so verification is strictly opt-in — with the var unset, `GoPeerClient`
behaves exactly as before (unsigned cards accepted). The enforcement hook itself,
`A2AClient.discover()`, is peer-agnostic; `GoPeerClient.from_env()` is the one
production call site that now wires a real trusted-key registry into it.

### 3. Graph and ordered event trace

```text
discover() → GET /.well-known/agent-card.json → trust.verify(card)
  accept  → negotiate_interface() → DiscoveredAgent → message/send may proceed
  reject  → CardTrustError raised → discover() aborts → message/send never sent
```

### 4–5. Final result, evidence, agents

- Accept path: `discover()` returns a `DiscoveredAgent` with the negotiated JSONRPC
  endpoint (`tests/test_a2a_signed_card_trust.py::test_valid_signed_card_discovers_and_negotiates`).
- Reject paths: tampered, unsigned, or untrusted-kid cards all raise `CardTrustError`
  before any interface negotiation; `test_rejected_discovery_means_no_task_is_ever_delegated`
  proves a peer's `task_handler` is never invoked (server-side call count, not just a
  caught exception) when the card fails verification.
- No LLM/agent involved — this is a pure cryptographic path in `trust.py`/`client.py`/`go_peer.py`.

### 6. Adversarial failure and fix

**Attack:** an attacker without S13's trusted signing key serves a forged card whose
interface `url` points at their own endpoint (card-substitution).

| Mode | Config | Outcome |
|---|---|---|
| Before fix | `GoPeerClient`'s original default (`key_resolver=lambda _: None, require_signature=False`) | forged (unsigned) card accepted; S13 would delegate to the attacker URL |
| After fix | `S13_A2A_TRUSTED_KEYS` configured → `GoPeerClient.from_env()` builds `require_signature=True` + a real resolver | `CardTrustError` raised; S13 refuses, `message/send` never sent |

### 7. Reproduce from a fresh checkout

```bash
uv sync
uv run pytest s13code/core/a2a_adapter/tests/test_trust_resolver.py -v
uv run pytest tests/test_a2a_signed_card_trust.py -v
uv run pytest -q
uv run ruff check .
```

## License

MIT. See `LICENSE`.
