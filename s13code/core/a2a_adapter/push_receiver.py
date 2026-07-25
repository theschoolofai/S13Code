"""Inbound A2A push receiver: authenticated, idempotent, cancellation-safe."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

from s13code.core.live_graph import GraphPatch, NodeState

from .durable_push_store import DurablePushStore, PushOutcome, TERMINAL_STATES


class PushReceiver:
    """Apply trusted remote task pushes to a waiting live graph."""

    def __init__(
        self,
        store: DurablePushStore,
        graph_store,
        *,
        signing_secret: str | None = None,
    ) -> None:
        self.store = store
        self.graph = graph_store
        self.signing_secret = signing_secret

    def _verify_signature(self, payload: bytes, signature_header: str | None) -> bool:
        if not self.signing_secret:
            return True
        if not signature_header or not signature_header.startswith("sha256="):
            return False
        expected = hmac.new(self.signing_secret.encode(), payload, hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature_header.removeprefix("sha256="), expected)

    @staticmethod
    def _bearer_token(authorization: str | None) -> str:
        if not authorization:
            return ""
        lowered = authorization.lower()
        return authorization[7:] if lowered.startswith("bearer ") else ""

    @staticmethod
    def _task_state(params: dict[str, Any]) -> str:
        return str((params.get("status") or {}).get("state", "")).lower()

    @staticmethod
    def _artifacts(params: dict[str, Any]) -> list[dict[str, Any]]:
        return list(params.get("artifacts") or [])

    async def handle(
        self,
        body: dict[str, Any],
        *,
        remote_task_id: str,
        idempotency_key: str,
        authorization: str | None,
        signature: str | None,
        raw_payload: bytes,
    ) -> PushOutcome:
        if body.get("method") != "tasks/statusUpdate":
            return PushOutcome(False, False, True, "unsupported method")

        binding = self.store.binding(remote_task_id)
        if binding is None:
            return PushOutcome(False, False, True, "unknown remote task")

        token = self._bearer_token(authorization)
        if token != binding.callback_token:
            return PushOutcome(False, False, True, "callback authentication failed")

        if not self._verify_signature(raw_payload, signature):
            return PushOutcome(False, False, True, "push signature verification failed")

        if self.store.idempotency_seen(idempotency_key):
            return PushOutcome(True, True, False, "duplicate push suppressed")

        params = body.get("params") or {}
        state = self._task_state(params)
        artifacts = self._artifacts(params)

        if binding.cancelled or self.graph.node_state(binding.run_id, binding.node_id) == NodeState.CANCELLED:
            self.store.record_push(
                idempotency_key=idempotency_key,
                remote_task_id=remote_task_id,
                state=state,
                payload=params,
            )
            self.graph.record_external_event(
                binding.run_id,
                "a2a_push_suppressed",
                binding.node_id,
                {"remote_task_id": remote_task_id, "state": state, "reason": "node cancelled"},
            )
            return PushOutcome(True, False, True, "terminal push ignored after cancellation")

        self.store.record_push(
            idempotency_key=idempotency_key,
            remote_task_id=remote_task_id,
            state=state,
            payload=params,
        )
        self.store.save_snapshot(remote_task_id, state=state, artifacts=artifacts)

        event = self.graph.record_external_event(
            binding.run_id,
            "a2a_push_received",
            binding.node_id,
            {"remote_task_id": remote_task_id, "state": state, "idempotency_key": idempotency_key},
        )

        if self.graph.is_finished(binding.run_id):
            self.graph.record_external_event(
                binding.run_id,
                "a2a_push_suppressed",
                binding.node_id,
                {"remote_task_id": remote_task_id, "state": state, "reason": "graph finished"},
            )
            return PushOutcome(True, False, True, "push ignored for finished graph")

        resumed = False
        node_state = self.graph.node_state(binding.run_id, binding.node_id)
        if state in TERMINAL_STATES and node_state == NodeState.WAITING:
            self.graph.apply_patch(
                binding.run_id,
                GraphPatch(resume=(binding.node_id,), reason="durable A2A push completed"),
                trigger_event=event.sequence,
            )
            self.graph.record_external_event(
                binding.run_id,
                "a2a_task_completed",
                binding.node_id,
                {"remote_task_id": remote_task_id, "state": state},
            )
            resumed = True

        return PushOutcome(True, False, False, "push accepted", resumed=resumed)
