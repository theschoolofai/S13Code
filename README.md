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

## Extension: non-Python Go A2A peer (Part 2 + Part 3)

### 1. User-visible capability

S13 discovers and delegates work to a foreign **Go** A2A 1.0 JSON-RPC peer
(`examples/a2a-peer-go`). The peer never receives `MemoryStore`, gateway
credentials, or cross-tenant scope — only the explicit task text.

### 2. Exact prompt / API

```bash
# Terminal A — Go peer
cd examples/a2a-peer-go
GO_PEER_DB=/tmp/go-peer.sqlite go run ./cmd/peer

# Terminal B — S13 (after glc_v3 is up)
export S13_A2A_GO_PEER=http://127.0.0.1:8200
uv run s13code serve
```

```bash
curl -s http://127.0.0.1:8113/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "acme",
    "project_id": "demo",
    "user_id": "rohan",
    "prompt": "delegate to go peer: hello from graph"
  }'
```

### 3. Graph and ordered event trace

A successful delegation run looks like:

```text
events: run_started → graph_patched → task_started(go_peer) → task_succeeded(go_peer)
        → graph_patched → task_started(answer) → task_succeeded(answer) → graph_patched(finish)
nodes:  go_peer=succeeded, answer=succeeded
```

### 4–5. Final result, evidence, agents

- `go_peer` result text: `done: hello from graph` with source `a2a://go-peer/<task-id>`
- Answer worker cites that remote evidence (`kind=a2a_remote`)
- Agent assignment: `go_peer` skill / `go_a2a_delegate`; answer via gateway LLM

### 6. Adversarial failure and fix

**Attack:** local cancel fence without notifying the peer; peer still completes with an artifact.

| Mode | Flag | Outcome |
|---|---|---|
| Before fix | `accept_late_completions=True` | leaks `completed` + artifact |
| After fix | default | `discarded_late_completion`, empty text, `canceled` |

### 7. Reproduce from a fresh checkout

```bash
uv sync --dev
cd examples/a2a-peer-go && go test ./... && cd ../..
S13_REQUIRE_GO_PEER=1 uv run pytest -m go_peer -q
S13_REQUIRE_GO_PEER=1 uv run python scripts/prove_go_a2a_peer.py
```

Proof checklist covered by the script and `-m go_peer` tests: discovery, JSONRPC/1.0
negotiation, auth failure, progress, completion artifact, cancellation, duplicate push
suppression, process restart, memory isolation, Part 3 late-completion discard.

Without Go on `PATH`, `-m go_peer` tests **skip** unless `S13_REQUIRE_GO_PEER=1`
(then they fail). CI runs a dedicated `go-peer` job with Go installed.

See [`examples/a2a-peer-go/README.md`](examples/a2a-peer-go/README.md) for peer env vars and surface.

## Extension: signed Agent Card trust (verified outbound delegation)

### 1. User-visible capability

> S13 cryptographically verifies a peer's Agent Card against a trusted key before
> delegating, rejecting tampered, unsigned, or untrusted-key cards — closing the
> card-substitution attack where a forged card redirects delegated tasks.

Threat model, precisely: this closes the **card-substitution / tampering MITM**,
where an attacker serves or alters a card (e.g. rewrites the task `url`) to redirect
S13's delegated tasks to itself. It authenticates *card integrity + agent identity*
against a pre-shared key registry. It does **not** encrypt the task channel — that's
TLS's job, a separate layer.

### 2. Exact code path

```python
from s13code.go_peer import GoPeerClient

peer = GoPeerClient.from_env()  # wires key_resolver_from_env() when S13_A2A_TRUSTED_KEYS is set
result = await peer.run("hello from graph")  # CardTrustError before message/send if the card fails trust
```

`key_resolver_from_env()` parses `S13_A2A_TRUSTED_KEYS=kid=/path/to/pub.pem[,kid2=/path2]`
(see `.env.example`); `require_signature` is `True` iff at least one key is
configured, so verification is strictly opt-in — with the var unset, `GoPeerClient`
behaves exactly as before (unsigned cards accepted). The enforcement hook itself,
`A2AClient.discover()`, is peer-agnostic; `GoPeerClient.from_env()` is the one
production call site that now wires a real trusted-key registry into it.

### 3. Graph and ordered event trace

```text
discover() → GET /.well-known/agent-card.json → trust.verify(card)
  accept  → negotiate_interface() → DiscoveredAgent → message/send may proceed
  reject  → CardTrustError raised → discover() aborts → message/send never sent
```

### 4–5. Final result, evidence, agents

- Accept path: `discover()` returns a `DiscoveredAgent` with the negotiated JSONRPC
  endpoint (`tests/test_a2a_signed_card_trust.py::test_valid_signed_card_discovers_and_negotiates`).
- Reject paths: tampered, unsigned, or untrusted-kid cards all raise `CardTrustError`
  before any interface negotiation; `test_rejected_discovery_means_no_task_is_ever_delegated`
  proves a peer's `task_handler` is never invoked (server-side call count, not just a
  caught exception) when the card fails verification.
- No LLM/agent involved — this is a pure cryptographic path in `trust.py`/`client.py`/`go_peer.py`.

### 6. Adversarial failure and fix

**Attack:** an attacker without S13's trusted signing key serves a forged card whose
interface `url` points at their own endpoint (card-substitution).

| Mode | Config | Outcome |
|---|---|---|
| Before fix | `GoPeerClient`'s original default (`key_resolver=lambda _: None, require_signature=False`) | forged (unsigned) card accepted; S13 would delegate to the attacker URL |
| After fix | `S13_A2A_TRUSTED_KEYS` configured → `GoPeerClient.from_env()` builds `require_signature=True` + a real resolver | `CardTrustError` raised; S13 refuses, `message/send` never sent |

### 7. Reproduce from a fresh checkout

```bash
uv sync
uv run pytest s13code/core/a2a_adapter/tests/test_trust_resolver.py -v
uv run pytest tests/test_a2a_signed_card_trust.py -v
uv run pytest -q
uv run ruff check .
```

## License

MIT. See `LICENSE`.
