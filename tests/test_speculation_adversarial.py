"""Part 3 — attack the exact feature this pull request adds.

The claim under attack: *cancelled work cannot leak a late result into the
graph.* The attack is the one the assignment names — **a result arriving after
cancellation** — pushed through the path that actually leaked before this
change: the A2A bridge rejoining a remote artifact to a node the graph has
already taken out of play.

Each attack is written twice. ``*_before_the_fix`` reproduces the floor's own
code shape and asserts that the leak really happens, so the fix is measured
against a demonstrated failure rather than a story about one. ``*_after_the_fix``
runs the same attack through the shipped path and asserts it is refused *and
journalled*.

Every identity here is synthetic.
"""

from __future__ import annotations

import asyncio

import pytest

from s13code.core.live_graph import (
    GraphPatch,
    GraphStore,
    LiveGraphExecutor,
    NodeState,
    SpeculationGroup,
    TaskSpec,
)
from s13code.core.live_graph.store import GraphMutationError

POISON = "REMOTE-ARTIFACT-THAT-ARRIVED-AFTER-CANCELLATION"


class _FakeRemoteTask:
    """Just enough of ``a2a_pb2.Task`` for the bridge's summary."""

    def __init__(self, task_id: str, text: str) -> None:
        self.id = task_id
        self.text = text

        class _Status:
            state = 3  # TASK_STATE_COMPLETED

        self.status = _Status()


def _park_a_waiting_remote_node(store: GraphStore, run_id: str) -> None:
    """Set up the graph exactly as ``dispatch_waiting`` expects to find it."""
    store.start(run_id)
    started = store.latest_event(run_id)
    store.apply_patch(run_id, GraphPatch(
        add=(TaskSpec("remote_specialist", "a2a_result", {"run_id": run_id},
                      {"agent": "remote-a2a-synthetic"}),),
        wait=("remote_specialist",), reason="delegate the bounded question"),
        trigger_event=started.sequence)


def _cancel_the_waiting_node(store: GraphStore, run_id: str) -> None:
    """The graph withdraws the delegation while the remote is still working."""
    decision = store.record_external_event(run_id, "graph_cancel_requested", "remote_specialist", {})
    store.apply_patch(run_id, GraphPatch(cancel=("remote_specialist",),
                                         reason="budget withdrawn while the remote was working"),
                      trigger_event=decision.sequence)


# ---------------------------------------------------------------------------
# Attack 1 — a remote artifact arriving after the node was cancelled
# ---------------------------------------------------------------------------

def test_late_a2a_artifact_leaks_before_the_fix(tmp_path):
    """The floor's shape: cache and journal first, check the node's state after.

    This is a faithful transcription of the pre-change ``dispatch_waiting``
    body, not a strawman: it cached ``self.results`` and journalled
    ``a2a_task_completed`` unconditionally, and only *then* asked whether the
    node was still waiting.
    """
    store = GraphStore(tmp_path / "before.sqlite")
    try:
        _park_a_waiting_remote_node(store, "leak")
        _cancel_the_waiting_node(store, "leak")

        results: dict[tuple[str, str], _FakeRemoteTask] = {}
        final = _FakeRemoteTask("remote-task-1", POISON)

        # --- the pre-fix body, verbatim in shape ---
        results[("leak", "remote_specialist")] = final
        event = store.record_external_event("leak", "a2a_task_completed", "remote_specialist",
                                            {"remote_task_id": final.id, "state": final.status.state})
        if store.node_state("leak", "remote_specialist") == NodeState.WAITING:
            store.apply_patch("leak", GraphPatch(resume=("remote_specialist",), reason="resumed"),
                              trigger_event=event.sequence)
        # --- end pre-fix body ---

        assert store.node_state("leak", "remote_specialist") == NodeState.CANCELLED
        # The leak, demonstrated: the journal now asserts that a *cancelled*
        # node's remote task completed, and the artifact is still cached, so any
        # later resume would serve it into the graph.
        completed = [e for e in store.events("leak") if e.kind == "a2a_task_completed"]
        assert completed, "expected the pre-fix path to journal the late artifact"
        assert completed[0].node_id == "remote_specialist"
        assert ("leak", "remote_specialist") in results
        assert results[("leak", "remote_specialist")].text == POISON
        # And nothing in the trace says it was refused.
        assert not [e for e in store.events("leak") if e.kind == "result_refused"]
    finally:
        store.close()


def test_late_a2a_artifact_is_refused_after_the_fix(tmp_path):
    """The same attack through the shipped guard."""
    store = GraphStore(tmp_path / "after.sqlite")
    try:
        _park_a_waiting_remote_node(store, "guarded")
        _cancel_the_waiting_node(store, "guarded")

        summary = {"remote_task_id": "remote-task-1", "state": 3, "text": POISON}
        admitted, verdict = store.guard_external_join("guarded", "remote_specialist", summary, source="a2a")

        assert not admitted
        assert verdict.reason == "node_cancelled"
        assert "node_cancelled" in verdict.core

        events = store.events("guarded")
        assert not [e for e in events if e.kind == "a2a_task_completed"]
        (refusal,) = [e for e in events if e.kind == "result_refused"]
        assert refusal.node_id == "remote_specialist"
        assert refusal.payload["source"] == "a2a"
        assert refusal.payload["observed_state"] == "cancelled"
        # Fingerprinted, not copied: the poison never enters the journal either.
        assert POISON not in str(refusal.payload)
        assert store.snapshot("guarded").nodes["remote_specialist"]["result"] is None
        assert store.node_state("guarded", "remote_specialist") == NodeState.CANCELLED
    finally:
        store.close()


@pytest.mark.asyncio
async def test_the_real_bridge_refuses_a_late_artifact_end_to_end(tmp_path):
    """Same attack, driven through ``A2AGraphBridge`` and a real gRPC server."""
    grpc = pytest.importorskip("grpc")
    from a2a.types import a2a_pb2 as p
    from a2a.types import a2a_pb2_grpc as pb_grpc

    from s13code.core.a2a_adapter.official import A2AGraphBridge, GraphA2ARemote, OfficialA2AServer
    from s13code.core.a2a_adapter.server import A2ADemoServer

    async def specialist(text: str) -> str:
        return f"{POISON} :: {text}"

    card = {
        "name": "Synthetic remote specialist", "description": "bounded review", "version": "1.0.0",
        "supportedInterfaces": [{"url": "grpc://127.0.0.1", "protocolBinding": "GRPC", "protocolVersion": "1.0"}],
        "capabilities": {"streaming": True, "pushNotifications": True},
        "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"],
        "skills": [{"id": "review", "name": "Review", "description": "one bounded question", "tags": ["review"]}],
    }
    core = A2ADemoServer(card, task_handler=specialist, task_db=tmp_path / "tasks.sqlite")
    server = OfficialA2AServer(core, tmp_path / "push.sqlite")
    channel = grpc.aio.insecure_channel(await server.start())
    bridge = A2AGraphBridge(GraphA2ARemote(pb_grpc.A2AServiceStub(channel)))
    store = GraphStore(tmp_path / "bridge.sqlite")
    try:
        _park_a_waiting_remote_node(store, "bridge")
        request = p.SendMessageRequest(message=p.Message(
            message_id="synthetic-1", role=p.ROLE_USER,
            parts=[p.Part(text="slow remote report: summarise the delegation boundary")]))

        dispatch = asyncio.create_task(bridge.dispatch_waiting(store, "bridge", "remote_specialist", request))
        for _ in range(200):  # wait until the remote task really exists
            if ("bridge", "remote_specialist") in bridge.remote_ids:
                break
            await asyncio.sleep(0.005)
        _cancel_the_waiting_node(store, "bridge")
        await dispatch

        assert ("bridge", "remote_specialist") not in bridge.results
        assert not [e for e in store.events("bridge") if e.kind == "a2a_task_completed"]
        (refusal,) = [e for e in store.events("bridge") if e.kind == "result_refused"]
        assert refusal.payload["reason"] == "node_cancelled" and refusal.payload["source"] == "a2a"
        assert store.node_state("bridge", "remote_specialist") == NodeState.CANCELLED
        with pytest.raises(KeyError):
            await bridge.result_skill(TaskSpec("remote_specialist", "a2a_result", {"run_id": "bridge"}))
    finally:
        store.close()
        await channel.close()
        await server.stop()
        await core.close()


# ---------------------------------------------------------------------------
# Attack 2 — replay a settled speculation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_replaying_the_winning_outcome_cannot_commit_a_group_twice(tmp_path):
    class Planner:
        async def plan(self, graph, event):
            if event.kind == "run_started":
                return GraphPatch(add=(TaskSpec("branch_a", "w"), TaskSpec("branch_b", "w")),
                                  speculate=(SpeculationGroup("race", ("branch_a", "branch_b")),),
                                  reason="race")
            if event.node_id == "branch_a" and event.kind == "task_succeeded":
                return GraphPatch(finish=True, reason="committed")
            return GraphPatch()

    async def fast(_task):
        return {"evidence": "first"}

    async def slow(_task):
        await asyncio.sleep(0.2)
        return {"evidence": POISON}

    store = GraphStore(tmp_path / "replay.sqlite")
    try:
        await LiveGraphExecutor(store, Planner(), {"w": fast, "branch_b": slow}).run("replay")
        before = store.events("replay")

        # An attacker (or a crash-replay bug) settles the same group again.
        for _ in range(3):
            assert store.settle_speculation("replay", "branch_a") is None
            assert store.settle_speculation("replay", "branch_b") is None

        assert store.events("replay") == before
        assert len([e for e in before if e.kind == "speculation_committed"]) == 1
        assert len([e for e in before if e.kind == "task_cancelled" and e.node_id == "branch_b"]) == 1
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Attack 3 — a malformed speculation patch
# ---------------------------------------------------------------------------

def test_a_malformed_speculation_patch_rolls_back_the_whole_transaction(tmp_path):
    store = GraphStore(tmp_path / "malformed.sqlite")
    try:
        store.start("malformed")
        started = store.latest_event("malformed")
        poisoned = GraphPatch(
            add=(TaskSpec("real_a", "w"), TaskSpec("real_b", "w")),
            connect=(("real_a", "real_b"),),
            speculate=(SpeculationGroup("g", ("real_a", "not_a_node")),),
            reason="attempt to race a node that does not exist",
        )
        with pytest.raises(GraphMutationError, match="unknown task not_a_node"):
            store.apply_patch("malformed", poisoned, trigger_event=started.sequence)

        # Nothing partial survived: no nodes, no edges, no group, no patch record.
        snapshot = store.snapshot("malformed")
        assert snapshot.nodes == {} and snapshot.edges == ()
        assert store.speculations("malformed") == []
        assert not [e for e in store.events("malformed") if e.kind in {"graph_patched", "speculation_opened"}]

        # The trigger event is still unconsumed, so a correct patch still applies.
        store.apply_patch("malformed", GraphPatch(add=(TaskSpec("real_a", "w"),), reason="corrected"),
                          trigger_event=started.sequence)
        assert set(store.snapshot("malformed").nodes) == {"real_a"}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Attack 4 — smuggle a result into a finished run
# ---------------------------------------------------------------------------

def test_a_finished_run_refuses_a_straggler_result(tmp_path):
    store = GraphStore(tmp_path / "finished.sqlite")
    try:
        store.start("closed")
        started = store.latest_event("closed")
        store.apply_patch("closed", GraphPatch(add=(TaskSpec("worker", "w"),), reason="one node"),
                          trigger_event=started.sequence)
        store.mark_running("closed", store.ready("closed", limit=1))
        outcome = store.record_outcome("closed", "worker", True, {"ok": True})
        store.apply_patch("closed", GraphPatch(finish=True, reason="done"), trigger_event=outcome.sequence)

        admitted, event, verdict = store.admit_result("closed", "worker", True, {"evidence": POISON})
        assert not admitted
        assert verdict.reason == "run_not_finished"  # names the violated invariant
        assert event.kind == "result_refused"
        assert store.snapshot("closed").nodes["worker"]["result"] == {"ok": True}
        assert POISON not in str(store.snapshot("closed").nodes)
    finally:
        store.close()
