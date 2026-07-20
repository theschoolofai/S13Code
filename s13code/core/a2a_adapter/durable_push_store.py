"""Durable storage for inbound A2A push callbacks and remote-task bindings."""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


TERMINAL_STATES = {"completed", "failed", "canceled"}


@dataclass(frozen=True)
class RemoteBinding:
    remote_task_id: str
    run_id: str
    node_id: str
    callback_token: str
    cancelled: bool = False


@dataclass(frozen=True)
class PushOutcome:
    accepted: bool
    duplicate: bool
    ignored: bool
    reason: str
    resumed: bool = False


class DurablePushStore:
    """SQLite ledger: remote-task bindings, push idempotency, terminal artifacts."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma journal_mode=WAL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS a2a_bindings(
          remote_task_id TEXT PRIMARY KEY,
          run_id TEXT NOT NULL,
          node_id TEXT NOT NULL,
          callback_token TEXT NOT NULL,
          cancelled INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS a2a_push_events(
          idempotency_key TEXT PRIMARY KEY,
          remote_task_id TEXT NOT NULL,
          state TEXT NOT NULL,
          payload_json TEXT NOT NULL,
          delivered_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS a2a_task_snapshots(
          remote_task_id TEXT PRIMARY KEY,
          state TEXT NOT NULL,
          artifacts_json TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        """)
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def create_binding(self, *, run_id: str, node_id: str, callback_token: str | None = None) -> tuple[str, str]:
        remote_task_id = str(uuid.uuid4())
        token = callback_token or str(uuid.uuid4())
        self.db.execute(
            "INSERT INTO a2a_bindings VALUES (?,?,?,?,0)",
            (remote_task_id, run_id, node_id, token),
        )
        self.db.commit()
        return remote_task_id, token

    def register_remote_task(self, remote_task_id: str, *, run_id: str, node_id: str, callback_token: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO a2a_bindings VALUES (?,?,?,?,0)",
            (remote_task_id, run_id, node_id, callback_token),
        )
        self.db.commit()

    def binding(self, remote_task_id: str) -> RemoteBinding | None:
        row = self.db.execute(
            "SELECT remote_task_id, run_id, node_id, callback_token, cancelled FROM a2a_bindings WHERE remote_task_id=?",
            (remote_task_id,),
        ).fetchone()
        if not row:
            return None
        return RemoteBinding(
            remote_task_id=row["remote_task_id"],
            run_id=row["run_id"],
            node_id=row["node_id"],
            callback_token=row["callback_token"],
            cancelled=bool(row["cancelled"]),
        )

    def binding_for_node(self, run_id: str, node_id: str) -> RemoteBinding | None:
        row = self.db.execute(
            "SELECT remote_task_id, run_id, node_id, callback_token, cancelled FROM a2a_bindings WHERE run_id=? AND node_id=?",
            (run_id, node_id),
        ).fetchone()
        if not row:
            return None
        return RemoteBinding(
            remote_task_id=row["remote_task_id"],
            run_id=row["run_id"],
            node_id=row["node_id"],
            callback_token=row["callback_token"],
            cancelled=bool(row["cancelled"]),
        )

    def mark_cancelled(self, remote_task_id: str) -> None:
        self.db.execute("UPDATE a2a_bindings SET cancelled=1 WHERE remote_task_id=?", (remote_task_id,))
        self.db.commit()

    def snapshot(self, remote_task_id: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT state, artifacts_json FROM a2a_task_snapshots WHERE remote_task_id=?",
            (remote_task_id,),
        ).fetchone()
        if not row:
            return None
        return {"state": row["state"], "artifacts": json.loads(row["artifacts_json"])}

    def save_snapshot(self, remote_task_id: str, *, state: str, artifacts: list[dict[str, Any]]) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO a2a_task_snapshots VALUES (?,?,?,?)",
            (remote_task_id, state, json.dumps(artifacts), datetime.now(UTC).isoformat()),
        )
        self.db.commit()

    def idempotency_seen(self, key: str) -> bool:
        return self.db.execute("SELECT 1 FROM a2a_push_events WHERE idempotency_key=?", (key,)).fetchone() is not None

    def record_push(self, *, idempotency_key: str, remote_task_id: str, state: str, payload: dict[str, Any]) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO a2a_push_events VALUES (?,?,?,?,?)",
            (idempotency_key, remote_task_id, state, json.dumps(payload), datetime.now(UTC).isoformat()),
        )
        self.db.commit()
