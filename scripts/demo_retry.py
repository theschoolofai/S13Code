"""End-to-end demo: retry policy on a network-bound skill.

Boots the FastAPI app in-process (via ``TestClient``) with a stubbed
``fetch_url`` that raises :class:`TransientError` twice before returning.
A stubbed ``gateway_text_llm`` supplies a canned grounded answer so no
external provider is required. The script then POSTs a real
``/v1/agent/runs`` request and prints:

  1. the prompt,
  2. the resulting graph (nodes + edges),
  3. the ordered event trace with ``task_retry_scheduled`` events
     highlighted,
  4. the final answer,
  5. the provider/agent assignments.

Fully offline: no ``glc_v3``, no Ollama, no external network.

Run:
    uv run python scripts/demo_retry.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path


def _section(title: str) -> None:
    line = "=" * len(title)
    print(f"\n{line}\n{title}\n{line}")


async def _fake_gateway(_app, prompt: str, _system: str) -> dict[str, str]:
    return {
        "text": ("The requested page eventually loaded after two transient failures; "
                 "the retry policy absorbed both without escalating a task_failed event."),
        "provider": "demo-stub",
        "model": "demo-stub",
    }


class _FlakyFetcher:
    """Stateful stub for ``s13code.runtime.fetch_url`` that fails twice then succeeds."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, url: str) -> dict[str, object]:
        # Import lazily so the stub can be swapped in before app init reads
        # the retry module.
        from s13code.core.live_graph.retry import TransientError

        self.calls += 1
        if self.calls <= 2:
            raise TransientError(f"connection reset (simulated attempt {self.calls})")
        return {
            "url": url,
            "status": 200,
            "content_type": "text/plain",
            "text": f"successful fetch of {url} on attempt {self.calls}",
        }


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="s13-retry-demo-"))
    (tmp / "sandbox").mkdir()
    os.environ["S13_DATA_DIR"] = str(tmp / "state")
    os.environ["S13_A2A_GRPC_ENABLED"] = "0"
    os.environ["S13_SANDBOX_ROOT"] = str(tmp / "sandbox")

    # Delayed imports so environment variables are read at app init time.
    from fastapi.testclient import TestClient

    import s13code.routes as routes
    import s13code.runtime as runtime_module
    from s13code.core.memory.embeddings import DeterministicEmbedder
    from s13code.main import app

    fetcher = _FlakyFetcher()
    routes.gateway_text_llm = _fake_gateway
    runtime_module.fetch_url = fetcher

    prompt = "Fetch https://example.test/page and tell me what it says."

    with TestClient(app) as client:
        # Deterministic embedder so the offline path is stable end-to-end.
        client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
        response = client.post(
            "/v1/agent/runs",
            json={
                "tenant_id": "demo",
                "project_id": "retry-proof",
                "user_id": "student-01",
                "prompt": prompt,
            },
        )
    if response.status_code != 200:
        print(f"[FAIL] HTTP {response.status_code}: {response.text}", file=sys.stderr)
        return 1
    body = response.json()

    _section("Prompt")
    print(prompt)

    _section(f"Graph ({len(body['graph']['nodes'])} nodes, {len(body['graph']['edges'])} edges)")
    for node_id, node in body["graph"]["nodes"].items():
        print(f"  {node_id:12s}  skill={node['skill']:24s}  state={node['state']}")
    for parent, child in body["graph"]["edges"]:
        print(f"  edge  {parent} -> {child}")

    _section("Ordered event trace (retry events highlighted)")
    for event in body["events"]:
        marker = "  <-- RETRY" if event["kind"] == "task_retry_scheduled" else ""
        node = event["node_id"] if event["node_id"] is not None else "-"
        print(f"  #{event['sequence']:3d}  {event['kind']:22s}  node={node:14s}{marker}")
        if event["kind"] == "task_retry_scheduled":
            payload = event["payload"]
            print(f"        attempt={payload['attempt']}  "
                  f"backoff_ms={payload['backoff_ms']}  "
                  f"error={payload['error']!r}")

    _section(f"Flaky fetcher call count: {fetcher.calls}")
    if fetcher.calls != 3:
        print(f"[FAIL] expected 2 transient failures + 1 success (3 calls), got {fetcher.calls}",
              file=sys.stderr)
        return 1

    _section("Final answer")
    print(body.get("answer") or "(no answer produced)")

    _section("Provider / agent assignments")
    print(json.dumps(body.get("trace", {}).get("agents", {}), indent=2, default=str))

    retry_events = [e for e in body["events"] if e["kind"] == "task_retry_scheduled"]
    fetch_state = body["graph"]["nodes"].get("fetch_1", {}).get("state")
    answer_state = body["graph"]["nodes"].get("answer", {}).get("state")

    _section("Result summary")
    print(f"  retry events recorded:   {len(retry_events)} (expected 2)")
    print(f"  fetch_1 final state:     {fetch_state} (expected succeeded)")
    print(f"  answer final state:      {answer_state} (expected succeeded)")
    print(f"  run status:              {body.get('status')}")

    ok = (len(retry_events) == 2 and fetch_state == "succeeded"
          and answer_state == "succeeded" and body.get("status") == "completed")
    if not ok:
        print("[FAIL] end-to-end invariants not met", file=sys.stderr)
        return 1

    print("\n[OK] Retry policy demo: 2 transient failures absorbed, 1 successful attempt, "
          "grounded answer produced.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
