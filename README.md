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

## Session 13 submission: memory forgetting workflow (right-to-be-forgotten)

### Part 1 — reproducing the floor

Baseline on this branch, from a fresh `uv sync`: `uv run ruff check .` clean, `uv run pytest -q` → **44 passed** before this feature, **50 passed** after (44 baseline + 6 new). `S13Proof`'s deterministic harness (`uv run pytest -q` in `../S13Proof`) → **3 passed**. Four cases, each run through the same `TestClient` harness the test suite uses (`DeterministicEmbedder`, mocked gateway/search/fetch, no live `glc_v3`/Ollama needed for these):

1. **Live expansion** — prompt `Search for "Python asyncio best practices", read the top 3 results, and summarize.` The ordered trace shows `fetch_1/2/3` and `distill`/`answer` are added to the graph **only after** `search`'s real outcome lands (event 5 `graph_patched add=[fetch_1,fetch_2,fetch_3]`, reason *"search outcome discovered concrete pages"*), and `distill` only after all three fetches succeed (event 14). Final answer: `"Async best practices: use asyncio.gather for independent I/O, avoid blocking calls in the event loop, and propagate cancellation."` (provider `gemini`, evidence_count `7`).
2. **Durable-memory round trip** — write `"Team standup is at 9am IST."`, recall it, write a correction that supersedes it (`"Team standup moved to 9:30am IST."`), recall again (only the new text returns), and confirm a different tenant's identical query returns `hits: []`.
3. **Semantic document query** — index `sandbox/papers/attention.txt` through the real run path, then query `"What does the Transformer rely on instead of recurrence?"` directly against `/v1/agent/memory/search` and get the indexed chunk back; a second `/v1/agent/documents` call with the same `source_uri`/content returns `idempotent: true` with the identical `record_ids`.
4. **A2A waiting/resume** — `s13code/core/a2a_adapter/tests/test_hardening.py::test_official_subscription_resumes_waiting_graph_and_maps_cancel`, replayed standalone: the graph parks with `waiting=("remote",)`, an official A2A gRPC `SendMessage` call resolves the node, `run(resume=True)` reaches `finished=True`, and a parallel cancellation run shows `remote_task_state_after_cancel="TASK_STATE_CANCELED"`, `node_state_after_cancel="cancelled"`, and `late_result_leaked_into_graph: null` — the late remote result never reaches the snapshot.

**Honest limitation the trace exposed:** in case 3, `recall()`'s scope containment is stricter than it first looks. A query scope that *omits* a field (e.g. no `agent_id`) does **not** fall back to "match anything" — it only matches records whose corresponding field is `NULL`. Concretely: the document was indexed under `agent_id="assistant"` (because the run that indexed it carried an `agent_id`), and a follow-up query with the same tenant/project/user but *no* `agent_id` returned `hits: []` even though a human would expect "narrower or equal scope" to see it. The code comment ("a broader record may be read inside a narrower request") describes the *record*-side rule correctly, but a caller who simply omits a field is not automatically "narrower" — they are asking for the `NULL` slice specifically. This is a real, exploitable-by-confusion sharp edge for any caller (including our own forgetting endpoint, which is why `forget` requires an *exact* scope match rather than reusing `_scope_where`'s containment semantics). It is not a security hole — nothing leaks — but it is a UX/correctness trap: a caller who forgets to pass `agent_id` silently gets zero results instead of the broader set they likely intended. Fixing that ergonomics gap is out of scope for this PR (which targets `forget`, not `recall`), but any future work on `recall`'s scope semantics should treat this as a documented, reproduced limitation rather than a surprise.

### Part 2/3 — the extension itself

### 1. User-visible capability

Any fact, episode, or document chunk that a specific principal owns can now be **forgotten on request**: `POST /v1/agent/memory/forget` permanently tombstones that record (`status='forgotten'`), so it never again surfaces in `/v1/agent/memory/search` or in a future run's evidence — even under `include_history=True`, which still shows ordinary superseded/expired records. The row itself is *not* deleted: an audited entry records who asked, when, and why, so the system can prove compliance (a "right-to-be-forgotten" request happened) without ever again treating the forgotten content as answer evidence. Authorization is scope-exact: only the principal that owns the record's full `MemoryScope` (tenant, project, user, agent, run) may forget it, or an `operator`/`system` principal bound to the same tenant. A duplicate forget request is a no-op (idempotent, no double audit entry).

### 2. Exact prompt / API requests

```bash
# 1. Write a fact under a student's own scope
curl -s http://127.0.0.1:8113/v1/agent/facts -H 'Content-Type: application/json' -d '{
  "tenant_id": "course", "project_id": "s13-proof", "user_id": "student-07",
  "text": "My locker combination is 41-19-07",
  "source_uri": "message://slack/whisper/1", "source_author": "student-07"
}'
# -> {"id": "mem_bcfb1fefeebf4be6a8a2797f227981d6", "status": "current", ...}

# 2. Another student in the SAME tenant tries to forget it (denied)
curl -s http://127.0.0.1:8113/v1/agent/memory/forget -H 'Content-Type: application/json' -d '{
  "tenant_id": "course", "project_id": "s13-proof", "user_id": "student-08",
  "record_id": "mem_bcfb1fefeebf4be6a8a2797f227981d6",
  "principal_id": "student-08", "principal_role": "agent", "reason": "trying to erase someone else'"'"'s memory"
}'
# -> HTTP 403 {"detail": "only the exact owning scope may forget its own memory"}

# 3. The owner forgets it
curl -s http://127.0.0.1:8113/v1/agent/memory/forget -H 'Content-Type: application/json' -d '{
  "tenant_id": "course", "project_id": "s13-proof", "user_id": "student-07",
  "record_id": "mem_bcfb1fefeebf4be6a8a2797f227981d6",
  "principal_id": "student-07", "principal_role": "agent",
  "reason": "user requested erasure under classroom data policy"
}'
# -> HTTP 200 {"id": "mem_bcfb1fefeebf4be6a8a2797f227981d6", "status": "forgotten", "reason": "..."}
```

### 3. Graph and ordered event trace

This is a memory-service capability, not a graph node, so the "trace" is the ordered sequence of store operations captured through the exact HTTP calls above (real output, `S13_DATA_DIR` isolated, `DeterministicEmbedder` for reproducibility, captured via a `TestClient` run against this branch):

| # | Operation | Result |
|---|---|---|
| 1 | `POST /v1/agent/facts` (owner `student-07`) | `200` — `mem_bcfb1...` written, `status=current` |
| 2 | `POST /v1/agent/memory/search` (owner) | `1` hit: *"My locker combination is 41-19-07"* |
| 3 | `POST /v1/agent/memory/forget` (attacker `student-08`, same tenant) | `403` — `only the exact owning scope may forget its own memory` |
| 4 | `POST /v1/agent/memory/forget` (operator, different tenant) | `403` — `forgetting cannot cross a tenant boundary` |
| 5 | `POST /v1/agent/memory/forget` (owner `student-07`, correct scope) | `200` — `status=forgotten` |
| 6 | `POST /v1/agent/memory/search` (owner, same query) | `0` hits — evidence permanently gone |
| 7 | `POST /v1/agent/memory/forget` (owner, duplicate retry) | `200` — idempotent, same record, no new audit row |

### 4. Actual final result

```json
{
  "recall_before_forget": {"query": "locker combination", "hits": [{"id": "mem_bcfb1fefeebf4be6a8a2797f227981d6",
      "kind": "fact", "text": "My locker combination is 41-19-07", "sources": ["message://slack/whisper/1"]}]},
  "recall_after_forget_is_empty": {"query": "locker combination", "hits": []}
}
```

### 5. Evidence and provider/agent assignments

No LLM provider is invoked by this capability (it is a pure memory-service operation over SQLite), so the "evidence" is the audit trail itself — the provenance the assignment asks for:

```json
[
  {"text": "write fact mem_bcfb1fefeebf4be6a8a2797f227981d6",
   "metadata": {"record_id": "mem_bcfb1fefeebf4be6a8a2797f227981d6", "actor": "gateway"}},
  {"text": "forget fact mem_bcfb1fefeebf4be6a8a2797f227981d6: user requested erasure under classroom data policy",
   "metadata": {"record_id": "mem_bcfb1fefeebf4be6a8a2797f227981d6", "actor": "student-07",
                "actor_role": "agent", "reason": "user requested erasure under classroom data policy"}}
]
```

The audit rows are principal-attributed (`gateway` for the original write, `student-07` for the forget) and durable — they survive the forget itself, because only the `record`'s own row is tombstoned, never the audit ledger.

### 6. Adversarial failure and fix

**Attack:** a second user inside the *same tenant* attempts to forget another user's private memory (`s13code/core/tests/test_memory.py::MemoryForgettingTests::test_forget_cannot_be_used_to_erase_another_users_memory_in_the_same_tenant`).

**Before the fix** (`_assert_forget_allowed` checked only `tenant_id` for non-operator principals):

```
FAILED s13code/core/tests/test_memory.py::MemoryForgettingTests::test_forget_cannot_be_used_to_erase_another_users_memory_in_the_same_tenant
AssertionError: PermissionDenied not raised
1 failed, 7 passed in 0.26s
```

**Fix** (`s13code/core/memory/store.py`): a non-operator principal must now match the record's *entire* `MemoryScope` (tenant, project, user, agent, run), not just the tenant:

```python
if principal.role in {"operator", "system"}:
    return
if requester_scope != record.scope:
    raise PermissionDenied("only the exact owning scope may forget its own memory")
```

**After the fix:**

```
50 passed in 2.13s
```

Git history on this branch keeps both states as separate commits so the failing run is reproducible: `Add adversarial test: cross-user forget within the same tenant` (red) followed by `Fix forget authorization to require the exact owning scope` (green).

### 7. Commands that reproduce everything from a fresh checkout

```bash
git clone https://github.com/<your-fork>/S13Code.git
cd S13Code
git checkout feature/memory-forgetting-workflow
uv sync
uv run ruff check .
uv run pytest -q                              # 50 passed, including the forgetting + adversarial tests
uv run pytest s13code/core/tests/test_memory.py -q -k Forgetting -v   # forgetting proofs in isolation

# Live end-to-end, once glc_v3 + Ollama are running (see "Install and run" above):
uv run s13code serve &
curl -s http://127.0.0.1:8113/v1/agent/facts -H 'Content-Type: application/json' -d '{
  "tenant_id": "course", "project_id": "s13-proof", "user_id": "student-07",
  "text": "My locker combination is 41-19-07",
  "source_uri": "message://slack/whisper/1", "source_author": "student-07"}'
curl -s http://127.0.0.1:8113/v1/agent/memory/forget -H 'Content-Type: application/json' -d '{
  "tenant_id": "course", "project_id": "s13-proof", "user_id": "student-07",
  "record_id": "<id from the previous response>",
  "principal_id": "student-07", "principal_role": "agent", "reason": "user requested erasure"}'

# The wider S13Proof harness (unchanged, sibling checkout):
cd ../S13Proof
uv sync
uv run pytest -q                              # 3 passed — live graph, scoped memory, semantic chunking
uv run python run_a2a_proof.py --output a2a-proof.json
```

## License

MIT. See `LICENSE`.
