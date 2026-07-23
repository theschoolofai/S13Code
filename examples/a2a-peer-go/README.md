# S13 Go A2A peer

Minimal non-Python [A2A 1.0](https://a2a-protocol.org/) worker used for cross-language interop proofs.

Requires Go 1.22+ (`go.mod` pins `toolchain go1.24.4` so newer macOS can auto-fetch a working toolchain).

## Run

```bash
cd examples/a2a-peer-go
GO_PEER_BEARER=peer-secret GO_PEER_PUSH_SIGNING_SECRET=webhook-secret go run ./cmd/peer
```

Env:

| Variable | Default | Meaning |
|---|---|---|
| `GO_PEER_ADDR` | `:8200` | Listen address |
| `GO_PEER_BASE_URL` | `http://127.0.0.1:<port>` | Public base used in the Agent Card JSONRPC URL |
| `GO_PEER_BEARER` | _(empty)_ | If set, `POST /a2a` requires `Authorization: Bearer …` |
| `GO_PEER_PUSH_SIGNING_SECRET` | _(empty)_ | HMAC secret for `A2A-Signature` on outbound pushes |
| `GO_PEER_DB` | _(empty)_ | SQLite path for durable tasks + push ledger; empty = memory only |

## Surface

- `GET /healthz` — public
- `GET /.well-known/agent-card.json` — public
- `POST /a2a` — JSON-RPC; bearer-gated when `GO_PEER_BEARER` is set
  - `message/send` — echo completes immediately; text containing `slow` (optional `slow 200ms`) returns `working` then completes
  - optional `configuration.pushNotificationConfig` → signed webhook with retries + `Idempotency-Key` ledger
  - `tasks/get` / `tasks/cancel` — cancel wins over late completion

## Tests

```bash
go test ./...
```

From the repo root (requires `go` on `PATH`):

```bash
pytest -m go_peer tests/test_go_peer_*.py
```

S13 wiring (Step 6): set `S13_A2A_GO_PEER=http://127.0.0.1:8200` and prompt with
`delegate to go peer: <text>`. Only that text is sent; local memory never crosses the boundary.

## Part 3 — adversarial late completion after cancel

**Claim:** after S13 marks a Go-peer task cancelled locally, a late remote `completed`
artifact must not become usable evidence — even if the peer never received `tasks/cancel`.

**Attack:** send `slow 250ms late-leak …`, fence cancel locally without notifying the peer,
wait until the peer finishes.

| Mode | Flag | Outcome |
|---|---|---|
| Before fix | `GoPeerClient(..., accept_late_completions=True)` | leaks `completed` + artifact text |
| After fix | default (`accept_late_completions=False`) | `discarded_late_completion`, empty text, `canceled` |

```bash
pytest -m go_peer tests/test_go_peer_adversarial.py -v
```

## Full proof checklist

```bash
# From repo root — skips if ``go`` is missing; set S13_REQUIRE_GO_PEER=1 to fail instead
uv run python scripts/prove_go_a2a_peer.py
S13_REQUIRE_GO_PEER=1 uv run pytest -m go_peer -q
```

| Proof | Covered by |
|---|---|
| Discovery | card GET + `validate_agent_card` |
| Version/binding negotiation | `negotiate_interface` → JSONRPC/1.0 |
| Auth failure | 401 without bearer |
| Task progress | `slow` → `working` then complete |
| Completion artifact | echo / slow artifact text |
| Cancellation | cancel + no late peer overwrite |
| Duplicate push suppression | retries + idempotency ledger |
| Process restart | SQLite snapshot + in-flight recover |
| Memory isolation | other-tenant secret never crosses A2A |
| Part 3 late completion | `accept_late_completions` before/after |
