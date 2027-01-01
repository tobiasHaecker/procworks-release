# SPDX-License-Identifier: BUSL-1.1
"""A performer rule whose combination lacks its parts is refused by name.

AND, OR and EXCEPT combine other rules. One without the parts it needs says
nobody can do the work -- that is an ordinary refusal (``Z1.except-two``,
``Z1.too-few-operands``) wherever a rule can be set: as the performer of a
step, as the target of an escalation stage, alone, nested in another rule, and
with a mail notification on the step whose recipients are determined from it.
"""

from __future__ import annotations

import itertools

import pytest
from fastapi.testclient import TestClient

import procworks.api as api_module
from procworks import (
    CorrectnessError,
    EscalationKind,
    EscalationPolicy,
    EscalationStage,
    ProcessSchema,
    StaffRule,
    StaffRuleKind,
    add_agent,
    add_role,
    assign_staff_rule,
    create_empty_schema,
    serial_insert,
    set_escalation_policy,
    set_mail_binding,
    set_time_constraint,
    validate,
)
from procworks.model import MailBinding, TimeConstraint

client = TestClient(api_module.app)
_ids = (f"incomplete-rule-{n}" for n in itertools.count(1))

_CLERK = StaffRule(kind=StaffRuleKind.ROLE, ref="sb")
_NO_PARTS = StaffRule(kind=StaffRuleKind.EXCEPT)

#: Incomplete rules and the Z1 finding each one gets.
_INCOMPLETE = {
    "except without parts": (_NO_PARTS, "Z1.except-two"),
    "except with one part": (
        StaffRule(kind=StaffRuleKind.EXCEPT, operands=[_CLERK]), "Z1.except-two"),
    "and without parts": (StaffRule(kind=StaffRuleKind.AND), "Z1.too-few-operands"),
    "or without parts": (StaffRule(kind=StaffRuleKind.OR), "Z1.too-few-operands"),
    "nested on the left": (
        StaffRule(kind=StaffRuleKind.EXCEPT, operands=[_NO_PARTS, _CLERK]), "Z1.except-two"),
    "nested on the right": (
        StaffRule(kind=StaffRuleKind.EXCEPT, operands=[_CLERK, _NO_PARTS]), "Z1.except-two"),
    "nested in or": (
        StaffRule(kind=StaffRuleKind.OR, operands=[_CLERK, _NO_PARTS]), "Z1.except-two"),
}


def _draft() -> tuple[ProcessSchema, str]:
    """A draft with one step (role ``sb``, two clerks with address, 60 s target
    time) and the id of that step."""

    schema = serial_insert(create_empty_schema("Regel", schema_id=next(_ids)), "Prüfen", "start")
    step = next(n.id for n in schema.nodes.values() if n.label == "Prüfen")
    schema = add_role(schema, "Sachbearbeitung", role_id="sb")
    for name in ("anna", "bert"):
        schema = add_agent(schema, name, role_ids=["sb"], agent_id=name,
                           email=f"{name}@example.org")
    schema = assign_staff_rule(schema, step, _CLERK)
    return set_time_constraint(schema, step, TimeConstraint(max_duration_seconds=60)), step


def _escalating_to(rule: StaffRule) -> EscalationPolicy:
    return EscalationPolicy(
        stages=[EscalationStage(after_seconds=1, kind=EscalationKind.FUNCTIONAL, rule=rule)]
    )


@pytest.mark.parametrize("mailed", [False, True], ids=["plain", "with mail notification"])
@pytest.mark.parametrize("case", list(_INCOMPLETE))
def test_an_incomplete_rule_is_refused_wherever_it_is_set(case: str, mailed: bool) -> None:
    rule, code = _INCOMPLETE[case]
    schema, step = _draft()
    if mailed:
        schema = set_mail_binding(schema, step, MailBinding(subject="Neu", body="Bitte"))

    with pytest.raises(CorrectnessError) as as_performer:
        assign_staff_rule(schema, step, rule)
    with pytest.raises(CorrectnessError) as as_target:
        set_escalation_policy(schema, step, _escalating_to(rule))

    for refused in (as_performer, as_target):
        assert (code, step) in {(f.code, f.node_id) for f in refused.value.findings}


def test_an_escalation_to_a_rule_without_parts_also_finds_nobody() -> None:
    """Like every other target that resolves to no one."""

    schema, step = _draft()
    with pytest.raises(CorrectnessError) as refused:
        set_escalation_policy(schema, step, _escalating_to(_NO_PARTS))
    assert [f.code for f in refused.value.findings] == ["Z1.except-two", "T3.nobody"]


def test_a_complete_except_stays_a_valid_performer_and_target() -> None:
    all_but_bert = StaffRule(
        kind=StaffRuleKind.EXCEPT,
        operands=[_CLERK, StaffRule(kind=StaffRuleKind.AGENT, ref="bert")],
    )
    schema, step = _draft()
    schema = set_mail_binding(schema, step, MailBinding(subject="Neu", body="Bitte"))
    schema = assign_staff_rule(schema, step, all_but_bert)
    schema = set_escalation_policy(schema, step, _escalating_to(all_but_bert))
    assert validate(schema) == []


@pytest.mark.parametrize("path", ["escalation-policy", "staff-rule"])
def test_the_api_answers_with_the_finding_and_keeps_the_model(path: str) -> None:
    schema, step = _draft()
    schema = set_mail_binding(schema, step, MailBinding(subject="Neu", body="Bitte"))
    api_module._store.put(schema)
    before = client.get(f"/schemas/{schema.id}").json()
    rule = {"kind": "EXCEPT", "operands": []}
    stage = {"after_seconds": 1, "kind": "FUNCTIONAL", "rule": rule}
    body = {"policy": {"stages": [stage]}} if path == "escalation-policy" else {"rule": rule}

    refused = client.post(f"/schemas/{schema.id}/{path}", json={"node_id": step, **body})

    assert refused.status_code == 422, refused.text
    findings = refused.json()["detail"]["findings"]
    assert "Z1.except-two" in {f["code"] for f in findings}
    assert client.get(f"/schemas/{schema.id}").json() == before


def test_the_agents_a_stored_incomplete_rule_may_need_are_none() -> None:
    """The licence check names the agents of a stored model's rules without
    validating it first; an incomplete rule needs nobody."""

    schema, step = _draft()
    schema.staff_rules[step] = _NO_PARTS
    assert api_module._required_agent_ids(schema) == set()
