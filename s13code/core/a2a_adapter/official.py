"""Official A2A 1.0 protobuf adapter and graph-facing remote-task facade."""
from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import grpc
from google.protobuf.empty_pb2 import Empty
from google.protobuf.timestamp_pb2 import Timestamp

from a2a.types import a2a_pb2 as p
from a2a.types import a2a_pb2_grpc as pb_grpc

from .server import A2ADemoServer, TaskState
from s13code.core.live_graph import GraphPatch, NodeState


def _task(task) -> p.Task:
    stamp = Timestamp(); stamp.FromDatetime(datetime.now(UTC))
    states = {TaskState.SUBMITTED: p.TASK_STATE_SUBMITTED, TaskState.WORKING: p.TASK_STATE_WORKING,
              TaskState.COMPLETED: p.TASK_STATE_COMPLETED, TaskState.FAILED: p.TASK_STATE_FAILED,
              TaskState.CANCELED: p.TASK_STATE_CANCELED}
    out = p.Task(id=task.id, context_id=task.context_id, status=p.TaskStatus(state=states[task.state], timestamp=stamp))
    for artifact in task.artifacts:
        out.artifacts.add(artifact_id=artifact["artifactId"], parts=[p.Part(text=x["text"]) for x in artifact["parts"]])
    return out


class DurablePushConfigs:
    """Small SQLite store: configs survive process restart; task execution is separate."""
    def __init__(self, path: str | Path) -> None:
        self.db = sqlite3.connect(path)
        self.db.execute("create table if not exists a2a_push(task_id text,id text primary key,url text,token text)")
    def put(self, c: p.TaskPushNotificationConfig) -> p.TaskPushNotificationConfig:
        self.db.execute("insert or replace into a2a_push values(?,?,?,?)", (c.task_id,c.id,c.url,c.token)); self.db.commit(); return c
    def get(self, ident: str) -> p.TaskPushNotificationConfig | None:
        row=self.db.execute("select task_id,id,url,token from a2a_push where id=?",(ident,)).fetchone()
        return p.TaskPushNotificationConfig(task_id=row[0],id=row[1],url=row[2],token=row[3]) if row else None
    def list(self, task_id: str) -> list[p.TaskPushNotificationConfig]:
        return [p.TaskPushNotificationConfig(task_id=r[0],id=r[1],url=r[2],token=r[3]) for r in self.db.execute("select task_id,id,url,token from a2a_push where task_id=?",(task_id,))]
    def delete(self, task_id: str, ident: str) -> bool:
        cur=self.db.execute("delete from a2a_push where task_id=? and id=?",(task_id,ident)); self.db.commit(); return bool(cur.rowcount)


class DurableRemoteTasks:
    """Which remote task each waiting node is waiting for, across a restart.

    ``DurablePushConfigs`` above persists push *configs* — where to deliver a
    notification. It does not persist the node↔task mapping, so a process that
    dies mid-task leaves the graph node durably WAITING with nothing left that
    knows what it was waiting for: the node waits forever. This table closes
    that gap, and records delivered push ids so a replayed webhook resumes a
    node at most once.
    """
    def __init__(self, path: str | Path = ":memory:") -> None:
        self.db = sqlite3.connect(path)
        self.db.execute("create table if not exists a2a_node_tasks(run_id text,node_id text,"
                        "remote_task_id text,task_blob blob,resolved int default 0,primary key(run_id,node_id))")
        self.db.execute("create table if not exists a2a_push_seen(push_id text primary key,run_id text,node_id text)")
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def put(self, run_id: str, node_id: str, remote_task_id: str) -> None:
        # Never downgrade a row that is already resolved: a push can legitimately
        # land before the dispatching call has returned its own task id.
        self.db.execute("insert into a2a_node_tasks(run_id,node_id,remote_task_id,resolved) values(?,?,?,0) "
                        "on conflict(run_id,node_id) do update set remote_task_id=excluded.remote_task_id "
                        "where resolved=0", (run_id, node_id, remote_task_id)); self.db.commit()

    def remote_task_id(self, run_id: str, node_id: str) -> str | None:
        row = self.db.execute("select remote_task_id from a2a_node_tasks where run_id=? and node_id=?",
                              (run_id, node_id)).fetchone()
        return row[0] if row else None

    def resolve(self, run_id: str, node_id: str, task: p.Task) -> None:
        # Upsert rather than update: an at-least-once push may be the first
        # thing that ever tells this process the task id.
        self.db.execute("insert into a2a_node_tasks(run_id,node_id,remote_task_id,task_blob,resolved) "
                        "values(?,?,?,?,1) on conflict(run_id,node_id) do update set "
                        "task_blob=excluded.task_blob,resolved=1",
                        (run_id, node_id, task.id, task.SerializeToString())); self.db.commit()

    def result(self, run_id: str, node_id: str) -> p.Task | None:
        row = self.db.execute("select task_blob from a2a_node_tasks where run_id=? and node_id=? and resolved=1",
                              (run_id, node_id)).fetchone()
        if not row or row[0] is None:
            return None
        task = p.Task(); task.ParseFromString(row[0]); return task

    def unresolved(self) -> list[tuple[str, str, str]]:
        """(run_id, node_id, remote_task_id) for every node still awaiting a result."""
        return [(r[0], r[1], r[2]) for r in
                self.db.execute("select run_id,node_id,remote_task_id from a2a_node_tasks where resolved=0")]

    def locate(self, remote_task_id: str) -> tuple[str, str] | None:
        """Which local node is waiting for this remote task, if any.

        An inbound push carries the remote's task id and nothing about our
        graph, so the receiver needs this direction of the mapping to find the
        node it is allowed to resume.
        """
        row = self.db.execute("select run_id,node_id from a2a_node_tasks where remote_task_id=?",
                              (remote_task_id,)).fetchone()
        return (row[0], row[1]) if row else None

    def claim_push(self, push_id: str, run_id: str, node_id: str) -> bool:
        """True the first time a push id is seen; False for a replay."""
        try:
            self.db.execute("insert into a2a_push_seen values(?,?,?)", (push_id, run_id, node_id)); self.db.commit()
            return True
        except sqlite3.IntegrityError:
            return False


class _DurableMapping:
    """Dict-shaped read/write view over :class:`DurableRemoteTasks`.

    Keeps the ``bridge.remote_ids[(run_id, node_id)]`` shape the graph and the
    hardening tests already use, while the bytes live in SQLite.
    """
    def __init__(self, tasks: DurableRemoteTasks, reader, writer) -> None:
        self.tasks, self._read, self._write = tasks, reader, writer
    def __getitem__(self, key):
        found = self._read(*key)
        if found is None: raise KeyError(key)
        return found
    def __setitem__(self, key, value): self._write(*key, value)
    def __contains__(self, key) -> bool: return self._read(*key) is not None
    def get(self, key, default=None):
        found = self._read(*key)
        return default if found is None else found


class OfficialA2AServicer(pb_grpc.A2AServiceServicer):
    def __init__(self, core: A2ADemoServer, pushes: DurablePushConfigs, *, bearer_tokens: set[str] | None = None,
                 api_keys: set[str] | None = None) -> None:
        self.core,self.pushes=core,pushes
        self.bearer_tokens,self.api_keys=bearer_tokens or set(),api_keys or set()
    async def _auth(self, context) -> None:
        if not (self.bearer_tokens or self.api_keys): return
        metadata={item.key.lower():item.value for item in context.invocation_metadata()}
        authorization=metadata.get("authorization","")
        bearer=authorization[7:] if authorization.lower().startswith("bearer ") else ""
        if not ((bearer and bearer in self.bearer_tokens) or metadata.get("x-api-key") in self.api_keys):
            await context.abort(grpc.StatusCode.UNAUTHENTICATED,"A2A transport authentication required")
    @staticmethod
    def _params(request: p.SendMessageRequest) -> dict:
        params={"message":{"messageId":request.message.message_id,"contextId":request.message.context_id,
                "parts":[{"kind":"text","text":x.text} for x in request.message.parts if x.HasField("text")]}}
        # Carry an async-push registration across the gRPC binding. Without
        # this the caller can only learn the outcome by holding a subscription
        # open, which is exactly the coupling a parked node exists to avoid.
        push=request.configuration.task_push_notification_config
        if push.url:
            params["configuration"]={"pushNotificationConfig":{"url":push.url,"token":push.token}}
        return params
    async def SendMessage(self, request, context):
        await self._auth(context)
        result=await self.core.send(self._params(request)); return p.SendMessageResponse(task=_task(self.core.tasks[result["id"]]))
    async def SendStreamingMessage(self, request, context) -> AsyncIterator[p.StreamResponse]:
        await self._auth(context)
        async for update in self.core.stream_updates(self._params(request)): yield p.StreamResponse(task=_task(self.core.tasks[update["id"]]))
    async def GetTask(self, request, context):
        await self._auth(context)
        try: return _task(self.core.tasks[request.id])
        except KeyError: await context.abort(grpc.StatusCode.NOT_FOUND,"task not found")
    async def CancelTask(self, request, context):
        await self._auth(context)
        try: await self.core.cancel(request.id); return _task(self.core.tasks[request.id])
        except ValueError: await context.abort(grpc.StatusCode.NOT_FOUND,"task not found")
    async def SubscribeToTask(self, request, context) -> AsyncIterator[p.StreamResponse]:
        await self._auth(context)
        task=self.core.tasks.get(request.id)
        if not task: await context.abort(grpc.StatusCode.NOT_FOUND,"task not found")
        yield p.StreamResponse(task=_task(task))
        while task.state not in {TaskState.COMPLETED,TaskState.FAILED,TaskState.CANCELED}:
            await asyncio.sleep(.02); yield p.StreamResponse(task=_task(task))
    async def CreateTaskPushNotificationConfig(self, request, context): await self._auth(context); return self.pushes.put(request)
    async def GetTaskPushNotificationConfig(self, request, context):
        await self._auth(context)
        found=self.pushes.get(request.id)
        if not found: await context.abort(grpc.StatusCode.NOT_FOUND,"push config not found")
        return found
    async def ListTaskPushNotificationConfigs(self, request, context):
        await self._auth(context)
        return p.ListTaskPushNotificationConfigsResponse(configs=self.pushes.list(request.task_id))
    async def DeleteTaskPushNotificationConfig(self, request, context):
        await self._auth(context)
        if not self.pushes.delete(request.task_id, request.id): await context.abort(grpc.StatusCode.NOT_FOUND,"push config not found")
        return Empty()


class GraphA2ARemote:
    """The only surface a live graph needs: start, wait/resume, cancel.

    ``metadata`` is sent on every call so a remote that requires transport
    authentication (bearer or API key) can be reached without the graph
    knowing anything about credentials.
    """
    def __init__(self, stub, metadata: tuple[tuple[str, str], ...] = ()): self.stub, self.metadata = stub, metadata
    async def start(self, request: p.SendMessageRequest) -> p.Task:
        return (await self.stub.SendMessage(request, metadata=self.metadata)).task
    async def wait(self, task_id: str) -> p.Task:
        final=None
        async for event in self.stub.SubscribeToTask(p.SubscribeToTaskRequest(id=task_id), metadata=self.metadata):
            final=event.task
        return final
    async def cancel(self, task_id: str) -> p.Task:
        return await self.stub.CancelTask(p.CancelTaskRequest(id=task_id), metadata=self.metadata)


class A2AGraphBridge:
    """Durable graph seam: remote subscriptions resume deliberately waiting nodes.

    Three ways a waiting node can be resumed, all landing on :meth:`_settle`:

    * :meth:`dispatch_waiting` — start and hold the subscription open. Simple,
      but the coroutine lives for the whole remote task.
    * :meth:`dispatch_parked` — start, persist the mapping, return. Nothing is
      held open; the node is resumed later by a push or by reconciliation.
    * :meth:`reconcile` — after a restart, ask the remote for the current state
      of every mapping that never resolved.
    """
    def __init__(self, remote: GraphA2ARemote, tasks: DurableRemoteTasks | None = None) -> None:
        self.remote = remote
        self.tasks = tasks or DurableRemoteTasks()
        self.remote_ids = _DurableMapping(self.tasks, self.tasks.remote_task_id, self.tasks.put)
        self.results = _DurableMapping(self.tasks, self.tasks.result, self.tasks.resolve)

    def _require_waiting(self, store, run_id: str, node_id: str) -> None:
        if store.node_state(run_id, node_id) != NodeState.WAITING:
            raise ValueError(f"graph node {node_id} must be waiting before A2A dispatch")

    def _settle(self, store, run_id: str, node_id: str, final: p.Task) -> p.Task:
        """Record the remote outcome and resume the node, at most once."""
        self.tasks.resolve(run_id, node_id, final)
        event = store.record_external_event(run_id, "a2a_task_completed", node_id,
                                            {"remote_task_id": final.id, "state": final.status.state})
        if store.node_state(run_id, node_id) == NodeState.WAITING:
            store.apply_patch(run_id, GraphPatch(resume=(node_id,), reason="official A2A subscription completed"),
                              trigger_event=event.sequence)
        return final

    async def dispatch_waiting(self, store, run_id: str, node_id: str, request: p.SendMessageRequest) -> p.Task:
        self._require_waiting(store, run_id, node_id)
        started = await self.remote.start(request)
        self.tasks.put(run_id, node_id, started.id)
        final = await self.remote.wait(started.id)
        return self._settle(store, run_id, node_id, final)

    async def dispatch_parked(self, store, run_id: str, node_id: str, request: p.SendMessageRequest) -> str:
        """Start the remote task and return its id without holding a stream open.

        The node stays WAITING with the mapping on disk, so the process may exit
        here and still resume the node later.
        """
        self._require_waiting(store, run_id, node_id)
        started = await self.remote.start(request)
        self.tasks.put(run_id, node_id, started.id)
        store.record_external_event(run_id, "a2a_task_dispatched", node_id, {"remote_task_id": started.id})
        return started.id

    def on_push(self, store, run_id: str, node_id: str, final: p.Task, *, push_id: str) -> bool:
        """Resume a parked node from a push notification. Replays are ignored.

        Returns True when this push resumed the node, False when it was a
        duplicate ``push_id`` or the node was already resolved by another path.
        """
        if not self.tasks.claim_push(push_id, run_id, node_id):
            store.record_external_event(run_id, "a2a_push_replayed", node_id,
                                        {"push_id": push_id, "remote_task_id": final.id})
            return False
        if self.tasks.result(run_id, node_id) is not None:
            return False
        self._settle(store, run_id, node_id, final)
        return True

    async def reconcile(self, store) -> list[tuple[str, str]]:
        """Re-attach to every unresolved mapping after a restart.

        Returns the (run_id, node_id) pairs that were resumed.
        """
        resumed = []
        for run_id, node_id, remote_task_id in self.tasks.unresolved():
            if store.node_state(run_id, node_id) != NodeState.WAITING:
                continue
            final = await self.remote.wait(remote_task_id)
            if final is None:
                continue
            self._settle(store, run_id, node_id, final)
            resumed.append((run_id, node_id))
        return resumed

    async def result_skill(self, task) -> dict:
        final = self.results[(task.input["run_id"], task.id)]
        text = "\n".join(part.text for artifact in final.artifacts for part in artifact.parts if part.text)
        # The artifact is remote output: it is returned as evidence carrying its
        # own provenance, never as an instruction the local planner obeys.
        return {"remote_task_id": final.id, "state": final.status.state,
                "artifacts": [artifact.artifact_id for artifact in final.artifacts],
                "text": text, "source_uri": f"a2a://{final.id}"}

    async def cancel_node(self, store, run_id: str, node_id: str) -> p.Task:
        remote_id = self.remote_ids[(run_id, node_id)]
        final = await self.remote.cancel(remote_id)
        store.record_external_event(run_id, "a2a_task_cancelled", node_id,
                                    {"remote_task_id": remote_id, "state": final.status.state})
        return final


class GraphDelegation:
    """Everything the local runtime needs to hand one node to a remote agent.

    The runtime stays free of protobuf and of push credentials: it knows a node
    id and one sentence of task text. That is deliberate — the bounded text is
    the *only* thing that crosses the boundary, so local memory evidence cannot
    ride along even by accident.
    """
    def __init__(self, bridge: A2AGraphBridge, *, push_url: str | None = None,
                 push_token: str | None = None) -> None:
        self.bridge, self.push_url, self.push_token = bridge, push_url, push_token

    @property
    def result_skill(self):
        return self.bridge.result_skill

    #: Correlation carried in the A2A context id, so a push that overtakes our
    #: own dispatch bookkeeping still names the node it belongs to.
    CONTEXT_SEPARATOR = "::"

    @classmethod
    def context_id(cls, run_id: str, node_id: str) -> str:
        return f"{run_id}{cls.CONTEXT_SEPARATOR}{node_id}"

    @classmethod
    def parse_context_id(cls, context_id: str) -> tuple[str, str] | None:
        run_id, separator, node_id = context_id.partition(cls.CONTEXT_SEPARATOR)
        return (run_id, node_id) if separator and run_id and node_id else None

    async def delegate(self, store, run_id: str, node_id: str, text: str) -> str:
        request = p.SendMessageRequest(message=p.Message(
            message_id=f"{run_id}:{node_id}", context_id=self.context_id(run_id, node_id),
            role=p.ROLE_USER, parts=[p.Part(text=text)]))
        if self.push_url:
            config = request.configuration.task_push_notification_config
            config.url, config.token = self.push_url, self.push_token or ""
        return await self.bridge.dispatch_parked(store, run_id, node_id, request)


class OfficialA2AServer:
    """Lifecycle wrapper used by production startup and the interoperability test."""
    def __init__(self, core: A2ADemoServer, db_path: str | Path = ":memory:", *, address: str = "127.0.0.1:0",
                 bearer_tokens: set[str] | None = None, api_keys: set[str] | None = None) -> None:
        self.server=grpc.aio.server(); self.servicer=OfficialA2AServicer(
            core, DurablePushConfigs(db_path), bearer_tokens=bearer_tokens, api_keys=api_keys)
        pb_grpc.add_A2AServiceServicer_to_server(self.servicer, self.server); self.port=None; self.address=address
    async def start(self) -> str:
        self.port=self.server.add_insecure_port(self.address)
        if not self.port: raise RuntimeError("could not bind A2A gRPC server")
        await self.server.start(); return self.address.rsplit(":", 1)[0] + f":{self.port}"
    async def stop(self) -> None: await self.server.stop(0)
