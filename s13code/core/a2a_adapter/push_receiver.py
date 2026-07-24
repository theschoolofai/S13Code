"""Durable receiver for A2A async-push webhooks.

The push *sender* side (``A2ADemoServer._notify``) already has its own
durable, idempotent delivery ledger for outbound retries. This module is
the *receiver*'s counterpart: it durably remembers which ``(run_id,
node_id)`` a ``dispatch_id`` maps to *before* the outbound send happens,
and durably records each inbound delivery under its own idempotency key
*before* anything acts on it. Two consequences follow directly from that
ordering:

* a webhook delivered twice for the same dispatch is recorded once —
  duplicate suppression is a property of the ledger, not of an in-memory
  ``asyncio.Future``'s ``.done()`` flag, which is reset to a blank state on
  every process restart;
* a coordinator process that crashes and restarts loses nothing durable —
  the dispatch registration and any delivery that already arrived (even
  entirely while the process was down) are both still on disk, so a
  resumed run can recover from them without re-sending to the remote agent.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any


class DurableA2APushReceiver:
    def __init__(self, path: str | Path) -> None:
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS dispatches (
          dispatch_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, node_id TEXT NOT NULL,
          remote_task_id TEXT, registered_at TEXT NOT NULL DEFAULT (datetime('now')));
        CREATE TABLE IF NOT EXISTS deliveries (
          dispatch_id TEXT PRIMARY KEY, task_wire_json TEXT NOT NULL, state TEXT NOT NULL,
          received_at TEXT NOT NULL DEFAULT (datetime('now')),
          FOREIGN KEY (dispatch_id) REFERENCES dispatches(dispatch_id));
        """)
        self.db.commit()

    def register(self, dispatch_id: str, run_id: str, node_id: str) -> None:
        """Durable *before* the outbound A2A send — a crash between
        registering and sending leaves an outstanding dispatch with no
        remote counterpart, which recovery treats the same as "never sent"."""
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO dispatches (dispatch_id, run_id, node_id) VALUES (?, ?, ?)",
                            (dispatch_id, run_id, node_id))

    def record_remote_task_id(self, dispatch_id: str, remote_task_id: str) -> None:
        with self.db:
            self.db.execute("UPDATE dispatches SET remote_task_id=? WHERE dispatch_id=?",
                            (remote_task_id, dispatch_id))

    def dispatch_for(self, dispatch_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM dispatches WHERE dispatch_id=?", (dispatch_id,)).fetchone()

    def dispatch_id_for(self, run_id: str, node_id: str) -> str | None:
        row = self.db.execute("SELECT dispatch_id FROM dispatches WHERE run_id=? AND node_id=? ORDER BY registered_at DESC LIMIT 1",
                              (run_id, node_id)).fetchone()
        return row["dispatch_id"] if row else None

    def record_delivery(self, dispatch_id: str, task_wire: dict[str, Any], state: str) -> bool:
        """Idempotently record one inbound webhook delivery.

        Returns True the first time this dispatch_id's delivery is
        recorded, False for a duplicate — the caller uses this to decide
        whether to act (resume the graph) or do nothing, so a duplicate
        delivery is suppressed *before* it can trigger a second resume.
        """
        with self.db:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO deliveries (dispatch_id, task_wire_json, state) VALUES (?, ?, ?)",
                (dispatch_id, json.dumps(task_wire), state))
            return cursor.rowcount == 1

    def delivery_for(self, dispatch_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT task_wire_json FROM deliveries WHERE dispatch_id=?", (dispatch_id,)).fetchone()
        return json.loads(row["task_wire_json"]) if row else None

    def undelivered_dispatches(self) -> list[sqlite3.Row]:
        """Dispatches sent but with no recorded terminal delivery yet —
        what a resumed coordinator needs to reconcile (poll the remote
        task directly) instead of blindly re-sending."""
        return self.db.execute("""
          SELECT d.* FROM dispatches d
          LEFT JOIN deliveries e ON e.dispatch_id = d.dispatch_id
          WHERE e.dispatch_id IS NULL
        """).fetchall()

    def delivered_dispatches(self) -> list[sqlite3.Row]:
        """Dispatches whose delivery already arrived — what startup
        recovery replays against any graph node still (durably) WAITING,
        including a delivery that arrived entirely while the process was
        down."""
        return self.db.execute("""
          SELECT d.*, e.task_wire_json, e.state FROM dispatches d
          JOIN deliveries e ON e.dispatch_id = d.dispatch_id
        """).fetchall()

    def close(self) -> None:
        self.db.close()
