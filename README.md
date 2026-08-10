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

Do not commit `.env`, credentials, personal memory, generated databases, unrestricted local paths, benchmark output containing private data, or provider responses containing secrets. Use synthetic identities in every proof.

### Human-approval wait (live graph)

**Capability.** Prompts that require human approval park a first-class `approval` node in `waiting`. No remember/answer (or other side-effect) nodes exist until a human calls the approval API. Approve resumes the node and expands the graph; deny cancels the gate and finishes the run with `status=denied`. Part 1 floor traces showed the planner had no approval surface for durable side effects; this extension adds that wait/resume path without dumping Part 1 artifacts into the PR.

**Exact request.**

```bash
curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "course",
    "project_id": "s13-approval-live",
    "user_id": "student-01",
    "prompt": "Requires human approval: My mom'\''s birthday is 15 May 2026. Remember that."
  }'
```

Parked response: `status=waiting`, `waiting_nodes=["approval"]`, graph nodes `{approval}` only.

```bash
curl -s http://127.0.0.1:8113/v1/agent/runs/<run-id>/approvals/approval \
  -H 'Content-Type: application/json' \
  -d '{"decision":"approve","comment":"synthetic-reviewer-ok"}'
```

**Graph and ordered events (live proof `run-08d8c81cf7f4`).**

- Nodes after approve: `approval → remember → answer` (edges `approval→remember`, `remember→answer`; answer also cites the approval decision).
- Event order: `run_started → graph_patched(wait=approval) → human_approval_granted → graph_patched(resume) → run_resumed → task_started/succeeded(approval) → graph_patched(add remember) → … → task_succeeded(answer) → graph_patched(finish)`.

**Final result.** `status=completed`. Answer cited the approved, sourced fact (Gemini via `glc_v3`). Approval result: `{"decision":"approved","comment":"synthetic-reviewer-ok","agent":"human_approver"}`. Remember wrote `Mom's birthday is 15 May 2026.` with source `api://agent/runs`.

**Evidence / assignments.** `trace.agents.approval.agent=human_approver`, `remember` / `answer` local skills; answer provider `gemini_1` / model `gemini-2.5-flash`. Evidence includes the human decision plus the promoted fact.

**Adversarial failure before the fix / same attack after.**

- **Before (Part 1 floor / no approval gate):** a remember prompt scheduled `remember`/`answer` immediately with no waiting node, so durable side effects ran without a human decision. There was also no terminal cancel path: a late second decision had nothing to reject against.
- **Attack after deny:** `POST .../approvals/approval` with `{"decision":"deny"}`, then the same URL with `{"decision":"approve","comment":"too-late"}`.
- **After this change:** deny finishes the run (`status=denied`, `approval` cancelled, no `remember`/`answer`). The late approve returns HTTP `409` with `node 'approval' is cancelled, not waiting` (live proof `04_late_approve.json`). The cancelled gate is not resumed. Covered by `tests/test_human_approval.py::test_adversarial_approve_after_deny_is_rejected`.

**Reproduce from a fresh checkout.**

```bash
uv sync
uv run ruff check .
uv run pytest -q
# focused approval proof:
uv run pytest -q tests/test_human_approval.py

# Live path (glc_v3 on :8111):
uv run s13code serve
# park → approve (happy path), or park → deny → late approve (expects HTTP 409):
# POST .../approvals/approval {"decision":"deny"}
# POST .../approvals/approval {"decision":"approve","comment":"too-late"}
```

## License

MIT. See `LICENSE`.
