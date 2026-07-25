"""Local S13 runtime endpoints."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from s13code.core.live_graph import GraphPatch
from s13code.core.memory import MemoryKind, MemoryScope, Principal

router = APIRouter(prefix="/v1/agent", tags=["S13 live agent"])


async def gateway_text_llm(app, prompt: str, system: str):
    """Patchable test seam; production crosses HTTP through GatewayClient."""
    return await app.state.gateway.complete(prompt, system)


class ScopeBody(BaseModel):
    tenant_id: str
    project_id: str | None = None
    user_id: str | None = None
    agent_id: str | None = None

    def scope(self, run_id: str | None = None) -> MemoryScope:
        return MemoryScope(self.tenant_id, self.project_id, self.user_id, self.agent_id, run_id)


class RunBody(ScopeBody):
    prompt: str = Field(min_length=1, max_length=40_000)


class ResumeBody(BaseModel):
    run_id: str = Field(min_length=1, max_length=128)


class FactBody(ScopeBody):
    text: str = Field(min_length=1, max_length=20_000)
    source_uri: str
    source_author: str = "user"
    supersedes_id: str | None = None


class IndexBody(ScopeBody):
    text: str = Field(min_length=1, max_length=500_000)
    source_uri: str
    source_author: str = "indexer"


class SearchBody(ScopeBody):
    query: str = Field(min_length=1, max_length=20_000)
    limit: int = Field(default=5, ge=1, le=50)
    kinds: list[MemoryKind] | None = None


class ApproveBody(BaseModel):
    approved: bool
    approved_by: str = "human"
    approver_tenant_id: str  # required; must match the run's tenant


class ForgetBody(BaseModel):
    tenant_id: str  # required; must match the record's tenant


@router.post("/runs")
async def run(body: RunBody, request: Request):
    runtime = request.app.state.s13_runtime
    try:
        return await runtime.run(prompt=body.prompt, scope=body.scope(),
                                 llm=lambda prompt, system: gateway_text_llm(request.app, prompt, system),
                                 source_uri="api://agent/runs", source_author=body.user_id or "api-user")
    except RuntimeError as error:
        raise HTTPException(503, str(error)) from error


@router.post("/runs/{run_id}/resume")
async def resume(run_id: str, request: Request):
    runtime = request.app.state.s13_runtime
    try:
        return await runtime.run(prompt=None, scope=None,
                                 llm=lambda prompt, system: gateway_text_llm(request.app, prompt, system),
                                 source_uri=None, source_author=None, run_id=run_id, resume=True)
    except KeyError:
        raise HTTPException(404, "run not found") from None
    except RuntimeError as error:
        raise HTTPException(503, str(error)) from error


@router.post("/facts")
async def fact(body: FactBody, request: Request):
    return request.app.state.s13_runtime.remember_fact(text=body.text, scope=body.scope(), source_uri=body.source_uri,
        source_author=body.source_author, principal=Principal("gateway", "gateway"), supersedes_id=body.supersedes_id)


@router.post("/documents")
async def document(body: IndexBody, request: Request):
    return request.app.state.s13_runtime.index_document(text=body.text, source_uri=body.source_uri,
                                                        scope=body.scope(), source_author=body.source_author)


@router.post("/memory/search")
async def memory_search(body: SearchBody, request: Request):
    hits = request.app.state.s13_runtime.memory.recall(body.query, body.scope(),
                                                       kinds=body.kinds, limit=body.limit)
    return {"query": body.query, "hits": [{"id": hit.id, "kind": hit.kind.value,
            "text": hit.text, "sources": [source.uri for source in hit.sources],
            "metadata": hit.metadata} for hit in hits]}


@router.get("/runs/{run_id}")
async def get_run(run_id: str, request: Request):
    runtime = request.app.state.s13_runtime
    try:
        snapshot = runtime.graph.snapshot(run_id)
    except KeyError:
        raise HTTPException(404, "run not found") from None
    return {"run_id": run_id, "finished": snapshot.finished, "nodes": snapshot.nodes, "edges": snapshot.edges,
            "events": [event.__dict__ for event in runtime.graph.events(run_id)]}


@router.post("/runs/{run_id}/approve")
async def approve_scope_gate(run_id: str, body: ApproveBody, request: Request):
    """Resume a graph parked at a wide-scope memory write. Approving commits the write at the
    requested scope; denying falls back to a user-id-scoped write and records the denial."""
    runtime = request.app.state.s13_runtime
    try:
        ctx = runtime.graph.context(run_id)
        snapshot = runtime.graph.snapshot(run_id)
    except KeyError:
        raise HTTPException(404, "run not found") from None
    run_tenant = ctx.get("scope", {}).get("tenant_id")
    if body.approver_tenant_id != run_tenant:
        raise HTTPException(403,
            f"approver tenant '{body.approver_tenant_id}' does not match run tenant '{run_tenant}'")
    if "scope_gate" not in snapshot.nodes:
        raise HTTPException(400, "no scope_gate node in this run")
    if snapshot.nodes["scope_gate"]["state"] != "waiting":
        raise HTTPException(400, f"scope_gate is not waiting (state={snapshot.nodes['scope_gate']['state']})")
    runtime.graph.update_context(run_id, {"scope_approval": {"approved": body.approved, "approved_by": body.approved_by}})
    event = runtime.graph.record_external_event(run_id, "scope_approval_decided", "scope_gate",
                                                {"approved": body.approved, "approved_by": body.approved_by})
    runtime.graph.apply_patch(run_id,
        GraphPatch(resume=("scope_gate",),
                   reason=f"approval decision: {'approved' if body.approved else 'denied'} by {body.approved_by}"),
        trigger_event=event.sequence)
    try:
        return await runtime.run(prompt=None, scope=None,
                                 llm=lambda prompt, system: gateway_text_llm(request.app, prompt, system),
                                 source_uri=None, source_author=None, run_id=run_id, resume=True)
    except RuntimeError as error:
        raise HTTPException(503, str(error)) from error


@router.post("/facts/{record_id}/forget")
async def forget_fact(record_id: str, body: ForgetBody, request: Request):
    """Soft-expire a memory record. Caller must declare their tenant_id; it must
    match the record's tenant or the request is rejected with 403."""
    runtime = request.app.state.s13_runtime
    record = runtime.memory.get(record_id)
    if record is None:
        raise HTTPException(404, "record not found")
    if record.scope.tenant_id != body.tenant_id:
        raise HTTPException(403,
            f"caller tenant '{body.tenant_id}' does not match record tenant '{record.scope.tenant_id}'")
    try:
        expired = runtime.memory.expire(record_id)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return {"id": expired.id, "status": expired.status, "valid_to": expired.valid_to,
            "text": expired.text, "kind": expired.kind.value}
