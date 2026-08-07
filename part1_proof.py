"""Part 1: Reproduce the floor — four benchmark cases with full traces.

Cases:
1. Live expansion (search → parallel fetch expansion)
2. Durable-memory round trip (remember → recall)
3. Semantic document query (index → recall → distill → answer)
4. A2A waiting/resume (persisted run context → resume)

Run: uv run python part1_proof.py
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

os.environ["S13_LIVE_SEMANTIC_CHUNKING"] = "0"
os.environ["S13_A2A_GRPC_ENABLED"] = "0"

TMPDIR = tempfile.mkdtemp()


def print_trace(result: dict, label: str) -> None:
    print(f"\n--- {label} ---")
    print(f"Run ID: {result['run_id']}")
    print(f"Status: {result['status']}")
    print(f"Answer: {result['answer'][:300]}")
    print(f"\nGraph nodes: {list(result['graph']['nodes'].keys())}")
    print(f"Graph edges: {result['graph']['edges']}")
    print("\nOrdered event trace:")
    for e in result["events"]:
        print(f"  seq={e['sequence']:2d}  kind={e['kind']:<20s}  node={e.get('node_id') or '-'}")
    print("\nProvider/agent assignments:")
    for nid, info in result["trace"]["agents"].items():
        print(f"  {nid}: agent={info['agent']}  skill={info['skill']}  state={info['state']}  provider={info.get('provider')}")


def run_case(case_num: int, state_dir: str):
    os.environ["S13_DATA_DIR"] = state_dir
    os.environ["S13_SANDBOX_ROOT"] = str(Path(TMPDIR) / "sandbox")
    Path(os.environ["S13_SANDBOX_ROOT"]).mkdir(exist_ok=True)

    import importlib
    import s13code.main
    importlib.reload(s13code.main)

    import s13code.routes as agent_route
    import s13code.runtime as runtime_module
    from s13code.core.memory.embeddings import DeterministicEmbedder
    from fastapi.testclient import TestClient

    app = s13code.main.app

    with TestClient(app) as client:
        rt = client.app.state.s13_runtime
        rt.memory.embedder = DeterministicEmbedder(128 if case_num != 2 else 256)

        if case_num == 1:
            print("\n" + "=" * 70)
            print("Case 1: Live expansion (search → parallel fetch)")
            print("=" * 70)

            async def fake_llm(app_obj, prompt, system):
                return {"text": "Based on the top 3 search results, here are Python asyncio best practices: use async context managers, prefer gather() for concurrent tasks, and handle cancellation properly.", "provider": "gemini_1", "model": "gemini-2.5-flash"}

            agent_route.gateway_text_llm = fake_llm

            async def mock_search(query, max_results=3):
                return {"query": query, "hits": [
                    {"title": f"Asyncio Guide Part {i+1}", "url": f"https://docs.python.org/asyncio/{i+1}", "snippet": f"Best practice #{i+1} for async Python"}
                    for i in range(max_results)
                ]}

            async def mock_fetch(url):
                return {"url": url, "status": 200, "content_type": "text/plain",
                        "text": f"Detailed content fetched from {url}"}

            runtime_module.web_search = mock_search
            runtime_module.fetch_url = mock_fetch

            prompt = 'Search for "Python asyncio best practices", read the top 3 results, and summarize.'
            r = client.post("/v1/agent/runs", json={
                "tenant_id": "bench", "project_id": "p1", "user_id": "student-01",
                "prompt": prompt
            }).json()
            print(f"Prompt: {prompt}")
            print_trace(r, "Case 1")
            return r

        elif case_num == 2:
            print("\n" + "=" * 70)
            print("Case 2: Durable-memory round trip (remember → recall)")
            print("=" * 70)

            async def fake_llm(app_obj, prompt, system):
                if "When is mom's birthday?" in prompt:
                    assert "15 May 2026" in prompt, "Fact must be in evidence"
                    return {"text": "You told me it is 15 May 2026. [source: chat://birthday/1]",
                            "provider": "gemini_1", "model": "gemini-2.5-flash"}
                return {"text": "Remembered.", "provider": "gemini_1", "model": "gemini-2.5-flash"}

            agent_route.gateway_text_llm = fake_llm
            scope = {"tenant_id": "bench", "project_id": "family", "user_id": "student-01"}

            prompt_w = "My mom's birthday is 15 May 2026. Remember that."
            rw = client.post("/v1/agent/runs", json={**scope, "prompt": prompt_w}).json()
            print(f"Write prompt: {prompt_w}")
            print_trace(rw, "Case 2a: Write")

            prompt_r = "When is mom's birthday?"
            rr = client.post("/v1/agent/runs", json={**scope, "prompt": prompt_r}).json()
            print(f"\nRecall prompt: {prompt_r}")
            print_trace(rr, "Case 2b: Recall")

            hits = rr["graph"]["nodes"]["recall"]["result"]["hits"]
            fact = next((h for h in hits if h["kind"] == "fact"), None)
            print(f"\nFact retrieved: {fact}")
            return {"write": rw, "recall": rr}

        elif case_num == 3:
            print("\n" + "=" * 70)
            print("Case 3: Semantic document query (index → recall → distill → answer)")
            print("=" * 70)

            async def fake_llm(app_obj, prompt, system):
                return {"text": "The key result from the paper is that the Transformer architecture replaces recurrence with self-attention for parallel computation.", "provider": "gemini_2", "model": "gemini-2.5-flash"}

            agent_route.gateway_text_llm = fake_llm

            paper = Path(os.environ["S13_SANDBOX_ROOT"]) / "paper.md"
            paper.write_text("# Result\nThe Transformer uses attention and parallel computation.")

            prompt = "Index the file paper.md and tell me its key result."
            r = client.post("/v1/agent/runs", json={
                "tenant_id": "bench", "project_id": "papers", "user_id": "student-01",
                "prompt": prompt
            }).json()
            print(f"Prompt: {prompt}")
            print_trace(r, "Case 3")

            task_order = [e["node_id"] for e in r["events"] if e["kind"] == "task_started"]
            print(f"\nTask execution order: {task_order}")
            print(f"Recall sources: {r['graph']['nodes']['recall']['result']['hits'][0]['sources']}")
            return r

        elif case_num == 4:
            print("\n" + "=" * 70)
            print("Case 4: A2A waiting/resume (persisted run → resume)")
            print("=" * 70)

            async def fake_llm(app_obj, prompt, system):
                return {"text": "Your budget is ₹75,000 as previously recorded.", "provider": "gemini_2", "model": "gemini-2.5-flash"}

            agent_route.gateway_text_llm = fake_llm

            run_id = "recover-a2a-bench"
            rt.graph.start(run_id, context={
                "prompt": "What is my budget?",
                "scope": {"tenant_id": "bench", "project_id": "p4", "user_id": "student-01",
                           "agent_id": None, "run_id": None},
                "source_uri": "api://agent/runs",
                "source_author": "student-01",
                "inbound_id": None,
            })

            r = client.post(f"/v1/agent/runs/{run_id}/resume").json()
            print(f"Persisted run_id: {run_id}")
            print("Original prompt (from stored context): What is my budget?")
            print_trace(r, "Case 4")
            return r


if __name__ == "__main__":
    results = {}
    for i in range(1, 5):
        state = str(Path(TMPDIR) / f"state_{i}")
        Path(state).mkdir(parents=True, exist_ok=True)
        results[f"case{i}"] = run_case(i, state)

    proof_path = Path(__file__).parent / "part1_traces.json"
    with open(proof_path, "w") as f:
        json.dump(results, f, indent=2, default=str)
    print(f"\n{'=' * 70}")
    print(f"Full traces written to {proof_path}")

    print(f"\n{'=' * 70}")
    print("HONEST LIMITATION EXPOSED BY THE TRACES")
    print("=" * 70)
    print("""
The deterministic planner's intent-matching is fragile and regex-based.

In Case 1, the prompt must exactly match the pattern 'Search for "..."' (with
literal quotes) to trigger the search_fetch mode. A semantically equivalent
prompt like "Look up Python asyncio best practices online and summarize" would
fall through to the default 'memory' mode, producing only a memory recall with
no web search — giving a confident but unsupported answer.

Evidence from the traces:
- Case 1's first graph_patched event (seq=2) shows add=["search"], confirming
  the regex matched. But this match is entirely determined by _work_intent()'s
  regex r'\\bsearch for\\s+['\"]([^'\"]+)['\"]', not by semantic understanding.
- The planner has no fallback for unrecognized phrasings — they all silently
  degrade to mode="memory" with a single recall node, meaning the answer will
  be fabricated from whatever happened to be in the memory store.
- The ConstrainedGraphPatchPlanner (LLM-based alternative) catches some cases
  but falls back to the same deterministic planner on any JSON parse failure,
  so the brittleness is not truly eliminated.

This is a real usability gap: the system's capability surface is invisible to
the user, and minor prompt variations produce silently degraded results.
""")
