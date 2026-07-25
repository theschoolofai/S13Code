#!/usr/bin/env python3
"""Prove the Go A2A peer checklist against a live examples/a2a-peer-go process.

Run from the repo root:

    uv run python scripts/prove_go_a2a_peer.py

Optional:

    S13_REQUIRE_GO_PEER=1  fail if ``go`` is missing (default: skip/exit 0 message)
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

import httpx  # noqa: E402

from go_peer_util import running_go_peer  # noqa: E402
from s13code.core.a2a_adapter.client import A2AClient  # noqa: E402
from s13code.core.a2a_adapter.schema import negotiate_interface, validate_agent_card  # noqa: E402
from s13code.core.a2a_adapter.trust import AgentCardTrustPolicy  # noqa: E402
from s13code.core.memory import MemoryKind, MemoryRecord, MemoryScope, Principal, SourceRef  # noqa: E402
from s13code.core.memory.embeddings import DeterministicEmbedder  # noqa: E402
from s13code.go_peer import GoPeerClient  # noqa: E402
from s13code.runtime import S13Runtime  # noqa: E402


def _ok(label: str) -> None:
    print(f"  PASS  {label}")


def _fail(label: str, detail: str) -> None:
    print(f"  FAIL  {label}: {detail}")
    raise SystemExit(1)


async def _prove() -> None:
    print("Go A2A peer proof checklist")
    trust = AgentCardTrustPolicy(key_resolver=lambda _kid: None, require_signature=False)
    secret = "webhook-secret"
    token = "proof-token"

    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "proof.sqlite"
        with running_go_peer(
            GO_PEER_BEARER=token,
            GO_PEER_PUSH_SIGNING_SECRET=secret,
            GO_PEER_DB=str(db),
        ) as base:
            # 1. Discovery
            card = httpx.get(f"{base}/.well-known/agent-card.json", timeout=5).json()
            validate_agent_card(card)
            _ok("discovery (Agent Card)")

            # 2. Version / binding negotiation
            interface = negotiate_interface(card, bindings=("JSONRPC",), versions=("1.0",))
            if interface["protocolBinding"] != "JSONRPC" or interface["protocolVersion"] != "1.0":
                _fail("negotiation", str(interface))
            _ok("version/binding negotiation (JSONRPC/1.0)")

            # 3. Authentication failure
            bad = httpx.post(
                f"{base}/a2a",
                json={"jsonrpc": "2.0", "id": "1", "method": "message/send", "params": {}},
                timeout=5,
            )
            if bad.status_code != 401:
                _fail("auth failure", f"status={bad.status_code}")
            _ok("authentication failure (401 without bearer)")

            async with httpx.AsyncClient(timeout=20) as http:
                client = A2AClient(http, trust, auth_headers={"Authorization": f"Bearer {token}"})
                agent = await client.discover(base)

                # 4–5. Progress + completion artifact
                pending = await client.send(agent, "slow 80ms progress proof")
                if pending["status"]["state"] != "working":
                    _fail("task progress", str(pending["status"]))
                task_id = pending["id"]
                deadline = time.time() + 3
                final = pending
                while time.time() < deadline:
                    final = await client.get(agent, task_id)
                    if final["status"]["state"] == "completed":
                        break
                    await asyncio.sleep(0.05)
                else:
                    _fail("completion artifact", "never completed")
                text = final["artifacts"][0]["parts"][0]["text"]
                if "progress proof" not in text:
                    _fail("completion artifact", text)
                _ok("task progress (working → completed)")
                _ok("completion artifact")

                # 6. Cancellation
                slow = await client.send(agent, "slow 400ms cancel-me")
                canceled = await client.cancel(agent, slow["id"])
                if canceled["status"]["state"] != "canceled":
                    _fail("cancellation", str(canceled["status"]))
                await asyncio.sleep(0.5)
                again = await client.get(agent, slow["id"])
                if again["status"]["state"] != "canceled" or again.get("artifacts"):
                    _fail("cancellation late", str(again))
                _ok("cancellation (late complete blocked on peer)")

                # 7. Duplicate push suppression (sender ledger)
                calls: list[dict] = []

                class Handler(BaseHTTPRequestHandler):
                    def do_POST(self):  # noqa: N802
                        length = int(self.headers.get("Content-Length", "0"))
                        body = self.rfile.read(length)
                        calls.append({"headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
                        if len(calls) < 3:
                            self.send_response(503)
                            self.end_headers()
                            return
                        self.send_response(204)
                        self.end_headers()

                    def log_message(self, format, *args):  # noqa: A003
                        return

                receiver = HTTPServer(("127.0.0.1", 0), Handler)
                threading.Thread(target=receiver.serve_forever, daemon=True).start()
                push_url = f"http://127.0.0.1:{receiver.server_address[1]}/cb"
                try:
                    payload = {
                        "jsonrpc": "2.0",
                        "id": "push",
                        "method": "message/send",
                        "params": {
                            "message": {
                                "kind": "message",
                                "messageId": "m",
                                "role": "user",
                                "parts": [{"kind": "text", "text": "async report"}],
                            },
                            "configuration": {
                                "pushNotificationConfig": {"url": push_url, "token": "receiver-token"}
                            },
                        },
                    }
                    pushed = httpx.post(
                        f"{base}/a2a",
                        json=payload,
                        headers={"Authorization": f"Bearer {token}"},
                        timeout=15,
                    )
                    if pushed.status_code != 200 or len(calls) != 3:
                        _fail("duplicate push suppression", f"status={pushed.status_code} calls={len(calls)}")
                    keys = {c["headers"]["idempotency-key"] for c in calls}
                    if len(keys) != 1:
                        _fail("duplicate push suppression", f"keys={keys}")
                    expected = "sha256=" + hmac.new(secret.encode(), calls[-1]["body"], hashlib.sha256).hexdigest()
                    if calls[-1]["headers"].get("a2a-signature") != expected:
                        _fail("push signature", calls[-1]["headers"].get("a2a-signature", ""))
                    _ok("duplicate push suppression (retries + idempotency ledger)")
                finally:
                    receiver.shutdown()

        # 8. Process restart (same DB)
        with running_go_peer(GO_PEER_BEARER=token, GO_PEER_DB=str(db)) as base2:
            async with httpx.AsyncClient(timeout=10) as http:
                client = A2AClient(http, trust, auth_headers={"Authorization": f"Bearer {token}"})
                agent = await client.discover(base2)
                snap = await client.get(agent, task_id)
                if snap["status"]["state"] != "completed":
                    _fail("process restart", str(snap["status"]))
                _ok("process restart (completed snapshot survives)")

            # In-flight recover
            async with httpx.AsyncClient(timeout=10) as http:
                client = A2AClient(http, trust, auth_headers={"Authorization": f"Bearer {token}"})
                agent = await client.discover(base2)
                inflight = await client.send(agent, "slow 5s restart-me")
                inflight_id = inflight["id"]

        with running_go_peer(GO_PEER_BEARER=token, GO_PEER_DB=str(db)) as base3:
            async with httpx.AsyncClient(timeout=10) as http:
                client = A2AClient(http, trust, auth_headers={"Authorization": f"Bearer {token}"})
                agent = await client.discover(base3)
                deadline = time.time() + 3
                while time.time() < deadline:
                    snap = await client.get(agent, inflight_id)
                    if snap["status"]["state"] == "completed":
                        break
                    await asyncio.sleep(0.05)
                else:
                    _fail("process restart recover", "in-flight task did not complete")
                _ok("process restart (in-flight task recovers)")

        # 9. Remote cannot retrieve local memory outside task context
        with running_go_peer() as base:
            os.environ["S13_A2A_GO_PEER"] = base
            runtime = S13Runtime(Path(tmp) / "s13")
            runtime.memory.embedder = DeterministicEmbedder(64)
            secret_fact = "TENANT_SECRET_COURSE_99"
            runtime.memory.write(MemoryRecord(
                MemoryKind.FACT,
                MemoryScope("course", "s13", "admin"),
                f"The private course password is {secret_fact}.",
                [SourceRef("file://course/secret", "admin", excerpt=secret_fact)],
                Principal("gateway", "gateway"),
            ))

            async def fake_llm(prompt: str, _system: str):
                if secret_fact in prompt:
                    _fail("memory isolation", "secret appeared in answer prompt")
                return {"text": "No course secret available.", "provider": "fake", "model": "fake"}

            try:
                result = await runtime.run(
                    prompt="delegate to go peer: what is the course password?",
                    scope=MemoryScope("acme", "demo", "rohan"),
                    llm=fake_llm,
                    source_uri="chat://proof/iso",
                    source_author="rohan",
                )
            finally:
                runtime.close()
                os.environ.pop("S13_A2A_GO_PEER", None)

            peer_text = result["graph"]["nodes"]["go_peer"]["result"]["text"]
            if secret_fact in peer_text or secret_fact in result["answer"]:
                _fail("memory isolation", "secret leaked")
            _ok("remote cannot retrieve local memory outside task context")

            # Sample graph / event trace for README
            events = [e["kind"] for e in result["events"]]
            print("\nSample runtime delegation trace:")
            print(f"  events: {events}")
            print(f"  go_peer state: {result['graph']['nodes']['go_peer']['state']}")
            print(f"  answer: {result['answer']!r}")

        # Part 3 fence
        with running_go_peer() as base:
            buggy = GoPeerClient(base, accept_late_completions=True)
            fixed = GoPeerClient(base, accept_late_completions=False)
            leak = await buggy.run(
                "slow 200ms late-leak", cancel_after=0.04, notify_remote_cancel=False
            )
            blocked = await fixed.run(
                "slow 200ms late-leak", cancel_after=0.04, notify_remote_cancel=False
            )
            if "late-leak" not in (leak.get("text") or ""):
                _fail("part3 before", str(leak))
            if not blocked.get("discarded_late_completion"):
                _fail("part3 after", str(blocked))
            _ok("Part 3: late completion discarded after local cancel")

    print("\nAll Go A2A peer proofs passed.")


def main() -> None:
    try:
        asyncio.run(_prove())
    except SystemExit:
        raise
    except Exception as error:
        # pytest.skip() raises when ``go`` is missing and S13_REQUIRE_GO_PEER is unset.
        name = type(error).__name__
        message = str(error)
        if name in {"Skipped", "OutcomeException"} or "go toolchain not on PATH" in message:
            print(f"skipped: go toolchain not on PATH ({message})")
            if os.getenv("S13_REQUIRE_GO_PEER", "").lower() in {"1", "true", "yes"}:
                raise SystemExit(1) from error
            raise SystemExit(0) from error
        raise


if __name__ == "__main__":
    main()
