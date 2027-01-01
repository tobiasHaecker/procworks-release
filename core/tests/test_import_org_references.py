# SPDX-License-Identifier: BUSL-1.1
"""An organisation refers only to what it contains, also after an import.

Every operation refuses a role or department that does not exist, and a
department above itself. ``validate()`` says the same about a whole
organisation, so the import -- the one input that brings an organisation in
one piece -- accepts no other. Models stored before the rule stay editable
and their cases migratable; publishing asks for a clean organisation.
"""

from __future__ import annotations

import random
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient

from procworks import (
    CorrectnessError,
    StaffRule,
    StaffRuleKind,
    add_agent,
    add_org_unit,
    add_role,
    assign_staff_rule,
    check_migration,
    create_empty_schema,
    eligible_agents,
    export_bpmn,
    import_bpmn,
    instantiate,
    new_revision,
    release,
    serial_insert,
    set_org_unit_manager,
    set_org_unit_parent,
    update_agent,
    validate,
    validate_org,
)
from procworks.api import app
from procworks.migration import RUNTIME_SAFE_OLD_FINDINGS
from procworks.model import NodeType, OrgModel, OrgUnit, ProcessSchema
from procworks.validator import hierarchy_findings


def _schema() -> ProcessSchema:
    schema = serial_insert(create_empty_schema("Amt"), "Prüfen", "start")
    schema = add_role(schema, "Sachbearbeitung", role_id="sb")
    schema = add_org_unit(schema, "Haus", org_unit_id="haus")
    schema = add_org_unit(schema, "Einkauf", parent_id="haus", org_unit_id="einkauf")
    schema = add_agent(schema, "Erika", role_ids=["sb"], org_unit_id="einkauf", agent_id="erika")
    step = next(n.id for n in schema.nodes.values() if n.type is NodeType.ACTIVITY)
    return assign_staff_rule(schema, step, StaffRule(kind=StaffRuleKind.ROLE, ref="sb"))


def _role(org: OrgModel) -> None:
    org.agents["erika"].role_ids.append("weg")


def _unit(org: OrgModel) -> None:
    org.agents["erika"].org_unit_id = "weg"


def _parent(org: OrgModel) -> None:
    org.org_units["haus"].parent_id = "weg"


def _circle(org: OrgModel) -> None:
    org.org_units["haus"].parent_id = "einkauf"


_BROKEN = [
    pytest.param(_role, [("Z1.agent-unknown-role", {"agent": "erika", "role": "weg"})], id="role"),
    pytest.param(
        _unit, [("Z1.agent-unknown-unit", {"agent": "erika", "unit_ref": "weg"})], id="unit"
    ),
    pytest.param(_parent, [("Z1.unknown-parent", {"unit": "haus", "parent": "weg"})], id="parent"),
    pytest.param(
        _circle,
        [("Z1.unit-cycle", {"unit": "haus"}), ("Z1.unit-cycle", {"unit": "einkauf"})],
        id="circle",
    ),
]
Break = Callable[[OrgModel], None]
Expected = list[tuple[str, dict[str, str]]]


def _broken(change: Break) -> ProcessSchema:
    schema = _schema().model_copy(deep=True)
    change(schema.org_model)
    return schema


@pytest.mark.parametrize(("change", "expected"), _BROKEN)
def test_an_import_with_such_a_reference_is_refused(change: Break, expected: Expected) -> None:
    document = export_bpmn(_broken(change))
    with pytest.raises(CorrectnessError) as refused:
        import_bpmn(document)
    assert [(f.code, f.params) for f in refused.value.findings] == expected

    answer = TestClient(app).post("/bpmn-import", json={"xml": document})
    assert answer.status_code == 422
    found = answer.json()["detail"]["findings"]
    assert [(f["rule"], f["code"]) for f in found] == [("Z1", code) for code, _ in expected]


@pytest.mark.parametrize(("change", "expected"), _BROKEN)
def test_a_shared_organisation_is_judged_alike(change: Break, expected: Expected) -> None:
    org = _broken(change).org_model
    assert [(f.code, f.params) for f in validate_org(org)] == expected


def test_a_sound_organisation_is_imported() -> None:
    schema = _schema()
    assert validate(schema) == []
    restored = import_bpmn(export_bpmn(schema))
    assert restored.org_model.agents == schema.org_model.agents
    assert restored.org_model.org_units == schema.org_model.org_units


@pytest.mark.parametrize(("change", "expected"), _BROKEN)
def test_a_stored_model_stays_editable_and_is_published_once_repaired(
    change: Break, expected: Expected
) -> None:
    stored = _broken(change)
    edited = add_role(stored, "Leitung", role_id="lt")
    assert "lt" in edited.org_model.roles
    with pytest.raises(CorrectnessError) as refused:
        release(edited)
    assert [f.code for f in refused.value.findings] == [code for code, _ in expected]

    repaired = update_agent(edited, "erika", role_ids=["sb"], org_unit_id="einkauf")
    repaired = set_org_unit_parent(repaired, "haus", None)
    assert validate(repaired) == []
    release(repaired)


def test_the_reference_holds_back_no_other_finding() -> None:
    """A step without performers is reported beside it, and still not addable."""

    schema = _broken(_unit)
    [step] = schema.staff_rules
    nobody = StaffRule(kind=StaffRuleKind.ORG_UNIT, ref="haus")
    with pytest.raises(CorrectnessError) as refused:
        assign_staff_rule(schema, step, nobody)
    assert [f.code for f in refused.value.findings] == ["Z2.nobody"]


@pytest.mark.parametrize(("change", "expected"), _BROKEN)
def test_running_cases_move_to_a_model_stored_before_the_rule(
    change: Break, expected: Expected
) -> None:
    assert {code for code, _ in expected} <= RUNTIME_SAFE_OLD_FINDINGS
    first = release(_schema())
    second = release(new_revision(first))
    case = instantiate(first)
    stored = second.model_copy(deep=True)
    change(stored.org_model)
    assert [f.code for f in validate(stored)] == [code for code, _ in expected]
    assert check_migration(case, first, stored) == []


@pytest.mark.parametrize(("change", "expected"), _BROKEN)
def test_work_is_assigned_as_if_the_reference_were_not_there(
    change: Break, expected: Expected
) -> None:
    schema = add_agent(_schema(), "Leiterin", agent_id="chefin")
    schema = set_org_unit_manager(schema, "haus", "chefin")
    [first] = schema.staff_rules
    schema = serial_insert(schema, "Freigeben", first)
    second = next(n.id for n in schema.nodes.values() if n.label == "Freigeben")
    schema = assign_staff_rule(
        schema, second, StaffRule(kind=StaffRuleKind.NODE_PERFORMING_AGENT_SUPERVISOR, ref=first)
    )
    case = instantiate(release(schema))
    case.performed_by[first] = "erika"
    assert eligible_agents(schema, second, case) == {"chefin"}

    stored = schema.model_copy(deep=True)
    change(stored.org_model)
    assert eligible_agents(stored, first, case) == {"erika"}
    # Without her department nobody is above Erika.
    lost = stored.org_model.agents["erika"].org_unit_id == "weg"
    assert eligible_agents(stored, second, case) == (set() if lost else {"chefin"})
    stored.org_model.org_units["haus"].manager_id = None
    assert eligible_agents(stored, second, case) == set()  # the search ends


def test_circles_in_a_hierarchy_are_found_as_defined() -> None:
    """Per department the first one its way up meets twice, in one pass."""

    rng = random.Random(3)
    for _ in range(500):
        names = [f"u{i}" for i in range(rng.randint(1, 12))]
        units = {
            n: OrgUnit(id=n, name=n, parent_id=rng.choice([None, "weg", *names, *names]))
            for n in names
        }
        expected = []
        for start in names:
            seen: set[str] = set()
            current: str | None = start
            while current in units and current not in seen:
                seen.add(current)
                current = units[current].parent_id
            if current in seen:
                expected.append(current)
        assert [f.params["unit"] for f in hierarchy_findings(OrgModel(org_units=units))] == expected


def test_a_deep_hierarchy_is_walked_once() -> None:
    size = 20_000
    units = {
        f"u{i}": OrgUnit(id=f"u{i}", name="u", parent_id=f"u{i + 1}" if i + 1 < size else None)
        for i in range(size)
    }
    assert list(hierarchy_findings(OrgModel(org_units=units))) == []
