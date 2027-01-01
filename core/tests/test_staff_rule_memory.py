# SPDX-License-Identifier: BUSL-1.1
"""Evaluating a staff rule takes memory for its result, not for all its terms.

A rule may combine thousands of terms, each standing for many agents. Both
readers of such a rule -- the design-time check who *could* do a step and the
resolution who may do it *now* -- combine the terms one after the other. These
tests hold the memory of an evaluation to that, for wide and for nested rules,
and hold the result to the plain definition of AND, OR and EXCEPT.
"""

from __future__ import annotations

import random
import tracemalloc
from collections.abc import Callable
from typing import Any

import pytest

from procworks import OrgModel, ProcessInstance, StaffRule, StaffRuleKind
from procworks.assignment import _resolve
from procworks.model import STAFF_NODE_REF_KINDS
from procworks.validator import _possible_agents

K = StaffRuleKind
Evaluate = Callable[[OrgModel, StaffRule], set[str] | None]


def _instance(**performed_by: str) -> ProcessInstance:
    return ProcessInstance(id="i", schema_id="m", performed_by=performed_by)


def _resolved(org: OrgModel, rule: StaffRule) -> set[str]:
    return _resolve(org, rule, _instance())


def _org(agents: int, roles: int = 1) -> OrgModel:
    """Everybody holds every role."""

    names = [f"r{i}" for i in range(roles)]
    return OrgModel.model_validate(
        {
            "roles": {r: {"id": r, "name": r} for r in names},
            "agents": {
                f"g{i}": {"id": f"g{i}", "name": f"g{i}", "role_ids": names} for i in range(agents)
            },
        }
    )


def _role(ref: str = "r0") -> StaffRule:
    return StaffRule(kind=K.ROLE, ref=ref)


def _peak(evaluate: Evaluate, org: OrgModel, rule: StaffRule) -> int:
    """Largest amount of memory in use at a time while ``rule`` is evaluated."""

    tracemalloc.start()
    try:
        assert evaluate(org, rule) is not None
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def _wide_same(kind: StaffRuleKind) -> StaffRule:
    return StaffRule(kind=kind, operands=[_role()] * 400)


def _wide_distinct(kind: StaffRuleKind) -> StaffRule:
    return StaffRule(kind=kind, operands=[_role(f"r{i}") for i in range(400)])


def _wide_combined(kind: StaffRuleKind) -> StaffRule:
    pair = StaffRule(kind=K.EXCEPT, operands=[_role(), StaffRule(kind=K.AGENT, ref="g0")])
    return StaffRule(kind=kind, operands=[pair.model_copy() for _ in range(400)])


def _nested(kind: StaffRuleKind) -> StaffRule:
    """A combined term next to an ever deeper one, 60 levels."""

    rule = _role()
    for _ in range(60):
        beside = StaffRule(kind=kind, operands=[_role(), _role()])
        rule = StaffRule(kind=kind, operands=[beside, rule])
    return rule


@pytest.mark.parametrize("evaluate", [_possible_agents, _resolved])
@pytest.mark.parametrize("kind", [K.AND, K.OR])
@pytest.mark.parametrize("build", [_wide_same, _wide_distinct, _wide_combined, _nested])
def test_the_number_of_terms_does_not_multiply_the_memory(
    evaluate: Evaluate, kind: StaffRuleKind, build: Callable[[StaffRuleKind], StaffRule]
) -> None:
    org = _org(1_000, roles=400 if build is _wide_distinct else 1)
    one_set = _peak(evaluate, org, _role())
    assert _peak(evaluate, org, build(kind)) < 8 * one_set


@pytest.mark.parametrize("evaluate", [_possible_agents, _resolved])
def test_nested_exceptions_do_not_multiply_the_memory(evaluate: Evaluate) -> None:
    org = _org(1_000)
    rule = _role()
    for _ in range(60):
        rule = StaffRule(kind=K.EXCEPT, operands=[_role(), rule])
    assert _peak(evaluate, org, rule) < 8 * _peak(evaluate, org, _role())


# --- the same result as the definition ---------------------------------------


def _leaf(org: OrgModel, rule: StaffRule) -> set[str]:
    """The agents of a role, unit or person, straight from the organisation."""

    if rule.kind is K.AGENT:
        return {a for a in org.agents if a == rule.ref}
    if rule.kind is K.ROLE:
        return {a.id for a in org.agents.values() if rule.ref in a.role_ids}
    units = {rule.ref}
    while rule.recursive:
        below = {u.id for u in org.org_units.values() if u.parent_id in units and u.parent_id}
        if below <= units:
            break
        units |= below
    return {a.id for a in org.agents.values() if a.org_unit_id in units}


def _now(org: OrgModel, rule: StaffRule, case: ProcessInstance) -> set[str]:
    """Who may do the step, spelt out: all operands first, then combined."""

    if rule.kind is K.NODE_PERFORMING_AGENT:
        return {case.performed_by[rule.ref]} if rule.ref in case.performed_by else set()
    if rule.kind is K.NODE_PERFORMING_AGENT_SUPERVISOR:
        return set()  # nobody in the generated organisation has a unit with a manager above
    if rule.kind not in (K.AND, K.OR, K.EXCEPT):
        return _leaf(org, rule)
    sets = [_now(org, operand, case) for operand in rule.operands]
    if not sets:
        return set()
    if rule.kind is K.AND:
        return set.intersection(*sets)
    if rule.kind is K.OR:
        return set.union(*sets)
    return sets[0] - sets[1] if len(sets) > 1 else sets[0]


def _known(org: OrgModel, rule: StaffRule) -> set[str] | None:
    """The set the organisation alone decides, ``None`` with a runtime term."""

    if rule.kind in STAFF_NODE_REF_KINDS:
        return None
    if rule.kind not in (K.AND, K.OR, K.EXCEPT):
        return _leaf(org, rule)
    if any(_known(org, operand) is None for operand in rule.operands):
        return None
    return _now(org, rule, _instance())


def _bound(org: OrgModel, rule: StaffRule) -> set[str] | None:
    """Who could do the step at most, spelt out (``None``: anybody)."""

    if rule.kind is K.NODE_PERFORMING_AGENT:
        return None
    if rule.kind is K.NODE_PERFORMING_AGENT_SUPERVISOR:
        return {u.manager_id for u in org.org_units.values() if u.manager_id is not None}
    if rule.kind not in (K.AND, K.OR, K.EXCEPT):
        return _leaf(org, rule)
    bounds = [_bound(org, operand) for operand in rule.operands]
    limited = [b for b in bounds if b is not None]
    if rule.kind is K.AND:
        return set.intersection(*limited) if limited else None
    if rule.kind is K.OR:
        return set().union(*limited) if len(limited) == len(bounds) else None
    if not bounds:
        return set()
    removed = _known(org, rule.operands[1]) if len(bounds) > 1 else None
    return bounds[0] if bounds[0] is None or removed is None else bounds[0] - removed


def _random_rule(rng: random.Random, depth: int) -> StaffRule:
    if depth == 0 or rng.random() < 0.3:
        pick = rng.randrange(8)
        if pick < 3:
            return _role(rng.choice(["r0", "r1", "r2", "unknown"]))
        if pick < 5:
            return StaffRule(
                kind=K.ORG_UNIT, ref=rng.choice(["u0", "u1", "u2"]), recursive=rng.random() < 0.5
            )
        if pick < 6:
            return StaffRule(kind=K.AGENT, ref=rng.choice(["g0", "g1", "unknown"]))
        return StaffRule(
            kind=rng.choice([K.NODE_PERFORMING_AGENT, K.NODE_PERFORMING_AGENT_SUPERVISOR]),
            ref=rng.choice(["done", "open"]),
        )
    kind = rng.choice([K.AND, K.OR, K.OR, K.EXCEPT, K.EXCEPT])
    # Incomplete rules, too: no operand, one or three sides of an exception.
    count = rng.choice([2, 2, 2, 0, 1, 3]) if kind is K.EXCEPT else rng.randrange(5)
    return StaffRule(kind=kind, operands=[_random_rule(rng, depth - 1) for _ in range(count)])


def test_the_result_is_that_of_the_definition() -> None:
    rng = random.Random(20265)
    seen: dict[str, int] = {"nobody": 0, "somebody": 0, "anybody": 0}
    for _ in range(4_000):
        units: dict[str, Any] = {
            "u0": {"id": "u0", "name": "u0", "manager_id": rng.choice([None, "g2"])},
            "u1": {"id": "u1", "name": "u1", "parent_id": "u0"},
            "u2": {"id": "u2", "name": "u2", "parent_id": "u1"},
        }
        agents = {
            f"g{i}": {
                "id": f"g{i}",
                "name": f"g{i}",
                "role_ids": rng.sample(["r0", "r1", "r2"], rng.randrange(3)),
                "org_unit_id": rng.choice(["u0", "u1", "u2", None]),
            }
            for i in range(5)
        }
        org = OrgModel.model_validate({"org_units": units, "agents": agents})
        rule = _random_rule(rng, 4)
        before = rule.model_copy(deep=True)
        possible = _possible_agents(org, rule)
        assert possible == _bound(org, rule)
        # "outside" is no member of the organisation, so nobody supervises them.
        case = _instance(done="outside")
        assert _resolve(org, rule, case) == _now(org, rule, case)
        assert rule == before
        seen["anybody" if possible is None else "somebody" if possible else "nobody"] += 1
    assert min(seen.values()) > 200


def test_each_evaluation_returns_a_set_of_its_own() -> None:
    org, rule = _org(3), StaffRule(kind=K.OR, operands=[_role()])
    for evaluate in (_possible_agents, _resolved):
        first = evaluate(org, rule)
        assert first == {"g0", "g1", "g2"}
        first.clear()
        assert evaluate(org, rule) == {"g0", "g1", "g2"}
