"""Outbound A2A client for the Go peer (cancel-safe result handling).

The remote peer receives only explicit task text. It never gets MemoryStore,
gateway credentials, or cross-tenant scope. Once S13 records a local cancel for
a task id, later remote ``completed`` payloads are discarded.
"""
from __future__ import annotations

import asyncio
import os
import re
from typing import Any

import httpx

from s13code.core.a2a_adapter.client import A2AClient, DiscoveredAgent
from s13code.core.a2a_adapter.trust import AgentCardTrustPolicy, KeyResolver, key_resolver_from_env

_DELEGATE = re.compile(r"^\s*delegate\s+to\s+go\s+peer\s*:\s*(.*)$", re.IGNORECASE | re.DOTALL)


class GoPeerError(RuntimeError):
    """The Go peer was unreachable, misconfigured, or returned a hard failure."""


class GoPeerClient:
    """Discover/send/get/cancel against ``S13_A2A_GO_PEER`` with local cancel fencing."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        token: str | None = None,
        http: httpx.AsyncClient | None = None,
        poll_interval: float = 0.05,
        require_signature: bool = False,
        key_resolver: KeyResolver | None = None,
        accept_late_completions: bool = False,
    ) -> None:
        self.base_url = (base_url or os.getenv("S13_A2A_GO_PEER", "")).rstrip("/")
        self.token = token if token is not None else os.getenv("S13_A2A_GO_PEER_TOKEN", "")
        self.poll_interval = poll_interval
        # Part 3: True reproduces the pre-fix bug (trust remote completed after local cancel).
        self.accept_late_completions = accept_late_completions
        self._http = http
        self._owns_http = http is None
        self._cancelled: set[str] = set()
        self._trust = AgentCardTrustPolicy(
            key_resolver=key_resolver or (lambda _kid: None),
            require_signature=require_signature,
        )

    @classmethod
    def from_env(cls) -> GoPeerClient | None:
        base = os.getenv("S13_A2A_GO_PEER", "").strip()
        if not base:
            return None
        resolver, require_signature = key_resolver_from_env()
        return cls(base, key_resolver=resolver, require_signature=require_signature)

    def mark_cancelled(self, task_id: str) -> None:
        self._cancelled.add(task_id)

    def is_cancelled(self, task_id: str) -> bool:
        return task_id in self._cancelled

    def accept_terminal(self, task_id: str, remote: dict[str, Any]) -> dict[str, Any] | None:
        """Return a usable terminal snapshot, or None when a late success must be dropped.

        When ``accept_late_completions`` is True (adversarial / pre-fix mode), remote
        ``completed`` is trusted even after a local cancel — that is the bug Part 3 attacks.

        In-flight ``working`` / ``submitted`` snapshots are returned unchanged so the
        waiter can observe a late remote completion and discard it.
        """
        state = str((remote.get("status") or {}).get("state", ""))
        if task_id in self._cancelled and not self.accept_late_completions:
            if state == "completed":
                return None
            if state in {"canceled", "failed"}:
                return {
                    **remote,
                    "status": {**(remote.get("status") or {}), "state": "canceled"},
                    "artifacts": [],
                    "locally_cancelled": True,
                }
        return remote

    async def _client(self) -> tuple[httpx.AsyncClient, A2AClient]:
        http = self._http or httpx.AsyncClient(timeout=30)
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else None
        return http, A2AClient(http, self._trust, auth_headers=headers)

    async def discover(self) -> DiscoveredAgent:
        if not self.base_url:
            raise GoPeerError("S13_A2A_GO_PEER is not configured")
        http, client = await self._client()
        try:
            return await client.discover(self.base_url)
        finally:
            if self._owns_http:
                await http.aclose()

    async def run(
        self,
        text: str,
        *,
        cancel_after: float | None = None,
        notify_remote_cancel: bool = True,
    ) -> dict[str, Any]:
        """Send ``text`` only (no memory) and wait for a terminal remote state.

        ``notify_remote_cancel=False`` fences cancel locally without telling the peer —
        used by Part 3 when the attack assumes a remote that still completes.
        """
        if not self.base_url:
            raise GoPeerError("S13_A2A_GO_PEER is not configured")
        http, client = await self._client()
        try:
            agent = await client.discover(self.base_url)
            pending = await client.send(agent, text)
            task_id = str(pending["id"])
            if cancel_after is not None:
                await asyncio.sleep(cancel_after)
                self.mark_cancelled(task_id)
                if notify_remote_cancel:
                    await client.cancel(agent, task_id)
            return await self._wait_terminal(client, agent, task_id, pending)
        finally:
            if self._owns_http:
                await http.aclose()

    async def cancel(self, task_id: str) -> dict[str, Any]:
        if not self.base_url:
            raise GoPeerError("S13_A2A_GO_PEER is not configured")
        self.mark_cancelled(task_id)
        http, client = await self._client()
        try:
            agent = await client.discover(self.base_url)
            remote = await client.cancel(agent, task_id)
            accepted = self.accept_terminal(task_id, remote)
            return accepted or {
                "id": task_id,
                "status": {"state": "canceled"},
                "artifacts": [],
                "locally_cancelled": True,
            }
        finally:
            if self._owns_http:
                await http.aclose()

    async def _wait_terminal(
        self,
        client: A2AClient,
        agent: DiscoveredAgent,
        task_id: str,
        seed: dict[str, Any],
    ) -> dict[str, Any]:
        remote = seed
        for _ in range(200):
            accepted = self.accept_terminal(task_id, remote)
            if accepted is None:
                return {
                    "id": task_id,
                    "status": {"state": "canceled"},
                    "artifacts": [],
                    "locally_cancelled": True,
                    "discarded_late_completion": True,
                }
            state = str((accepted.get("status") or {}).get("state", ""))
            if state in {"completed", "failed", "canceled"}:
                return {
                    "id": task_id,
                    "status": accepted.get("status"),
                    "artifacts": accepted.get("artifacts") or [],
                    "text": _artifact_text(accepted),
                    "source": f"a2a://go-peer/{task_id}",
                    "locally_cancelled": bool(accepted.get("locally_cancelled")),
                }
            await asyncio.sleep(self.poll_interval)
            remote = await client.get(agent, task_id)
        raise GoPeerError(f"Go peer task {task_id} did not reach a terminal state")


def _artifact_text(task: dict[str, Any]) -> str:
    for artifact in task.get("artifacts") or []:
        for part in artifact.get("parts") or []:
            if part.get("text"):
                return str(part["text"])
    return ""


def delegate_text(prompt: str) -> str:
    """Strip the runtime trigger prefix; pass only the remote task body."""
    match = _DELEGATE.match(prompt)
    if match:
        return match.group(1).strip()
    return prompt.strip()
