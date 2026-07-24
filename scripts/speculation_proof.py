"""Capture one live hedged-evidence run against a running S13Code service.

The raw JSON response is the authority. The Markdown is only a readable
rendering of prompt -> graph -> speculation -> ordered event trace -> answer.

Nothing here invents evidence: every field printed is read back out of the
service's own response, and the script fails loudly if the run did not actually
open a speculation group.

    uv run --native-tls python scripts/speculation_proof.py \
        --base-url http://127.0.0.1:8113 --output speculation-proof.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import httpx

# Synthetic identities only. Nothing here maps to a real person or tenant.
TENANT, USER = "s13-spec-proof", "student-synthetic-01"
DEFAULT_PROMPT = ("Using whichever source answers first, tell me what an Agent Card does and does not "
                  "authorise a remote agent to read.")
SEED_FACT = ("An Agent Card advertises an agent's identity, skills, transports and authentication "
             "requirements. It is discovery metadata only: it grants a remote agent no authority to "
             "read local memory outside the explicit task context it was given.")

TRACE_KINDS = ("run_started", "graph_patched", "speculation_opened", "task_started", "task_succeeded",
               "task_failed", "task_cancelled", "speculation_committed", "speculation_exhausted",
               "result_refused", "run_resumed", "a2a_task_completed")


def clip(value, limit: int = 400):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + f"… [{len(text) - limit} more chars]"


def render(body: dict, result: dict, elapsed: float) -> str:
    graph = result.get("graph", {})
    lines = [
        "# Hedged evidence — live run", "",
        "## Exact request", "", "```json", json.dumps(body, indent=2), "```", "",
        f"Status `{result.get('status')}` · run `{result.get('run_id')}` · elapsed `{elapsed:.2f}s`", "",
        "## Graph", "", "| node | agent | skill | state | group | created by event | provider/model |",
        "|---|---|---|---|---|---|---|",
    ]
    for node_id, node in graph.get("nodes", {}).items():
        outcome = node.get("result") or {}
        lines.append(
            f"| `{node_id}` | {(node.get('metadata') or {}).get('agent', node.get('skill'))} | "
            f"`{node.get('skill')}` | `{node.get('state')}` | {node.get('speculation_group') or '—'} | "
            f"{node.get('created_event')} | {outcome.get('provider', '—')}/{outcome.get('model', '—')} |")
    lines += ["", "Edges: `" + json.dumps(graph.get("edges", [])) + "`", "",
              "## Speculation groups", "", "```json",
              json.dumps(result.get("speculations", []), indent=2), "```", "",
              f"Refused results: `{json.dumps(result.get('refused', []))}`", "",
              "## Ordered event trace", ""]
    for event in result.get("events", []):
        if event.get("kind") in TRACE_KINDS:
            node = f" `{event['node_id']}`" if event.get("node_id") else ""
            lines.append(f"{event['sequence']:>4}. `{event['kind']}`{node} — {clip(event.get('payload', {}))}")
    lines += ["", "## Final answer", "", result.get("answer") or "*(no answer)*", ""]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8113")
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--output", type=Path, default=Path("speculation-proof.json"))
    parser.add_argument("--timeout", type=float, default=900.0)
    # A scope that has never been written to is the only way to demonstrate the
    # "local route found nothing" branch: an earlier run's answer episode is
    # itself recallable evidence and would otherwise win every later race.
    parser.add_argument("--project", default="hedge-" + str(int(time.time())),
                        help="memory scope for this proof; defaults to a fresh one")
    parser.add_argument("--seed-local-fact", action="store_true",
                        help="write one synthetic fact into the scope first, so the local route can win")
    args = parser.parse_args()

    body = {"tenant_id": TENANT, "project_id": args.project, "user_id": USER,
            "prompt": args.prompt, "evidence_strategy": "hedge"}
    base = args.base_url.rstrip("/")
    started = time.perf_counter()
    with httpx.Client(timeout=args.timeout) as client:
        if args.seed_local_fact:
            seeded = client.post(base + "/v1/agent/facts", json={
                "tenant_id": TENANT, "project_id": args.project, "user_id": USER,
                "text": SEED_FACT, "source_uri": "chat://synthetic/agent-card-note",
                "source_author": USER})
            seeded.raise_for_status()
            print(f"seeded synthetic fact {seeded.json()['id']} into project {args.project}")
        response = client.post(base + "/v1/agent/runs", json=body)
        response.raise_for_status()
        result = response.json()
    elapsed = time.perf_counter() - started

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({"request": body, "elapsed_seconds": elapsed, "response": result},
                                      indent=2, ensure_ascii=False), encoding="utf-8")
    args.output.with_suffix(".md").write_text(render(body, result, elapsed), encoding="utf-8")

    groups = result.get("speculations") or []
    if not groups:
        print("FAIL: the run opened no speculation group", file=sys.stderr)
        return 1
    group = groups[0]
    kinds = [event["kind"] for event in result.get("events", [])]
    checks = {
        "speculation opened once": kinds.count("speculation_opened") == 1,
        "group reached a decision": group["state"] in {"committed", "exhausted"},
        "at most one commit": kinds.count("speculation_committed") <= 1,
    }
    if group["state"] == "exhausted":
        # Every route failed. The answer must still exist and must carry the
        # failures as evidence rather than inventing a source.
        checks["exhausted group still produced an answer"] = result.get("status") == "completed"
        checks["no member is recorded as succeeded"] = all(
            node["state"] in {"failed", "cancelled"}
            for node in result["graph"]["nodes"].values()
            if node.get("speculation_group") == group["group"])
    if group["state"] == "committed":
        checks["cancelled loser produced no node result"] = all(
            node["result"] is None
            for node_id, node in result["graph"]["nodes"].items()
            if node.get("speculation_group") == group["group"] and node_id != group["winner"]
            and node["state"] == "cancelled")
        winner_outcome = next(e["sequence"] for e in result["events"]
                              if e["kind"] == "task_succeeded" and e["node_id"] == group["winner"])
        answer = result["graph"]["nodes"].get("answer", {})
        checks["answer node created by the winning outcome"] = answer.get("created_event") == winner_outcome
        checks["no member outlived the commit"] = all(
            node["state"] in {"cancelled", "failed"}
            for node_id, node in result["graph"]["nodes"].items()
            if node.get("speculation_group") == group["group"] and node_id != group["winner"])

    for name, ok in checks.items():
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    print(f"\nwrote {args.output} and {args.output.with_suffix('.md')}")
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
