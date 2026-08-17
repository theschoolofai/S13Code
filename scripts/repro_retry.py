"""End-to-end proof of the transient-vs-permanent retry policy.

Starts a local origin that is deliberately flaky, asks the running `S13Code`
service to fetch it, and prints the graph, the ordered event trace, the
provider/agent assignments and the final answer for two scenarios:

1. a **transient** origin - 503 for the first two requests, then a real page.
   The graph must retry and finish with a grounded answer.
2. a **permanent** origin - 404 forever. The graph must *not* retry, and must
   still answer by explaining the failure.

Nothing here is mocked inside `S13Code`: the requests cross real HTTP, the
graph is the durable one, and the answer comes back through `glc_v3`.

    uv run python scripts/repro_retry.py --base-url http://127.0.0.1:8113
"""

from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

PAGE = (b"<html><body><h1>Quarterly reliability report</h1>"
        b"<p>The retry budget absorbed three upstream incidents this quarter. "
        b"Mean time to recovery was four minutes. No incident required manual intervention.</p>"
        b"</body></html>")

# Synthetic identities only; nothing here refers to a real tenant or person.
SCOPE = {"tenant_id": "synthetic-course", "project_id": "retry-proof",
         "user_id": "student-synthetic", "agent_id": "assistant"}


class FlakyHandler(BaseHTTPRequestHandler):
    """503 for the first `fail_times` requests to /report, then the page."""

    fail_times = 2
    seen = 0
    lock = threading.Lock()

    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        return

    def do_GET(self):  # noqa: N802 - stdlib naming
        if self.path == "/always-missing":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        with FlakyHandler.lock:
            FlakyHandler.seen += 1
            attempt = FlakyHandler.seen
        if attempt <= FlakyHandler.fail_times:
            self.send_response(503, "Service Unavailable")
            self.send_header("Retry-After", "1")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(PAGE)))
        self.end_headers()
        self.wfile.write(PAGE)


def render(title: str, body: dict) -> str:
    graph = body.get("graph", {})
    nodes = graph.get("nodes", {})
    lines = [f"## {title}", "",
             f"status: `{body.get('status')}` · run: `{body.get('run_id')}`", "",
             "| node | agent | skill | state | attempt | provider/model |",
             "|---|---|---|---|---|---|"]
    for node_id, node in sorted(nodes.items()):
        metadata = node.get("metadata") or {}
        result = node.get("result") or {}
        attempt = metadata.get("retry_attempt", 1)
        lines.append(f"| `{node_id}` | {metadata.get('agent', node.get('skill'))} | `{node.get('skill')}` "
                     f"| `{node.get('state')}` | {attempt} | "
                     f"{result.get('provider') or '-'}/{result.get('model') or '-'} |")
    lines += ["", f"edges: `{json.dumps(graph.get('edges', []))}`", "", "ordered event trace:", ""]
    for event in body.get("events", []):
        payload = event.get("payload", {})
        detail = ""
        if event["kind"] == "task_retry_scheduled":
            detail = (f" attempt {payload.get('attempt')}/{payload.get('max_attempts')}"
                      f" after {payload.get('delay_seconds')}s — {payload.get('reason')}")
        elif event["kind"] == "task_failed":
            detail = f" {payload.get('error', '')}"
        elif event["kind"] == "graph_patched":
            detail = f" {payload.get('reason', '')}"
        lines.append(f"{event['sequence']:>3}  {event['kind']:<22} {event.get('node_id') or '-':<24}{detail}")
    lines += ["", "final answer:", "", body.get("answer") or "*(empty)*", ""]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8113")
    parser.add_argument("--port", type=int, default=8231)
    parser.add_argument("--output", type=Path, default=Path("retry-proof.json"))
    args = parser.parse_args()

    origin = ThreadingHTTPServer(("127.0.0.1", args.port), FlakyHandler)
    thread = threading.Thread(target=origin.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{args.port}"
    results = {}
    try:
        with httpx.Client(timeout=300) as client:
            transient = client.post(f"{args.base_url}/v1/agent/runs", json={
                **SCOPE, "prompt": f"Fetch {base}/report and tell me what it says."}).json()
            results["transient"] = transient
            print(render("Transient origin: 503, 503, then 200", transient))
            print(f"\norigin received {FlakyHandler.seen} request(s) for /report\n")

            permanent = client.post(f"{args.base_url}/v1/agent/runs", json={
                **SCOPE, "project_id": "retry-proof-permanent",
                "prompt": f"Fetch {base}/always-missing and tell me what it says."}).json()
            results["permanent"] = permanent
            print(render("Permanent origin: 404 forever", permanent))

        results["origin_requests_for_report"] = FlakyHandler.seen
        args.output.write_text(json.dumps(results, indent=2))
        print(f"\nwrote {args.output}")
    finally:
        origin.shutdown()


if __name__ == "__main__":
    main()
