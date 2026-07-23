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

## Extension: a durable A2A federation boundary

A delegating graph node could not really sleep. It was durably `WAITING` in SQLite, but the
knowledge of *which remote task it was waiting for* lived in a plain Python dict, and the
dispatching coroutine held an open gRPC `SubscribeToTask` stream for the whole remote task. A
process that died mid-delegation came back with a node waiting forever on a task id that no
longer existed anywhere. This extension persists that mapping, adds the inbound half of A2A
asynchronous push so dispatch can return holding nothing at all, and wires the whole path into
the running service — where it was previously reachable only from tests.

### Part 1 — reproducing the floor

| Suite | Command | Result |
|---|---|---|
| `glc_v3` | `uv run pytest -q` | **253 passed**, 9.2s |
| `S13Code` (before this branch) | `uv run pytest -q` | **44 passed**, 5.1s |
| `S13Code` (after this branch) | `uv run pytest -q` | **55 passed**, 4.3s |

The session notes say "the reference build passed 289 tests" under `glc_v3`. The distributed
build has 253 there, and 253 + 44 = 297, so 289 is a reference build that was not shipped. The
declared `requires_live_api` / `requires_models` markers are never applied to any test, and
`pytest -m ""` yields the same 253 — this is not an environment gap. The contract, not the
count, is what the floor establishes.

Benchmark: `uv run python ../S13Proof/run_benchmark.py` against `glc_v3` on `:8111` and
`S13Code` on `:8113`. Thirteen of fourteen cases completed. The fourteenth, `structured_growth`,
failed on a Gemini free-tier `429` quota burn rather than on logic — all three researcher nodes
failed, the planner still patched in the distiller, and no answer was invented. The four
required cases:

**1. Live expansion — `asyncio_research`** (`run-d246b9a7dd02`, 28.0s)

```text
Search for 'Python asyncio best practices', read the top 3 results, and give me a short
numbered list of the advice they agree on.
```

The graph starts with one node. Only after `search` returns three URLs does it earn three
fetches — the ordered trace is `run_started → graph_patched: add [search] → task_succeeded:
search → graph_patched: add [fetch_1, fetch_2, fetch_3]` (all three `task_started` before any
`task_succeeded`) `→ graph_patched: add [distill] → graph_patched: add [answer] → finish`.
Assignments: `search`/`fetch_*` local tools, `distill` and `answer` on `gemini_1` /
`gemini-flash-latest`. Final answer, on four pieces of evidence: *"Based on the supplied text
from the search results, there is insufficient evidence to provide a list of best practices
agreed upon by all three."* The fetches succeeded and the pages were real; the answer worker
still refused to claim agreement it had not been shown.

**2. Durable memory round trip — `birthday_write` then `birthday_read`**
(`run-d0a05d14ee6f`, `run-29a5195d4d55`)

```text
My mom's birthday is 15 May 2026. Remember that and give me a calendar reminder for two weeks
before and on the day.
When is mom's birthday?
```

Write run: `recall` and `remember` start as independent nodes; only after the durable fact
write does the graph add `calendar_writer`, which produces two real `.ics` artifacts (1 May and
15 May). Read run, a separate run with its own run id: `recall → answer`. Final answer:
*"You told me that your mom's birthday is 15 May 2026 [api://agent/runs]."* It cites the user's
original statement, not its own earlier answer — `answer_with_evidence` on `gemini_1`.

**3. Semantic document query — `attention_index`** (`run-78f4e0897245`, 76.6s)

```text
Index the file papers/attention.txt and tell me what the three key contributions of the
Transformer architecture are according to this paper.
```

Graph: `index_file → recall → distill (paper_distiller) → answer`. Extraction kept 213 of 898
words and recorded 685 excluded wrapper words. Phi-4 (`phi4:latest`, `ollama_topic_segmenter`)
produced four chunks of **46, 102, 40 and 25 words** — the reference boundaries exactly — with
decisions `suffix_rollover ×3` then `below_semantic_floor` for the 25-word tail. Re-indexing
the unchanged file returned `idempotent: true` rather than four more records. Embeddings:
`nomic-embed-text`, 768-dim. Distiller and answer on `gemini_1` / `gemini-flash-latest`.

**4. A2A wait/resume — the live delegated run** (`run-5b8103767c4e`, below in Part 2)

**One honest limitation the trace exposed.** The A2A trace is the one that did not hold up. The
node parked, the remote task ran, and the node resumed — but the resume path was
`dispatch_waiting`, which `await`s `remote.wait(task_id)` and so holds an open gRPC stream for
the entire remote task. The executor frees a worker slot; the dispatching coroutine does not go
away. The claim that waiting "lets an agent sleep for six hours without holding a Python task
open" was not delivered by that path. Worse, `remote_ids` and `results` were plain in-memory
dicts: kill the process mid-task and the node is durably `WAITING` with nothing left that knows
what it was waiting for. `DurablePushConfigs` persisted push *configs* but never this mapping.
Everything in Part 2 exists to close that specific gap.

A second, smaller limitation visible across every case above: answers are truncated at roughly
120 characters by the gateway's token cap, so several "final results" quoted here stop
mid-sentence. That is a gateway configuration limit, not a graph or memory failure.

### Part 2 — the extension

**The user-visible capability.** A node that delegates to a remote A2A agent now parks with
nothing held open, and the run survives the process that started it. The HTTP request returns
immediately with the node `waiting`; the remote agent's signed webhook arrives later — minutes
or a restart later — and drives the exact node to completion. A replayed webhook cannot resume
it twice.

**The exact API request.**

```sh
curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "prompt": "Slow remote report: explain in two lines why an agent card is not permission to access local memory.",
    "tenant_id": "course", "project_id": "s13",
    "user_id": "student-01", "agent_id": "assistant"
  }'
```

**The graph and ordered event trace.** `run-5b8103767c4e`. The request returned **HTTP 200 in
0.40s** with the node parked; the run finished later, out of band.

```json
{"run_id": "run-5b8103767c4e", "status": "waiting", "waiting": ["remote_specialist"],
 "remote_task_ids": {"remote_specialist": "7789595e-59b5-4e70-a9b0-5e9b1505ea0d"}}
```

```
 1. run_started
 2. graph_patched          add [remote_specialist], wait [remote_specialist]
 3. a2a_task_progress      remote_specialist   <- pre-terminal push, node stays parked
 4. a2a_task_dispatched    remote_specialist
 5. a2a_task_completed     remote_specialist   <- signed webhook over loopback TCP
 6. graph_patched          resume [remote_specialist]
 7. run_resumed
 8. task_started           remote_specialist
 9. task_succeeded         remote_specialist
10. graph_patched          add [answer]
11. task_started           answer
12. task_succeeded         answer
13. graph_patched          finish
```

Event 2 adds the node and parks it in **one patch**, so the node is durably `WAITING` before any
dispatch happens — a crash between the two cannot leave a remote task that nothing is waiting
for. Events 3 and 4 are in that order because the remote's `working` push genuinely overtook our
own dispatch bookkeeping; at-least-once delivery gives no ordering guarantee against the
dispatching call returning. That race is why the correlation is carried in the A2A **context
id** (`run_id::node_id`) as well as the task id, and why the mapping row upserts rather than
updates. Events 3 and 5 are two separate `POST /v1/a2a/push` requests in the uvicorn access log.

**The actual final result.**

```
The provided evidence (`a2a://inbound/task` containing
`a2a://7789595e-59b5-4e70-a9b0-5e9b1505ea0d`) is insufficient to provide a source-backed
explanation. Therefore, an explanation for why an agent card is not permission to access
local memory cannot be established from the supplied sources.
```

That refusal is the boundary working, not the demo failing. The remote agent ran under
`MemoryScope("a2a", "inbound", "remote-agent", "s13code")`, so it could not reach the local
tenant's memory, had nothing to ground an answer on, and said so. The local answer worker then
reported the shortfall and cited the artifact's own `a2a://` provenance instead of paraphrasing
it as fact.

**Evidence and provider/agent assignments.**

| Concern | Assignment |
|---|---|
| Delegating node | `remote_specialist`, skill `a2a_result`, agent `remote-a2a` |
| Outbound transport | official generated gRPC stubs (`a2a-sdk`), `dns:///127.0.0.1:8114` |
| Inbound webhook | real loopback TCP to `127.0.0.1:8113/v1/a2a/push`, HMAC-SHA256 + bearer |
| Remote execution scope | `MemoryScope("a2a", "inbound", "remote-agent", "s13code")` |
| Local answer worker | `gemini_1` / `gemini-flash-latest`, via `glc_v3` on `:8111` |
| Mapping + replay ledger | `DurableRemoteTasks` — `a2a_node_tasks`, `a2a_push_seen` |

`S13Code` holds no provider credentials; every model call is routed through `glc_v3`.

**What changed.** `DurableRemoteTasks` lives beside the existing `DurablePushConfigs` and
persists node → remote-task plus a delivered-push ledger. `A2AGraphBridge` gains three resume
paths that all funnel through one `_settle`: `dispatch_parked` (start, persist, return holding
nothing), `on_push` (resume from a webhook; a duplicate push id is refused and logged as
`a2a_push_replayed`), and `reconcile` (re-attach to every unresolved mapping after restart).
`remote_ids` and `results` became dict-shaped views over SQLite, so existing callers and the
cancellation test are untouched, and `dispatch_waiting` is kept for backward compatibility.
`DurablePushReceiver` is the new inbound half. `GraphDelegation` is the seam the runtime uses —
it takes a node id and one sentence, so the runtime never sees protobuf or push credentials and
local evidence cannot ride along by accident.

**One defect the live run found.** The inbound A2A leg runs the same runtime with the same
planner, so the delegating prompt made it park a second node and hand the task straight back to
the peer — a federation loop that only appears once the peer is real, and one the hermetic tests
could not see because a *failed* remote task also resumes the node. The inbound leg now runs
with delegation off, and the end-to-end test asserts `TASK_STATE_COMPLETED` rather than just
"the node resumed".

### Part 3 — attacking my own claim

The attack is a **replayed push notification**: re-deliver a captured completion webhook to
resume a node twice and double-count a remote result. It is run in two places.

*Against the library* — `test_replay_attack_succeeds_without_the_ledger_and_fails_with_it` runs
both halves in one test. The pre-fix resume path was unguarded, so driving `_settle` twice
reproduces the original behaviour exactly: the graph records **two** `a2a_task_completed` events
for one remote task. Routed through `on_push`, the second delivery is refused and exactly
**one** completion remains.

*Against the deployed endpoint* — `test_a_replayed_webhook_is_refused_by_the_live_endpoint`
replays the captured delivery byte for byte against `POST /v1/a2a/push`, with its original
idempotency key and a valid HMAC signature. This is the strongest form of the attack: everything
the receiver checks is genuine except the fact that it has already been applied. The response is
`{"status": "duplicate"}`, the journal keeps one `a2a_task_completed` and one
`a2a_push_replayed`, and the continuation is not re-invoked. The ledger is a SQLite primary key,
so `test_push_seen_ledger_survives_restart` shows an attacker cannot reopen the replay window by
waiting for a redeploy.

Three related attacks are covered alongside it: an unauthenticated push and a wrongly-signed
push are both rejected `401` with the node left `waiting`; a correctly signed push naming a task
this service never delegated is rejected `404` rather than inventing local work.

### The nine A2A-track proofs

| Required proof | Test |
|---|---|
| Discovery | `test_discovery_sync_and_stream`, `test_s13code_advertises_an_a2a_agent_card` |
| Version / binding negotiation | `test_official_card_schema_and_version_negotiation` |
| Authentication failure | `test_jsonrpc_transport_requires_bearer_or_api_key`, `test_official_grpc_mount_enforces_transport_auth`, `test_an_unauthenticated_or_unsigned_push_cannot_resume_anything` |
| Task progress | `test_a_delegated_run_parks_over_http_and_a_signed_webhook_finishes_it` asserts the pre-terminal push is journalled as `a2a_task_progress` without resuming |
| Completion artifact | same test — `TASK_STATE_COMPLETED` plus a `result-…` artifact reaching the answer as evidence |
| Cancellation | `test_async_push_and_cancellation`, `test_grpc_send_stream_get_and_cancel`, `test_official_subscription_resumes_waiting_graph_and_maps_cancel` |
| Duplicate push suppression | `test_a_replayed_webhook_is_refused_by_the_live_endpoint`, `test_replayed_push_cannot_resume_a_node_twice` |
| Process restart | `test_a_run_parked_by_one_process_is_finished_by_another` (service level), `test_parked_dispatch_survives_a_process_restart` (library level) |
| Remote cannot read local memory | `test_remote_agent_cannot_reach_local_memory_outside_its_task_context`, `test_an_inbound_delegated_task_does_not_delegate_it_straight_back` |

The restart proof is deliberately not timing-dependent: the remote task is held open for the
whole first process, and the test asserts on disk that the node was still `waiting` when that
process died before starting the second one.

### Reproducing from a fresh checkout

Hermetic — no network, no provider keys, no Ollama models, every database a `tmp_path` fixture,
every identity synthetic:

```sh
git clone https://github.com/theschoolofai/S13Code.git && cd S13Code
git fetch origin pull/13/head:a2a-federation-boundary   # omit once merged
git switch a2a-federation-boundary
uv sync
uv run crawl4ai-setup            # one-time Chromium download for fetch_url
uv run ruff check .
uv run pytest -q                 # 55 passed
```

The live delegated run additionally needs `glc_v3` on `:8111` with its own `.env`, Ollama, and
these values in `S13Code/.env` (local synthetic values, never committed):

```sh
S13_BASE_URL=http://127.0.0.1:8113
S13_A2A_PUSH_RECEIVER_TOKEN=<local synthetic token>
S13_A2A_PUSH_SIGNING_SECRET=<local synthetic secret>
```

```sh
uv run uvicorn s13code.main:app --host 127.0.0.1 --port 8113
curl -s http://127.0.0.1:8113/v1/agent/runs -H 'Content-Type: application/json' \
  -d '{"prompt":"Slow remote report: explain in two lines why an agent card is not permission to access local memory.","tenant_id":"course","project_id":"s13","user_id":"student-01","agent_id":"assistant"}'
curl -s http://127.0.0.1:8113/v1/agent/runs/<run-id>
```

Every identity in this section is synthetic: `student-01` and `student-synthetic` for the API
runs, `rohan-proof` for the benchmark harness's own default, and `tenant-local` / `tenant-remote`
in the boundary proofs. No `.env`, credential, generated database, unrestricted local path or
real user memory is committed; the birthday fact quoted in Part 1 is the session's own example
prompt written under a synthetic user, and the push token and signing secret above are
placeholders for local-only values.

By default the federation peer is this service's own official gRPC surface, which proves the
protocol, the durability and the trust boundary but not cross-organisation identity, key
rotation or revocation. `S13_A2A_REMOTE_TARGET` points the same code at a different
organisation's agent.

### Two remaining limitations

`dispatch_waiting` is kept for backward compatibility and still holds a stream open for the
whole remote task; only `dispatch_parked` delivers the zero-held-connection behaviour, so
callers must opt in. And `reconcile` re-attaches by subscribing, which assumes the remote still
knows the task — a remote that forgets completed tasks would leave the node waiting until a
push arrives.

### Unrelated environment fix in this branch

`fetch_url` sent a bot User-Agent on a plain GET, and Wikipedia and realpython.com answered
`403 Forbidden`, failing two benchmark cases for reasons unrelated to A2A. It now renders
through crawl4ai/headless Chromium and falls back to the original GET if Chromium is
unavailable. Disclosed separately because it is not part of the federation work.

## License

MIT. See `LICENSE`.
