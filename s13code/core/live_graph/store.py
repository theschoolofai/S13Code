"""SQLite event journal and materialised graph state for S13Core live graphs."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from .core import Event, GraphPatch, GraphSnapshot, NodeState, TaskSpec
from .invariants import Ingestion, InvariantOracle, Verdict, default_oracle
from .speculation import Settlement, choose_winner


class GraphMutationError(ValueError):
    pass


class GraphStore:
    """Durable graph storage. A patch and its journal entry commit together."""

    def __init__(self, path: str | Path, *, oracle: InvariantOracle | None = None):
        # The oracle is injectable so a test can compare the Z3 encoding against
        # the pure-Python reference on the same real database.
        self.oracle = oracle or default_oracle()
        self.path = str(path)
        # FastAPI's test/client boundary (and a local server's worker thread)
        # may resume a durable run from a different thread than construction.
        # Graph mutations remain transaction-scoped; callers do not share a
        # patch transaction across awaits.
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self._create_schema()

    def close(self) -> None:
        self.db.close()

    def _create_schema(self) -> None:
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, finished INTEGER NOT NULL DEFAULT 0,
                                         context_json TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE IF NOT EXISTS nodes (
          run_id TEXT NOT NULL, id TEXT NOT NULL, skill TEXT NOT NULL,
          input_json TEXT NOT NULL, metadata_json TEXT NOT NULL,
          state TEXT NOT NULL, result_json TEXT,
          PRIMARY KEY (run_id, id), FOREIGN KEY (run_id) REFERENCES runs(id));
        CREATE TABLE IF NOT EXISTS edges (
          run_id TEXT NOT NULL, parent_id TEXT NOT NULL, child_id TEXT NOT NULL,
          PRIMARY KEY (run_id, parent_id, child_id), FOREIGN KEY (run_id) REFERENCES runs(id));
        CREATE TABLE IF NOT EXISTS events (
          sequence INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
          kind TEXT NOT NULL, node_id TEXT, payload_json TEXT NOT NULL,
          FOREIGN KEY (run_id) REFERENCES runs(id));
        CREATE TABLE IF NOT EXISTS patches (
          run_id TEXT NOT NULL, trigger_event INTEGER NOT NULL, patch_json TEXT NOT NULL,
          PRIMARY KEY (run_id, trigger_event), FOREIGN KEY (run_id) REFERENCES runs(id));
        CREATE TABLE IF NOT EXISTS speculations (
          run_id TEXT NOT NULL, group_id TEXT NOT NULL, commit_on TEXT NOT NULL,
          reason TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'open', winner_id TEXT,
          opened_event INTEGER NOT NULL,
          PRIMARY KEY (run_id, group_id), FOREIGN KEY (run_id) REFERENCES runs(id));
        -- The primary key is the invariant: a node belongs to at most one group,
        -- so two groups can never both claim the right to commit the same node.
        CREATE TABLE IF NOT EXISTS speculation_members (
          run_id TEXT NOT NULL, node_id TEXT NOT NULL, group_id TEXT NOT NULL,
          PRIMARY KEY (run_id, node_id), FOREIGN KEY (run_id) REFERENCES runs(id));
        """)
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(runs)")}
        if "context_json" not in columns:
            self.db.execute("ALTER TABLE runs ADD COLUMN context_json TEXT NOT NULL DEFAULT '{}'")
        node_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(nodes)")}
        if "created_event" not in node_columns:
            # Recorded so "this node did not exist before its inputs landed" is a
            # store query rather than an inference from the patch journal.
            self.db.execute("ALTER TABLE nodes ADD COLUMN created_event INTEGER")
        self.db.commit()

    def start(self, run_id: str, *, context: dict[str, Any] | None = None) -> bool:
        with self.db:
            cursor = self.db.execute("INSERT OR IGNORE INTO runs(id, context_json) VALUES (?, ?)",
                                     (run_id, json.dumps(context or {})))
            if cursor.rowcount:
                self._event(run_id, "run_started", None, {})
                return True
        return False

    def context(self, run_id: str) -> dict[str, Any]:
        row = self.db.execute("SELECT context_json FROM runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise KeyError(run_id)
        return json.loads(row["context_json"])

    def resume(self, run_id: str) -> None:
        with self.db:
            found = self.db.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone()
            if not found:
                raise KeyError(f"cannot resume unknown run {run_id!r}")
            self.db.execute("UPDATE nodes SET state=? WHERE run_id=? AND state=?",
                            (NodeState.PENDING, run_id, NodeState.RUNNING))
            self._event(run_id, "run_resumed", None, {})

    def latest_event(self, run_id: str) -> Event | None:
        row = self.db.execute("SELECT * FROM events WHERE run_id=? ORDER BY sequence DESC LIMIT 1", (run_id,)).fetchone()
        return self._event_from_row(row) if row else None

    def snapshot(self, run_id: str) -> GraphSnapshot:
        run = self.db.execute("SELECT finished FROM runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            raise KeyError(run_id)
        rows = self.db.execute("SELECT * FROM nodes WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
        groups = {r["node_id"]: r["group_id"] for r in self.db.execute(
            "SELECT node_id, group_id FROM speculation_members WHERE run_id=?", (run_id,))}
        nodes = {r["id"]: {"id": r["id"], "skill": r["skill"], "input": json.loads(r["input_json"]),
                            "metadata": json.loads(r["metadata_json"]), "state": r["state"],
                            "result": json.loads(r["result_json"]) if r["result_json"] else None,
                            "created_event": r["created_event"], "speculation_group": groups.get(r["id"])}
                 for r in rows}
        edges = tuple((r["parent_id"], r["child_id"]) for r in self.db.execute(
            "SELECT parent_id, child_id FROM edges WHERE run_id=? ORDER BY parent_id, child_id", (run_id,)))
        return GraphSnapshot(run_id, bool(run["finished"]), nodes, edges)

    def ready(self, run_id: str, *, limit: int) -> list[TaskSpec]:
        # A task becomes ready only when every parent has actually succeeded.
        rows = self.db.execute("""
          SELECT n.* FROM nodes n WHERE n.run_id=? AND n.state=?
          AND NOT EXISTS (SELECT 1 FROM edges e JOIN nodes p ON p.run_id=e.run_id AND p.id=e.parent_id
                          WHERE e.run_id=n.run_id AND e.child_id=n.id AND p.state != ?)
          ORDER BY n.id LIMIT ?
        """, (run_id, NodeState.PENDING, NodeState.SUCCEEDED, limit)).fetchall()
        return [TaskSpec(r["id"], r["skill"], json.loads(r["input_json"]), json.loads(r["metadata_json"])) for r in rows]

    def mark_running(self, run_id: str, tasks: list[TaskSpec]) -> None:
        with self.db:
            for task in tasks:
                self.db.execute("UPDATE nodes SET state=? WHERE run_id=? AND id=? AND state=?",
                                (NodeState.RUNNING, run_id, task.id, NodeState.PENDING))
                self._event(run_id, "task_started", task.id,
                            {"skill": task.skill, "agent": task.metadata.get("agent", task.skill)})

    def record_outcome(self, run_id: str, node_id: str, success: bool, payload: dict[str, Any]) -> Event:
        """Unguarded primitive. Prefer :meth:`admit_result` on every new path.

        This remains public because it is the low-level write the guarded path
        performs once admission is granted, and because removing it would break
        the crash-replay test that deliberately writes an outcome by hand.
        """
        state = NodeState.SUCCEEDED if success else NodeState.FAILED
        with self.db:
            row = self.db.execute("UPDATE nodes SET state=?, result_json=? WHERE run_id=? AND id=? AND state=?",
                                  (state, json.dumps(payload), run_id, node_id, NodeState.RUNNING))
            if row.rowcount != 1:
                raise GraphMutationError(f"cannot record outcome for {node_id}: it is not running")
            return self._event(run_id, "task_succeeded" if success else "task_failed", node_id, payload)

    # ------------------------------------------------------------------
    # Guarded ingestion
    # ------------------------------------------------------------------

    def observe(self, run_id: str, node_id: str) -> Ingestion:
        """Read every fact the admission rule needs, in one consistent pass."""
        row = self.db.execute("SELECT state FROM nodes WHERE run_id=? AND id=?", (run_id, node_id)).fetchone()
        if not row:
            raise KeyError(f"unknown task {node_id!r} in run {run_id!r}")
        finished = bool(self.db.execute("SELECT finished FROM runs WHERE id=?", (run_id,)).fetchone()["finished"])
        unmet = self.db.execute(
            "SELECT COUNT(*) AS n FROM edges e JOIN nodes p ON p.run_id=e.run_id AND p.id=e.parent_id "
            "WHERE e.run_id=? AND e.child_id=? AND p.state != ?",
            (run_id, node_id, NodeState.SUCCEEDED)).fetchone()["n"]
        group = self.db.execute(
            "SELECT s.group_id, s.winner_id FROM speculation_members m JOIN speculations s "
            "ON s.run_id=m.run_id AND s.group_id=m.group_id WHERE m.run_id=? AND m.node_id=?",
            (run_id, node_id)).fetchone()
        return Ingestion(node_id=node_id, node_state=row["state"], run_finished=finished,
                         parents_all_succeeded=unmet == 0,
                         group_id=group["group_id"] if group else None,
                         group_committed_to=group["winner_id"] if group else None)

    def admit_result(self, run_id: str, node_id: str, success: bool, payload: dict[str, Any], *,
                     source: str = "worker") -> tuple[bool, Event, Verdict]:
        """The only sanctioned way for a result to enter the graph.

        Every ingestion path — the local executor, the A2A bridge, any future
        push receiver — goes through here, so non-leakage is a property of the
        store rather than of one caller remembering to check a node's state.

        A refusal is *journalled*, never silently dropped. That is the whole
        point: the ordered event trace can now prove that a late result existed
        and was refused, which reading the executor's source cannot.
        """
        ingestion = self.observe(run_id, node_id)
        verdict = self.oracle.check(ingestion)
        if verdict.allowed:
            return True, self.record_outcome(run_id, node_id, success, payload), verdict
        event = self._journal_refusal(run_id, node_id, payload, ingestion, verdict,
                                      source=source, success=success)
        return False, event, verdict

    def guard_external_join(self, run_id: str, node_id: str, summary: dict[str, Any], *,
                            source: str) -> tuple[bool, Verdict]:
        """May an external artifact rejoin a node that is deliberately waiting?

        A waiting node is legitimately *not* running, so the worker rule would
        reject every A2A rejoin. This substitutes ``waiting`` for ``running``
        and reuses every other invariant unchanged — cancelled, terminal,
        finished, unmet inputs, and a committed speculation group all still
        refuse. Nothing is mutated on either branch except the refusal journal.
        """
        observed = self.observe(run_id, node_id)
        if observed.node_state != NodeState.WAITING:
            # Ask the oracle anyway so the journalled reason names a real
            # invariant (`node_cancelled`, `run_not_finished`, …) whenever one
            # applies, rather than the generic precondition.
            verdict = self.oracle.check(observed)
            if verdict.allowed:  # the node is running: this is not its rejoin point
                verdict = Verdict(False, "node_not_waiting", verdict.engine, ("node_not_waiting",))
            self._journal_refusal(run_id, node_id, summary, observed, verdict, source=source, success=True)
            return False, verdict
        # A waiting node is deliberately not running, so `running` is
        # substituted for that one fact. Every other invariant is unchanged.
        verdict = self.oracle.check(Ingestion(node_id, "running", observed.run_finished,
                                              observed.parents_all_succeeded, observed.group_id,
                                              observed.group_committed_to))
        if verdict.allowed:
            return True, verdict
        self._journal_refusal(run_id, node_id, summary, observed, verdict, source=source, success=True)
        return False, verdict

    def _journal_refusal(self, run_id: str, node_id: str, payload: dict[str, Any], ingestion: Ingestion,
                         verdict: Verdict, *, source: str, success: bool) -> Event:
        with self.db:
            # The refused payload is fingerprinted, not stored. Copying an
            # untrusted late result into the journal would be the same leak in
            # a different table.
            body = json.dumps(payload, sort_keys=True, default=str).encode()
            return self._event(run_id, "result_refused", node_id, {
                "source": source, "success": success, "reason": verdict.reason,
                "engine": verdict.engine, "violated": list(verdict.core),
                "observed_state": ingestion.node_state, "run_finished": ingestion.run_finished,
                "speculation_group": ingestion.group_id,
                "payload_sha256": hashlib.sha256(body).hexdigest(), "payload_bytes": len(body),
            })

    # ------------------------------------------------------------------
    # Speculation groups
    # ------------------------------------------------------------------

    def speculation_of(self, run_id: str, node_id: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT s.* FROM speculation_members m JOIN speculations s ON s.run_id=m.run_id AND s.group_id=m.group_id "
            "WHERE m.run_id=? AND m.node_id=?", (run_id, node_id)).fetchone()

    def speculations(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM speculations WHERE run_id=? ORDER BY group_id", (run_id,)).fetchall()
        return [{"group": row["group_id"], "commit_on": row["commit_on"], "state": row["state"],
                 "winner": row["winner_id"], "reason": row["reason"], "opened_event": row["opened_event"],
                 "members": [r["node_id"] for r in self.db.execute(
                     "SELECT node_id FROM speculation_members WHERE run_id=? AND group_id=? ORDER BY node_id",
                     (run_id, row["group_id"]))]} for row in rows]

    def settle_speculation(self, run_id: str, node_id: str | None) -> Settlement | None:
        """Commit a group to its winner and cancel every other member.

        Idempotent by construction: a group leaves ``open`` exactly once, and a
        second call for the same group returns ``None`` and journals nothing.
        Cancellation is durable *before* the executor cancels any coroutine, so
        a crash mid-settle cannot leave a loser runnable.
        """
        if node_id is None:
            return None
        group = self.speculation_of(run_id, node_id)
        if not group or group["state"] != "open":
            return None
        group_id = group["group_id"]
        members = [r["node_id"] for r in self.db.execute(
            "SELECT node_id FROM speculation_members WHERE run_id=? AND group_id=? ORDER BY node_id",
            (run_id, group_id))]
        states = {r["id"]: r["state"] for r in self.db.execute(
            "SELECT id, state FROM nodes WHERE run_id=? AND id IN (%s)" % ",".join("?" * len(members)),
            (run_id, *members))}
        successes = [(member, sequence) for member in members
                     if (sequence := self._terminal_sequence(run_id, member, "task_succeeded")) is not None]
        winner = choose_winner(successes)

        with self.db:
            if winner is None:
                if any(states.get(member) not in {NodeState.FAILED, NodeState.CANCELLED} for member in members):
                    return None  # still racing
                self.db.execute("UPDATE speculations SET state='exhausted' WHERE run_id=? AND group_id=?",
                                (run_id, group_id))
                settlement = Settlement(group_id, "exhausted", None, ())
                self._event(run_id, "speculation_exhausted", None, settlement.as_payload())
                return settlement
            cancelled: list[str] = []
            for member in members:
                if member == winner:
                    continue
                if states.get(member) in {NodeState.PENDING, NodeState.WAITING, NodeState.RUNNING}:
                    self.db.execute("UPDATE nodes SET state=? WHERE run_id=? AND id=?",
                                    (NodeState.CANCELLED, run_id, member))
                    self._event(run_id, "task_cancelled", member,
                                {"reason": f"speculation {group_id} committed to {winner}",
                                 "was_running": states.get(member) == NodeState.RUNNING})
                    cancelled.append(member)
            self.db.execute("UPDATE speculations SET state='committed', winner_id=? WHERE run_id=? AND group_id=?",
                            (winner, run_id, group_id))
            settlement = Settlement(group_id, "committed", winner, tuple(cancelled))
            self._event(run_id, "speculation_committed", winner, settlement.as_payload())
            return settlement

    def _terminal_sequence(self, run_id: str, node_id: str, kind: str) -> int | None:
        row = self.db.execute(
            "SELECT MIN(sequence) AS sequence FROM events WHERE run_id=? AND node_id=? AND kind=?",
            (run_id, node_id, kind)).fetchone()
        return row["sequence"] if row and row["sequence"] is not None else None

    def pending_planner_events(self, run_id: str) -> list[Event]:
        """Events whose graph mutation was not committed yet."""
        rows = self.db.execute("""
          SELECT e.* FROM events e WHERE e.run_id=?
          AND e.kind IN ('run_started', 'task_succeeded', 'task_failed')
          AND NOT EXISTS (SELECT 1 FROM patches p WHERE p.run_id=e.run_id AND p.trigger_event=e.sequence)
          ORDER BY e.sequence
        """, (run_id,)).fetchall()
        return [self._event_from_row(row) for row in rows]

    def apply_patch(self, run_id: str, patch: GraphPatch, *, trigger_event: int) -> bool:
        with self.db:
            if self.db.execute("SELECT 1 FROM patches WHERE run_id=? AND trigger_event=?", (run_id, trigger_event)).fetchone():
                return False
            existing = self.snapshot(run_id)
            if existing.finished:
                raise GraphMutationError("cannot mutate a finished graph")
            ids = set(existing.nodes)
            add_ids = [task.id for task in patch.add]
            if len(add_ids) != len(set(add_ids)) or ids.intersection(add_ids):
                raise GraphMutationError("patch adds duplicate task id")
            all_ids = ids.union(add_ids)
            for parent, child in patch.connect:
                if parent not in all_ids or child not in all_ids:
                    raise GraphMutationError(f"edge {parent}->{child} references unknown task")
                if parent == child:
                    raise GraphMutationError("a task cannot depend on itself")
            for nid in (*patch.cancel, *patch.wait, *patch.resume):
                if nid not in all_ids:
                    raise GraphMutationError(f"patch references unknown task {nid}")
            for nid in patch.cancel:
                state = existing.nodes[nid]["state"]
                if state not in (NodeState.PENDING, NodeState.WAITING, NodeState.RUNNING):
                    raise GraphMutationError(f"can only cancel pending/waiting/running task {nid}, got {state}")
            for nid in patch.wait:
                if nid in ids and existing.nodes[nid]["state"] != NodeState.PENDING:
                    raise GraphMutationError(f"can only wait pending task {nid}")
            for nid in patch.resume:
                if nid in ids and existing.nodes[nid]["state"] != NodeState.WAITING:
                    raise GraphMutationError(f"can only resume waiting task {nid}")
            claimed = {r["node_id"] for r in self.db.execute(
                "SELECT node_id FROM speculation_members WHERE run_id=?", (run_id,))}
            open_groups = {r["group_id"] for r in self.db.execute(
                "SELECT group_id FROM speculations WHERE run_id=?", (run_id,))}
            for group in patch.speculate:
                if group.id in open_groups:
                    raise GraphMutationError(f"speculation group {group.id} already exists")
                open_groups.add(group.id)
                for member in group.members:
                    if member not in all_ids:
                        raise GraphMutationError(f"speculation {group.id} references unknown task {member}")
                    if member in claimed:
                        raise GraphMutationError(f"task {member} already belongs to a speculation group")
                    claimed.add(member)

            for task in patch.add:
                self.db.execute(
                    "INSERT INTO nodes(run_id, id, skill, input_json, metadata_json, state, result_json, created_event) "
                    "VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
                    (run_id, task.id, task.skill, json.dumps(task.input), json.dumps(task.metadata),
                     NodeState.PENDING, trigger_event))
            for parent, child in patch.connect:
                self.db.execute("INSERT OR IGNORE INTO edges VALUES (?, ?, ?)", (run_id, parent, child))
            # Detect cycles after adding all edges, while the transaction can still roll back.
            if self._has_cycle(run_id):
                raise GraphMutationError("patch would create a dependency cycle")
            for group in patch.speculate:
                self.db.execute("INSERT INTO speculations(run_id, group_id, commit_on, reason, state, winner_id, "
                                "opened_event) VALUES (?, ?, ?, ?, 'open', NULL, ?)",
                                (run_id, group.id, group.commit_on, group.reason, trigger_event))
                for member in group.members:
                    self.db.execute("INSERT INTO speculation_members(run_id, node_id, group_id) VALUES (?, ?, ?)",
                                    (run_id, member, group.id))
                self._event(run_id, "speculation_opened", None, group.as_payload())
            for nid in patch.cancel:
                self.db.execute("UPDATE nodes SET state=? WHERE run_id=? AND id=?", (NodeState.CANCELLED, run_id, nid))
                self._event(run_id, "task_cancelled", nid,
                            {"reason": patch.reason, "was_running": existing.nodes[nid]["state"] == NodeState.RUNNING})
            for nid in patch.wait:
                self.db.execute("UPDATE nodes SET state=? WHERE run_id=? AND id=?", (NodeState.WAITING, run_id, nid))
            for nid in patch.resume:
                self.db.execute("UPDATE nodes SET state=? WHERE run_id=? AND id=?", (NodeState.PENDING, run_id, nid))
            if patch.finish:
                # A planner may conclude that an answer is final while a
                # speculative sibling is still running. Finish is therefore
                # a durable cancellation boundary, not permission to leave a
                # coroutine recorded as running after the executor returns.
                leftovers = self.db.execute(
                    "SELECT id, state FROM nodes WHERE run_id=? AND state IN (?, ?, ?)",
                    (run_id, NodeState.PENDING, NodeState.WAITING, NodeState.RUNNING),
                ).fetchall()
                for leftover in leftovers:
                    self.db.execute("UPDATE nodes SET state=? WHERE run_id=? AND id=?",
                                    (NodeState.CANCELLED, run_id, leftover["id"]))
                    self._event(run_id, "task_cancelled", leftover["id"],
                                {"reason": "graph finished", "was_running": leftover["state"] == NodeState.RUNNING})
                self.db.execute("UPDATE runs SET finished=1 WHERE id=?", (run_id,))
            summary = {"trigger_event": trigger_event, "reason": patch.reason, "add": add_ids,
                       "connect": list(patch.connect), "cancel": list(patch.cancel), "wait": list(patch.wait),
                       "resume": list(patch.resume), "speculate": [g.as_payload() for g in patch.speculate],
                       "finish": patch.finish}
            self._event(run_id, "graph_patched", None, summary)
            self.db.execute("INSERT INTO patches(run_id, trigger_event, patch_json) VALUES (?, ?, ?)",
                            (run_id, trigger_event, json.dumps({k: v for k, v in summary.items()
                                                                if k != "trigger_event"})))
            return True

    def is_finished(self, run_id: str) -> bool:
        row = self.db.execute("SELECT finished FROM runs WHERE id=?", (run_id,)).fetchone()
        return bool(row and row["finished"])

    def node_state(self, run_id: str, node_id: str) -> str:
        row = self.db.execute("SELECT state FROM nodes WHERE run_id=? AND id=?", (run_id, node_id)).fetchone()
        if not row:
            raise KeyError(f"unknown task {node_id!r} in run {run_id!r}")
        return row["state"]

    def events(self, run_id: str) -> list[Event]:
        return [self._event_from_row(r) for r in self.db.execute("SELECT * FROM events WHERE run_id=? ORDER BY sequence", (run_id,))]

    def record_external_event(self, run_id: str, kind: str, node_id: str, payload: dict[str, Any]) -> Event:
        """Journal a trusted transport event before it mutates a waiting graph."""
        with self.db:
            if not self.db.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone():
                raise KeyError(run_id)
            return self._event(run_id, kind, node_id, payload)

    def _event(self, run_id: str, kind: str, node_id: str | None, payload: dict[str, Any]) -> Event:
        cursor = self.db.execute("INSERT INTO events(run_id, kind, node_id, payload_json) VALUES (?, ?, ?, ?)",
                                 (run_id, kind, node_id, json.dumps(payload)))
        return Event(cursor.lastrowid, kind, node_id, payload)

    @staticmethod
    def _event_from_row(row: sqlite3.Row) -> Event:
        return Event(row["sequence"], row["kind"], row["node_id"], json.loads(row["payload_json"]))

    def _has_cycle(self, run_id: str) -> bool:
        edges: dict[str, list[str]] = {}
        for row in self.db.execute("SELECT parent_id, child_id FROM edges WHERE run_id=?", (run_id,)):
            edges.setdefault(row["parent_id"], []).append(row["child_id"])
        seen, active = set(), set()
        def visit(nid: str) -> bool:
            if nid in active: return True
            if nid in seen: return False
            seen.add(nid); active.add(nid)
            cycle = any(visit(child) for child in edges.get(nid, ()))
            active.remove(nid)
            return cycle
        return any(visit(nid) for nid in edges)
