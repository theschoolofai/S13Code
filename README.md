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

## Part 1 floor — four retained cases

Synthetic identity throughout: `student-01` / scope principals such as `procurement-agent`. Reproduce without live provider keys via S13Proof core scenarios plus the official A2A wait/resume script. The live HTTP non-browser benchmark was also run (`S13Proof/run_benchmark.py`); its traces inform the limitation below.

### 1. Live expansion (`live_procurement_prompt` / benchmark `structured_growth`)

**Prompt:** `Find a laptop under ₹75,000 and recommend one. Check legal terms only if the best option needs it.`

**Graph:** first frontier `["budget", "market"]` only; after market succeeds, conditional add `["legal"]` with edge `market → legal`. Executed: `budget`, `market`, `legal`.

**Ordered events:** `run_started` → patch add budget+market → tasks succeed → patch add legal (only then) → legal succeeds → `finish=true`.

**Agents/skills:** `read_budget`, `scan_market`, `review_terms` (deterministic workers).

**Evidence / final answer:** market result `Framework 13` @ ₹72,000 with `requires_legal_review=true`; legal verdict `approved`. Answer: recommend Framework 13 at ₹72,000; legal review approved its standard return policy.

### 2. Durable memory round trip (`memory_correction_prompt` / benchmark `birthday_write`+`birthday_read`)

**Prompts:** write `My laptop budget for this project is ₹50,000.` → correct to ₹75,000 → ask `What is my budget for the travel project?`

**Graph / flow:** write fact → superseding correction → recall current fact (old record status preserved as superseded).

**Evidence / final answer:** recall returns `Laptop budget is ₹75,000.` with provenance `chat://travel/2`; superseded id retains history. Live HTTP birthday path also showed `remember`/`recall`/`reminder` succeeding with fact `Mom's birthday is 15 May 2026.` and `.ics` artifacts before the answer worker failed (see limitation).

### 3. Semantic document query (`semantic_document_prompt` / benchmark `attention_index`)

**Prompt:** `Can a second Gemini key let two independent workers run together?`

**Graph / indexing:** document chunked with Rohan-style semantic boundaries (vs fixed-word control), stored as `DOCUMENT_CHUNK`, recalled under scope.

**Evidence / final answer:** top semantic hit cites the Gemini-quota heading; claim: yes — the second key has separate quota, and the gateway chooses keys while the graph chooses tasks.

### 4. A2A waiting / resume (`run_a2a_proof.py`)

**Prompt:** `Slow remote report: explain in two lines why an agent card is not permission to access local memory.`

**Graph:** initial `waiting=["remote_specialist"]` → after remote completion `executed=["remote_specialist"]`, `finished=true`. Agent `remote-a2a-architecture-specialist`, skill `a2a_result`.

**Ordered events:** `run_started` → patch wait `remote_specialist` → `a2a_task_completed` → patch resume → `run_resumed` → `task_started`/`task_succeeded` → `finish=true`.

**Final result:** Agent Card advertises capabilities/transports only; it grants no local-memory authority; coordinator must authorize task context and validate the artifact.

### Honest limitation (from the live HTTP benchmark trace)

In `birthday_write` / `birthday_read`, durable memory and calendar nodes **succeeded** (facts stored, `.ics` artifacts written, recall returned birthday hits), but every `answer_with_evidence` node **failed** with `GLC /v1/chat` 502 because the configured Gemini model (`gemini-2.5-flash`) was unavailable. The graph still finished and journaled `task_failed`, yet the HTTP run reports *(no answer)*. A client that only reads the top-level answer misses the evidence already present on earlier nodes; `/v1/agent/runs` also has no top-level `evidence` array, so provenance stays buried in per-node results.

**Floor reproduce commands**

```bash
cd ../S13Proof
uv sync
uv run pytest -q
uv run python -c "import asyncio,json; from s13proof.core_scenarios.scenarios import run_all; print(json.dumps(asyncio.run(run_all()), indent=2, ensure_ascii=False))"
uv run python run_a2a_proof.py --output a2a-proof.json
# optional live HTTP floor (needs glc_v3 + S13Code serving):
# uv run python run_benchmark.py --base-url http://127.0.0.1:8113 --output benchmark.md
```

## Student contribution — durable A2A push receiver

Waiting A2A graph nodes resume from durable inbound push callbacks at `POST /a2a/push`. Pushes are bearer-authenticated (optional HMAC), idempotent by `Idempotency-Key`, restart-safe via SQLite bindings/artifacts, and cancellation-safe so a late terminal push never resumes a cancelled node or leaks its artifact into the graph.

**Exact prompt / API request**

Delegated remote prompt (synthetic identity `student-01` / run `durable-a2a-push-proof-student-01`):

```text
Slow remote report: explain in two lines why an agent card is not permission to access local memory.
```

Inbound push shape (headers required):

```http
POST /a2a/push
A2A-Task-ID: <remote-task-id>
Idempotency-Key: push-1
Authorization: Bearer <callback-token>
Content-Type: application/json

{"jsonrpc":"2.0","method":"tasks/statusUpdate","params":{"kind":"task","id":"<remote-task-id>","status":{"state":"completed"},"artifacts":[{"artifactId":"report","parts":[{"kind":"text","text":"<artifact>"}]}]}}
```

In-repo proof (no external S13Proof script required):

```bash
uv run pytest s13code/core/a2a_adapter/tests/test_durable_push_receiver.py s13code/core/a2a_adapter/tests/test_late_completion_after_cancel.py -q
```

**Graph**

- Initial: `finished=false`, `waiting=["remote_specialist"]`
- After resume: `finished=true`, `executed=["remote_specialist"]`
- Node `remote_specialist`: skill `a2a_result`, agent `remote-a2a-architecture-specialist`, state `succeeded`
- Edges: `[]`

**Ordered event trace**

1. `run_started`
2. `graph_patched` — add `["remote_specialist"]`, wait `["remote_specialist"]`
3. `a2a_push_received` — authenticated terminal push accepted
4. `a2a_task_completed` — waiting node resumed from durable push
5. `run_resumed`
6. `task_started` — skill `a2a_result`, agent `remote-a2a-architecture-specialist`
7. `task_succeeded` — artifact joined from restart-safe snapshot
8. `graph_patched` — `finish=true`

**Final result**

```text
An Agent Card advertises capabilities and transports; it grants no local-memory authority.
The coordinator must send only explicitly authorized task context and validate the returned artifact.
```

**Evidence and provider/agent assignments**

- Evidence: remote completion artifact text (above); durable SQLite snapshot readable after store reopen; auth failure leaves the node waiting; duplicate `Idempotency-Key` does not double-resume
- Agent: `remote-a2a-architecture-specialist`
- Skill: `a2a_result`
- Transport: official A2A gRPC `1.0` plus inbound `POST /a2a/push` (no LLM provider keys in S13Code; remote specialist in the proof is a deterministic task handler)

**Adversarial failure and fix**

- Attack: deliver an authenticated terminal `tasks/statusUpdate` push after the waiting node was cancelled (late result after cancellation).
- Before fix: a naive receiver stored the late artifact and could join it via `result_skill` / resume.
- After fix: `PushReceiver` ignores terminal pushes when the binding or node is `cancelled`; node stays cancelled and late artifact text never appears in results.
- Test: `uv run pytest s13code/core/a2a_adapter/tests/test_late_completion_after_cancel.py -q`

**Commands that reproduce from a fresh checkout**

```bash
cd S13Code
uv sync
uv run ruff check .
uv run pytest -q
uv run pytest s13code/core/a2a_adapter/tests/test_durable_push_receiver.py s13code/core/a2a_adapter/tests/test_late_completion_after_cancel.py -q

cd ../S13Proof
uv sync
uv run pytest -q
uv run python run_a2a_proof.py --output a2a-proof.json
```

Do not commit `.env`, credentials, personal memory, generated databases, unrestricted local paths, or proof/benchmark output containing private data. Use synthetic identities only.

## License

MIT. See `LICENSE`.
