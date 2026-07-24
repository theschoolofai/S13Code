"""The inbound half of A2A asynchronous push.

``A2ADemoServer._notify`` has always been able to *send* a signed webhook. The
receiving side did not exist, so a delegating node could only learn its outcome
by holding a ``SubscribeToTask`` stream open for the whole remote task. This
module supplies the receiver, which is what lets :meth:`A2AGraphBridge.dispatch_parked`
return holding nothing at all.

Delivery is at-least-once in any real distributed system, so the receiver
authenticates the sender, verifies the payload signature, and claims the
idempotency key *before* the graph is touched.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from google.protobuf.timestamp_pb2 import Timestamp

from a2a.types import a2a_pb2 as p

from .official import A2AGraphBridge, GraphDelegation
from .server import TaskState

_STATES = {TaskState.SUBMITTED: p.TASK_STATE_SUBMITTED, TaskState.WORKING: p.TASK_STATE_WORKING,
           TaskState.COMPLETED: p.TASK_STATE_COMPLETED, TaskState.FAILED: p.TASK_STATE_FAILED,
           TaskState.CANCELED: p.TASK_STATE_CANCELED}
TERMINAL = {p.TASK_STATE_COMPLETED, p.TASK_STATE_FAILED, p.TASK_STATE_CANCELED}


class PushAuthError(Exception):
    """The delivery did not prove it came from the agent we delegated to."""


def task_from_wire(params: dict[str, Any]) -> p.Task:
    """Rebuild the protobuf task from the JSON a webhook carries."""
    stamp = Timestamp(); stamp.FromDatetime(datetime.now(UTC))
    state = _STATES.get(TaskState(params.get("status", {}).get("state", "submitted")), p.TASK_STATE_UNSPECIFIED)
    task = p.Task(id=str(params.get("id", "")), context_id=str(params.get("contextId", "")),
                  status=p.TaskStatus(state=state, timestamp=stamp))
    for artifact in params.get("artifacts", []):
        task.artifacts.add(artifact_id=artifact.get("artifactId", ""),
                           parts=[p.Part(text=part.get("text", "")) for part in artifact.get("parts", [])])
    return task


class DurablePushReceiver:
    """Authenticate, de-duplicate, then resume exactly one waiting node.

    ``continuation`` is how the run gets back on the executor after the node
    leaves ``waiting``; it is awaited only for a delivery that actually mutated
    the graph, so a replay costs nothing downstream.
    """

    def __init__(self, bridge: A2AGraphBridge, store, *, signing_secret: str | None = None,
                 receiver_token: str | None = None,
                 continuation: Callable[[str], Awaitable[Any]] | None = None) -> None:
        self.bridge, self.store = bridge, store
        self.signing_secret, self.receiver_token = signing_secret, receiver_token
        self.continuation = continuation

    def _authenticate(self, headers, body: bytes) -> None:
        if self.receiver_token:
            presented = headers.get("authorization", "")
            presented = presented[7:] if presented.lower().startswith("bearer ") else ""
            if not hmac.compare_digest(presented, self.receiver_token):
                raise PushAuthError("push receiver bearer token missing or wrong")
        if self.signing_secret:
            expected = "sha256=" + hmac.new(self.signing_secret.encode(), body, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(headers.get("a2a-signature", ""), expected):
                raise PushAuthError("push signature does not match the delivered body")

    async def handle(self, headers: dict[str, str], body: bytes) -> dict[str, Any]:
        headers = {key.lower(): value for key, value in headers.items()}
        self._authenticate(headers, body)

        params = json.loads(body).get("params", {})
        task = task_from_wire(params)
        # The task id is the normal correlation. The context id is the fallback
        # for a push that overtakes our own bookkeeping — at-least-once delivery
        # gives no ordering guarantee against the dispatching call returning.
        located = self.bridge.tasks.locate(task.id) or GraphDelegation.parse_context_id(task.context_id)
        if located is None:
            # Nothing local is waiting on this task. Refusing is the point: a
            # push cannot introduce work the local graph never delegated.
            return {"status": "unknown_task", "remote_task_id": task.id}
        run_id, node_id = located
        try:
            self.store.node_state(run_id, node_id)
        except KeyError:
            # A correlation that names no real node resumes nothing, whatever
            # it claims and however well it is signed.
            return {"status": "unknown_task", "remote_task_id": task.id}

        if task.status.state not in TERMINAL:
            # Progress is real information but not a resume trigger; the node
            # stays parked and the graph is left exactly as it was.
            self.store.record_external_event(run_id, "a2a_task_progress", node_id,
                                             {"remote_task_id": task.id, "state": task.status.state})
            return {"status": "progress", "run_id": run_id, "node_id": node_id, "state": task.status.state}

        push_id = headers.get("idempotency-key") or f"{task.id}:{task.status.state}"
        if not self.bridge.on_push(self.store, run_id, node_id, task, push_id=push_id):
            return {"status": "duplicate", "run_id": run_id, "node_id": node_id}

        resumed = {"status": "resumed", "run_id": run_id, "node_id": node_id, "remote_task_id": task.id}
        if self.continuation:
            resumed["continued"] = await self.continuation(run_id)
        return resumed
