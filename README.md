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

### The user-visible capability

A graph node that delegates work to a remote A2A agent can now genuinely sleep. Before this
change a delegating node was durably `WAITING` in SQLite, but the knowledge of *which remote
task it was waiting for* lived in a plain Python dict, and the dispatching coroutine held an
open gRPC `SubscribeToTask` stream for the entire remote task. So the durability was only
half real: if the process died mid-task the graph came back with a node waiting forever on a
task whose id no longer existed anywhere, and a long delegation pinned a live connection the
whole time. After this change the node↔remote-task mapping is persisted, dispatch can return
immediately holding nothing open, and a restarted process re-attaches to every unfinished
delegation. A replayed push notification can no longer resume a node twice.

### The exact API request

```python
request = p.SendMessageRequest(message=p.Message(
    message_id="m", role=p.ROLE_USER,
    parts=[p.Part(text="produce the quarterly risk summary")]))

remote_task_id = await bridge.dispatch_parked(store, "risk-run", "remote", request)
# ... process exits here ...
resumed = await A2AGraphBridge(remote, DurableRemoteTasks(mapping)).reconcile(store)
```

### The graph and ordered event trace

One node, `remote`, running skill `a2a_result`, agent `remote-a2a`. The trace below is the
real output of the sequence above — the process restart happens between events 3 and 4:

```
node state after run        : waiting  waiting=('remote',)
dispatch_parked returned    : 2fc3caa3-2234-4ec8-bb50-acef34b46143  (no stream held)
unresolved mapping on disk  : [('risk-run', 'remote', '2fc3caa3-2234-4ec8-bb50-acef34b46143')]
--- process restart ---
mapping recovered           : 2fc3caa3-2234-4ec8-bb50-acef34b46143
reconcile resumed           : [('risk-run', 'remote')]
replayed push accepted?     : False

ordered event trace:
   1. run_started
   2. graph_patched
   3. a2a_task_dispatched remote
   4. a2a_task_completed remote
   5. graph_patched
   6. run_resumed
   7. task_started remote
   8. task_succeeded remote
   9. graph_patched
```

Event 3 is new: the dispatch is now recorded when the remote task *starts*, not only when it
finishes, so an interrupted delegation is visible in the log rather than silent.

### The actual final result

```json
{"remote_task_id": "2fc3caa3-2234-4ec8-bb50-acef34b46143",
 "state": 3,
 "artifacts": ["result-2fc3caa3-2234-4ec8-bb50-acef34b46143"]}
```

`state: 3` is `TASK_STATE_COMPLETED`. The run reports `finished: True` — a node parked by one
process was carried to completion by a different one.

### Evidence and provider/agent assignments

| Concern | Assignment |
|---|---|
| Delegating node | skill `a2a_result`, agent `remote-a2a` |
| Remote execution | `A2ADemoServer` over the official generated gRPC stubs (`a2a-sdk`) |
| Mapping + replay ledger | `DurableRemoteTasks`, SQLite, `a2a_node_tasks` / `a2a_push_seen` |
| Local reasoning | unchanged — routed through `glc_v3`; `S13Code` never holds provider keys |

Persistence lives in `DurableRemoteTasks` beside the existing `DurablePushConfigs`. That class
already persisted push *configs* — where to deliver a notification — but never which task a
node awaited, which is precisely why restart recovery was impossible. `remote_ids` and
`results` are now dict-shaped views over SQLite, so existing callers are unchanged.

### The adversarial failure and its fix

The attack is a **replayed push notification**: an attacker re-delivers a captured completion
callback to resume a node twice, double-counting a remote result.

`test_replay_attack_succeeds_without_the_ledger_and_fails_with_it` runs both halves in one
test. The pre-fix resume path was unguarded — every delivery went straight through — so
driving it twice reproduces the original behaviour and the graph records **two**
`a2a_task_completed` events for one remote task. Routed through `on_push`, the second delivery
is refused, logged as `a2a_push_replayed`, and leaves exactly **one** completion. The ledger is
a SQLite primary key, so the suppression survives restart too — an attacker cannot reopen the
replay window by waiting for a redeploy.

### Reproducing from a fresh checkout

```sh
git clone https://github.com/theschoolofai/S13Code.git && cd S13Code
uv sync
uv run ruff check .
./.venv/bin/python -m pytest -q
```

Result: **49 passed** — the 44 the reference build ships, plus 5 added here. No network,
no provider keys, and no Ollama models are needed for these proofs; identities are synthetic
(`tenant-local` / `tenant-remote`) and every database is a `tmp_path` fixture.

The five added proofs:

| Test | Proves |
|---|---|
| `test_parked_dispatch_survives_a_process_restart` | process restart |
| `test_replayed_push_cannot_resume_a_node_twice` | duplicate push suppression |
| `test_replay_attack_succeeds_without_the_ledger_and_fails_with_it` | the attack, before and after |
| `test_push_seen_ledger_survives_restart` | suppression outlives the process |
| `test_remote_agent_cannot_reach_local_memory_outside_its_task_context` | memory boundary holds under federation |

Discovery, version/binding negotiation, authentication failure, task progress, completion
artifact and cancellation are already proven by the reference suite and still pass unchanged.

### One honest limitation

`dispatch_waiting` is kept as-is for backward compatibility and still holds a stream open for
the whole remote task; only `dispatch_parked` delivers the zero-held-connection behaviour.
Callers must opt in. `reconcile` also re-attaches by subscribing, so it assumes the remote
still knows the task — a remote that forgets completed tasks would leave the node waiting, and
closing that needs a push receiver endpoint rather than a reconciliation pass.

### Unrelated environment fix in this branch

`fetch_url` sent a bot User-Agent on a plain GET, and Wikipedia and realpython.com answered
`403 Forbidden`, failing two benchmark cases for reasons unrelated to A2A. It now renders
through crawl4ai/headless Chromium and falls back to the original GET if Chromium is
unavailable. This is disclosed separately because it is not part of the federation work.

## License

MIT. See `LICENSE`.
