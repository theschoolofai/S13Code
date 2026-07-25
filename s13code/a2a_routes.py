"""GLC's inbound A2A surface: Agent Card discovery plus JSON-RPC task methods."""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

router = APIRouter(tags=["A2A"])


@router.get("/.well-known/agent-card.json")
async def agent_card(request: Request):
    return await request.app.state.s13_a2a.agent_card()


@router.post("/a2a")
async def a2a_rpc(request: Request):
    return await request.app.state.s13_a2a.rpc(request)


@router.post("/a2a/push")
async def a2a_push(request: Request):
    receiver = request.app.state.s13_a2a_push_receiver
    body = await request.json()
    remote_task_id = request.headers.get("A2A-Task-ID", "")
    idempotency_key = request.headers.get("Idempotency-Key", "")
    if not remote_task_id or not idempotency_key:
        raise HTTPException(400, "A2A push requires A2A-Task-ID and Idempotency-Key headers")
    raw = json.dumps({key: value for key, value in body.items() if key != "url"}, separators=(",", ":")).encode()
    outcome = await receiver.handle(
        body,
        remote_task_id=remote_task_id,
        idempotency_key=idempotency_key,
        authorization=request.headers.get("authorization"),
        signature=request.headers.get("A2A-Signature"),
        raw_payload=raw,
    )
    if not outcome.accepted:
        raise HTTPException(401 if "authentication" in outcome.reason else 400, outcome.reason)
    return JSONResponse({"ok": True, "duplicate": outcome.duplicate, "ignored": outcome.ignored,
                         "resumed": outcome.resumed, "reason": outcome.reason})
