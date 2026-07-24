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

---

## Submission — hedged evidence: speculative branches with Z3-verified cancellation

### 1. The user-visible capability

`POST /v1/agent/runs` accepts `evidence_strategy: "hedge"`. The runtime then launches two ways of
answering the same question at once — scoped memory recall and allow-listed web research — and the
**durable store**, not the planner, commits the run to whichever produces usable evidence first. The
losing branch is cancelled inside the same SQLite transaction that records the win, before any
coroutine is touched, and any result it delivers afterwards is refused and journalled as
`result_refused` rather than silently dropped. The caller gets the faster of the two paths without
the risk that an abandoned branch contributes to the answer: on the runs below the same question took
**25s** when memory won and **76s** when the web branch had to run. A group in which every branch
found nothing is journalled `speculation_exhausted`, and the answer says so instead of inventing a
source. The admission rule is written once as a set of Z3 constraints, proved to have no
counter-example over the whole modelled state space, and evaluated by the same encoding at run time,
so a refusal names the invariant that stopped it.

### 2. The exact API request

Local memory has an authorised fact; the web branch is cancelled.

```bash
curl -s http://127.0.0.1:8113/v1/agent/facts -H 'Content-Type: application/json' -d '{
  "tenant_id": "s13-spec-proof", "project_id": "hedge-local-04", "user_id": "student-synthetic-01",
  "text": "An Agent Card advertises an agent'\''s identity, skills, transports and authentication requirements. It is discovery metadata only: it grants a remote agent no authority to read local memory outside the explicit task context it was given.",
  "source_uri": "chat://synthetic/agent-card-note", "source_author": "student-synthetic-01"}'

curl -s http://127.0.0.1:8113/v1/agent/runs -H 'Content-Type: application/json' -d '{
  "tenant_id": "s13-spec-proof",
  "project_id": "hedge-local-04",
  "user_id": "student-synthetic-01",
  "prompt": "What is an A2A Agent Card?",
  "evidence_strategy": "hedge"}'
```

Both requests are issued by `scripts/speculation_proof.py`, which re-checks the invariants against the
service's own response and exits non-zero on any failure. All identities are synthetic.

### 3. The graph and ordered event trace

Run `run-c61afdadde90`, verbatim from the response:

| node | agent | skill | state | group | created by event | provider/model |
|---|---|---|---|---|---|---|
| `evidence_local` | `local_memory_retriever` | `hedged_memory_recall` | `succeeded` | `evidence_race` | 98 | — |
| `evidence_web` | `web_researcher` | `hedged_web_research` | `cancelled` | `evidence_race` | 98 | — |
| `answer` | `answer_with_evidence` | `answer_with_evidence` | `succeeded` | — | **103** | `ollama` / `gemma3:27b` |

Edges: `[["evidence_local", "answer"]]`

```
 98. run_started
 99. speculation_opened      {group: evidence_race, members: [evidence_local, evidence_web],
                              commit_on: first_success}
100. graph_patched           add: [evidence_local, evidence_web]  speculate: [evidence_race]
101. task_started            evidence_local   (hedged_memory_recall / local_memory_retriever)
102. task_started            evidence_web     (hedged_web_research / web_researcher)
103. task_succeeded          evidence_local   {hits: [mem_7f91a464… kind=fact]}
104. task_cancelled          evidence_web     {reason: "speculation evidence_race committed to
                                               evidence_local", was_running: true}
105. speculation_committed   evidence_local   {winner: evidence_local, cancelled: [evidence_web]}
106. graph_patched           add: [answer]  connect: [[evidence_local, answer]]
107. task_started            answer
108. task_succeeded          answer           {provider: ollama, model: gemma3:27b}
109. graph_patched           finish: true
```

**Future nodes do not exist before their inputs.** `answer.created_event == 103`, the sequence of the
winner's `task_succeeded`. No event before 103 mentions `answer` in its `add` list. `created_event` is
a column on `nodes`, so this is a query, not an inference.

**Cancelled work does not leak.** `evidence_web` is `cancelled` with `result IS NULL` at event 104 —
one event *before* the commit is journalled and before any coroutine is cancelled, so a crash in
between leaves the loser durably cancelled, never durably runnable. When the loser does finish first
(both branches completing in the same event-loop tick, forced in
`test_a_late_result_from_the_cancelled_branch_is_refused_and_journalled`), the store refuses its
payload and journals:

```json
{"kind": "result_refused", "node_id": "evidence_web",
 "payload": {"source": "worker", "reason": "node_cancelled", "engine": "z3",
             "violated": ["node_cancelled", "node_not_running"],
             "observed_state": "cancelled", "speculation_group": "evidence_race",
             "payload_sha256": "…", "payload_bytes": 34}}
```

The payload is fingerprinted, never copied — writing an untrusted late result into the journal would
be the same leak in a different table.

### 4. The actual final result

```
You told me an Agent Card advertises an agent's identity, skills, transports and authentication
requirements. It is discovery metadata only and does not grant a remote agent authority to read
local memory outside of its task context. [chat://synthetic/agent-card-note]

Conceptual relationship: This defines what an A2A Agent Card *is* based on your provided information.
```

The symmetric run (`run-eecdf9c8d006`, fresh scope with nothing remembered) had `evidence_local` fail
with `LookupError: no authorized local evidence matched this request`, `evidence_web` win, and
answered from three cited URLs including `https://a2a-protocol.org/...` and
`https://agent2agent.info/docs/concepts/agentcard/`. Nothing in the store prefers memory; the rule is
only "first success".

### 5. Evidence and provider/agent assignments

| item | value |
|---|---|
| gateway | `glc_v3` on `:8111`, `LLM_ORDER=ollama`, `OLLAMA_MODEL=gemma3:27b` |
| answer provider/model | `ollama` / `gemma3:27b` (reported by the gateway, not assumed) |
| embeddings | `nomic-embed-text` via local Ollama |
| winning evidence | `mem_7f91a464c2844c2281b9fd64738b6482`, `kind=fact`, source `chat://synthetic/agent-card-note` |
| losing branch evidence | none — `evidence_web.result IS NULL` |
| `evidence_count` seen by the answer worker | 1 |
| agents | `local_memory_retriever`, `web_researcher`, `answer_with_evidence` |
| invariant engine | `z3` (`Z3Oracle`); `ReferenceOracle` ships alongside and is asserted equivalent |

`prove_safety()` discharges nine properties, each by asserting its negation over free variables and
requiring `unsat`: no admission into a cancelled node (P1), no runnable node with missing inputs (P2),
a committed group admits only its winner (P3), no second outcome for a terminal node (P4), a finished
run admits nothing (P5), the winner is the earliest successful journal sequence (P6a–c), and admission
requires ready inputs (P7). `test_z3_and_reference_oracles_agree_on_the_whole_observation_space`
checks both engines on all 72 representable observations — `allowed`, `reason` and `core` must match.

**Stated honestly:** the run-time check is not stronger than the equivalent `if`, and
`ReferenceOracle` *is* that `if`. Z3 buys one source of truth shared by the proof and the runtime, a
proof quantified over the whole state space rather than sampled states, and refusals that name the
rule that stopped them. It does not prove that `GraphStore.observe()` reads the database faithfully;
ordinary tests cover that.

### 6. The adversarial failure and its fix

**Attack: a result arriving after cancellation, over the A2A path** —
`tests/test_speculation_adversarial.py`.

*Before.* `A2AGraphBridge.dispatch_waiting` awaited `remote.wait(...)`, then cached the artifact and
journalled `a2a_task_completed` **unconditionally**; only the `resume` was conditional on the node
still waiting. `test_late_a2a_artifact_leaks_before_the_fix` transcribes that body, cancels the node
during the await, and asserts the leak really happens: `a2a_task_completed` journalled against a
`cancelled` node, the artifact retained in `bridge.results` where any later resume would serve it, and
no refusal anywhere in the trace.

*After.* The bridge routes through `GraphStore.guard_external_join`, which observes the node and asks
the oracle before anything is cached. `test_late_a2a_artifact_is_refused_after_the_fix` asserts the
verdict is `node_cancelled`, no `a2a_task_completed` is written, the node result stays `NULL`, and a
`result_refused` event names the violated invariant.
`test_the_real_bridge_refuses_a_late_artifact_end_to_end` repeats it against a live gRPC server and
additionally asserts `bridge.result_skill` raises `KeyError` — a cancelled node has no artifact to
serve.

Three supporting attacks: replaying the winning outcome three times (nothing changes; exactly one
`speculation_committed`), a `speculate` naming an unknown node (the whole transaction rolls back —
no nodes, no edges, no group — and the trigger event remains available for a corrected patch), and a
straggler offered to a finished run (refused with `run_not_finished`).

**Floor defects found by Part 1 and fixed here**, because the proof path runs through them:

- `OfficialA2AServicer.SubscribeToTask` built its snapshot *before* the `yield` suspended but
  classified the *live* task after resumption, so a task completing during the suspension ended the
  stream on `WORKING`. `GraphA2ARemote.wait` keeps the last event, so a waiting graph node resumed on
  evidence that never arrived. Measured 2/5 failures before the fix, 6/6 green after. Fixed by
  classifying the snapshot that is actually transmitted, and by confirming a non-terminal stream with
  `GetTask`.
- A failed `researcher` node matched its skill branch in the answer worker, produced no hits, and
  disappeared — its error never reached the user. Failure is now checked first, so a visible failure
  is always evidence.
- `test_birthday_creates_two_real_calendar_artifacts` stripped `file://` by hand, leaving an
  unopenable `/C:/…` on Windows. Now decoded with `url2pathname(urlparse(uri).path)`.

### 7. Reproducing from a fresh checkout

```bash
# Deterministic proofs — no services, no provider quota.
cd S13Code
uv sync
uv run ruff check .
uv run pytest -q                       # 74 passed

# The formal proofs and the adversarial attacks on their own:
uv run pytest -q s13code/core/live_graph/tests/test_invariants_z3.py
uv run pytest -q s13code/core/live_graph/tests/test_speculation.py
uv run pytest -q tests/test_speculation_adversarial.py
uv run pytest -q tests/test_hedged_evidence_route.py
```

```bash
# The live run. Terminal 1 — gateway:
cd glc_v3 && LLM_ORDER=ollama OLLAMA_MODEL=gemma3:27b \
  uv run uvicorn glc.main:app --host 127.0.0.1 --port 8111

# Terminal 2 — S13Code:
cd S13Code
export GLC_BASE_URL=http://127.0.0.1:8111
export S13_GATEWAY_PROVIDER=ollama
export S13_SANDBOX_ROOT="$PWD/sandbox"
export S13_CHUNK_MODEL=gemma4:latest
uv run uvicorn s13code.main:app --host 127.0.0.1 --port 8113

# Terminal 3 — both halves of the proof:
uv run python scripts/speculation_proof.py \
  --project hedge-web --prompt "What is an A2A Agent Card?" --output proof-web.json
uv run python scripts/speculation_proof.py \
  --project hedge-local --prompt "What is an A2A Agent Card?" \
  --seed-local-fact --output proof-local.json
```

Requires `ollama pull gemma3:27b` and `ollama pull nomic-embed-text`. Each proof run prints one
`PASS`/`FAIL` line per re-checked invariant and exits non-zero if any fails; it writes the raw JSON
(the authority) and a readable Markdown rendering. Generated proof output is git-ignored.

**Windows note.** Some endpoint-security products set `SSLKEYLOGFILE` to a device path, which aborts
CPython's OpenSSL with `OPENSSL_Uplink(...): no OPENSSL_Applink` and kills pytest mid-run without a
traceback. If that happens, clear it first (`Remove-Item Env:SSLKEYLOGFILE`). Behind a TLS-inspecting
proxy, `uv` needs `--native-tls` and the outbound web branch needs the proxy root in `SSL_CERT_FILE`.

### 8. Limitations

1. Two branches completing in the *same* event-loop tick still get their journal sequences in
   `sorted(done, key=node_id)` order, so the node id remains the final tie-break. Deterministic and
   reproducible, but not semantic; a `prefer=` ordering on the group would fix it and is not in this
   change.
2. Cancellation stops a result entering the graph. It cannot un-send an HTTP request the loser already
   issued or un-bill a provider call already made. Hedging trades cost for latency.
3. `_search_query` keeps only the first sentence for the web branch, capped at 16 words. Its output is
   journalled in the node input so the shaping is inspectable, but a prompt whose meaning lives past
   the first sentence loses it on that branch.
4. There is no budget accounting: a hedge doubles the work of its widest branch and nothing caps that.
   `commit_on` is a named policy precisely so a budget-aware one can be added later.
5. `result_refused` retains a SHA-256 and a byte count, not the payload, so a reviewer can prove a
   specific something was refused but cannot inspect what it was.

## License

MIT. See `LICENSE`.
