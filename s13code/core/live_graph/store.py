"""SQLite event journal and materialised graph state for S13Core live graphs."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .core import Event, GraphPatch, GraphSnapshot, NodeState, TaskSpec
from .retry import retry_node_id


class GraphMutationError(ValueError):
    pass


class GraphStore:
    """Durable graph storage. A patch and its journal entry commit together."""

    def __init__(self, path: str | Path, *, max_attempts: int = 3):
        # A hard ceiling on attempts belongs in the mechanism, not only in the
        # planner: an LLM planner that proposes a retry every time it sees a
        # failure must not be able to spend an unbounded budget.
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least one")
        self.max_attempts = max_attempts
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
        """)
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(runs)")}
        if "context_json" not in columns:
            self.db.execute("ALTER TABLE runs ADD COLUMN context_json TEXT NOT NULL DEFAULT '{}'")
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
        nodes = {r["id"]: {"id": r["id"], "skill": r["skill"], "input": json.loads(r["input_json"]),
                            "metadata": json.loads(r["metadata_json"]), "state": r["state"],
                            "result": json.loads(r["result_json"]) if r["result_json"] else None}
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
        state = NodeState.SUCCEEDED if success else NodeState.FAILED
        with self.db:
            row = self.db.execute("UPDATE nodes SET state=?, result_json=? WHERE run_id=? AND id=? AND state=?",
                                  (state, json.dumps(payload), run_id, node_id, NodeState.RUNNING))
            if row.rowcount != 1:
                raise GraphMutationError(f"cannot record outcome for {node_id}: it is not running")
            return self._event(run_id, "task_succeeded" if success else "task_failed", node_id, payload)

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
            retry_plan = self._plan_retries(existing, patch)
            retry_ids = [spec.id for spec, _, _ in retry_plan]
            if set(retry_ids) & (ids | set(add_ids)) or len(retry_ids) != len(set(retry_ids)):
                raise GraphMutationError("retry would reuse an existing task id")
            all_ids = ids.union(add_ids, retry_ids)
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

            for task in patch.add:
                self.db.execute("INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, NULL)",
                                (run_id, task.id, task.skill, json.dumps(task.input), json.dumps(task.metadata), NodeState.PENDING))
            for spec, request, attempt in retry_plan:
                self._insert_retry(run_id, spec, request, attempt)
            for parent, child in patch.connect:
                self.db.execute("INSERT OR IGNORE INTO edges VALUES (?, ?, ?)", (run_id, parent, child))
            # Detect cycles after adding all edges, while the transaction can still roll back.
            if self._has_cycle(run_id):
                raise GraphMutationError("patch would create a dependency cycle")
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
            summary = {"trigger_event": trigger_event, "reason": patch.reason,
                       "add": add_ids, "connect": list(patch.connect), "cancel": list(patch.cancel),
                       "wait": list(patch.wait), "resume": list(patch.resume),
                       "retry": retry_ids, "finish": patch.finish}
            self._event(run_id, "graph_patched", None, summary)
            self.db.execute("INSERT INTO patches(run_id, trigger_event, patch_json) VALUES (?, ?, ?)",
                            (run_id, trigger_event, json.dumps({key: value for key, value in summary.items()
                                                                if key != "trigger_event"})))
            return True

    # -- retry mechanism ---------------------------------------------------
    #
    # A retry is a *new node*, never an edited one. The failed attempt keeps
    # its FAILED state and its recorded error, and the journal keeps the whole
    # lineage. The new node inherits the failed node's edges so it occupies
    # exactly the same position in the dependency order: it cannot run before
    # the inputs the original needed, and whatever waited on the original now
    # waits on the attempt that might actually succeed.

    def _attempt_number(self, nodes: dict[str, dict[str, Any]], node_id: str) -> int:
        return int(nodes[node_id]["metadata"].get("retry_attempt", 1))

    def _root_of(self, nodes: dict[str, dict[str, Any]], node_id: str) -> str:
        return str(nodes[node_id]["metadata"].get("retry_root") or node_id)

    def _plan_retries(self, existing: GraphSnapshot, patch: GraphPatch
                      ) -> list[tuple[TaskSpec, Any, int]]:
        """Validate every retry request and build the node it would create."""
        planned: list[tuple[TaskSpec, Any, int]] = []
        seen: set[str] = set()
        # Which nodes already have a successor attempt. A failed node may be
        # retried at most once; without that, a replayed or duplicated planner
        # decision fans one failure out into several concurrent attempts of
        # the same work, which is the exact bug the journal is meant to prevent.
        already_retried = {str(node["metadata"]["retry_of"]) for node in existing.nodes.values()
                           if node["metadata"].get("retry_of")}
        for request in patch.retry:
            node = existing.nodes.get(request.node_id)
            if node is None:
                raise GraphMutationError(f"patch retries unknown task {request.node_id}")
            if node["state"] != NodeState.FAILED:
                raise GraphMutationError(
                    f"can only retry a failed task {request.node_id}, got {node['state']}")
            if request.node_id in already_retried or request.node_id in seen:
                raise GraphMutationError(f"task {request.node_id} has already been retried")
            root = self._root_of(existing.nodes, request.node_id)
            attempt = self._attempt_number(existing.nodes, request.node_id) + 1
            if attempt > self.max_attempts:
                raise GraphMutationError(
                    f"task {root} exhausted its {self.max_attempts} attempts")
            seen.add(request.node_id)
            metadata = {**node["metadata"], "retry_of": request.node_id, "retry_root": root,
                        "retry_attempt": attempt, "retry_reason": request.reason,
                        "retry_delay_seconds": max(0.0, float(request.delay_seconds))}
            planned.append((TaskSpec(retry_node_id(root, attempt), node["skill"],
                                     dict(node["input"]), metadata), request, attempt))
        return planned

    def _insert_retry(self, run_id: str, spec: TaskSpec, request: Any, attempt: int) -> None:
        self.db.execute("INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, NULL)",
                        (run_id, spec.id, spec.skill, json.dumps(spec.input),
                         json.dumps(spec.metadata), NodeState.PENDING))
        # Inherit both directions: parents so the attempt still cannot start
        # before its inputs, children so nothing downstream is left waiting on
        # a node that will never succeed.
        parents = [row["parent_id"] for row in self.db.execute(
            "SELECT parent_id FROM edges WHERE run_id=? AND child_id=? ORDER BY parent_id",
            (run_id, request.node_id))]
        children = [row["child_id"] for row in self.db.execute(
            "SELECT child_id FROM edges WHERE run_id=? AND parent_id=? ORDER BY child_id",
            (run_id, request.node_id))]
        for parent in parents:
            self.db.execute("INSERT OR IGNORE INTO edges VALUES (?, ?, ?)", (run_id, parent, spec.id))
        for child in children:
            self.db.execute("INSERT OR IGNORE INTO edges VALUES (?, ?, ?)", (run_id, spec.id, child))
            # The failed attempt must stop gating its children, or the child
            # stays unreachable forever: `ready()` requires every parent to
            # have succeeded, and a FAILED parent never will.
            self.db.execute("DELETE FROM edges WHERE run_id=? AND parent_id=? AND child_id=?",
                            (run_id, request.node_id, child))
        self._event(run_id, "task_retry_scheduled", spec.id, {
            "retry_of": request.node_id, "retry_root": spec.metadata["retry_root"], "attempt": attempt,
            "max_attempts": self.max_attempts, "delay_seconds": spec.metadata["retry_delay_seconds"],
            "reason": request.reason, "inherited_parents": parents, "adopted_children": children,
        })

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
