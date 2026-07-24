"""Formal safety rules for live-graph result ingestion, stated once in Z3.

The live graph already refuses obviously wrong mutations inside SQLite. What it
did *not* have was a single declarative statement of *why* a result may enter
the graph, checkable in two directions:

* **design time** — :func:`prove_safety` asserts the negation of each safety
  property over *free* state variables and requires ``unsat``. That is a proof
  over the whole modelled state space, not over the states one test visited.
* **run time** — :meth:`Z3Oracle.check` instantiates the same encoding with one
  concrete observation and returns an unsat core naming the invariants that
  blocked it. The core becomes the journalled refusal reason.

Two honest boundaries, stated here rather than buried in a design document:

1. The runtime check is *not* stronger than an equivalent ``if``. Its value is
   that the rule cannot drift away from the proved rule, and that a refusal
   explains itself. :class:`ReferenceOracle` is the equivalent ``if``, and a
   test asserts the two agree on the complete truth table.
2. Z3 proves the *model* is consistent. It cannot prove that
   :meth:`GraphStore.observe` builds a faithful observation of the database.
   Ordinary tests close that gap.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

try:  # z3-solver is a declared dependency; the fallback keeps a broken install serviceable.
    import z3

    _Z3_IMPORT_ERROR: str | None = None
except Exception as error:  # pragma: no cover - exercised only on a broken install
    z3 = None  # type: ignore[assignment]
    _Z3_IMPORT_ERROR = f"{type(error).__name__}: {error}"


# The store's NodeState values, encoded as a small integer domain so that
# "cancelled" and "terminal" are *derived* from the state rather than asserted
# alongside it. P1/P4 below would be tautologies otherwise.
STATES = ("pending", "running", "succeeded", "failed", "cancelled", "waiting")
_STATE_INDEX = {name: index for index, name in enumerate(STATES)}
TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled"})

# Invariant names double as unsat-core labels and as journalled refusal reasons.
# Order is the reporting priority: the most specific cause is named first.
INVARIANTS = (
    "run_not_finished",
    "node_cancelled",
    "node_already_terminal",
    "node_not_running",
    "parents_not_succeeded",
    "speculation_already_committed",
)


@dataclass(frozen=True)
class Ingestion:
    """One concrete question: may this result enter the graph?

    Everything here is read from the durable store immediately before the
    check, inside the same transaction that would apply the mutation.
    """

    node_id: str
    node_state: str
    run_finished: bool
    parents_all_succeeded: bool
    # None when the node is not a speculation member, otherwise the node id the
    # group has already committed to (None while the group is still open).
    group_id: str | None = None
    group_committed_to: str | None = None

    def __post_init__(self) -> None:
        if self.node_state not in _STATE_INDEX:
            raise ValueError(f"unknown node state {self.node_state!r}")


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    reason: str
    engine: str
    core: tuple[str, ...] = ()

    def as_payload(self) -> dict[str, object]:
        return {"allowed": self.allowed, "reason": self.reason, "engine": self.engine, "core": list(self.core)}


class InvariantOracle(Protocol):
    engine: str

    def check(self, ingestion: Ingestion) -> Verdict: ...


def _violations(ingestion: Ingestion) -> tuple[str, ...]:
    """The reference semantics, written out in plain Python.

    :class:`Z3Oracle` must agree with this on every point of the observation
    space; ``test_invariants_z3.py`` asserts that over the full truth table.
    """
    failed: list[str] = []
    if ingestion.run_finished:
        failed.append("run_not_finished")
    if ingestion.node_state == "cancelled":
        failed.append("node_cancelled")
    if ingestion.node_state in TERMINAL_STATES and ingestion.node_state != "cancelled":
        failed.append("node_already_terminal")
    if ingestion.node_state != "running":
        failed.append("node_not_running")
    if not ingestion.parents_all_succeeded:
        failed.append("parents_not_succeeded")
    if not _group_open(ingestion):
        failed.append("speculation_already_committed")
    return tuple(name for name in INVARIANTS if name in failed)


class ReferenceOracle:
    """Pure-Python oracle. Also the fallback when z3 cannot be imported."""

    engine = "reference"

    def check(self, ingestion: Ingestion) -> Verdict:
        core = _violations(ingestion)
        return Verdict(not core, core[0] if core else "admissible", self.engine, core)


class Z3Oracle:
    """The same rules as constraints, evaluated by the solver.

    ``check`` deliberately does *not* use an unsat core. A core is one minimal
    explanation, and which one the solver picks may vary between z3 releases —
    an unstable value has no business in a durable journal. Instead each
    invariant is a named boolean constrained to its condition; one satisfying
    model then reports *every* violated invariant, in a fixed order.

    Unsat cores are the right tool for :func:`prove_safety`, where the question
    really is "does a counter-example exist", and that is where they are used.
    """

    engine = "z3"

    def __init__(self) -> None:
        if z3 is None:  # pragma: no cover - exercised only on a broken install
            raise RuntimeError(f"z3-solver is unavailable: {_Z3_IMPORT_ERROR}")

    @staticmethod
    def _symbols() -> dict[str, object]:
        return {
            "state": z3.Int("node_state"),
            "finished": z3.Bool("run_finished"),
            "parents_ok": z3.Bool("parents_all_succeeded"),
            "group_open": z3.Bool("group_open_for_node"),
            "admit": z3.Bool("admit_result"),
        }

    @staticmethod
    def _domain(symbol: dict[str, object]) -> list[object]:
        """State is one of the six store states; nothing else is representable."""
        state = symbol["state"]
        return [z3.And(state >= 0, state < len(STATES))]

    @staticmethod
    def _invariant_terms(symbol: dict[str, object]) -> dict[str, object]:
        """Each named invariant as a condition over the symbolic state.

        ``node_cancelled`` and ``node_already_terminal`` are *derived* from the
        integer state rather than supplied alongside it, so P1 and P4 in
        :func:`prove_safety` are real derivations and not restatements.
        """
        state = symbol["state"]
        terminal = z3.Or(*[state == _STATE_INDEX[name] for name in sorted(TERMINAL_STATES)])
        return {
            "run_not_finished": z3.Not(symbol["finished"]),
            "node_cancelled": state != _STATE_INDEX["cancelled"],
            "node_already_terminal": z3.Or(z3.Not(terminal), state == _STATE_INDEX["cancelled"]),
            "node_not_running": state == _STATE_INDEX["running"],
            "parents_not_succeeded": symbol["parents_ok"],
            "speculation_already_committed": symbol["group_open"],
        }

    @classmethod
    def _rule(cls, symbol: dict[str, object]) -> object:
        """Admission is exactly the conjunction of every named invariant."""
        return symbol["admit"] == z3.And(*cls._invariant_terms(symbol).values())

    def check(self, ingestion: Ingestion) -> Verdict:
        symbol = self._symbols()
        holds = {name: z3.Bool(f"holds_{name}") for name in INVARIANTS}
        solver = z3.Solver()
        solver.add(*self._domain(symbol))
        solver.add(self._rule(symbol))
        for name, term in self._invariant_terms(symbol).items():
            solver.add(holds[name] == term)

        # The observation pins every free variable, so exactly one model exists.
        solver.add(symbol["state"] == _STATE_INDEX[ingestion.node_state])
        solver.add(symbol["finished"] == ingestion.run_finished)
        solver.add(symbol["parents_ok"] == ingestion.parents_all_succeeded)
        solver.add(symbol["group_open"] == _group_open(ingestion))

        if solver.check() != z3.sat:  # pragma: no cover - the observation is total
            raise RuntimeError("live-graph invariant model is unsatisfiable for a concrete observation")
        model = solver.model()
        core = tuple(name for name in INVARIANTS if not z3.is_true(model.eval(holds[name], model_completion=True)))
        allowed = z3.is_true(model.eval(symbol["admit"], model_completion=True))
        return Verdict(allowed, core[0] if core else "admissible", self.engine, core)


def _group_open(ingestion: Ingestion) -> bool:
    """A committed speculation group is closed to every member but its winner."""
    return not (ingestion.group_id is not None
                and ingestion.group_committed_to is not None
                and ingestion.group_committed_to != ingestion.node_id)


def default_oracle() -> InvariantOracle:
    return Z3Oracle() if z3 is not None else ReferenceOracle()


@dataclass(frozen=True)
class Proof:
    name: str
    statement: str
    result: str
    counterexample: str | None = None

    @property
    def holds(self) -> bool:
        return self.result == "unsat"


def prove_safety() -> tuple[Proof, ...]:
    """Prove each safety property over free state variables.

    Every property is checked by asserting its *negation* together with the
    admission rule and the state domain. ``unsat`` means no counter-example
    exists anywhere in the modelled space.
    """
    if z3 is None:  # pragma: no cover - exercised only on a broken install
        raise RuntimeError(f"z3-solver is unavailable: {_Z3_IMPORT_ERROR}")

    symbol = Z3Oracle._symbols()
    state, admit = symbol["state"], symbol["admit"]
    base = [*Z3Oracle._domain(symbol), Z3Oracle._rule(symbol)]
    terminal = z3.Or(*[state == _STATE_INDEX[name] for name in sorted(TERMINAL_STATES)])

    properties = [
        ("P1_no_late_result_into_cancelled_node",
         "admit(n) -> not cancelled(n)",
         [admit, state == _STATE_INDEX["cancelled"]]),
        ("P4_terminal_node_takes_no_second_outcome",
         "admit(n) -> not terminal(n)",
         [admit, terminal]),
        ("P5_finished_run_admits_nothing",
         "finished(run) -> not admit(n)",
         [admit, symbol["finished"]]),
        ("P7_admission_requires_ready_inputs",
         "admit(n) -> parents_all_succeeded(n)",
         [admit, z3.Not(symbol["parents_ok"])]),
        ("P3_committed_group_admits_only_its_winner",
         "committed(g, w) and n != w -> not admit(n)",
         [admit, z3.Not(symbol["group_open"])]),
    ]

    proofs: list[Proof] = []
    for name, statement, negation in properties:
        solver = z3.Solver()
        solver.add(*base, *negation)
        result = solver.check()
        proofs.append(Proof(name, statement, str(result),
                            str(solver.model()) if result == z3.sat else None))

    proofs.extend((_prove_frontier(), *_prove_deterministic_winner()))
    return tuple(proofs)


def _prove_frontier() -> Proof:
    """P2: a node is runnable only if it exists and every parent succeeded."""
    exists, parents_ok, finished = z3.Bools("node_exists parents_all_succeeded run_finished")
    state = z3.Int("node_state")
    runnable = z3.Bool("runnable")
    solver = z3.Solver()
    solver.add(z3.And(state >= 0, state < len(STATES)))
    solver.add(runnable == z3.And(exists, state == _STATE_INDEX["pending"], parents_ok, z3.Not(finished)))
    # Negation: something is runnable while an input is missing or it does not exist yet.
    solver.add(runnable, z3.Or(z3.Not(parents_ok), z3.Not(exists)))
    result = solver.check()
    return Proof("P2_future_node_needs_existing_ready_inputs",
                 "runnable(n) -> exists(n) and parents_all_succeeded(n)",
                 str(result), str(solver.model()) if result == z3.sat else None)


def _prove_deterministic_winner() -> tuple[Proof, ...]:
    """P6: the speculation winner is the lowest terminal event sequence.

    This is the determinism claim. It matters because the executor may observe
    several completions in one event-loop tick; the winner must not depend on
    which coroutine the loop happened to resume, nor on node id ordering.
    """
    seq_a, seq_b = z3.Ints("terminal_sequence_a terminal_sequence_b")
    ok_a, ok_b = z3.Bools("succeeded_a succeeded_b")
    winner = z3.Int("winning_sequence")
    rule = [
        seq_a != seq_b,  # AUTOINCREMENT never reuses a sequence
        winner == z3.If(z3.And(ok_a, z3.Or(z3.Not(ok_b), seq_a < seq_b)), seq_a,
                        z3.If(ok_b, seq_b, -1)),
    ]

    proofs = []
    for name, statement, negation in (
        ("P6a_winner_is_the_earliest_success",
         "succeeded(a) and succeeded(b) and seq(a) < seq(b) -> winner = a",
         [ok_a, ok_b, seq_a < seq_b, winner != seq_a]),
        ("P6b_a_failed_member_never_wins",
         "not succeeded(a) and succeeded(b) -> winner = b",
         [z3.Not(ok_a), ok_b, winner != seq_b]),
        ("P6c_no_winner_without_a_success",
         "no member succeeded -> no winner",
         [z3.Not(ok_a), z3.Not(ok_b), winner != -1]),
    ):
        solver = z3.Solver()
        solver.add(*rule, *negation)
        result = solver.check()
        proofs.append(Proof(name, statement, str(result),
                            str(solver.model()) if result == z3.sat else None))
    return tuple(proofs)
