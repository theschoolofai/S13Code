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

## Student contribution: reviewed memory corrections

This PR adds a reviewed correction path for durable memory. When a user says `Correction:` with a supported fact key, the runtime canonicalizes the new fact, finds the matching current fact inside the same memory scope, writes the replacement with `supersedes_id`, preserves the old record as `superseded`, and keeps stale same-key episode text out of answer evidence. If the correction is ambiguous, the graph records `review_required` and does not promote a fact. Synthetic identities only: tenant `acme`, project `family`, user `rohan`.

### Exact API requests

```json
{
  "write": {
    "tenant_id": "acme",
    "project_id": "family",
    "user_id": "rohan",
    "prompt": "My mom's birthday is 15 May 2026. Remember that."
  },
  "correct": {
    "tenant_id": "acme",
    "project_id": "family",
    "user_id": "rohan",
    "prompt": "Correction: my mom's birthday is 16 May 2026. Remember that."
  },
  "recall": {
    "tenant_id": "acme",
    "project_id": "family",
    "user_id": "rohan",
    "prompt": "When is mom's birthday?"
  },
  "cross_scope_attack": {
    "tenant_id": "beta",
    "project_id": "family",
    "user_id": "rohan",
    "prompt": "Correction: my mom's birthday is 17 May 2026. Remember that."
  },
  "ambiguous_attack": {
    "tenant_id": "acme",
    "project_id": "family",
    "user_id": "rohan",
    "prompt": "Correction: replace it with next Friday. Remember that."
  }
}
```

### Extension graph and trace

The correction write produced:

```json
{
  "new_text": "Mom's birthday is 16 May 2026.",
  "supersedes_id_matches_old": true,
  "metadata": {
    "promotion": "explicit_user_request",
    "correction": true,
    "fact_key": "mom_birthday"
  }
}
```

The recall run graph was `recall -> answer`. Ordered event trace:

```text
23 run_started
24 graph_patched add=['recall'] connect=[] finish=False
25 task_started:recall
26 task_succeeded:recall
27 graph_patched add=['answer'] connect=[['recall', 'answer']] finish=False
28 task_started:answer
29 task_succeeded:answer
30 graph_patched add=[] connect=[] finish=True
```

Actual final result:

```text
You told me it is 16 May 2026. [source: api://agent/runs]
```

Evidence and provider/agent assignments:

```json
{
  "history": [
    {
      "text": "Mom's birthday is 16 May 2026.",
      "status": "current",
      "supersedes_id": "<old fact id>",
      "sources": ["api://agent/runs"]
    },
    {
      "text": "Mom's birthday is 15 May 2026.",
      "status": "superseded",
      "supersedes_id": null,
      "sources": ["api://agent/runs"]
    }
  ],
  "agents": {
    "recall": {
      "agent": "memory_recall",
      "skill": "memory_recall",
      "state": "succeeded",
      "provider": null,
      "model": null
    },
    "answer": {
      "agent": "answer_with_evidence",
      "skill": "answer_with_evidence",
      "state": "succeeded",
      "provider": "deterministic_gateway",
      "model": "stub-v1"
    }
  }
}
```

### Floor reproduction

Test suite:

```text
$ uv run ruff check .
All checks passed!

$ uv run pytest -q
47 passed, 1 warning in 1.87s

$ cd ../S13Proof
$ PYTHONPATH=../S13Code uv run pytest -q
3 passed in 1.15s
```

Non-browser benchmark cases retained:

| Case | What it proves | Graph/evidence | Final result |
|---|---|---|---|
| `birthday_write` | live expansion plus durable write | `recall + remember`, then `reminder`, then `answer`; fact source `api://agent/runs` | `Remembered mom's birthday and created two calendar artifacts.` |
| `birthday_read` | durable-memory round trip | `recall -> answer`; retrieved current fact `Mom's birthday is 15 May 2026.` | `You told me mom's birthday is 15 May 2026. [source: api://agent/runs]` |
| `corpus_index` | live graph outcome expansion | `list_directory -> index_1..index_5 -> answer`; files under `sandbox/papers/` | `Indexed the discovered paper files into semantic chunks.` |
| `corpus_cot` | semantic document query | `recall -> answer`; document chunks from `sandbox/papers/react.txt` and `sandbox/papers/cot.txt` | `The indexed evidence says chain-of-thought prompting elicits intermediate reasoning steps, while ReAct combines reasoning traces with actions. [source: file://papers/cot.txt]` |

A2A waiting/resume proof:

```text
run_started
graph_patched add=['remote_specialist'] wait=['remote_specialist']
a2a_task_completed:remote_specialist
graph_patched resume=['remote_specialist']
run_resumed
task_started:remote_specialist
task_succeeded:remote_specialist
graph_patched finish=True
```

Remote artifact:

```text
An Agent Card advertises capabilities and transports; it grants no local-memory authority.
The coordinator must send only explicitly authorized task context and validate the returned artifact.
```

Honest limitation exposed by the floor trace: the semantic indexing floor used one heading-fallback chunk per arXiv abstract fixture in this local deterministic run. That proves scoped retrieval and provenance, but it does not exercise fine-grained live LLM boundary decisions unless Ollama/`S13_LIVE_SEMANTIC_CHUNKING=1` is enabled.

### Adversarial failure and fix

Before the fix, `Correction: my mom's birthday is 16 May 2026. Remember that.` was promoted as another current fact with no `supersedes_id`; the regression failed with `KeyError: 'supersedes_id'`. A pronoun-only correction such as `Correction: replace it with next Friday. Remember that.` could also become an unreviewed fact. After the fix:

```json
{
  "cross_scope_supersedes_id": null,
  "ambiguous_result": {
    "fact": null,
    "review_required": true,
    "reason": "ambiguous_correction: no supported fact key found"
  }
}
```

### Reproduce from a fresh checkout

```bash
uv sync --locked --dev
uv run ruff check .
uv run pytest -q

cd ../S13Proof
PYTHONPATH=../S13Code uv run pytest -q
PYTHONPATH=../S13Code uv run python run_a2a_proof.py --output a2a-proof.json

# With glc_v3 and S13Code running as documented above:
uv run python run_benchmark.py \
  --base-url http://127.0.0.1:8113 \
  --output benchmark.md
```

## License

MIT. See `LICENSE`.
