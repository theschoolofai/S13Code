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

### Memory Contradiction Handling Extension
We implemented automated **Contradiction Handling** for user facts within the S13 Memory Store. When a new fact is written (either via the `/v1/facts` API or through the `remember` task in a live graph), the runtime queries all active facts in the user's scope and uses the LLM to classify if the new fact directly contradicts or updates an existing fact. If a contradiction is detected, the old fact is automatically marked as `"superseded"` in the database and linked to the new fact's `supersedes_id`, maintaining a clean active memory retrieval while preserving the complete historical audit trail.

#### 1. User-Visible Capability
Users can correct or update their facts naturally (e.g., changing their birthday or budget). The runtime resolves conflicts seamlessly so the agent only recalls the correct up-to-date facts, and attributes the history of modifications when asked.

#### 2. Exact API Request
```bash
# Save first fact
curl -s http://127.0.0.1:8113/v1/agent/facts \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "acme",
    "project_id": "travel",
    "user_id": "rohan",
    "text": "My favorite color is blue.",
    "source_uri": "chat://u/1",
    "source_author": "rohan"
  }'

# Save contradictory fact (automatically detected and resolved)
curl -s http://127.0.0.1:8113/v1/agent/facts \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "acme",
    "project_id": "travel",
    "user_id": "rohan",
    "text": "Actually, my favorite color is red.",
    "source_uri": "chat://u/2",
    "source_author": "rohan"
  }'
```

#### 3. Execution Graph & Ordered Event Trace

##### Run Case A: Mom's Birthday Correction
*   **Run ID**: `run-eab99906fdb5`
*   **Graph Structure**:
    *   **Nodes**: `recall` (succeeded), `answer` (succeeded)
    *   **Edges**: `[["recall", "answer"]]`
*   **Ordered Events**:
    1.  `run_started`
    2.  `graph_patched` (adds `recall`)
    3.  `task_started` (`recall`)
    4.  `task_succeeded` (`recall`) returning only: `{"hits": [{"id": "mem_dc0b279d3ae74d4ebd9c58d5197712f9", "kind": "fact", "text": "Actually, my mom's birthday is 20 May 2026.", "sources": ["chat://u/2"]}]}`
    5.  `graph_patched` (adds `answer` connected to `recall`)
    6.  `task_started` (`answer`)
    7.  `task_succeeded` (`answer`) returning `"You told me that your mom's birthday is 20 May 2026 (chat://u/2)."`
    8.  `graph_patched` (finish)

##### Run Case B: Travel Budget Correction
*   **Run ID**: `run-e8eb50baa5b1`
*   **Graph Structure**:
    *   **Nodes**: `recall` (succeeded), `answer` (succeeded)
    *   **Edges**: `[["recall", "answer"]]`
*   **Ordered Events**:
    1.  `run_started`
    2.  `graph_patched` (adds `recall`)
    3.  `task_started` (`recall`)
    4.  `task_succeeded` (`recall`) returning only: `{"hits": [{"id": "mem_24c444f1f9dc4524973f9ae120633508", "kind": "fact", "text": "Actually, my travel budget is ₹75,000.", "sources": ["chat://u/2"]}]}`
    5.  `graph_patched` (adds `answer` connected to `recall`)
    6.  `task_started` (`answer`)
    7.  `task_succeeded` (`answer`) returning `"You told me that your travel budget is ₹75,000 [source: chat://u/2]."`
    8.  `graph_patched` (finish)

#### 4. Final Answer & Provenance
*   **Case A Prompt**: *"When is mom's birthday?"*
*   **Case A Result**: *"You told me that your mom's birthday is 20 May 2026 (chat://u/2)."*
*   **Case B Prompt**: *"What is my travel budget?"*
*   **Case B Result**: *"You told me that your travel budget is ₹75,000 [source: chat://u/2]."*
*   **Attribution/Provenance**: In both cases, only the updated active facts were recalled and cited in the final answer (sources: `chat://u/2`). Superseded facts were successfully ignored during retrieval.

#### 5. Adversarial Failure and Fix
*   **Adversarial Attack (Failure)**: An attacker writes two contradicting facts ("color is blue" and "color is red") while bypassing or disabling the LLM classification check (`gateway_text_llm=None`). The system blindly accepts both facts as `status='current'`, resulting in active memory corruption where the agent retrieves both conflicting colors.
*   **Defense (Fix)**: When contradiction classification is enabled, the runtime checks the incoming fact against all active facts inside `remember_fact` before committing to the database. It detects that "color is red" conflicts with "color is blue", marks the old record as superseded, and links them via `supersedes_id` to enforce consistency.

#### 6. Reproduction Commands
To run the automated contradiction handling test suite:
```bash
# Sync dependencies and run tests
uv sync
uv run pytest tests/test_memory_contradiction.py -v
```

## License

MIT. See `LICENSE`.
