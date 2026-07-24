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
    """Receiver side of the async-push demo: authenticate, verify, suppress
    duplicates, and resolve the coordinator's waiting dispatch — only on the
    task's *terminal* state, since a webhook fires once for "working" too."""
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
        future = request.app.state.s13_runtime.a2a_push_waiters.get(dispatch_id)
        if future and not future.done():
            future.set_result(task_wire)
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
