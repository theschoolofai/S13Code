"""Speculative work with deterministic cancellation: `race_fetch` mode.

The plain "fetch" mode always waits for every URL to reach a terminal state
before proceeding — a wave-wide barrier the old planner had no way around.
`race_fetch` starts every candidate URL speculatively, same as "fetch", but
the instant one returns real content it wins deterministically (first
`task_succeeded` with non-empty text) and every still-pending or
still-running sibling is cancelled in the same patch, instead of being
finished and ignored.

This test proves the two invariants the assignment calls out specifically:
  1. the `answer` node does not exist in the graph until the winner's real
     outcome exists — it is not pre-committed at run_started.
  2. the cancelled loser's content — never produced, since its coroutine is
     genuinely interrupted mid-flight — never reaches the evidence handed to
     the answer LLM, and its stored result stays None rather than being
     silently overwritten.
"""
from __future__ import annotations

import asyncio

import pytest

import s13code.routes as agent_route
import s13code.runtime as runtime_module
from s13code.core.memory.embeddings import DeterministicEmbedder
from s13code.runtime import _work_intent

# The ten sample queries from docs/new_skill.md's "Sample queries to test
# this skill" section, each paired with the mode and task ids _work_intent()
# was directly verified to produce. One parametrized case per query so a
# regression in routing shows up against the specific query it broke, not a
# generic "queries changed" failure.
SAMPLE_QUERIES = [
    ("race_two_urls_whichever",
     "Whichever of these two loads first, https://example.com/one https://example.com/two, "
     "fetch it and summarize what it says.",
     "race_fetch", ["fetch_1", "fetch_2"]),
    ("race_three_urls_race_word",
     "Race these three pages and tell me about whichever responds first: "
     "https://a.test/page https://b.test/page https://c.test/page",
     "race_fetch", ["fetch_1", "fetch_2", "fetch_3"]),
    ("race_two_urls_whichever_named_sites",
     "Fetch whichever of https://news.ycombinator.com and https://lobste.rs loads first "
     "and summarize the front page.",
     "race_fetch", ["fetch_1", "fetch_2"]),
    ("race_three_urls_fastest_to_respond",
     "I want the fastest to respond of these mirrors: "
     "https://mirror1.test/doc https://mirror2.test/doc https://mirror3.test/doc — "
     "fetch and summarize it.",
     "race_fetch", ["fetch_1", "fetch_2", "fetch_3"]),
    ("race_three_urls_first_to_respond",
     "First to respond wins: https://api.github.com https://api.gitlab.com https://bitbucket.org — "
     "fetch whichever answers first and describe it.",
     "race_fetch", ["fetch_1", "fetch_2", "fetch_3"]),
    ("race_fallback_both_unreachable",
     "Whichever of these loads first — https://this-domain-does-not-exist-12345.test/x "
     "https://this-other-domain-also-fake-98765.test/y — fetch it and summarize it.",
     "race_fetch", ["fetch_1", "fetch_2"]),
    ("race_mixed_success_and_failure",
     "Whichever of these responds first, https://httpstat.us/200 https://httpstat.us/500, "
     "fetch it and tell me the result.",
     "race_fetch", ["fetch_1", "fetch_2"]),
    ("negative_single_url_falls_to_plain_fetch",
     "Fetch https://example.com/only-one-url and tell me what it says.",
     "fetch", ["fetch_1"]),
    ("negative_two_urls_no_race_word_falls_to_plain_fetch",
     "Read these two pages and summarize both: https://example.com/a https://example.com/b",
     "fetch", ["fetch_1", "fetch_2"]),
    ("negative_no_urls_stays_structured_population",
     "For Lagos, Cairo, and Kinshasa, find current populations and growth rates "
     "and tell me which is growing fastest.",
     "structured_population", ["search_1", "search_2", "search_3"]),
]


@pytest.mark.parametrize("query,expected_mode,expected_task_ids",
                         [(query, mode, task_ids) for _, query, mode, task_ids in SAMPLE_QUERIES],
                         ids=[name for name, *_ in SAMPLE_QUERIES])
def test_sample_query_selects_the_documented_mode(query, expected_mode, expected_task_ids):
    mode, tasks = _work_intent(query)
    assert mode == expected_mode
    assert [task.id for task in tasks] == expected_task_ids


def test_race_fetch_cancels_the_loser_and_the_answer_only_sees_the_winner(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)

    captured: dict[str, str] = {}

    async def answer(_app, prompt, _system):
        captured["prompt"] = prompt
        return {"text": "grounded answer", "provider": "fake", "model": "fake"}
    monkeypatch.setattr(agent_route, "gateway_text_llm", answer)

    slow_cancelled = asyncio.Event()

    async def fetch(url):
        if url == "https://fast.test/ok":
            return {"url": url, "status": 200, "content_type": "text/plain", "text": "FAST WINNER CONTENT"}
        if url == "https://slow.test/ok":
            try:
                await asyncio.Event().wait()  # never set: only cancellation ends this
            except asyncio.CancelledError:
                slow_cancelled.set()
                raise
        raise AssertionError(f"unexpected url fetched: {url}")
    monkeypatch.setattr(runtime_module, "fetch_url", fetch)

    result = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "race",
        "prompt": "Whichever of these loads first, https://fast.test/ok https://slow.test/ok, "
                  "fetch it and summarize it."}).json()

    assert result["status"] == "completed"
    assert result["answer"] == "grounded answer"
    # The loser's coroutine was genuinely interrupted mid-flight, not merely
    # left unawaited -- proof the cancellation actually reached it.
    assert slow_cancelled.is_set()

    nodes = result["graph"]["nodes"]
    assert nodes["fetch_1"]["state"] == "succeeded"
    assert nodes["fetch_2"]["state"] == "cancelled"
    assert nodes["fetch_2"]["result"] is None

    events = result["events"]
    winner_succeeded = next(e for e in events if e["kind"] == "task_succeeded" and e["node_id"] == "fetch_1")
    add_answer = next(e for e in events if e["kind"] == "graph_patched" and "answer" in e["payload"]["add"])
    # Invariant 1: the answer node's own creating patch is causally the
    # winner's real outcome -- not any earlier event, and nothing earlier in
    # the journal ever added it.
    assert add_answer["payload"]["trigger_event"] == winner_succeeded["sequence"]
    assert add_answer["payload"]["connect"] == [["fetch_1", "answer"]]
    assert add_answer["payload"]["cancel"] == ["fetch_2"]
    earlier = [e for e in events if e["sequence"] < add_answer["sequence"]]
    assert not any(e["kind"] == "graph_patched" and "answer" in e["payload"]["add"] for e in earlier)

    # Invariant 2: the loser never leaks into the *evidence* handed to the
    # answer LLM (the user's own request text naturally still names both
    # URLs, so check the evidence section specifically, not the whole prompt).
    evidence = captured["prompt"].split("Authorized memory evidence:\n", 1)[1]
    assert "FAST WINNER CONTENT" in evidence
    assert "slow.test" not in evidence


def test_race_fetch_explains_when_every_racer_comes_back_empty(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)

    captured: dict[str, str] = {}

    async def answer(_app, prompt, _system):
        captured["prompt"] = prompt
        return {"text": "no usable source", "provider": "fake", "model": "fake"}
    monkeypatch.setattr(agent_route, "gateway_text_llm", answer)

    async def fetch(url):
        return {"url": url, "status": 200, "content_type": "text/plain", "text": ""}
    monkeypatch.setattr(runtime_module, "fetch_url", fetch)

    result = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "race",
        "prompt": "Whichever of these loads first, https://a.test/empty https://b.test/empty, "
                  "fetch it and summarize it."}).json()

    assert result["status"] == "completed"
    assert result["graph"]["nodes"]["fetch_1"]["state"] == "succeeded"
    assert result["graph"]["nodes"]["fetch_2"]["state"] == "succeeded"
    assert result["graph"]["nodes"]["answer"]["state"] == "succeeded"


# ---------------------------------------------------------------------------
# Part 3: attack the exact claim just proved above -- "cancelled work does
# not leak a late result into the graph."
#
# `answer()` (runtime.py) gathers evidence by scanning every node's stored
# result unconditionally -- it never checks whether that node is actually
# graph-connected to `answer`. That means the "no leak" guarantee has
# exactly one line of defense: the winning patch's `cancel=losers` actually
# reaching the store. If a bug, a careless refactor, or a tampered patch
# ever silently drops that `cancel=`, nothing else stops the loser's real,
# late-arriving content from landing in the LLM's evidence.
#
# `_defeat_cancellation` simulates exactly that: it wraps the real
# `GraphStore.apply_patch` and strips `cancel` from every patch before
# applying it, while leaving `add`/`connect`/`finish` untouched. This is not
# a reimplementation of the feature -- it runs the real, unmodified
# `runtime.py` DeterministicPlanner logic; only the store's honoring of one
# field is defeated, standing in for the transport/refactor/tamper class of
# bug that could make that field never arrive.
# ---------------------------------------------------------------------------

def _defeat_cancellation(monkeypatch) -> None:
    from s13code.core.live_graph import GraphPatch as _GraphPatch
    from s13code.core.live_graph.store import GraphStore

    original_apply_patch = GraphStore.apply_patch

    def neutered_apply_patch(self, run_id, patch, *, trigger_event):
        neutered = _GraphPatch(add=patch.add, connect=patch.connect, cancel=(), wait=patch.wait,
                               resume=patch.resume, finish=patch.finish, reason=patch.reason)
        return original_apply_patch(self, run_id, neutered, trigger_event=trigger_event)

    monkeypatch.setattr(GraphStore, "apply_patch", neutered_apply_patch)


def _race_attack_scenario(app_client, monkeypatch) -> dict:
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)

    captured: dict[str, str] = {}

    async def answer(_app, prompt, _system):
        # Long enough that the "loser" below has already finished for real
        # by the time this runs -- otherwise the race is won on evidence
        # timing rather than on the cancellation guarantee actually being
        # attacked.
        await asyncio.sleep(0.2)
        captured["prompt"] = prompt
        return {"text": "grounded answer", "provider": "fake", "model": "fake"}
    monkeypatch.setattr(agent_route, "gateway_text_llm", answer)

    async def fetch(url):
        if url == "https://fast.test/ok":
            return {"url": url, "status": 200, "content_type": "text/plain", "text": "WINNER CONTENT"}
        if url == "https://slow.test/ok":
            await asyncio.sleep(0.02)  # short: must finish well before the fake LLM call above does
            return {"url": url, "status": 200, "content_type": "text/plain",
                    "text": "LOSER CONTENT THAT SHOULD NEVER APPEAR"}
        raise AssertionError(f"unexpected url fetched: {url}")
    monkeypatch.setattr(runtime_module, "fetch_url", fetch)

    result = app_client.post("/v1/agent/runs", json={"tenant_id": "t", "project_id": "attack",
        "prompt": "Whichever of these loads first, https://fast.test/ok https://slow.test/ok, "
                  "fetch it and summarize it."}).json()
    return result, captured


def test_ATTACK_defeated_cancellation_leaks_the_loser_into_the_graph(app_client, monkeypatch):
    """The attack succeeds: with the store silently dropping `cancel=`, the
    "loser" is never actually stopped. It runs to completion for real and
    its outcome is recorded as an ordinary success -- not cancelled, not
    None -- durably contaminating this run's graph state with content the
    race protocol says should never have been allowed to land. This is the
    failure "before the fix": once the one line of defense (`cancel=`
    actually reaching the store) is compromised, nothing else in the graph
    stops the loser's real result from being written.

    A second, sharper part of the attack: `answer()`'s own evidence filter
    (`node["skill"] == "fetch_url" and result.get("text")`, runtime.py) has
    no check that the node is actually graph-connected to `answer` -- it
    just scans every node's stored result. Applying that exact predicate to
    this run's real returned node data shows the loser passes it and would
    be handed to an LLM as evidence. (Whether it reaches *this specific*
    call's captured prompt is a separate, timing-dependent question --
    `answer()` snapshots the graph the instant it starts, which happens to
    be before this loser's short delay elapses either way. That timing
    quirk is not a defense: it doesn't depend on cancellation working, and
    a slower winner, a slower scheduler, or a longer-running loser would
    close the gap. The filter itself carries zero protection.)
    """
    _defeat_cancellation(monkeypatch)
    result, _captured = _race_attack_scenario(app_client, monkeypatch)

    nodes = result["graph"]["nodes"]
    assert nodes["fetch_2"]["state"] == "succeeded"  # should have been "cancelled"
    assert nodes["fetch_2"]["result"]["text"] == "LOSER CONTENT THAT SHOULD NEVER APPEAR"

    would_be_evidence = [node["result"]["text"] for node in nodes.values()
                         if node["skill"] == "fetch_url" and (node.get("result") or {}).get("text")]
    assert "LOSER CONTENT THAT SHOULD NEVER APPEAR" in would_be_evidence


def test_the_same_attack_fails_against_the_real_shipped_cancellation(app_client, monkeypatch):
    """Identical scenario, byte-for-byte -- but no `_defeat_cancellation`
    monkeypatch this time, so the real, unmodified `GraphStore.apply_patch`
    and DeterministicPlanner's actual `cancel=losers` are what run. The same
    attack that succeeded above now has nothing to leak: the loser is
    genuinely cancelled before its `await asyncio.sleep(0.02)` ever returns,
    so `record_outcome` is never called for it at all -- its state stays
    "cancelled", its result stays None, and it fails the evidence filter
    for the most direct possible reason: there is no result to pass it.
    """
    result, captured = _race_attack_scenario(app_client, monkeypatch)

    nodes = result["graph"]["nodes"]
    assert nodes["fetch_2"]["state"] == "cancelled"
    assert nodes["fetch_2"]["result"] is None

    would_be_evidence = [node["result"]["text"] for node in nodes.values()
                         if node["skill"] == "fetch_url" and (node.get("result") or {}).get("text")]
    assert "LOSER CONTENT THAT SHOULD NEVER APPEAR" not in would_be_evidence

    evidence = captured["prompt"].split("Authorized memory evidence:\n", 1)[1]
    assert "LOSER CONTENT THAT SHOULD NEVER APPEAR" not in evidence

    evidence = captured["prompt"].split("Authorized memory evidence:\n", 1)[1]
    assert "LOSER CONTENT THAT SHOULD NEVER APPEAR" not in evidence
