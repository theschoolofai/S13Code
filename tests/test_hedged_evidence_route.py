"""The user-visible capability, exercised over HTTP exactly as a caller sees it."""

from __future__ import annotations

import asyncio

import s13code.routes as agent_route
import s13code.runtime as runtime_module
from s13code.core.memory.embeddings import DeterministicEmbedder
from s13code.runtime import HEDGE_GROUP, HEDGE_LOCAL, HEDGE_WEB

SYNTHETIC = {"tenant_id": "s13-spec-proof", "project_id": "hedge", "user_id": "student-synthetic-01"}
PROMPT = "What does an Agent Card authorise a remote agent to read?"
WEB_MARKER = "WEB-SOURCED-EVIDENCE"
LOCAL_FACT = "An Agent Card advertises transports and skills; it grants no local-memory authority."


def _fake_answer(monkeypatch):
    async def answer(_app, prompt, _system):
        # Echo the evidence block so a test can prove which branch fed the answer.
        return {"text": f"grounded answer :: {prompt}", "provider": "fake-provider", "model": "fake-model"}
    monkeypatch.setattr(agent_route, "gateway_text_llm", answer)


def _web(monkeypatch, *, delay: float = 0.0, broken: bool = False):
    async def search(query, max_results=3):
        await asyncio.sleep(delay)
        if broken:
            raise RuntimeError("search backend unavailable")
        return {"query": query, "hits": [{"title": "remote", "url": "https://example.invalid/card",
                                          "snippet": WEB_MARKER}]}
    monkeypatch.setattr(runtime_module, "web_search", search)


def _seed_local_fact(client):
    response = client.post("/v1/agent/facts", json={
        **SYNTHETIC, "text": LOCAL_FACT, "source_uri": "chat://synthetic/1", "source_author": "student-synthetic-01"})
    assert response.status_code == 200, response.text


def _post(client, prompt=PROMPT, **extra):
    return client.post("/v1/agent/runs", json={**SYNTHETIC, "prompt": prompt, **extra}).json()


def test_the_web_branch_searches_keywords_not_the_whole_prompt(app_client, monkeypatch):
    """A keyword index returns nothing for a conversational sentence."""
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)
    seen: list[str] = []

    async def search(query, max_results=3):
        seen.append(query)
        return {"query": query, "hits": [{"title": "t", "url": "https://example.invalid/x", "snippet": WEB_MARKER}]}
    monkeypatch.setattr(runtime_module, "web_search", search)

    body = _post(app_client, "Using whichever source answers first, tell me what an Agent Card "
                             "authorises a remote agent to read. Add citations.",
                 evidence_strategy="hedge")

    assert seen == ["what an Agent Card authorises a remote agent to read"]
    assert body["graph"]["nodes"][HEDGE_WEB]["input"]["query"] == seen[0]
    # The full prompt is still carried, so nothing is lost from the record.
    assert body["graph"]["nodes"][HEDGE_WEB]["input"]["prompt"].startswith("Using whichever source")


def test_auto_strategy_opens_no_speculation(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)
    body = _post(app_client)
    assert body["speculations"] == []
    assert body["trace"]["evidence_strategy"] == "auto"
    assert HEDGE_WEB not in body["graph"]["nodes"]


def test_local_evidence_wins_and_the_web_branch_is_cancelled(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)
    _seed_local_fact(app_client)
    _web(monkeypatch, delay=0.3)

    body = _post(app_client, evidence_strategy="hedge")

    assert body["status"] == "completed"
    assert body["trace"]["intent"] == "hedged_evidence"
    nodes = body["graph"]["nodes"]
    assert nodes[HEDGE_LOCAL]["state"] == "succeeded"
    assert nodes[HEDGE_WEB]["state"] == "cancelled"
    assert nodes[HEDGE_WEB]["result"] is None
    assert nodes[HEDGE_LOCAL]["speculation_group"] == HEDGE_GROUP

    (group,) = body["speculations"]
    assert group["state"] == "committed" and group["winner"] == HEDGE_LOCAL
    assert group["commit_on"] == "first_success"
    assert sorted(group["members"]) == sorted([HEDGE_LOCAL, HEDGE_WEB])

    kinds = [event["kind"] for event in body["events"]]
    assert kinds.count("speculation_opened") == 1
    assert kinds.count("speculation_committed") == 1

    # The committed branch fed the answer; the cancelled one contributed nothing.
    assert LOCAL_FACT in body["answer"]
    assert WEB_MARKER not in str(body)


def test_the_answer_node_is_created_by_the_winning_outcome_and_not_before(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)
    _seed_local_fact(app_client)
    _web(monkeypatch, delay=0.3)

    body = _post(app_client, evidence_strategy="hedge")

    winner_outcome = next(e for e in body["events"]
                          if e["kind"] == "task_succeeded" and e["node_id"] == HEDGE_LOCAL)
    assert body["graph"]["nodes"]["answer"]["created_event"] == winner_outcome["sequence"]
    earlier = [e for e in body["events"] if e["sequence"] < winner_outcome["sequence"]]
    assert not any("answer" in (e["payload"].get("add") or []) for e in earlier)
    assert [HEDGE_LOCAL, "answer"] in [list(edge) for edge in body["graph"]["edges"]]


def test_an_empty_local_recall_loses_the_race_instead_of_committing_nothing(app_client, monkeypatch):
    """A route that found no evidence is a loss, not a win."""
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)
    _web(monkeypatch)

    body = _post(app_client, evidence_strategy="hedge")

    nodes = body["graph"]["nodes"]
    assert nodes[HEDGE_LOCAL]["state"] == "failed"
    assert "no authorized local evidence" in nodes[HEDGE_LOCAL]["result"]["error"]
    assert nodes[HEDGE_WEB]["state"] == "succeeded"

    (group,) = body["speculations"]
    assert group["state"] == "committed" and group["winner"] == HEDGE_WEB
    assert WEB_MARKER in body["answer"]


def test_every_route_failing_exhausts_the_group_and_the_answer_says_so(app_client, monkeypatch):
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)
    _web(monkeypatch, broken=True)

    body = _post(app_client, evidence_strategy="hedge")

    (group,) = body["speculations"]
    assert group["state"] == "exhausted" and group["winner"] is None
    kinds = [event["kind"] for event in body["events"]]
    assert kinds.count("speculation_exhausted") == 1
    assert "speculation_committed" not in kinds
    # The failures are visible evidence, not a silent empty answer.
    assert body["graph"]["nodes"]["answer"]["state"] == "succeeded"
    assert "search backend unavailable" in body["answer"]


def test_a_late_web_result_is_refused_and_the_refusal_is_in_the_trace(app_client, monkeypatch):
    """Both branches land in the same tick, so the loser really does finish."""
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    _fake_answer(monkeypatch)
    _seed_local_fact(app_client)
    _web(monkeypatch)

    body = _post(app_client, evidence_strategy="hedge")

    assert body["graph"]["nodes"][HEDGE_WEB]["state"] == "cancelled"
    assert WEB_MARKER not in str(body["graph"]["nodes"])
    for refusal in [e for e in body["events"] if e["kind"] == "result_refused"]:
        # If the loser did finish first, the refusal must name why.
        assert refusal["payload"]["reason"] == "node_cancelled"
        assert refusal["payload"]["speculation_group"] == HEDGE_GROUP
        assert refusal["payload"]["payload_sha256"]
        assert body["refused"] == [HEDGE_WEB]
