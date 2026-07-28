"""Speculative Parallel Expansion with Deterministic Quorum Cancellation.

Extension Track: Live Graph Track
──────────────────────────────────
The current planner cannot express *speculative parallel work with deterministic
cancellation*.  This planner adds exactly that behaviour:

1. At ``run_started`` it launches N speculative researcher nodes in parallel
   (one per target city), before any result is known.
2. As soon as ``quorum`` (≥ 2) nodes succeed, the planner emits a single
   ``GraphPatch`` that simultaneously:
   - adds the ``distill`` node (downstream work earned by the evidence),
   - connects only the quorum-approved nodes to ``distill``,
   - *cancels* all still-running speculative nodes.
3. Once ``distill`` completes it earns the final ``answer`` node.

Cancellation guarantee
──────────────────────
The ``GraphStore.apply_patch`` implementation only transitions nodes that are
in ``PENDING``, ``WAITING``, or ``RUNNING`` state.  ``record_outcome`` uses a
conditional UPDATE guarded by ``AND state='running'``, so a cancelled node
whose coroutine completes after the patch is committed cannot record a
SUCCEEDED outcome – the SQL rowcount is 0 and the call raises
``GraphMutationError`` which the executor swallows without mutating the graph.

This means:
  * Future nodes (``distill``, ``answer``) do not exist before their inputs.
  * Cancelled speculative work cannot leak a late SUCCEEDED result into the
    graph.  The adversarial test in
    ``tests/test_speculative_cancellation.py`` verifies this invariant.
"""

from __future__ import annotations

from s13code.core.live_graph import Event, GraphPatch, GraphSnapshot, NodeState, TaskSpec

# Configurable constants – keep small for proof runs.
CITIES = ("London", "Berlin", "Paris")
QUORUM = 2  # how many successes trigger distillation + cancel the rest


# ── Proof-level deterministic skill stubs ────────────────────────────────────
# These are exported so external callers (README example, notebooks) can import
# a self-contained SKILLS dict without re-implementing the stubs.

async def _city_skill(task: TaskSpec) -> dict:
    """Deterministic stub: returns city population data immediately."""
    city = task.input.get("city", "Unknown")
    pop = {"London": "9.5M", "Berlin": "3.7M", "Paris": "2.1M"}.get(city, "1.0M")
    return {"city": city, "population": pop}


async def _distill_skill(task: TaskSpec) -> dict:
    sources = task.input.get("sources", [])
    return {"closest_pair": sources[:QUORUM], "summary": "distilled"}


async def _answer_skill(task: TaskSpec) -> dict:
    return {"answer": "Speculative quorum synthesis complete."}


# The canonical proof-run SKILLS mapping.  Import this alongside SpeculativeQuorumPlanner.
SKILLS: dict = {
    "researcher": _city_skill,
    "distiller": _distill_skill,
    "formatter": _answer_skill,
}


class SpeculativeQuorumPlanner:
    """Outcome-driven planner: speculative parallel expansion with quorum cancellation."""

    async def plan(self, graph: GraphSnapshot, event: Event) -> GraphPatch:
        nodes = graph.nodes

        # ── Step 1: initial speculative fan-out ──────────────────────────────
        if event.kind == "run_started":
            specs = tuple(
                TaskSpec(
                    id=f"res_{city.lower()}",
                    skill="researcher",
                    input={"city": city, "goal": "population and GDP"},
                    metadata={"agent": "researcher"},
                )
                for city in CITIES
            )
            return GraphPatch(
                add=specs,
                reason=f"Speculative fan-out: {len(specs)} parallel city researchers launched.",
            )

        # ── Step 2: quorum check after each city result ──────────────────────
        if event.kind == "task_succeeded" and event.node_id and event.node_id.startswith("res_"):
            # Count succeeded researchers.
            succeeded = [
                nid for nid, n in nodes.items()
                if nid.startswith("res_") and n["state"] == NodeState.SUCCEEDED
            ]
            # Identify researchers still running or pending (speculative remainders).
            still_active = [
                nid for nid, n in nodes.items()
                if nid.startswith("res_") and n["state"] in (NodeState.RUNNING, NodeState.PENDING)
            ]

            if len(succeeded) >= QUORUM and "distill" not in nodes:
                # Earn distill node and deterministically cancel the remainder.
                distill = TaskSpec(
                    id="distill",
                    skill="distiller",
                    input={"sources": succeeded[:QUORUM]},
                    metadata={"agent": "distiller"},
                )
                connections = tuple(("res_" + city.lower(), "distill") for city in CITIES
                                    if "res_" + city.lower() in succeeded[:QUORUM])
                return GraphPatch(
                    add=(distill,),
                    connect=connections,
                    cancel=tuple(still_active),
                    reason=(
                        f"Quorum reached ({len(succeeded)} succeeded). "
                        f"Earning distill from {succeeded[:QUORUM]}. "
                        f"Deterministically cancelling: {still_active}."
                    ),
                )

        # ── Step 3: distill done → earn final answer ─────────────────────────
        if event.kind == "task_succeeded" and event.node_id == "distill":
            return GraphPatch(
                add=(TaskSpec(
                    id="answer",
                    skill="formatter",
                    input={"distill_id": "distill"},
                    metadata={"agent": "formatter"},
                ),),
                connect=(("distill", "answer"),),
                reason="Distill succeeded – earning final answer node.",
            )

        # ── Step 4: answer done → finish run ────────────────────────────────
        if event.kind == "task_succeeded" and event.node_id == "answer":
            return GraphPatch(finish=True, reason="Speculative quorum run complete.")

        return GraphPatch()
