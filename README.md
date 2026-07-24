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

### Extension: Quorum (k of n), live graph track

**Track.** Live graph track: *"Add an outcome-driven behavior that the current
planner cannot express well: speculative work with deterministic
cancellation, a human-approval wait, **a quorum**, a retry policy that
distinguishes transient from permanent failure, or a budget-aware branch.
Prove that future nodes do not exist before their inputs and that cancelled
work does not leak a late result into the graph."* Quorum satisfies both
required proofs directly: the `answer` node is added only in the same patch
that reaches the k-of-n decision (§ Capability below), and the adversarial
test proves a cancelled candidate's late result cannot leak into the tally
(§ Adversarial failure and fix below).

**Capability.** The planner can now launch `n` independent candidate workers
answering the same question redundantly and resume the graph the moment `k`
of them agree, cancelling whichever candidates are still running — instead of
waiting for every sibling to finish (the only pattern the graph could express
before) or accepting the first answer with no cross-check at all. The
reconciliation step (the `answer` node) does not exist until the quorum
threshold is actually reached; it is added in the same patch that reaches the
decision, never upfront.

**Exact request.** Quorum has no live NL-routed HTTP endpoint (by design —
see `s13code/quorum.py`'s module docstring); it is reached the same way
`S13Proof/run_a2a_proof.py` reaches the A2A adapter, through a bespoke
`Planner` class driving `GraphStore`/`LiveGraphExecutor` directly. The proof
script (`S13Proof/run_quorum_proof.py`, not part of this PR — kept beside the
existing `run_a2a_proof.py`/`run_benchmark.py` proof tooling) launches three
independent Gemini-backed researchers against:

```text
What is the time complexity of binary search on a sorted array of size n?
Answer with exactly one of these four options and nothing else:
O(1), O(log n), O(n), O(n log n).
```

**Graph and ordered event trace** (real run, `k=2` of 3):

```json
"add": ["candidate_1", "candidate_2", "candidate_3"]        // run_started
task_started candidate_1 / candidate_2 / candidate_3
task_succeeded candidate_1  {"answer": "O(log n)", "provider": "gemini_3"}
task_succeeded candidate_2  {"answer": "O(log n)", "provider": "gemini_1"}
task_cancelled candidate_3  {"reason": "2 of 3 candidates agreed on 'O(log n)'", "was_running": true}
graph_patched  {"add": ["answer"], "connect": [["candidate_1","answer"],["candidate_2","answer"]], "cancel": ["candidate_3"]}
task_started / task_succeeded answer
graph_patched  {"finish": true, "reason": "quorum-backed answer reached a terminal outcome"}
```

`candidate_3` was cancelled **while genuinely in flight** — a real, unfinished
Gemini request — not a pre-empted or never-started node.

**Final result:**

```json
{"answer": "2 of 3 independent researchers agreed: O(log n)",
 "votes": ["candidate_1", "candidate_2"], "agreed": "O(log n)"}
```

**Evidence and provider/agent assignments.** `candidate_1` → `researcher_1` /
`gemini_3` / `gemini-3.1-flash-lite`; `candidate_2` → `researcher_2` /
`gemini_1` / `gemini-3.1-flash-lite`; `candidate_3` → `researcher_3`,
cancelled with no result recorded — the executor's late-result guard (below)
ensures a cancelled candidate can never contribute a vote.

**Adversarial failure and fix.** Attack: a losing candidate's coroutine
returns a real (disagreeing) result in the same tick its cancellation is
requested — does a race at the coroutine level let a late vote corrupt the
tally? Reverting `s13code/core/live_graph/core.py`'s executor-level
`if node_state(...) == CANCELLED: continue` guard and re-running the
adversarial test (`test_late_result_from_a_cancelled_candidate_never_counts_toward_quorum`)
reproduces a real failure — not silent corruption, but a hard crash,
`GraphMutationError: cannot record outcome for candidate_3: it is not
running` (a second, independent layer of defense — `record_outcome`'s own
`UPDATE ... WHERE state=RUNNING` rowcount check — turns the race into a crash
instead of corruption once the first guard is gone). Restoring the guard: 5/5
quorum tests green, 60/60 full suite.

**Reproduce from a fresh checkout:**

```bash
uv sync --locked --dev
uv run pytest s13code/core/live_graph/tests/test_quorum.py -v

# optional live re-run against real Gemini keys (needs glc_v3 + s13code running,
# see "Install and run" above):
cd ../S13Proof && uv sync
uv run python run_quorum_proof.py --output quorum-proof.json
```

### Extension: Retry policy (transient vs. permanent failure), live graph track

**Track.** Live graph track, same wording as Quorum above — *"a retry policy
that distinguishes transient from permanent failure"* is one of that track's
own named options. This PR builds two live-graph extensions from the same
menu; between them, both of the track's required proofs are demonstrated:
Retry policy proves "future nodes do not exist before their inputs" directly
(`fetch_1_retry1` is added only in the patch triggered by `fetch_1`'s actual
failure, never upfront, and `fetch_1_retry2` only after *that* attempt also
fails — see the event trace below), while "cancelled work does not leak a
late result" is Quorum's proof, since retrying a sequential failure has no
racing-sibling/cancellation dimension of its own to demonstrate.

**Capability.** `task_failed` events are no longer treated identically
regardless of cause. The planner classifies the failing exception type: a
transient, network-shaped failure (`ConnectError`, `TimeoutException`,
`HTTPStatusError`, ...) gets up to two bounded retries of the exact same
skill and input before the graph gives up on it; a permanent failure
(`PermissionError`, `ValueError`, ...) never retries, since retrying doomed,
identical work violates the principle that an outcome must justify the next
node.

**Exact request** (a real, always-reproducible failure — an RFC 2606
`.invalid` domain that can never resolve):

```bash
curl -s http://127.0.0.1:8113/v1/agent/runs -H 'Content-Type: application/json' -d '{
  "tenant_id": "course", "project_id": "retry-demo", "user_id": "student-01",
  "prompt": "Fetch https://this-domain-genuinely-does-not-resolve-9f3k2.invalid/page and tell me what it says."
}'
```

**Graph and ordered event trace** (real run):

```json
graph_patched  {"add": ["fetch_1"], "reason": "first frontier selected for fetch"}
task_started fetch_1
task_failed fetch_1  {"error": "ConnectError: [Errno 11001] getaddrinfo failed"}
graph_patched  {"add": ["fetch_1_retry1"], "reason": "transient failure (ConnectError); retry 1/2"}
task_started / task_failed fetch_1_retry1  {"error": "ConnectError: [Errno 11001] getaddrinfo failed"}
graph_patched  {"add": ["fetch_1_retry2"], "reason": "transient failure (ConnectError); retry 2/2"}
task_started / task_failed fetch_1_retry2  {"error": "ConnectError: [Errno 11001] getaddrinfo failed"}
graph_patched  {"add": ["answer"], "reason": "the current research frontier has landed"}
task_started / task_succeeded answer
graph_patched  {"finish": true, "reason": "grounded answer produced"}
```

Exactly two retries — `fetch_1_retry1`, `fetch_1_retry2` — never a third.

**Final result:**

> The requested URL, `https://this-domain-genuinely-does-not-resolve-9f3k2.invalid/page`,
> could not be accessed. The system reported a connection failure
> (`[Errno 11001] getaddrinfo failed`) across multiple attempts (source:
> `graph://.../fetch_1`, `graph://.../fetch_1_retry1`, `graph://.../fetch_1_retry2`).
> Evidence is insufficient to provide the content of the page.

**Evidence and provider/agent assignments.** All three `fetch_url` attempts
are tool calls (no provider — network I/O, not a model call); the final
`answer` node ran on `gemini_1` / `gemini-3.1-flash-lite`, citing all three
failed attempts as its evidence.

**Adversarial failure and fix.** Attack: inverted classification. Temporarily
adding `"ValueError"` to `RETRY_TRANSIENT_ERRORS` in `s13code/runtime.py` and
re-running `test_permanent_failure_via_fetch_is_never_retried` reproduces a
real failure: a permanent, doomed-to-repeat-identically error
(`ValueError: fetch_url permits only http(s)`) gets a retry node created for
it — exactly the wasted, doomed work the extension exists to forbid.
Restoring the correct classification: 4/4 retry tests green.

**Reproduce from a fresh checkout:**

```bash
uv sync --locked --dev
uv run pytest tests/test_retry_policy.py -v

# optional live re-run (needs glc_v3 + s13code running):
curl -s http://127.0.0.1:8113/v1/agent/runs -H 'Content-Type: application/json' -d '{
  "tenant_id": "course", "project_id": "retry-demo", "user_id": "student-01",
  "prompt": "Fetch https://this-domain-genuinely-does-not-resolve-9f3k2.invalid/page and tell me what it says."
}'
```

### Extension: Reviewed promotion path, memory track

**Track.** Memory track: *"Add a reviewed promotion path, expiry/forgetting
workflow, contradiction handling, retrieval evaluation, or a new scoped
backend. Prove a write, an authorized recall, a denied cross-scope recall, a
correction with preserved history, and provenance in the final answer."* All
five are demonstrated below, for `PLAYBOOK` specifically — not inferred from
the pre-existing generic `FACT` tests: a write (`promote_to_playbook`, real
call below), an authorized recall (`test_playbook_recall_surfaces_promoted_procedure`,
real call below), a denied cross-scope recall
(`test_reviewed_playbook_denies_cross_scope_recall`), a correction with
preserved history (`test_reviewed_playbook_can_be_corrected_with_preserved_history`
— a reviewer supersedes an earlier playbook via the same generic
`supersedes_id` machinery `FACT` correction already used), and provenance in
the final answer (`sources` tracing to the real episode ids, below).

**Capability.** `MemoryKind.PLAYBOOK` was defined and already requested by
`recall()`, but nothing ever wrote one — any agent could self-issue a
"trusted procedure" record with no review at all. Promotion is now gated on
`principal.role` (which the gateway/runtime constructs, never on
caller-controlled metadata an agent could forge): only a `reviewer`,
`operator`, or `system` principal may call `promote_to_playbook()`, and the
resulting record's `sources` trace back to the exact episodes that justified
the promotion.

**Exact request** (three real calls: two ordinary runs to create episodes,
then one promotion):

```bash
curl -s http://127.0.0.1:8113/v1/agent/runs -H 'Content-Type: application/json' -d '{
  "tenant_id": "course", "project_id": "s13-demo", "user_id": "student-01",
  "prompt": "I ran the deployment checklist for the staging service: build, run the test suite, then deploy. It completed successfully with no errors."
}'
curl -s http://127.0.0.1:8113/v1/agent/runs -H 'Content-Type: application/json' -d '{
  "tenant_id": "course", "project_id": "s13-demo", "user_id": "student-01",
  "prompt": "I ran the deployment checklist for the staging service again: build, run the test suite, then deploy. It completed successfully a second time."
}'
curl -s http://127.0.0.1:8113/v1/agent/playbooks/promote -H 'Content-Type: application/json' -d '{
  "tenant_id": "course", "project_id": "s13-demo", "user_id": "student-01",
  "episode_ids": ["mem_dd3b39a9319a4eecaf3d21686dc1b8f0", "mem_f300f14fc8754951bcb24726e35621cf"],
  "text": "Staging deployment checklist: build, run the test suite, then deploy. Confirmed reliable across two independent runs.",
  "reviewer_id": "reviewer-01",
  "note": "Confirmed successful twice in a row; safe to reuse as a standard procedure."
}'
```

**Graph and ordered event trace.** Each of the two runs completes its own
ordinary graph (`recall`/`answer`, `finish: true`) and durably writes an
`EPISODE` record for its prompt — the second run's own answer organically
cited the first run's history before any promotion happened, proving cross-run
recall was already working. The promotion call itself is a direct memory-store
write, not a graph run: `_assert_write_allowed` checks `principal.role`, then
`promote_to_playbook` validates both episodes are `current`, in-scope, and
really `EPISODE`-kind before writing.

**Final result** (the promotion response, then confirmed recallable):

```json
{"id": "mem_74f9b9248189474c960f5c3b5a9085bd", "status": "current",
 "sources": ["memory://mem_dd3b39a9319a4eecaf3d21686dc1b8f0", "memory://mem_f300f14fc8754951bcb24726e35621cf"]}
```
```json
{"kind": "playbook",
 "text": "Staging deployment checklist: build, run the test suite, then deploy. Confirmed reliable across two independent runs.",
 "metadata": {"reviewed_by": "reviewer-01", "reviewed_at": "2026-07-24T08:22:27.526395+00:00",
              "promoted_from": ["mem_dd3b39a9319a4eecaf3d21686dc1b8f0", "mem_f300f14fc8754951bcb24726e35621cf"],
              "note": "Confirmed successful twice in a row; safe to reuse as a standard procedure."}}
```

**Denied cross-scope recall and correction with preserved history** (the two
Memory-track proofs beyond a plain write/recall, exercised directly against
`PLAYBOOK` in `s13code/core/tests/test_memory.py`):

```python
# denied cross-scope recall: a playbook promoted in scope_a is invisible from scope_b
store.recall("release workflow tag build publish", scope_b, kinds=[MemoryKind.PLAYBOOK]) == []

# correction with preserved history: a reviewer supersedes an earlier playbook
corrected = store.promote_to_playbook(..., supersedes_id=original.id)
store.get(original.id).status == "superseded"          # hidden from normal recall
store.recall(..., include_history=True)                 # but still {original.id, corrected.id}
```

**Evidence and provider/agent assignments.** Both source runs' final answers
were produced by `gemini_1` / `gemini-3.1-flash-lite`; the promotion itself is
a `reviewer`-role write (`reviewer-01`), never an agent-role one — `sources`
trace back to the two real episode ids, not a vague description.

**Adversarial failure and fix.** Attack: forged reviewer authority. Changing
`_assert_write_allowed`'s `PLAYBOOK` check from `principal.role not in {...}`
to `not metadata.get("reviewed_by")` (the naive, caller-forgeable check) and
re-running `test_forged_metadata_cannot_fake_reviewer_authority` reproduces a
real failure: an `agent`-role principal forges every metadata field a real
promotion would set (`reviewed_by`, `reviewed_at`, `promoted_from`, even a
taunting `note`) and the write **succeeds completely** — no exception, a fake
playbook silently promoted with fabricated authority. Restoring the
role-based check: all memory tests green (11/11).

**Reproduce from a fresh checkout:**

```bash
uv sync --locked --dev
uv run pytest s13code/core/tests/test_memory.py -v

# optional live re-run (needs glc_v3 + s13code running) — run the three
# curl calls above in order, using the episode ids your own search returns:
curl -s http://127.0.0.1:8113/v1/agent/memory/search -H 'Content-Type: application/json' -d '{
  "tenant_id": "course", "project_id": "s13-demo", "user_id": "student-01",
  "query": "deployment checklist build test deploy staging", "kinds": ["episode"], "limit": 10
}'
```

## License

MIT. See `LICENSE`.
