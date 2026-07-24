"""The formal half of the speculation extension.

These tests do two different jobs, and the difference matters:

* :func:`test_safety_properties_have_no_counterexample` is a **proof**. Each
  property is checked by asserting its negation over free variables; ``unsat``
  means no counter-example exists in the modelled space.
* the oracle-equivalence tests are **tests**. They pin the Z3 encoding to a
  pure-Python reference over the complete observation space, which is what
  guards against the model quietly drifting away from the store's behaviour.
"""

from __future__ import annotations

import itertools

import pytest

from s13code.core.live_graph.invariants import (
    INVARIANTS,
    STATES,
    Ingestion,
    ReferenceOracle,
    Z3Oracle,
    prove_safety,
)


def _observation_space():
    """Every representable observation, not a sample of them."""
    for state, finished, parents_ok, group in itertools.product(
        STATES, (True, False), (True, False), (None, "self", "other")
    ):
        yield Ingestion(
            node_id="n", node_state=state, run_finished=finished, parents_all_succeeded=parents_ok,
            group_id=None if group is None else "g",
            group_committed_to=None if group is None else ("n" if group == "self" else "rival"),
        )


def test_safety_properties_have_no_counterexample():
    proofs = prove_safety()
    assert proofs, "prove_safety produced no properties"
    broken = [(p.name, p.counterexample) for p in proofs if not p.holds]
    assert not broken, f"safety properties admit a counter-example: {broken}"
    # The five admission properties plus the frontier property plus three
    # determinism properties. A dropped property must fail loudly, not silently.
    assert {p.name for p in proofs} == {
        "P1_no_late_result_into_cancelled_node",
        "P2_future_node_needs_existing_ready_inputs",
        "P3_committed_group_admits_only_its_winner",
        "P4_terminal_node_takes_no_second_outcome",
        "P5_finished_run_admits_nothing",
        "P6a_winner_is_the_earliest_success",
        "P6b_a_failed_member_never_wins",
        "P6c_no_winner_without_a_success",
        "P7_admission_requires_ready_inputs",
    }


def test_z3_and_reference_oracles_agree_on_the_whole_observation_space():
    z3_oracle, reference = Z3Oracle(), ReferenceOracle()
    checked = 0
    for ingestion in _observation_space():
        left, right = z3_oracle.check(ingestion), reference.check(ingestion)
        assert left.allowed == right.allowed, ingestion
        assert left.core == right.core, ingestion
        assert left.reason == right.reason, ingestion
        checked += 1
    assert checked == len(STATES) * 2 * 2 * 3


def test_only_a_running_node_with_ready_inputs_is_admissible():
    oracle = Z3Oracle()
    allowed = [i for i in _observation_space() if oracle.check(i).allowed]
    assert allowed, "nothing is admissible: the rule is vacuous"
    for ingestion in allowed:
        assert ingestion.node_state == "running"
        assert ingestion.parents_all_succeeded and not ingestion.run_finished
        assert ingestion.group_committed_to in (None, ingestion.node_id)


@pytest.mark.parametrize("state,expected", [
    ("cancelled", "node_cancelled"),
    ("succeeded", "node_already_terminal"),
    ("pending", "node_not_running"),
])
def test_refusal_names_the_invariant_it_violated(state, expected):
    verdict = Z3Oracle().check(Ingestion("n", state, False, True))
    assert not verdict.allowed
    assert verdict.reason == expected
    assert expected in verdict.core
    assert set(verdict.core) <= set(INVARIANTS)


def test_a_finished_run_refuses_even_a_perfectly_running_node():
    verdict = Z3Oracle().check(Ingestion("n", "running", True, True))
    assert not verdict.allowed and verdict.reason == "run_not_finished"


def test_a_committed_group_refuses_every_member_but_the_winner():
    oracle = Z3Oracle()
    winner = Ingestion("n", "running", False, True, group_id="g", group_committed_to="n")
    loser = Ingestion("n", "running", False, True, group_id="g", group_committed_to="rival")
    assert oracle.check(winner).allowed
    assert not oracle.check(loser).allowed
    assert oracle.check(loser).reason == "speculation_already_committed"
