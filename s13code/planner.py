"""Strict GraphPatch proposal boundary for S13's non-browser agent catalogue."""
from __future__ import annotations

import json
import os
import re
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from s13code.core.live_graph import Event, GraphPatch, GraphSnapshot, TaskSpec

TextLLM = Callable[..., Awaitable[dict[str, Any]]]
_ID = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
# Chat models habitually wrap JSON in a markdown block even when told not to.
_FENCE = re.compile(r"\A\s*```[A-Za-z0-9_-]*\s*\n?(?P<body>.*?)\n?\s*```\s*\Z", re.DOTALL)

# These are roles, not raw tools. The runtime maps each to a safe local skill.
NON_BROWSER_ROLES = frozenset({"researcher", "retriever", "distiller", "summariser", "formatter", "coder_validator"})
# Roles whose worker reads input["query"]; a node without one would raise
# inside the executor, so the boundary rejects the patch instead.
QUERY_ROLES = frozenset({"researcher", "retriever"})
# `S13Runtime.run` reads the final answer from a node with this id, and only the
# formatter role writes an "answer" key. A proposed graph that never reaches it
# finishes with evidence and nothing to return.
ANSWER_NODE_ID = "answer"
# Ask the gateway to constrain decoding. The schema is deliberately not sent:
# task ``input`` is free-form by contract, and the strict parser below stays
# the authority on shape either way.
JSON_RESPONSE_FORMAT: dict[str, Any] = {"type": "json_object"}


def _patch_budget() -> int:
    """Token room for one patch.

    The prose default is sized for a short answer. A patch over a graph that
    already has nodes does not fit in it, and a reasoning model spends part of
    the same budget thinking, so the reply arrives cut mid-object.
    """
    return int(os.getenv("S13_PLANNER_MAX_TOKENS", "2000"))


def _excerpt(result: dict[str, Any] | None, limit: int = 240) -> str:
    """A short, flat view of what a node found, for sufficiency judgements."""
    if not result:
        return ""
    text = result.get("text") or result.get("answer") or ""
    if not text and (hits := result.get("hits")):
        text = "; ".join(str(hit.get("title") or hit.get("text", ""))[:80] for hit in hits[:3])
    return str(text)[:limit]


def _check_against(patch: GraphPatch, graph: GraphSnapshot) -> None:
    """Mirror the store's mutation rules before the executor applies the patch.

    ``GraphStore.apply_patch`` raises inside the executor, past the point where
    this planner could fall back, so an illegal patch would end the run instead
    of degrading to the deterministic frontier.
    """
    existing = set(graph.nodes)
    added = [task.id for task in patch.add]
    if len(added) != len(set(added)) or existing.intersection(added):
        raise ValueError("patch adds a duplicate task id")
    known = existing.union(added)
    for parent, child in patch.connect:
        if parent not in known or child not in known:
            raise ValueError(f"edge {parent}->{child} references an unknown task")
        if parent == child:
            raise ValueError("a task cannot depend on itself")
    for node_id in (*patch.cancel, *patch.wait, *patch.resume):
        if node_id not in known:
            raise ValueError(f"patch references an unknown task {node_id}")
    allowed = {"cancel": {"pending", "waiting", "running"}, "wait": {"pending"}, "resume": {"waiting"}}
    for field, states in allowed.items():
        for node_id in getattr(patch, field):
            if node_id in existing and str(graph.nodes[node_id]["state"]) not in states:
                raise ValueError(f"cannot {field} task {node_id} in state {graph.nodes[node_id]['state']}")


class FallbackPlanner(Protocol):
    async def plan(self, graph: GraphSnapshot, event: Event) -> GraphPatch: ...


class ConstrainedGraphPatchPlanner:
    """An LLM may propose role-labelled nodes; strict parsing keeps it safe.

    Invalid output falls back to the deterministic planner. This lets local
    proof runs remain deterministic while a configured live model can make
    the frontier adaptive.

    Every decision is journaled in :attr:`selections`. A fallback is a silent
    downgrade to a fixed frontier, so it has to be visible in the trace rather
    than inferred from an answer that quietly ignored the question.
    """
    def __init__(self, llm: TextLLM, fallback: FallbackPlanner, *, goal: str, roles: set[str] | None = None) -> None:
        self.llm, self.fallback = llm, fallback
        self.goal = goal
        self.roles = roles or set(NON_BROWSER_ROLES)
        self.last_selection: dict[str, Any] = {"mode": "deterministic_fallback"}
        self.selections: list[dict[str, Any]] = []
        # Cleared permanently the first time a seam rejects the keyword, so a
        # 2-arg test double never pays for the probe twice.
        self.structured_output = True

    async def plan(self, graph: GraphSnapshot, event: Event) -> GraphPatch:
        try:
            reply = await self._ask(self._prompt(graph, event))
            if reply.get("stop_reason") == "max_tokens":
                # Truncated JSON can still parse into a valid-looking patch with
                # the tail silently missing. Refuse it rather than plan on half.
                raise ValueError("model reply hit the token budget; patch may be incomplete")
            patch = self._parse(reply.get("text", ""))
            # Shape is not legality. A well-formed patch can still name an
            # unknown node or wait on one that already ran, and the store raises
            # out of the executor where no fallback can catch it.
            _check_against(patch, graph)
            self._record({"mode": "llm", "provider": reply.get("provider"), "model": reply.get("model"),
                          "event": event.sequence})
            return patch
        except Exception as error:
            self._record({"mode": "deterministic_fallback", "event": event.sequence,
                          "reason": f"{type(error).__name__}: {error}"})
            return await self.fallback.plan(graph, event)

    async def _ask(self, prompt: str) -> dict[str, Any]:
        system = "Return only valid GraphPatch JSON."
        if self.structured_output:
            try:
                return await self.llm(prompt, system, response_format=JSON_RESPONSE_FORMAT,
                                      max_tokens=_patch_budget())
            except TypeError as error:
                if "response_format" not in str(error) and "max_tokens" not in str(error):
                    raise
                self.structured_output = False
        return await self.llm(prompt, system)

    def _record(self, selection: dict[str, Any]) -> None:
        self.last_selection = selection
        self.selections.append(selection)

    def _parse(self, text: str) -> GraphPatch:
        fenced = _FENCE.match(text or "")
        data = json.loads(fenced.group("body") if fenced else text)
        if not isinstance(data, dict) or set(data).difference({"add", "connect", "cancel", "wait", "resume", "finish", "reason"}):
            raise ValueError("invalid GraphPatch object")
        add: list[TaskSpec] = []
        for raw in data.get("add", []):
            if not isinstance(raw, dict) or set(raw).difference({"id", "role", "input", "metadata"}):
                raise ValueError("invalid task object")
            node_id, role = raw.get("id"), raw.get("role")
            if not isinstance(node_id, str) or not _ID.fullmatch(node_id) or role not in self.roles:
                raise ValueError("invalid node id or unsupported role")
            task_input, metadata = raw.get("input", {}), raw.get("metadata", {})
            if not isinstance(task_input, dict) or not isinstance(metadata, dict):
                raise ValueError("task input/metadata must be objects")
            if role in QUERY_ROLES and not str(task_input.get("query", "")).strip():
                raise ValueError(f"role {role} requires a non-empty input.query")
            add.append(TaskSpec(node_id, role, task_input, {**metadata, "agent": role}))
        def id_list(name: str) -> tuple[str, ...]:
            value = data.get(name, [])
            if not isinstance(value, list) or not all(isinstance(x, str) and _ID.fullmatch(x) for x in value):
                raise ValueError(f"invalid {name}")
            return tuple(value)
        edges = data.get("connect", [])
        if not isinstance(edges, list) or not all(isinstance(e, list) and len(e) == 2 and all(isinstance(x, str) and _ID.fullmatch(x) for x in e) for e in edges):
            raise ValueError("invalid connect")
        if not isinstance(data.get("finish", False), bool) or not isinstance(data.get("reason", ""), str):
            raise ValueError("invalid finish/reason")
        return GraphPatch(tuple(add), tuple((e[0], e[1]) for e in edges), id_list("cancel"), id_list("wait"),
                          id_list("resume"), data.get("finish", False), data.get("reason", ""))

    def _prompt(self, graph: GraphSnapshot, event: Event) -> str:
        return json.dumps({"goal": self.goal, "event": {"kind": event.kind, "node_id": event.node_id, "payload": event.payload},
            # Findings, not just names. Asked whether the evidence answers the
            # goal while shown only ids and states, a model cannot judge and
            # keeps commissioning more research.
            "nodes": [{"id": i, "role": n["skill"], "state": n["state"],
                       "found": _excerpt(n.get("result"))} for i, n in graph.nodes.items()],
            "allowed_roles": sorted(self.roles),
            "patch_schema": {"add": [{"id": "safe_id", "role": "allowed_role", "input": {}, "metadata": {"agent": "role"}}],
                "connect": [["parent", "child"]], "cancel": [], "wait": [], "resume": [], "finish": False, "reason": "short"},
            "rules": ["emit only next useful work", "roles never call tools directly", "return JSON only",
                      f"{sorted(QUERY_ROLES)} nodes must carry input.query as a concrete search string "
                      "derived from the goal, naming the goal's own subject",
                      "never add a node whose work an existing node already covers",
                      # The runtime reads the final answer from this exact node.
                      # Without the contract a model researches forever and the
                      # run ends with evidence but nothing to return.
                      f"once the existing nodes can answer the goal, add exactly one node with id "
                      f"'{ANSWER_NODE_ID}' and role 'formatter', connect every evidence node to it, "
                      f"and add no further research",
                      f"set finish=true only after '{ANSWER_NODE_ID}' has succeeded"]})
