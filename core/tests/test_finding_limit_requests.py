# SPDX-License-Identifier: BUSL-1.1
"""No request answers with more findings than a refusal lists.

One small edit can add a finding for every pair of a step and a filter of a
large model, one change of a shared organisation for every step and person of
every linked process, and a request with values one for every key it names.
The answer lists the first ones and says so -- and stays a refusal (422), the
stored state unchanged. Only reading a stored model shows everything.

The check itself: ``test_finding_limit.py``.
"""

from __future__ import annotations

import itertools
from typing import Any

import pytest
from fastapi.testclient import TestClient

import procworks.api as api_module
from procworks import (
    MailBinding,
    ProcessSchema,
    StaffRule,
    StaffRuleKind,
    api,
    validate,
    validator,
)
from procworks.migration import (
    MAX_REPORT_FINDINGS,
    check_migration,
    draft_test_findings,
    findings_per_case,
)
from procworks.model import InstanceState, LifecycleState, NodeState, OrgModel, ProcessInstance
from procworks.store import InMemoryOrgStore, InMemorySchemaStore
from procworks.validator import completion_value_findings

MORE = "VALIDATION.more-findings"
client = TestClient(api_module.app)
_ids = (f"limit_{n}" for n in itertools.count(1))


@pytest.fixture(autouse=True)
def _own_stores(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "_store", InMemorySchemaStore())
    monkeypatch.setattr(api, "_org_store", InMemoryOrgStore())


def _steps(count: int, **more: Any) -> ProcessSchema:
    """A stored chain ``s -> a0 .. -> e``."""

    ids = [f"a{i}" for i in range(count)]
    nodes = {"s": "START", **dict.fromkeys(ids, "ACTIVITY"), "e": "END"}
    schema = ProcessSchema.model_validate(
        {
            "id": next(_ids),
            "name": "m",
            "nodes": {n: {"id": n, "type": kind, "label": n} for n, kind in nodes.items()},
            "edges": [{"source": a, "target": b} for a, b in itertools.pairwise(nodes)],
            **more,
        }
    )
    api._store.put(schema)
    return schema


def _organisation(agents: int, **person: Any) -> dict[str, Any]:
    people = {f"p{i}": {"id": f"p{i}", "name": f"p{i}", **person} for i in range(agents)}
    holder = {"id": "o", "name": "o", "role_ids": ["r"], "email": "o@example.org"}
    return {"roles": {"r": {"id": "r", "name": "r"}}, "agents": {"o": holder, **people}}


def _written_by_the_first_step(k: int, **more: Any) -> ProcessSchema:
    """``k`` steps read an external element whose ``k`` filters use what ``a0`` writes."""

    filters = [
        {"column": "id", "column_type": "STRING", "operator": "EQ", "key_element_id": "key"}
    ] * k
    select = {"connector_id": "c", "entity": "t", "column": "x", "column_type": "STRING"}
    schema = _steps(
        k + 1,
        connectors={"c": {"id": "c", "name": "c", "kind": "MS_SQL"}},
        data_elements={
            "key": {"id": "key", "name": "key", "data_type": "STRING"},
            "x": {
                "id": "x", "name": "x", "data_type": "STRING", "source": "EXTERNAL",
                "select": {**select, "filters": filters, "unique_column": "id"},
            },
        },
        data_accesses=[
            {"node_id": "a0", "element_id": "key", "mode": "WRITE"},
            *({"node_id": f"a{i}", "element_id": "x", "mode": "READ"} for i in range(1, k + 1)),
        ],
        org_model=_organisation(0),
        staff_rules={f"a{i}": {"kind": "ROLE", "ref": "r"} for i in range(k + 1)},
        **more,
    )
    assert validate(schema) == []
    return schema


def _notified(k: int) -> ProcessSchema:
    """``k`` steps notify whoever has role ``r``; ``k`` persons without an address."""

    schema = _steps(
        k,
        org_model=_organisation(k),
        staff_rules={f"a{i}": {"kind": "ROLE", "ref": "r"} for i in range(k)},
        mail_bindings={f"a{i}": {"subject": "x"} for i in range(k)},
    )
    for i in range(k - 1):
        schema.org_model.agents[f"p{i}"].deputy_id = f"p{i + 1}"
    api._store.put(schema)
    assert validate(schema) == []
    return schema


def _shortened(answer: Any, code: str) -> None:
    """422 with the notice first, then exactly the first 1,000 findings of ``code``."""

    assert answer.status_code == 422, answer.text[:300]
    notice, *listed = answer.json()["detail"]["findings"]
    assert (notice["code"], notice["params"]) == (MORE, {"limit": "1000"})
    assert [f["code"] for f in listed] == [code] * 1_000


def _started(schema: ProcessSchema) -> str:
    """The id of a new case of the released ``schema``."""

    started = client.post(f"/schemas/{schema.id}/instances", json={})
    assert started.status_code == 201, started.text
    return str(started.json()["id"])


@pytest.fixture
def made(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many findings validator and API have made (one entry, counted up)."""

    count, real = [0], validator.ValidationFinding

    def counted(**parts: Any) -> validator.ValidationFinding:
        count[0] += 1
        return real(**parts)

    monkeypatch.setattr(validator, "ValidationFinding", counted)
    monkeypatch.setattr(api, "ValidationFinding", counted)
    return count


# --- edits of a model ------------------------------------------------------


@pytest.mark.parametrize("path", ["nodes/a0", "data-access/a0/key"])
def test_taking_away_what_many_filters_need(path: str, made: list[int]) -> None:
    schema = _written_by_the_first_step(60)  # 3,600 pairs
    _shortened(client.delete(f"/schemas/{schema.id}/{path}"), "C5.source-unset")
    assert made[0] <= 1_300
    assert api._store.get(schema.id) == schema
    assert client.get("/health").status_code == 200


def test_one_deputy_makes_many_persons_possible_recipients(made: list[int]) -> None:
    schema = _notified(60)
    answer = client.post(f"/schemas/{schema.id}/agents/o/deputy", json={"deputy_id": "p0"})
    _shortened(answer, "N3.no-address")
    assert made[0] <= 1_300


def test_one_request_with_very_many_entries(made: list[int]) -> None:
    schema = _steps(1)
    terms = [{"kind": "ROLE", "ref": "x"}] * 3_000
    answer = client.post(
        f"/schemas/{schema.id}/staff-rule",
        json={"node_id": "a0", "rule": {"kind": "OR", "operands": terms}},
    )
    _shortened(answer, "Z1.unknown-role")
    link = {"target_schema_id": "no", "handover_mapping": {f"q{i}": "z" for i in range(3_000)}}
    _shortened(client.post(f"/schemas/{schema.id}/follow-up", json=link), "F2.unknown-source")
    assert made[0] <= 2_600


def test_taking_a_step_out_of_a_running_case(made: list[int]) -> None:
    schema = _written_by_the_first_step(60)
    before = schema.nodes["a0"].model_copy(update={"id": "b", "label": "b"})
    schema.nodes["b"] = before
    schema.edges[0].target = "b"
    schema.edges.append(type(schema.edges[0])(source="b", target="a0"))
    schema.staff_rules["b"] = schema.staff_rules["a1"]
    schema.lifecycle_state = LifecycleState.RELEASED
    api._store.put(schema)
    case = _started(schema)

    answer = client.post(
        f"/instances/{case}/adhoc/delete", json={"node_id": "a0", "reason": "entfällt"}
    )
    _shortened(answer, "C5.source-unset")
    assert made[0] <= 1_300
    stored = api._instances.get(case)
    assert stored is not None and stored.ad_hoc_schema is None


# --- a shared organisation ---------------------------------------------------


def _linked(count: int) -> list[ProcessSchema]:
    """Processes of 40 steps linked to the organisation ``org``, notifying role ``r``."""

    rule = StaffRule(kind=StaffRuleKind.ROLE, ref="r")
    return [
        _steps(
            40,
            org_model_id="org",
            staff_rules={f"a{i}": rule for i in range(40)},
            mail_bindings={f"a{i}": MailBinding(subject="x") for i in range(40)},
        )
        for _ in range(count)
    ]


def test_one_change_of_an_organisation_breaks_many_steps_of_many_processes(
    made: list[int],
) -> None:
    org = OrgModel.model_validate({"id": "org", "name": "O", **_organisation(20)})
    for i in range(19):
        org.agents[f"p{i}"].deputy_id = f"p{i + 1}"
    api._org_store.put(org)
    schemas = _linked(4)  # 800 findings each
    checked: list[str] = []
    real = api.hydrate_org

    def noted(schema: ProcessSchema, resolver: Any) -> ProcessSchema:
        checked.append(schema.id)
        return real(schema, resolver)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(api, "hydrate_org", noted)
        answer = client.post("/org-models/org/agents/o/deputy", json={"deputy_id": "p0"})

    _shortened(answer, "N3.no-address")
    assert answer.json()["detail"]["message"] == "org change would break referencing schemas"
    assert made[0] <= 1_300
    # The second process already fills the list; the others are not asked.
    assert len([s for s in schemas if s.id in checked]) == 2
    stored = api._org_store.get("org")
    assert stored is not None and stored.agents["o"].deputy_id is None


# --- values ----------------------------------------------------------------


@pytest.fixture
def case() -> tuple[str, str]:
    """A running case with one open step that writes ``key``: (schema, case)."""

    schema = _written_by_the_first_step(1, lifecycle_state=LifecycleState.RELEASED)
    return schema.id, _started(schema)


def test_values_for_very_many_unknown_elements(case: tuple[str, str], made: list[int]) -> None:
    schema_id, case_id = case
    unknown = {f"u{i}": 1 for i in range(5_000)}

    set_data = client.put(f"/instances/{case_id}/data", json={"values": unknown, "reason": "r"})
    _shortened(set_data, "D3.unknown-element")
    completed = client.post(
        f"/instances/{case_id}/complete", json={"node_id": "a0", "data": unknown}
    )
    _shortened(completed, "D6.unknown-element")
    simulated = client.post(f"/schemas/{schema_id}/simulate", json={"data": unknown})
    _shortened(simulated, "D3.unknown-element")

    assert made[0] <= 3_100
    stored = api._instances.get(case_id)
    assert stored is not None and stored.data_values == {}


def _masked(count: int) -> ProcessSchema:
    """One step whose mask has ``count`` fields that take at most one character."""

    ids = [f"d{i}" for i in range(count)]
    return _steps(
        1,
        lifecycle_state=LifecycleState.RELEASED,
        data_elements={i: {"id": i, "name": i, "data_type": "STRING"} for i in ids},
        data_accesses=[{"node_id": "a0", "element_id": i, "mode": "WRITE"} for i in ids],
        org_model=_organisation(0),
        staff_rules={"a0": {"kind": "ROLE", "ref": "r"}},
        forms={
            "a0": {
                "node_id": "a0",
                "fields": [
                    {
                        "id": i, "label": i, "element_id": i, "widget": "TEXT",
                        "mode": "WRITE", "max_length": 1,
                    }
                    for i in ids
                ]
            }
        },
    )


def test_values_that_break_very_many_fields_of_a_mask() -> None:
    schema = _masked(1_200)
    case_id = _started(schema)
    values = dict.fromkeys(schema.data_elements, "zu lang")

    set_data = client.put(f"/instances/{case_id}/data", json={"values": values, "reason": "r"})
    _shortened(set_data, "U4.too-long")
    done = client.post(f"/instances/{case_id}/complete", json={"node_id": "a0", "data": values})
    _shortened(done, "U4.too-long")

    # A worker is answered with the first finding, not with the notice.
    case = api._instances.get(case_id)
    assert case is not None
    first = completion_value_findings(schema, "a0", case, dict(values))[0]
    assert (first.code, first.params["field"]) == ("U4.too-long", "d0")


def test_a_few_wrong_values_are_all_named(case: tuple[str, str]) -> None:
    _, case_id = case
    answer = client.put(
        f"/instances/{case_id}/data", json={"values": {"key": 1, "no": 2}, "reason": "r"}
    )
    codes = [f["code"] for f in answer.json()["detail"]["findings"]]
    assert codes == ["D3.wrong-type", "D3.unknown-element"]


# --- cases and models that cannot be used -----------------------------------


def _many_unknown_reads(count: int, **more: Any) -> ProcessSchema:
    reads = [{"node_id": f"a{i}", "element_id": "no", "mode": "READ"} for i in range(count)]
    return _steps(count, data_accesses=reads, **more)


def test_a_test_case_of_a_draft_with_very_many_old_findings(made: list[int]) -> None:
    draft = _many_unknown_reads(1_500)
    _shortened(client.post(f"/schemas/{draft.id}/instances", json={}), "LC.test-incorrect")
    assert made[0] <= 1_100
    assert len(draft_test_findings(draft)) == 1_001


def test_the_view_of_a_stored_model_shows_every_finding() -> None:
    draft = _many_unknown_reads(1_500)
    report = client.get(f"/schemas/{draft.id}/validation").json()
    assert [f["code"] for f in report["findings"]] == ["D4.unknown-element"] * 1_500


@pytest.mark.parametrize(
    ("cases", "each"),
    [(0, 1_000), (1, 1_000), (10, 1_000), (11, 909), (500, 20), (10_000, 1), (99_999, 1)],
)
def test_every_case_of_a_report_gets_the_same_share(cases: int, each: int) -> None:
    assert findings_per_case(cases) == each
    assert cases * each <= max(MAX_REPORT_FINDINGS, cases)


def _cases_of_dropped_steps(cases: int, steps: int) -> tuple[ProcessSchema, ProcessSchema]:
    """Running cases that have passed ``steps`` steps the new version no longer has."""

    kept = {"lifecycle_state": LifecycleState.RELEASED}
    source, target = _steps(steps + 1, **kept), _steps(1, revision_of=None, version=2, **kept)
    target = target.model_copy(update={"revision_of": source.id})
    api._store.put(target)
    states = dict.fromkeys(source.nodes, NodeState.COMPLETED)
    states |= {f"a{steps}": NodeState.ACTIVATED, "e": NodeState.NOT_ACTIVATED}
    for i in range(cases):
        api._instances.put(
            ProcessInstance(
                id=f"{source.id}_case_{i}",
                schema_id=source.id,
                schema_version=1,
                state=InstanceState.RUNNING,
                node_states=states,
            )
        )
    return source, target


def test_a_migration_report_on_many_cases_shares_the_findings_out() -> None:
    source, target = _cases_of_dropped_steps(cases=20, steps=450)
    first = api._instances.get(f"{source.id}_case_0")
    assert first is not None
    complete = check_migration(first, source, target)
    assert len(complete) > 500 and complete[0].code != MORE

    report = client.get(f"/schemas/{target.id}/migration-report").json()["candidates"]
    dry_run = client.post(f"/schemas/{target.id}/migrate-instances", json={}).json()["results"]

    expected = [f.model_dump() for f in complete[:500]]
    assert len(report) == len(dry_run) == 20
    for entry in [*report, *dry_run]:
        notice, *listed = entry["findings"]
        assert (notice["code"], notice["params"]) == (MORE, {"limit": "500"})
        assert listed == expected
    assert {entry["migratable"] for entry in report} == {False}


def test_a_single_case_is_told_the_first_reasons() -> None:
    source, target = _cases_of_dropped_steps(cases=1, steps=1_100)
    case_id = f"{source.id}_case_0"
    check = client.post(
        f"/instances/{case_id}/migration-check", json={"target_schema_id": target.id}
    ).json()
    assert check["migratable"] is False
    assert check["findings"][0]["params"] == {"limit": "1000"}
    assert len(check["findings"]) == 1_001
    moved = client.post(f"/instances/{case_id}/migrate", json={"target_schema_id": target.id})
    assert moved.status_code == 422
    assert moved.json()["detail"]["findings"] == check["findings"]


def test_a_report_on_few_cases_is_complete() -> None:
    _, target = _cases_of_dropped_steps(cases=2, steps=5)
    report = client.get(f"/schemas/{target.id}/migration-report").json()["candidates"]
    assert all(MORE not in [f["code"] for f in entry["findings"]] for entry in report)
    assert all(len(entry["findings"]) >= 5 for entry in report)
