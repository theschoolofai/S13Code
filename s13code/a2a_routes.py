"""GLC's inbound A2A surface: Agent Card discovery plus JSON-RPC task methods."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from s13code.core.a2a_adapter.push_receiver import PushAuthError

router = APIRouter(tags=["A2A"])


@router.get("/.well-known/agent-card.json")
async def agent_card(request: Request):
    return await request.app.state.s13_a2a.agent_card()


@router.post("/a2a")
async def a2a_rpc(request: Request):
    return await request.app.state.s13_a2a.rpc(request)


@router.post("/v1/a2a/push")
async def a2a_push(request: Request):
    """Receive a signed task update for a node this service parked.

    Delivery is at-least-once, so this endpoint is idempotent by contract: the
    idempotency key is claimed before the graph is touched, and the local run
    continues out-of-band so the webhook returns immediately.
    """
    receiver = request.app.state.s13_a2a_push_receiver
    if receiver is None:
        return JSONResponse({"status": "push receiver is not configured"}, status_code=503)
    try:
        result = await receiver.handle(dict(request.headers), await request.body())
    except PushAuthError as error:
        return JSONResponse({"status": "unauthorized", "detail": str(error)}, status_code=401,
                            headers={"WWW-Authenticate": "Bearer"})
    return JSONResponse(result, status_code=404 if result["status"] == "unknown_task" else 200)
