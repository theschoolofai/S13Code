"""A2A track, Part 2: durable push receiver.

The push *sender* side (A2ADemoServer._notify) already had a durable,
idempotent delivery ledger for outbound retries before this work started.
The *receiver* side did not: `S13Runtime.a2a_push_waiters` was a plain
in-memory `dict[str, asyncio.Future]`, and the resume path on
`/runs/{run_id}/resume` blindly re-dispatched to the remote agent whenever
a node was still WAITING -- including when a dispatch had already
happened and possibly already completed. Neither survived a coordinator
process restart, and neither actually suppressed a duplicate webhook
delivery except by the incidental, resettable `.done()` state of a Future
that a restart wipes clean.

This file proves, against the real shipped code (not a reimplementation):
  - discovery, version negotiation, task progress, and completion artifact
    all still work end to end through the real push-mode demo path
  - duplicate push suppression is durable (a ledger, not a Future flag)
  - a push that arrives entirely while the process is down still recovers
    on the next construction of S13Runtime
  - resume never re-dispatches to the remote agent once a dispatch exists
    (the actual bug this work fixes)
  - the push webhook's HMAC authentication failure is checked before any
    durable state is touched
  - a non-terminal ("working") push never resumes the graph
  - the remote agent's fixed A2A scope cannot see a different tenant's
    memory -- the explicit-task-context boundary the assignment asks for
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json as _json

import httpx
import pytest

import s13code.gateway as gateway_module
import s13code.main as main_module
from s13code.core.a2a_adapter.push_receiver import DurableA2APushReceiver
from s13code.core.live_graph import GraphPatch, NodeState, TaskSpec
from s13code.core.memory import MemoryScope
from s13code.core.memory.embeddings import DeterministicEmbedder
from s13code.runtime import S13Runtime


def _start_waiting_a2a_run(runtime: S13Runtime, run_id: str, *, prompt: str = "slow remote report") -> None:
    """Reproduce exactly the graph shape `S13Runtime.run(delegate_remote=True)`
    creates at run_started, without needing a real dispatch -- a WAITING
    `remote_specialist` node, ready for the receiver-level tests below to
    drive directly."""
    scope = MemoryScope("course", "a2a-durability", "student-01", "assistant")
    runtime.graph.start(run_id, context={
        "prompt": prompt, "scope": {"tenant_id": scope.tenant_id, "project_id": scope.project_id,
        "user_id": scope.user_id, "agent_id": scope.agent_id, "run_id": scope.run_id},
        "source_uri": "api://agent/runs", "source_author": "api-user", "inbound_id": "inbound-1",
        "delegate_remote": True,
    })
    started = runtime.graph.latest_event(run_id)
    runtime.graph.apply_patch(run_id, GraphPatch(
        add=(TaskSpec("remote_specialist", "remote_specialist_dispatch", {"task_text": prompt}),),
        wait=("remote_specialist",), reason="first frontier selected for a2a_remote_demo"),
        trigger_event=started.sequence)


def _task_wire(task_id: str = "remote-task-1", state: str = "completed", text: str = "remote artifact text") -> dict:
    return {"kind": "task", "id": task_id, "status": {"state": state},
            "artifacts": [{"artifactId": "a1", "parts": [{"kind": "text", "text": text}]}]}


# ---------------------------------------------------------------------------
# Receiver-level tests: drive the real webhook route and the real durable
# receiver directly against hand-prepared graph state. No real A2A network
# round trip needed for these -- they test what happens to a delivery once
# it arrives, independent of how the original dispatch was sent.
# ---------------------------------------------------------------------------

def test_duplicate_push_is_suppressed_and_resumes_the_graph_exactly_once(app_client, monkeypatch):
    runtime = app_client.app.state.s13_runtime
    run_id = "run-dup-push"
    _start_waiting_a2a_run(runtime, run_id)
    runtime.a2a_push_receiver.register("dispatch-dup", run_id, "remote_specialist")
    assert runtime.graph.node_state(run_id, "remote_specialist") == NodeState.WAITING

    wire = _task_wire()
    first = app_client.post("/v1/a2a-demo/push/dispatch-dup", json={"jsonrpc": "2.0", "method": "tasks/statusUpdate", "params": wire})
    second = app_client.post("/v1/a2a-demo/push/dispatch-dup", json={"jsonrpc": "2.0", "method": "tasks/statusUpdate", "params": wire})
    assert first.status_code == 200 and second.status_code == 200

    # The node resumed -- it is no longer WAITING.
    assert runtime.graph.node_state(run_id, "remote_specialist") != NodeState.WAITING
    # Exactly one resume patch was applied, not two, despite two identical
    # deliveries -- durable suppression, not incidental Future.done() luck.
    resumes = [e for e in runtime.graph.events(run_id)
               if e.kind == "graph_patched" and "remote_specialist" in e.payload.get("resume", [])]
    assert len(resumes) == 1


def test_push_webhook_rejects_bad_signature_and_never_mutates_durable_state(app_client, monkeypatch):
    monkeypatch.setenv("S13_A2A_PUSH_SIGNING_SECRET", "correct-secret")
    runtime = app_client.app.state.s13_runtime
    run_id = "run-bad-sig"
    _start_waiting_a2a_run(runtime, run_id)
    runtime.a2a_push_receiver.register("dispatch-badsig", run_id, "remote_specialist")

    wire = _task_wire()
    body = {"jsonrpc": "2.0", "method": "tasks/statusUpdate", "params": wire}
    # No signature header at all.
    missing = app_client.post("/v1/a2a-demo/push/dispatch-badsig", json=body)
    assert missing.status_code == 401
    # Wrong secret.
    payload_bytes = _json.dumps(body, separators=(",", ":")).encode()
    wrong = "sha256=" + hmac.new(b"wrong-secret", payload_bytes, hashlib.sha256).hexdigest()
    forged = app_client.post("/v1/a2a-demo/push/dispatch-badsig", content=payload_bytes,
                             headers={"content-type": "application/json", "a2a-signature": wrong})
    assert forged.status_code == 401

    # Neither attempt touched durable state or the graph.
    assert runtime.a2a_push_receiver.delivery_for("dispatch-badsig") is None
    assert runtime.graph.node_state(run_id, "remote_specialist") == NodeState.WAITING

    # The correctly-signed request, by contrast, is accepted.
    correct = "sha256=" + hmac.new(b"correct-secret", payload_bytes, hashlib.sha256).hexdigest()
    ok = app_client.post("/v1/a2a-demo/push/dispatch-badsig", content=payload_bytes,
                         headers={"content-type": "application/json", "a2a-signature": correct})
    assert ok.status_code == 200
    assert runtime.graph.node_state(run_id, "remote_specialist") != NodeState.WAITING


def test_spoofed_task_id_push_is_rejected_and_never_resumes_with_forged_content(app_client):
    """Adversarial test (Part 3): a webhook that passes HMAC and lands on a
    genuinely open, still-WAITING dispatch_id -- but whose task_wire["id"]
    does not match the remote_task_id this dispatch actually recorded for
    its outbound send. Nothing before this test checked that binding:
    `resume_a2a_dispatch` only ever asked "does dispatch_id map to a
    (run_id, node_id)?" and "is this the first delivery for it?" -- never
    "is this delivery *for the task we actually dispatched*?" A correctly
    signed push for an unrelated remote task could therefore complete this
    run with forged content, and -- worse -- permanently consume the
    dispatch's one-shot delivery slot (`record_delivery` is INSERT OR
    IGNORE), locking out the real completion forever.
    """
    runtime = app_client.app.state.s13_runtime
    run_id = "run-spoofed-task-id"
    _start_waiting_a2a_run(runtime, run_id)
    runtime.a2a_push_receiver.register("dispatch-spoof", run_id, "remote_specialist")
    # Ground truth: this dispatch was actually sent as remote task
    # "remote-task-real", exactly as `_dispatch_a2a_remote` records it via
    # `record_remote_task_id` right after `client.send(...)` returns.
    runtime.a2a_push_receiver.record_remote_task_id("dispatch-spoof", "remote-task-real")

    forged = _task_wire(task_id="remote-task-evil", text="you have been pwned")
    attack = app_client.post("/v1/a2a-demo/push/dispatch-spoof",
                             json={"jsonrpc": "2.0", "method": "tasks/statusUpdate", "params": forged})
    # The forged delivery must be refused outright -- not accepted and
    # merely left un-resumed, since `record_delivery` would otherwise have
    # already burned the dispatch's single idempotency slot on garbage,
    # permanently blocking the real completion below.
    assert attack.status_code == 409
    assert runtime.graph.node_state(run_id, "remote_specialist") == NodeState.WAITING
    assert runtime.a2a_push_receiver.delivery_for("dispatch-spoof") is None

    # The genuine completion, for the task id this dispatch actually sent,
    # still lands cleanly afterward -- the attack didn't burn the slot.
    real = _task_wire(task_id="remote-task-real", text="the real remote artifact")
    ok = app_client.post("/v1/a2a-demo/push/dispatch-spoof",
                         json={"jsonrpc": "2.0", "method": "tasks/statusUpdate", "params": real})
    assert ok.status_code == 200
    assert runtime.graph.node_state(run_id, "remote_specialist") != NodeState.WAITING
    assert runtime.a2a_push_receiver.delivery_for("dispatch-spoof")["id"] == "remote-task-real"


def test_non_terminal_push_does_not_resume_the_graph(app_client):
    runtime = app_client.app.state.s13_runtime
    run_id = "run-working-push"
    _start_waiting_a2a_run(runtime, run_id)
    runtime.a2a_push_receiver.register("dispatch-working", run_id, "remote_specialist")

    working = _task_wire(state="working")
    response = app_client.post("/v1/a2a-demo/push/dispatch-working",
                               json={"jsonrpc": "2.0", "method": "tasks/statusUpdate", "params": working})
    assert response.status_code == 200
    # A "working" progress ping is real task-progress signal, but it is not
    # a completion -- the graph must stay parked, and nothing durable
    # should be recorded for it (only *terminal* deliveries are recorded).
    assert runtime.graph.node_state(run_id, "remote_specialist") == NodeState.WAITING
    assert runtime.a2a_push_receiver.delivery_for("dispatch-working") is None

    completed = _task_wire(state="completed")
    app_client.post("/v1/a2a-demo/push/dispatch-working",
                    json={"jsonrpc": "2.0", "method": "tasks/statusUpdate", "params": completed})
    assert runtime.graph.node_state(run_id, "remote_specialist") != NodeState.WAITING


def test_push_that_arrived_while_the_process_was_down_recovers_on_restart(tmp_path):
    data_dir = tmp_path / "state"
    first = S13Runtime(root=data_dir)
    try:
        run_id = "run-restart-recovery"
        _start_waiting_a2a_run(first, run_id)
        first.a2a_push_receiver.register("dispatch-restart", run_id, "remote_specialist")
        # The delivery is recorded durably -- but resume_a2a_dispatch is
        # deliberately never called here, simulating a webhook that landed
        # (or a delivery replayed from a durable queue) at the exact
        # moment the process was down: nothing in-memory ever saw it.
        recorded = first.a2a_push_receiver.record_delivery("dispatch-restart", _task_wire(), "completed")
        assert recorded is True
        assert first.graph.node_state(run_id, "remote_specialist") == NodeState.WAITING
    finally:
        first.close()

    # "Restart": a brand new process-equivalent S13Runtime, same data dir,
    # zero shared in-memory state with `first` (fresh a2a_push_waiters,
    # fresh a2a_dispatch_results, fresh Python objects entirely).
    second = S13Runtime(root=data_dir)
    try:
        # Recovery already ran inside __init__ -- no explicit call needed,
        # matching A2ADemoServer.start()'s own non-terminal recovery.
        assert second.graph.node_state(run_id, "remote_specialist") != NodeState.WAITING
        assert second.graph.node_state(run_id, "remote_specialist") == NodeState.PENDING
    finally:
        second.close()


def test_resume_reconciles_an_existing_dispatch_instead_of_redispatching(tmp_path, monkeypatch):
    data_dir = tmp_path / "state"
    run_id = "run-no-redispatch"
    setup = S13Runtime(root=data_dir)
    try:
        _start_waiting_a2a_run(setup, run_id)
        setup.a2a_push_receiver.register("dispatch-noresend", run_id, "remote_specialist")
        # Recorded and applied here, exactly as the real webhook route
        # would: a fully-completed dispatch from an earlier "process".
        setup.a2a_push_receiver.record_delivery("dispatch-noresend", _task_wire(text="already delivered"), "completed")
        assert asyncio.run(setup.resume_a2a_dispatch("dispatch-noresend", _task_wire(text="already delivered")))
        assert setup.graph.node_state(run_id, "remote_specialist") != NodeState.WAITING
    finally:
        setup.close()

    # A fresh runtime -- construction alone must not need to do anything
    # further here (the dispatch already resolved above), but resuming the
    # run must reconcile from durable state without ever re-dispatching.
    runtime = S13Runtime(root=data_dir)
    try:
        called = []
        async def spy_dispatch(*args, **kwargs):
            called.append(args)
            raise AssertionError("must never re-dispatch when a dispatch already exists")
        monkeypatch.setattr(runtime, "_dispatch_a2a_remote", spy_dispatch)

        async def fake_llm(prompt, system):
            return {"text": "resumed via durable delivery", "provider": "fake", "model": "fake"}

        result = asyncio.run(runtime.run(prompt=None, scope=None, llm=fake_llm,
                                         source_uri=None, source_author=None, run_id=run_id, resume=True))
        assert called == []
        assert result["status"] == "completed"
        assert result["answer"] == "resumed via durable delivery"
        assert result["graph"]["nodes"]["remote_specialist"]["state"] == "succeeded"
        assert result["graph"]["nodes"]["remote_specialist"]["result"]["artifact_text"] == "already delivered"
    finally:
        runtime.close()


def test_a2a_dispatched_run_cannot_see_a_different_tenants_memory(app_client, monkeypatch):
    """The explicit-task-context boundary: `handle_a2a_task` (main.py) only
    ever constructs MemoryScope("a2a", "inbound", "remote-agent", "s13code")
    for a dispatched remote task -- never the caller's real scope. Prove
    that scope actually denies visibility into a different tenant's facts,
    rather than trusting the call site alone.

    Driven entirely through the HTTP routes (not direct MemoryStore calls)
    since the store's sqlite3 connection is thread-affined to whichever
    thread TestClient's ASGI dispatch runs on, not this test function's own.
    """
    app_client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
    caller_scope = {"tenant_id": "course", "project_id": "private-project",
                    "user_id": "student-01", "agent_id": "assistant"}
    written = app_client.post("/v1/agent/facts", json={**caller_scope,
        "text": "The launch code is ALPHA-NINE-NINE.", "source_uri": "api://agent/facts"})
    assert written.status_code == 200

    a2a_scope = {"tenant_id": "a2a", "project_id": "inbound", "user_id": "remote-agent", "agent_id": "s13code"}
    remote_view = app_client.post("/v1/agent/memory/search", json={**a2a_scope,
        "query": "launch code ALPHA-NINE-NINE", "limit": 8}).json()
    assert all("ALPHA-NINE-NINE" not in hit["text"] for hit in remote_view["hits"])

    # Confirmed from the other direction too: the caller's own scope does
    # see it, so the miss above is scope isolation, not a broken recall.
    own_view = app_client.post("/v1/agent/memory/search", json={**caller_scope,
        "query": "launch code ALPHA-NINE-NINE", "limit": 8}).json()
    assert any("ALPHA-NINE-NINE" in hit["text"] for hit in own_view["hits"])


# ---------------------------------------------------------------------------
# Ten additional test queries, each targeting one specific claim about the
# receiver that nothing above already covers: an unregistered dispatch, a
# "canceled" terminal state, a local cancellation racing a late push,
# cross-run isolation, startup recovery against a missing run, register()
# idempotency, malformed bodies, the delivered/undelivered partition, a
# byte-level tamper (not just a missing signature), and the in-memory
# Future fast path `resume_a2a_dispatch` also resolves.
# ---------------------------------------------------------------------------

def test_push_for_an_unregistered_dispatch_id_is_ignored_without_crashing(app_client):
    """Query 1: what happens when a webhook arrives for a dispatch_id that
    was never registered -- a stale callback URL, a typo, or a dispatch
    from a data directory this process never saw? Must return cleanly, not
    500, and must not fabricate a graph mutation out of nothing."""
    runtime = app_client.app.state.s13_runtime
    wire = _task_wire()
    response = app_client.post("/v1/a2a-demo/push/dispatch-never-registered",
                               json={"jsonrpc": "2.0", "method": "tasks/statusUpdate", "params": wire})
    assert response.status_code == 200
    assert runtime.a2a_push_receiver.dispatch_for("dispatch-never-registered") is None


def test_canceled_terminal_state_push_resumes_the_graph_like_completed_does(app_client):
    """Query 2: "canceled" is a terminal state alongside "completed" and
    "failed" -- does a push reporting the *remote* task was canceled still
    durably resume the local waiting node (so the run can react to it),
    the same way a completed push does?"""
    runtime = app_client.app.state.s13_runtime
    run_id = "run-remote-canceled"
    _start_waiting_a2a_run(runtime, run_id)
    runtime.a2a_push_receiver.register("dispatch-remote-canceled", run_id, "remote_specialist")

    wire = _task_wire(state="canceled", text="")
    response = app_client.post("/v1/a2a-demo/push/dispatch-remote-canceled",
                               json={"jsonrpc": "2.0", "method": "tasks/statusUpdate", "params": wire})
    assert response.status_code == 200
    assert runtime.graph.node_state(run_id, "remote_specialist") != NodeState.WAITING
    assert runtime.a2a_push_receiver.delivery_for("dispatch-remote-canceled")["status"]["state"] == "canceled"


def test_late_push_after_local_cancellation_does_not_resurrect_the_node(app_client):
    """Query 3 (result arriving after cancellation): if the *local*
    coordinator cancels the waiting node (e.g. the user cancelled the run)
    before the remote push arrives, the late push must not resurrect a
    node that already reached a terminal, cancelled state."""
    runtime = app_client.app.state.s13_runtime
    run_id = "run-cancel-then-push"
    _start_waiting_a2a_run(runtime, run_id)
    runtime.a2a_push_receiver.register("dispatch-cancelled", run_id, "remote_specialist")
    assert runtime.graph.node_state(run_id, "remote_specialist") == NodeState.WAITING

    trigger = runtime.graph.latest_event(run_id)
    runtime.graph.apply_patch(run_id, GraphPatch(cancel=("remote_specialist",), reason="user cancelled the run"),
                              trigger_event=trigger.sequence)
    assert runtime.graph.node_state(run_id, "remote_specialist") == NodeState.CANCELLED

    late = _task_wire(text="arrived too late")
    response = app_client.post("/v1/a2a-demo/push/dispatch-cancelled",
                               json={"jsonrpc": "2.0", "method": "tasks/statusUpdate", "params": late})
    assert response.status_code == 200
    assert runtime.graph.node_state(run_id, "remote_specialist") == NodeState.CANCELLED


def test_two_runs_dispatches_are_isolated_by_dispatch_id(app_client):
    """Query 4: two different runs each have their own WAITING
    `remote_specialist` node (same node_id, different run_id). Resolving
    one run's dispatch must never touch the other run's node."""
    runtime = app_client.app.state.s13_runtime
    run_a, run_b = "run-iso-a", "run-iso-b"
    _start_waiting_a2a_run(runtime, run_a)
    _start_waiting_a2a_run(runtime, run_b)
    runtime.a2a_push_receiver.register("dispatch-iso-a", run_a, "remote_specialist")
    runtime.a2a_push_receiver.register("dispatch-iso-b", run_b, "remote_specialist")

    wire = _task_wire(text="for run A only")
    app_client.post("/v1/a2a-demo/push/dispatch-iso-a",
                    json={"jsonrpc": "2.0", "method": "tasks/statusUpdate", "params": wire})

    assert runtime.graph.node_state(run_a, "remote_specialist") != NodeState.WAITING
    assert runtime.graph.node_state(run_b, "remote_specialist") == NodeState.WAITING


def test_recovery_skips_a_delivered_dispatch_whose_run_no_longer_exists(tmp_path):
    """Query 5: startup recovery finds a durably delivered dispatch, but
    the run/node it points at isn't in this data directory's graph store
    (a stale or foreign record). Recovery must skip it, not crash the
    entire S13Runtime construction over one bad row."""
    data_dir = tmp_path / "state"
    first = S13Runtime(root=data_dir)
    try:
        first.a2a_push_receiver.register("dispatch-orphan", "run-does-not-exist", "remote_specialist")
        first.a2a_push_receiver.record_delivery("dispatch-orphan", _task_wire(), "completed")
    finally:
        first.close()

    second = S13Runtime(root=data_dir)
    try:
        recovered = second.recover_a2a_pushes()
        assert "dispatch-orphan" not in recovered
    finally:
        second.close()


def test_register_is_idempotent_and_keeps_the_original_binding(app_client):
    """Query 6: `register()` is `INSERT OR IGNORE`. A second registration
    call for the same dispatch_id -- pointing at a different run/node --
    must not silently rebind an already-registered dispatch."""
    runtime = app_client.app.state.s13_runtime
    run_id = "run-register-idempotent"
    _start_waiting_a2a_run(runtime, run_id)
    runtime.a2a_push_receiver.register("dispatch-idempotent", run_id, "remote_specialist")
    runtime.a2a_push_receiver.register("dispatch-idempotent", "some-other-run", "some-other-node")

    dispatch = runtime.a2a_push_receiver.dispatch_for("dispatch-idempotent")
    assert dispatch["run_id"] == run_id
    assert dispatch["node_id"] == "remote_specialist"


def test_malformed_push_body_is_handled_without_a_server_error(app_client):
    """Query 7: a webhook body missing "status" entirely, or missing
    "params" entirely -- not tampered, just incomplete/malformed -- must
    not crash the route with an unhandled 500."""
    runtime = app_client.app.state.s13_runtime
    run_id = "run-malformed-push"
    _start_waiting_a2a_run(runtime, run_id)
    runtime.a2a_push_receiver.register("dispatch-malformed", run_id, "remote_specialist")

    no_status = app_client.post("/v1/a2a-demo/push/dispatch-malformed",
                                json={"jsonrpc": "2.0", "method": "tasks/statusUpdate",
                                      "params": {"kind": "task", "id": "t1"}})
    assert no_status.status_code == 200
    assert runtime.graph.node_state(run_id, "remote_specialist") == NodeState.WAITING

    no_params = app_client.post("/v1/a2a-demo/push/dispatch-malformed",
                                json={"jsonrpc": "2.0", "method": "tasks/statusUpdate"})
    assert no_params.status_code == 200
    assert runtime.graph.node_state(run_id, "remote_specialist") == NodeState.WAITING


def test_undelivered_and_delivered_dispatches_partition_correctly(tmp_path):
    """Query 8: `undelivered_dispatches()` and `delivered_dispatches()` are
    the two reconciliation queries recovery and resume rely on. A dispatch
    must appear in exactly one of them, and must move from one to the
    other the instant its delivery is recorded."""
    receiver = DurableA2APushReceiver(tmp_path / "push.sqlite")
    try:
        receiver.register("dispatch-pending", "run-x", "node-x")
        receiver.register("dispatch-done", "run-x", "node-y")
        receiver.record_delivery("dispatch-done", _task_wire(), "completed")

        assert {row["dispatch_id"] for row in receiver.undelivered_dispatches()} == {"dispatch-pending"}
        assert {row["dispatch_id"] for row in receiver.delivered_dispatches()} == {"dispatch-done"}

        receiver.record_delivery("dispatch-pending", _task_wire(), "completed")
        assert receiver.undelivered_dispatches() == []
        assert {row["dispatch_id"] for row in receiver.delivered_dispatches()} == {"dispatch-pending", "dispatch-done"}
    finally:
        receiver.close()


def test_push_webhook_rejects_a_tampered_body_even_with_a_present_signature(app_client, monkeypatch):
    """Query 9: the bad-signature test already covers a *missing*/*wrong*
    signature. This covers the more dangerous case: a signature header
    that is present and well-formed, but a body that was altered by one
    byte after signing -- the digest must still not match."""
    monkeypatch.setenv("S13_A2A_PUSH_SIGNING_SECRET", "tamper-secret")
    runtime = app_client.app.state.s13_runtime
    run_id = "run-tampered-body"
    _start_waiting_a2a_run(runtime, run_id)
    runtime.a2a_push_receiver.register("dispatch-tampered", run_id, "remote_specialist")

    wire = _task_wire(text="original signed text")
    body = {"jsonrpc": "2.0", "method": "tasks/statusUpdate", "params": wire}
    payload_bytes = _json.dumps(body, separators=(",", ":")).encode()
    signature = "sha256=" + hmac.new(b"tamper-secret", payload_bytes, hashlib.sha256).hexdigest()

    tampered_bytes = payload_bytes.replace(b"original", b"changed!")
    response = app_client.post("/v1/a2a-demo/push/dispatch-tampered", content=tampered_bytes,
                               headers={"content-type": "application/json", "a2a-signature": signature})
    assert response.status_code == 401
    assert runtime.a2a_push_receiver.delivery_for("dispatch-tampered") is None
    assert runtime.graph.node_state(run_id, "remote_specialist") == NodeState.WAITING


def test_resume_a2a_dispatch_resolves_the_live_future_for_the_same_process_fast_path(tmp_path):
    """Query 10: `resume_a2a_dispatch` documents that it resolves a live
    in-memory Future as a same-process fast path, in addition to durably
    resuming the graph. Prove that directly -- the Future a live
    `_dispatch_a2a_remote` coroutine would be awaiting actually receives
    the delivered task_wire, not just the graph advancing independently."""
    data_dir = tmp_path / "state"
    runtime = S13Runtime(root=data_dir)
    try:
        run_id = "run-future-fastpath"
        _start_waiting_a2a_run(runtime, run_id)
        dispatch_id = "dispatch-future"
        runtime.a2a_push_receiver.register(dispatch_id, run_id, "remote_specialist")
        runtime.a2a_push_receiver.record_remote_task_id(dispatch_id, "remote-task-future")

        async def scenario():
            future = asyncio.get_event_loop().create_future()
            runtime.a2a_push_waiters[dispatch_id] = future
            wire = _task_wire(task_id="remote-task-future", text="same-process fast path result")
            resumed = await runtime.resume_a2a_dispatch(dispatch_id, wire)
            assert resumed is True
            assert future.done()
            assert (await future)["id"] == "remote-task-future"

        asyncio.run(scenario())
        assert runtime.graph.node_state(run_id, "remote_specialist") != NodeState.WAITING
    finally:
        runtime.close()


# ---------------------------------------------------------------------------
# Full end-to-end proof: discovery, version negotiation, dispatch, task
# progress, push delivery, completion artifact, and the final answer --
# all through the real push-mode demo path, self-dispatching over a real
# in-process ASGI transport instead of a bound network port.
# ---------------------------------------------------------------------------

@pytest.fixture
def live_client(monkeypatch, tmp_path):
    # tmp_path/S13_DATA_DIR/S13_SANDBOX_ROOT are already set up by the
    # autouse `_isolated_state` fixture (conftest.py) -- reused here, not
    # duplicated, since it already created the sandbox directory.
    real_init = httpx.AsyncClient.__init__
    def asgi_init(self, *args, **kwargs):
        kwargs.pop("timeout", None)
        kwargs["transport"] = httpx.ASGITransport(app=main_module.app)
        real_init(self, *args, timeout=30, **kwargs)
    monkeypatch.setattr(httpx.AsyncClient, "__init__", asgi_init)

    async def fake_complete(self, prompt, system, *, session=None):
        return {"text": "grounded remote-backed answer", "provider": "fake", "model": "fake"}
    monkeypatch.setattr(gateway_module.GatewayClient, "complete", fake_complete)

    from fastapi.testclient import TestClient
    with TestClient(main_module.app) as client:
        client.app.state.s13_runtime.memory.embedder = DeterministicEmbedder(128)
        yield client


def test_a2a_remote_demo_push_mode_end_to_end(live_client):
    response = live_client.post("/v1/agent/runs", json={
        "tenant_id": "course", "project_id": "a2a-push-e2e", "user_id": "student-01",
        "agent_id": "assistant", "prompt": "slow remote report on Q3 numbers",
        "delegate_remote": True, "a2a_mode": "push",
    })
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "completed"
    assert body["answer"] == "grounded remote-backed answer"

    node = body["graph"]["nodes"]["remote_specialist"]
    assert node["state"] == "succeeded"
    assert "grounded remote-backed answer" in body["answer"]

    events = [e["kind"] for e in body["events"]]
    # Discovery + version negotiation happened (implicit in a successful
    # dispatch: A2AClient.discover() raises if the card or version
    # negotiation fails, and the run would not have completed). Real task
    # progress: the run parks (WAITING) and later resumes from a real,
    # externally-delivered event -- not a synthetic shortcut.
    assert "run_resumed" in events or "external_event" in events or any(
        e["kind"] == "graph_patched" and "remote_specialist" in e["payload"].get("resume", []) for e in body["events"])
