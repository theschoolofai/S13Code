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

### Scope-Gated Memory Promotion with Contradiction Review

When a user asks the agent to remember a fact for the whole team (tenant scope) or the whole project, the agent does not write silently. The live task graph parks at a `scope_gate` node and waits for a human approver to POST a decision. Approval commits the fact at the requested wide scope so every teammate's recall can see it; denial falls back to a user-scoped write that the requester can still retrieve but teammates cannot. Corrections are non-destructive: supersession stamps the old record `superseded` and inserts a new `current` record that traces its lineage. A `/forget` endpoint soft-expires records (stamps `valid_to`) and enforces that only the record's own tenant may call it.

#### Exact API request

```bash
# Step 1 — trigger a wide-scope write
curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "course",
    "prompt": "Remember for the whole team: our semantic chunking model is phi-4."
  }'
# → {"run_id": "run-abc123", "status": "waiting", "answer": null}

# Step 2 — human approves
curl -s -X POST http://127.0.0.1:8113/v1/agent/runs/run-abc123/approve \
  -H 'Content-Type: application/json' \
  -d '{
    "approved": true,
    "approved_by": "instructor",
    "approver_tenant_id": "course"
  }'
```

#### Graph and ordered event trace

```
nodes after Step 1:
  recall       SUCCEEDED
  remember     SUCCEEDED   result: {approval_required: true, target_scope: "tenant"}
  scope_gate   WAITING

events (sequence order):
  1  task_started        recall
  2  task_started        remember
  3  task_succeeded      recall
  4  task_succeeded      remember
  5  graph_patched       add:[scope_gate]  connect:[remember→scope_gate]
                         wait:[scope_gate]
                         reason: "wide-scope write to tenant requires human approval"

events after Step 2 (approve):
  6  scope_approval_decided   approved=true  approved_by=instructor
  7  graph_patched            resume:[scope_gate]
                              reason: "approval decision: approved by instructor"
  8  task_started             scope_gate
  9  task_succeeded           scope_gate
  10 task_started             answer
  11 task_succeeded           answer
```

#### Final result

```json
{
  "status": "completed",
  "answer": "The team's semantic chunking model is phi-4.\nSource: api://agent/runs",
  "nodes": {
    "recall":     { "state": "succeeded" },
    "remember":   { "state": "succeeded" },
    "scope_gate": {
      "state": "succeeded",
      "result": {
        "approved": true,
        "approved_by": "instructor",
        "written_scope": "tenant",
        "fact": {
          "id": "mem-xyz",
          "kind": "fact",
          "text": "our semantic chunking model is phi-4",
          "scope": { "tenant_id": "course", "user_id": null }
        }
      }
    },
    "answer": { "state": "succeeded" }
  }
}
```

#### Evidence and provider / agent assignments

| Node | Skill / provider | Role |
|------|-----------------|------|
| `recall` | `MemoryStore` (FAISS + SQLite) | Similarity search scoped to `tenant_id=course` before any LLM call |
| `remember` | `MemoryStore` (scope check) | Detects wide scope, returns `approval_required` without writing |
| `scope_gate` | `MemoryStore` (write) | Commits fact at tenant scope (approved) or user scope (denied); records `approved_by` in metadata |
| `answer` | `glc_v3 → Gemini` | Composes grounded answer from scope_gate evidence; cites `Source:` URI |

After approval, scoped recall confirms the fact is tenant-visible:

```bash
curl -s http://127.0.0.1:8113/v1/agent/memory/search \
  -H 'Content-Type: application/json' \
  -d '{"tenant_id": "course", "query": "chunking model"}'
# hits: [{"text": "our semantic chunking model is phi-4", "sources": ["api://agent/runs"]}]
```

A user in a different tenant gets zero hits. A user-scoped fact written by `student-01` is invisible to `student-02` in the same tenant.

#### Adversarial failures and fixes

**Attack 1 — cross-tenant approval.**
Actor in tenant `intruder` POSTs `/approve` with `approver_tenant_id: "intruder"` for a run belonging to tenant `course`.

Before fix: `approver_tenant_id` was optional and unchecked → HTTP 200, fact written at tenant scope.  
Fix: field is required (`str`, no default); endpoint checks it against `ctx["scope"]["tenant_id"]`.

```bash
curl -s -X POST http://127.0.0.1:8113/v1/agent/runs/run-abc123/approve \
  -H 'Content-Type: application/json' \
  -d '{"approved": true, "approved_by": "evil-actor", "approver_tenant_id": "intruder"}'
# HTTP 403 — "approver tenant 'intruder' does not match run tenant 'course'"
```

**Attack 2 — omit `approver_tenant_id` to skip the tenant check.**

Before fix: field defaulted to `None`, check was bypassed → HTTP 200.  
Fix: Pydantic rejects the request before the handler runs.

```bash
curl -s -X POST http://127.0.0.1:8113/v1/agent/runs/run-abc123/approve \
  -H 'Content-Type: application/json' \
  -d '{"approved": true, "approved_by": "sneaky-caller"}'
# HTTP 422 Unprocessable Entity
```

**Attack 3 — cross-scope forget.**
Actor in tenant `intruder` calls `/forget` on a record owned by tenant `course`.

Before fix: `/forget` accepted an empty body with no tenant check → HTTP 200, record expired.  
Fix: `ForgetBody` requires `tenant_id`; endpoint compares it to `record.scope.tenant_id`.

```bash
# Attack — rejected
curl -s -X POST http://127.0.0.1:8113/v1/agent/facts/mem-xyz/forget \
  -H 'Content-Type: application/json' \
  -d '{"tenant_id": "intruder"}'
# HTTP 403 — "caller tenant 'intruder' does not match record tenant 'course'"

# Legitimate owner succeeds
curl -s -X POST http://127.0.0.1:8113/v1/agent/facts/mem-xyz/forget \
  -H 'Content-Type: application/json' \
  -d '{"tenant_id": "course"}'
# {"status": "expired", "valid_to": "..."}
```

Adversarial tests live in `tests/test_adversarial_scope_gate.py`. Each test parks a real graph node, fires the attack, asserts the rejection status code, confirms graph state is unchanged, and then confirms a legitimate request still succeeds.

#### Reproduce from a fresh checkout

```bash
# 1. Start glc_v3 on port 8111 — see glc_v3/README.md

# 2. Install and start S13Code
cd S13Code
uv sync
export GLC_BASE_URL=http://127.0.0.1:8111
export S13_GATEWAY_PROVIDER=gemini        # or groq / nvidia / ollama
export S13_SANDBOX_ROOT="$PWD/sandbox"
uv run s13code serve &

# 3. Full test suite (no live servers needed)
uv run pytest -q
# 48 passed

# 4. Adversarial tests only
uv run pytest tests/test_adversarial_scope_gate.py -v
# 4 passed

# 5. End-to-end proof (requires both servers live)
cd ../S13Proof
uv sync
uv run python run_part2_proof.py
# All 6 cases passed
```

All synthetic identities used throughout: `tenant_id=course`, `user_id=student-01`, `approved_by=instructor`. No credentials, `.env` values, personal memory, generated databases, or local absolute paths appear in any proof output or test fixture.

## License

MIT. See `LICENSE`.
