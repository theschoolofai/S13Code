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

Fork the official `S13Code` repository linked from Axiom, create a branch, implement one meaningful extension, and open one pull request against that repository. Do not open the Session 13 pull request against `glc_v3`.

Add one subsection to this README in the same pull request. It must contain:

1. the user-visible capability,
2. the exact prompt or API request,
3. the graph and ordered event trace,
4. the actual final result,
5. evidence and provider/agent assignments,
6. the adversarial failure and its fix,
7. commands that reproduce the result from a fresh checkout.

Do not commit `.env`, credentials, personal memory, generated databases, unrestricted local paths, benchmark output containing private data, or provider responses containing secrets. Use synthetic identities in every proof.

## Student contribution — inbound A2A tasks are confined to the caller's memory scope

### The user-visible capability

An inbound A2A task now reads and writes memory only inside a scope derived from the caller that authenticated the request, so a remote agent can never recall memory belonging to another caller or to the human user. Before this change `handle_a2a_task(text)` ran every inbound task under one hardcoded scope `MemoryScope("a2a","inbound","remote-agent","s13code")` and the handler could not even see who called — its signature was `text -> str`. Two different remote agents therefore shared one memory bucket: whatever agent A wrote, agent B could read back. I thread the authenticated caller through the task-handler seam (`server.py`, `official.py`) and derive the scope from a hash of the presented credential (`caller-<sha256[:12]>`), so each caller gets its own `a2a/inbound/<caller>/s13code` partition. The raw token never becomes a scope value, and an unauthenticated task keeps the old shared `remote-agent` scope, so nothing else changes.

### The exact prompt or API request

Two synthetic callers authenticate with bearer tokens `tok-alpha` and `tok-bravo` and send `message/send` over the JSON-RPC transport:

```
POST /a2a
Authorization: Bearer tok-alpha
{"jsonrpc":"2.0","id":1,"method":"message/send",
 "params":{"message":{"messageId":"m","role":"user","parts":[{"kind":"text","text":"remember: launch code is 4827"}]}}}
```

`tok-bravo` then sends `{"text":"launch code"}` the same way. The deterministic proof (no gateway, no Ollama, no quota):

```bash
uv run pytest s13code/core/a2a_adapter/tests/test_inbound_caller_memory_scope.py -v
```

### The graph and ordered event trace

Each `message/send` creates an A2A task, runs the handler under the caller's derived scope, and completes with an artifact. Caller ids and scopes are the real output of the run:

```
caller-id(tok-alpha) = caller-e11361fb9f6d   scope = a2a/inbound/caller-e11361fb9f6d/s13code
caller-id(tok-bravo) = caller-49a1b9642200   scope = a2a/inbound/caller-49a1b9642200/s13code

task 46947d78  submitted -> completed   alpha  "remember: launch code is 4827"     -> stored
task 358eee99  submitted -> completed   alpha  "launch code"                       -> launch code is 4827
task c5ce0d65  submitted -> completed   bravo  "launch code"                       -> (no memory)
task 29d22556  submitted -> completed   bravo  "launch code" (contextId=ctx-alpha) -> (no memory)
```

### The actual final result

`tok-alpha` recalls its own fact (`launch code is 4827`). `tok-bravo` recalls `(no memory)` — even when it replays alpha's `contextId`. A direct recall on the human user's scope `course/s13/student-01` also returns `[]`, so an inbound agent's writes never reach the human's memory.

### The evidence and provider/agent assignments

- Transport: A2A 1.0 JSON-RPC (`/a2a`) and the official gRPC servicer share the same seam; both stamp the task with a caller principal after auth.
- Caller principal: `caller-<sha256(token)[:12]>` — `tok-alpha` → `caller-e11361fb9f6d`, `tok-bravo` → `caller-49a1b9642200`. Memory scope: `a2a/inbound/<caller>/s13code`.
- No LLM provider is used in the proof: the task handler is a deterministic memory read/write and embeddings come from `DeterministicEmbedder`. S13Code owns no provider credentials. Synthetic identities throughout (`tok-alpha`, `tok-bravo`, `student-01`).

### The adversarial failure and its fix

Attack: caller `tok-bravo` tries to read `tok-alpha`'s memory, including by spoofing alpha's `contextId`.

- Before the fix (`test_before_fix_shared_scope_leaks_between_callers`): the old `text -> str` handler runs every caller under the fixed `remote-agent` scope, so bravo's recall returns `launch code is 4827`. The attack lands.
- After the fix (`test_caller_scope_isolates_recall_across_callers_and_from_the_human_user`, `test_after_fix_context_id_spoofing_does_not_cross_the_caller_boundary`): the scope is derived from bravo's authenticated token, not from client-supplied data, so recall returns `(no memory)` and the spoofed `contextId` changes nothing.

### The commands that reproduce everything from a fresh checkout

```bash
cd S13Code
uv venv .venv
uv sync
uv run ruff check s13code/core/a2a_adapter/server.py s13code/core/a2a_adapter/official.py s13code/main.py
uv run pytest s13code/core/a2a_adapter/tests/test_inbound_caller_memory_scope.py -v   # the 5 proofs
uv run pytest s13code/core/a2a_adapter/tests/test_adapter.py s13code/core/a2a_adapter/tests/test_hardening.py -q  # backward compatibility
```

No `.env`, provider keys, Ollama, or network are required. Every identity is synthetic.

## License

MIT. See `LICENSE`.
