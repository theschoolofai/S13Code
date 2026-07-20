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
```

Do not commit `.env`, credentials, personal memory, generated databases, unrestricted local paths, or proof/benchmark output containing private data. Use synthetic identities only.

## License

MIT. See `LICENSE`.
