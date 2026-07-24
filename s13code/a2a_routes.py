"""GLC's inbound A2A surface: Agent Card discovery plus JSON-RPC task methods."""
from __future__ import annotations

import hashlib
import hmac
import os
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

router = APIRouter(tags=["A2A"])

TESTRESULT_DIR = Path(__file__).resolve().parents[1] / "data" / "testresult"


class TestResultLog(BaseModel):
    prompt: str
    status: str
    trace: str
    answer: str = ""


@router.get("/.well-known/agent-card.json")
async def agent_card(request: Request):
    return await request.app.state.s13_a2a.agent_card()


@router.post("/a2a")
async def a2a_rpc(request: Request):
    return await request.app.state.s13_a2a.rpc(request)


@router.post("/v1/a2a-demo/push/{dispatch_id}")
async def a2a_demo_push(dispatch_id: str, request: Request):
    """Receiver side of the async-push demo: authenticate, durably record
    the delivery *before* acting on it, suppress duplicates, and resume
    the coordinator's waiting graph node directly and durably — only on
    the task's *terminal* state, since a webhook fires once for "working"
    too. The resume happens here, in the route handler, not only inside
    the coordinator's own dispatch coroutine — so it survives that
    coroutine (or the whole process) dying before the push arrives."""
    body = await request.body()
    secret = os.getenv("S13_A2A_PUSH_SIGNING_SECRET")
    if secret:
        expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, request.headers.get("a2a-signature", "")):
            raise HTTPException(401, "invalid A2A push signature")
    payload = (await request.json())
    task_wire = payload.get("params", {})
    state = task_wire.get("status", {}).get("state")
    if state in {"completed", "failed", "canceled"}:
        runtime = request.app.state.s13_runtime
        # Bind the delivery to the task this dispatch actually sent, before
        # it ever touches durable state. dispatch_id plus a valid signature
        # is not proof this payload describes *our* remote task — a
        # correctly signed push for a different task must not be accepted
        # here. remote_task_id is unset only in the narrow crash-recovery
        # window between register() and record_remote_task_id(); there is
        # nothing yet to bind against then, so the first delivery is
        # trusted (existing restart recovery relies on this).
        dispatch = runtime.a2a_push_receiver.dispatch_for(dispatch_id)
        expected_task_id = dispatch["remote_task_id"] if dispatch else None
        if expected_task_id and task_wire.get("id") != expected_task_id:
            raise HTTPException(409, "push task id does not match this dispatch's remote task")
        # record_delivery is the idempotency boundary: True only the first
        # time this dispatch_id's terminal delivery is recorded. A
        # duplicate webhook (retried by the sender, replayed, or arriving
        # twice for any transport reason) is suppressed here, durably —
        # not by an in-memory Future's incidental .done() state, which a
        # process restart resets to blank.
        if runtime.a2a_push_receiver.record_delivery(dispatch_id, task_wire, state):
            await runtime.resume_a2a_dispatch(dispatch_id, task_wire)
    return {"ok": True}


@router.post("/v1/a2a-demo/testresult-log")
async def testresult_log(body: TestResultLog):
    """Append (never overwrite) one record per UI run, for a running record
    of every prompt run through the demo page — not just the last one."""
    TESTRESULT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).isoformat()
    block = (f"\n{'=' * 70}\ntimestamp: {stamp}\nprompt: {body.prompt}\nstatus: {body.status}\n\n"
             f"--- trace panel ---\n{body.trace}\n\n--- answer panel ---\n{body.answer}\n")
    with open(TESTRESULT_DIR / "trace.txt", "a", encoding="utf-8") as f:
        f.write(block)
    return {"ok": True}
