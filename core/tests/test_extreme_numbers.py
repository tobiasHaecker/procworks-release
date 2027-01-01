# SPDX-License-Identifier: BUSL-1.1
"""Any number the model accepts gives an answer, never an error.

A whole number has no upper limit in the model, and a model stored before a
bound existed may carry any time value. ``validate()`` answers with findings
for all of them -- so an operation or an import answers 422, not 500 -- and
such a stored model takes neither the worklists nor the escalation of the
other cases down.
"""

from __future__ import annotations

import sys
import types
import typing
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from planted import plant
from pydantic import BaseModel
from test_escalation_sweep_isolation import _own_memory_cases

import procworks.api as api_module
from procworks import (
    CorrectnessError,
    DataType,
    StaffRule,
    StaffRuleKind,
    add_agent,
    add_data_element,
    assign_staff_rule,
    create_empty_schema,
    export_bpmn,
    insert_loop,
    model_report,
    set_deadline,
    set_loop_decision,
    set_time_constraint,
    validate,
)
from procworks.model import (
    AutomationKind,
    EscalationKind,
    EscalationPolicy,
    EscalationStage,
    FollowUpLink,
    Form,
    FormField,
    LifecycleState,
    LoopCell,
    ProcessSchema,
    ServiceBinding,
    SubProcessBinding,
    TimeConstraint,
    WidgetKind,
    XorBranch,
    XorDecision,
    XorDecisionKind,
)
from procworks.validator import ValidationFinding

client = TestClient(api_module.app, raise_server_exceptions=False)

#: The first whole number no float can hold; the one before still can.
_TOO_LARGE = 2**1024 - 2**970
#: More digits than Python writes; only a caller of the library can pass it.
_UNWRITABLE = 10**5000
_LARGEST = sys.float_info.max


def _step(schema: ProcessSchema, label: str) -> str:
    return next(n.id for n in schema.nodes.values() if n.label == label)


def _looping(seconds: float | None = 5, deadline: float | None = None) -> ProcessSchema:
    """A step in a loop that may take ``seconds`` a round."""

    schema = add_data_element(create_empty_schema("Zahlen"), "Nochmal", DataType.BOOLEAN, "d")
    schema = insert_loop(schema, "start", "Prüfen", discriminator="d", max_iterations=2)
    if seconds is not None:
        schema = set_time_constraint(
            schema, _step(schema, "Prüfen"), TimeConstraint(max_duration_seconds=seconds)
        )
    return schema if deadline is None else set_deadline(schema, deadline)


def _bounded(schema: ProcessSchema, rounds: int) -> ProcessSchema:
    """The same model with every loop bounded to ``rounds``, unchecked."""

    changed = schema.model_copy(deep=True)
    for decision in changed.loop_decisions.values():
        decision.max_iterations = rounds
    return changed


def _told(findings: list[ValidationFinding]) -> list[tuple[str | None, dict[str, str]]]:
    return [(f.code, f.params) for f in findings]


# --- how often a loop repeats, in time ----------------------------------------


def test_the_bound_is_charged_exactly_up_to_the_deadline() -> None:
    schema = _looping(5, 100)
    assert validate(_bounded(schema, 20)) == []
    assert _told(validate(_bounded(schema, 21))) == [
        ("T2.deadline", {"critical": "105", "deadline": "100"})
    ]


@pytest.mark.parametrize(
    "rounds",
    [10**300, _TOO_LARGE, _TOO_LARGE + 1, 10**400, _UNWRITABLE],
    ids=["product-fits", "last-to-compute", "first-too-large", "e400", "e5000"],
)
def test_a_loop_beyond_every_deadline_is_a_finding(rounds: int) -> None:
    [finding] = validate(_bounded(_looping(5, 100), rounds))
    assert finding.code == "T2.deadline"
    # The client shows the value as a number, so it is always a finite one.
    assert 100 < float(finding.params["critical"]) <= float(f"{_LARGEST:g}")


@pytest.mark.parametrize("seconds", [None, 0.0], ids=["no-time", "zero-seconds"])
def test_rounds_that_take_no_time_fit_every_deadline(seconds: float | None) -> None:
    schema = _looping(seconds, 0.0)
    for rounds in (2, _TOO_LARGE, _TOO_LARGE + 1, 10**400):
        assert validate(_bounded(schema, rounds)) == []


def test_a_huge_count_of_tiny_times_is_still_calculated() -> None:
    schema = _looping(5e-324, 100)
    assert validate(_bounded(schema, 10**320)) == []  # 0.0005 s
    assert [f.code for f in validate(_bounded(schema, 10**400))] == ["T2.deadline"]


def test_nested_loops_multiply_beyond_every_number() -> None:
    schema = add_data_element(_looping(5, 100), "Innen", DataType.BOOLEAN, "e")
    schema = insert_loop(
        schema, _step(schema, "Prüfen"), "Innen", discriminator="e", max_iterations=2
    )
    schema = set_time_constraint(
        schema, _step(schema, "Innen"), TimeConstraint(max_duration_seconds=1)
    )
    assert validate(schema) == []
    for rounds in (10**200, 10**400):
        [finding] = validate(_bounded(schema, rounds))
        assert (finding.code, finding.params["critical"]) == ("T2.deadline", f"{_LARGEST:g}")


@pytest.mark.parametrize(
    ("rounds", "told"),
    [(1, "1"), (0, "0"), (-(10**400), str(-(10**400))), (-_UNWRITABLE, "-10^5000")],
    ids=["one", "zero", "negative", "negative-unwritable"],
)
def test_a_bound_without_a_repetition_is_a_finding(rounds: int, told: str) -> None:
    findings = validate(_bounded(_looping(5, 100), rounds))
    assert _told(findings) == [("K6.max-iterations", {"value": told})]


# --- over the API ---------------------------------------------------------------


def _refused(answer: Any) -> list[str]:
    assert answer.status_code == 422, answer.text[:300]
    return [f["code"] for f in answer.json()["detail"]["findings"]]


@pytest.mark.parametrize(
    "rounds", [_TOO_LARGE + 1, 10**400, 10**4299], ids=["first-too-large", "e400", "e4299"]
)
def test_operations_and_import_refuse_it_with_the_finding(rounds: int) -> None:
    schema = plant(api_module._store, _looping(5, 100))
    [end] = schema.loop_decisions
    path = f"/schemas/{schema.id}"
    decision = {"node_id": end, "discriminator": "d", "max_iterations": rounds}
    assert _refused(client.post(f"{path}/loop-decision", json=decision)) == ["T2.deadline"]

    unlimited = plant(api_module._store, _bounded(_looping(5), rounds))
    path = f"/schemas/{unlimited.id}"
    assert client.get(f"{path}/validation").json()["correct"] is True
    assert _refused(client.post(f"{path}/deadline", json={"deadline_seconds": 9})) == [
        "T2.deadline"
    ]

    document = export_bpmn(_bounded(schema, rounds))
    assert _refused(client.post("/bpmn-import", json={"xml": document})) == ["T2.deadline"]


def test_the_operation_is_refused_for_a_library_caller_too() -> None:
    schema = _looping(5, 100)
    [end] = schema.loop_decisions
    with pytest.raises(CorrectnessError) as refused:
        set_loop_decision(schema, end, discriminator="d", max_iterations=_UNWRITABLE)
    assert [f.code for f in refused.value.findings] == ["T2.deadline"]


# --- every number of the model --------------------------------------------------

_WHOLE = (0, -1, 10**400, -(10**400), _UNWRITABLE, -_UNWRITABLE)
_REAL = (0.0, -1.0, 5e-324, 1e19, _LARGEST, -_LARGEST, float("inf"), float("-inf"), float("nan"))


def _number_kind(annotation: Any) -> type | None:
    """``int``/``float`` for a field that holds such a number, also optional."""

    parts = typing.get_args(annotation) or (annotation,)
    return next((kind for kind in (float, int) if kind in parts), None)


def _numbers(value: Any) -> Iterator[tuple[str, BaseModel, str, type]]:
    """Every number field in a model tree: its name, its owner, its kind."""

    if isinstance(value, BaseModel):
        for name, info in type(value).model_fields.items():
            kind = _number_kind(info.annotation)
            if kind is None:
                yield from _numbers(getattr(value, name))
            else:
                yield f"{type(value).__name__}.{name}", value, name, kind
    elif isinstance(value, dict | list):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _numbers(item)


def _declared(model: type[BaseModel], seen: set[type]) -> Iterator[str]:
    """The number fields a schema can hold at all, by the declared types."""

    if model in seen:
        return
    seen.add(model)

    def nested(annotation: Any) -> Iterator[str]:
        if isinstance(annotation, type) and not isinstance(annotation, types.GenericAlias):
            if issubclass(annotation, BaseModel):
                yield from _declared(annotation, seen)
        for part in typing.get_args(annotation):
            yield from nested(part)

    for name, info in model.model_fields.items():
        if _number_kind(info.annotation) is not None:
            yield f"{model.__name__}.{name}"
        else:
            yield from nested(info.annotation)


def _with_every_number() -> ProcessSchema:
    """A model that holds each kind of number at least once (it need not be valid)."""

    schema = _looping(5, 100)
    step = _step(schema, "Prüfen")
    schema = add_data_element(schema, "Betrag", DataType.FLOAT, "z").model_copy(deep=True)
    rule = StaffRule(kind=StaffRuleKind.AGENT, ref="g")
    stage = EscalationStage(after_seconds=1, kind=EscalationKind.FUNCTIONAL, rule=rule)
    schema.time_constraints[step].target_lead_seconds = 3
    schema.escalation_policies[step] = EscalationPolicy(stages=[stage])
    field = FormField(
        id="f", element_id="z", label="Z", widget=WidgetKind.NUMBER,
        min_value=1, max_value=2, max_length=3,
    )
    schema.forms[step] = Form(node_id=step, fields=[field])
    schema.service_bindings[step] = ServiceBinding(
        node_id=step, name="P", automation=AutomationKind.EXTERNAL_TASK, topic="t"
    )
    schema.sub_process_bindings[step] = SubProcessBinding(
        node_id=step, target_schema_id="t", target_version=1
    )
    schema.follow_up_links.append(FollowUpLink(id="f", target_schema_id="t", target_version=1))
    schema.xor_decisions[step] = XorDecision(
        discriminator="z",
        kind=XorDecisionKind.THRESHOLD,
        branches=[XorBranch(target=step, upper=1), XorBranch(target="end")],
    )
    for decision in schema.loop_decisions.values():
        decision.cells.append(LoopCell(upper=1, repeat=True))
    return schema


def test_the_model_below_holds_every_number_a_schema_can_hold() -> None:
    """A new number field belongs into ``_with_every_number``."""

    held = {name for name, *_ in _numbers(_with_every_number())}
    assert held == set(_declared(ProcessSchema, set()))


def test_every_number_the_model_accepts_gives_findings() -> None:
    places = [name for name, *_ in _numbers(_with_every_number())]
    for place, name in enumerate(places):
        schema = _with_every_number()
        _, owner, field, kind = list(_numbers(schema))[place]
        for value in _WHOLE if kind is int else _REAL:
            setattr(owner, field, value)
            for known in (None, lambda schema_id, version: None):
                findings = validate(schema, known)
                assert findings and all(f.message for f in findings), (name, value)
            model_report(schema)


# --- stored values at runtime ---------------------------------------------------


def _released(schema_id: str) -> tuple[ProcessSchema, str]:
    schema = add_agent(_looping(5, 1000), "Gerda", agent_id="g")
    step = _step(schema, "Prüfen")
    rule = StaffRule(kind=StaffRuleKind.AGENT, ref="g")
    schema = assign_staff_rule(schema, step, rule).model_copy(deep=True)
    schema.id, schema.lifecycle_state = schema_id, LifecycleState.RELEASED
    schema.escalation_policies[step] = EscalationPolicy(
        stages=[EscalationStage(after_seconds=0, kind=EscalationKind.FUNCTIONAL, rule=rule)]
    )
    schema.time_constraints[step].pause_stops_clock = True
    return schema, step


def _waiting_case(schema: ProcessSchema, step: str) -> str:
    """A case of ``schema`` whose step has been open since yesterday."""

    plant(api_module._store, schema)
    started = client.post(f"/schemas/{schema.id}/instances")
    assert started.status_code == 201, started.text[:300]
    case = api_module._instances.get(started.json()["id"])
    assert case is not None
    yesterday = datetime.now(UTC) - timedelta(days=1)
    case.started_at = case.node_activated_at[step] = yesterday
    case.node_paused_seconds[step] = 1e300  # as a paused clock would add
    api_module._instances.put(case)
    return case.id


_PLACES = [
    ("LoopDecision.max_iterations", (10**400, -(10**400))),
    ("TimeConstraint.max_duration_seconds", _REAL),
    ("TimeConstraint.target_lead_seconds", _REAL),
    ("EscalationStage.after_seconds", _REAL),
    ("ProcessSchema.deadline_seconds", _REAL),
]


@pytest.mark.parametrize(("place", "values"), _PLACES, ids=[name for name, _ in _PLACES])
def test_a_stored_number_stops_no_worklist_and_no_escalation(
    place: str, values: tuple[float, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    _own_memory_cases(monkeypatch)
    cases = []
    for number, value in enumerate(values):
        schema, step = _released(f"extrem-{place}-{number}")
        if place == "TimeConstraint.max_duration_seconds":
            schema.time_constraints[step].target_lead_seconds = 1e-300
        else:
            schema.time_constraints[step].target_lead_seconds = 60
        for name, owner, field, _ in list(_numbers(schema)):
            if name == place:
                setattr(owner, field, value)
        cases.append((schema, step, _waiting_case(schema, step)))
    sound, step = _released(f"gesund-{place}")
    sound.time_constraints[step].pause_stops_clock = False
    healthy = _waiting_case(sound, step)

    now = datetime.now(UTC)
    swept = api_module._sweep_escalations(now, None)
    assert swept.skipped == 0
    kept = api_module._instances.get(healthy)
    assert kept is not None and kept.escalated_stages == {step: 1}

    tasks = client.get("/agents/g/tasks")
    assert tasks.status_code == 200, tasks.text[:300]
    assert {t["instance_id"] for t in tasks.json()} == {healthy, *(case for *_, case in cases)}
    for path in ("tasks", "instances", "kpis", "unstaffed", "process-map"):
        assert client.get(f"/monitoring/{path}").status_code == 200, path
    for schema, step, case in cases:
        for path in ("validation", "metrics"):
            assert client.get(f"/schemas/{schema.id}/{path}").status_code == 200, path
        walked = client.post(f"/schemas/{schema.id}/simulate", json={"data": {"d": True}})
        assert walked.status_code == 200, walked.text[:300]
        claimed = client.post(f"/instances/{case}/claim", json={"node_id": step, "agent_id": "g"})
        assert claimed.status_code == 200, claimed.text[:300]
        done = client.post(
            f"/instances/{case}/complete",
            json={"node_id": step, "agent_id": "g", "data": {"d": True}},
        )
        assert done.status_code == 200, done.text[:300]
    assert client.get("/agents/g/tasks").status_code == 200
    assert api_module._sweep_escalations(now + timedelta(days=9), None).skipped == 0


def test_a_huge_bound_lets_the_loop_repeat_and_end(monkeypatch: pytest.MonkeyPatch) -> None:
    _own_memory_cases(monkeypatch)
    schema, step = _released("extrem-schleife")
    case = _waiting_case(_bounded(schema, 10**400), step)
    for again, state in ((True, "RUNNING"), (True, "RUNNING"), (False, "COMPLETED")):
        body = {"node_id": step, "agent_id": "g", "data": {"d": again}}
        assert client.post(f"/instances/{case}/claim", json=body).status_code == 200
        done = client.post(f"/instances/{case}/complete", json=body)
        assert (done.status_code, done.json()["state"]) == (200, state)
