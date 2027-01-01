# SPDX-License-Identifier: BUSL-1.1
"""A refused start or completion has stored nothing.

One engine operation can touch several cases: the one a person starts or
works on, the sub-process children and follow-ups the engine starts for it,
the parents it completes. Whichever of them refuses, the answer 409 stands for
all: no case, no audit event, no delivery, no used-up ``Idempotency-Key``, and
the case that was there before is unchanged. This holds with a database and
with the in-memory stores, on every start path.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sql_backed_api import use_sql_backend
from staffing import TEST_AGENT_ID, staff_via_api

import procworks.api as api_module
from procworks import ExecutionContext, ExecutionError, conditions, instantiate
from procworks.api import app
from procworks.model import ProcessInstance
from procworks.store import InMemoryInstanceStore

client = TestClient(app, raise_server_exceptions=False)

_REFUSES = "1/0 > 1"


@pytest.fixture(params=["memory", "sql"], autouse=True)
def _either_store(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every test runs on the in-memory stores and on a fresh database."""

    if request.param == "sql":
        use_sql_backend(monkeypatch, tmp_path)


def _model(name: str, *, step: str | None = None, child: str | None = None) -> str:
    """A draft: optionally one human step, then optionally a sub-process."""

    sid = str(client.post("/schemas", json={"name": name}).json()["id"])
    after = "start"
    if step is not None:
        res = client.post(
            f"/schemas/{sid}/serial-insert", json={"label": step, "after_node_id": after}
        )
        assert res.status_code == 200, res.text
        after = next(n["id"] for n in res.json()["nodes"].values() if n["label"] == step)
        staff_via_api(client, sid)
    if child is not None:
        res = client.post(
            f"/schemas/{sid}/subprocess",
            json={"label": "Teil", "after_node_id": after, "target_schema_id": child,
                  "target_version": 1},
        )
        assert res.status_code == 200, res.text
    return sid


def _follow(source: str, target: str, condition: str | None = None) -> None:
    """Link ``target`` as a follow-up: on every completion, or on a condition."""

    link: dict[str, Any] = {"target_schema_id": target, "target_version": 1}
    if condition is not None:
        link |= {"trigger": "CONDITIONAL", "condition": condition}
    res = client.post(f"/schemas/{source}/follow-up", json=link)
    assert res.status_code == 200, res.text


def _release(sid: str) -> str:
    res = client.post(f"/schemas/{sid}/release")
    assert res.status_code == 200, res.text
    return sid


def _stored() -> dict[str, Any]:
    """Everything an operation could have left behind."""

    cases = api_module._instances.list_instances()
    return {
        "cases": sorted((case.id, case.model_dump_json()) for case in cases),
        "events": [event.model_dump_json() for event in api_module._audit.list_all()],
        "deliveries": [
            client.get(f"/v1/webhooks/{hook['id']}/deliveries").json()
            for hook in client.get("/v1/webhooks").json()
        ],
        "tasks": client.get("/v1/external-tasks").json(),
    }


def _without_a_step(condition: str) -> str:
    """Completes while it starts; its own follow-up decides."""

    target = _release(_model("Ziel"))
    source = _model("Quelle")
    _follow(source, target, condition)
    return _release(source)


def _after_a_child(condition: str) -> str:
    """Starts and joins a sub-process child before its follow-up decides."""

    target, child = _release(_model("Ziel")), _release(_model("Kind"))
    source = _model("Quelle", child=child)
    _follow(source, target, condition)
    return _release(source)


def _in_the_follow_up(condition: str) -> str:
    """Starts a follow-up, and the follow-up of that one decides."""

    target = _release(_model("Ziel"))
    middle = _model("Mitte")
    _follow(middle, target, condition)
    source = _model("Quelle")
    _follow(source, _release(middle))
    return _release(source)


_SHAPES = {
    "its own follow-up": (_without_a_step, 2),
    "after a child": (_after_a_child, 3),
    "in the follow-up of a follow-up": (_in_the_follow_up, 3),
}


def _start(route: str, schema_id: str, key: str | None = None) -> Any:
    headers = {"Idempotency-Key": key} if key else {}
    path = f"/v1/schemas/{schema_id}/instances" if route == "v1" else (
        f"/schemas/{schema_id}/instances"
    )
    return client.post(path, headers=headers)


@pytest.mark.parametrize("route", ["plain", "v1"])
@pytest.mark.parametrize("shape", list(_SHAPES))
def test_a_refused_start_leaves_nothing_behind(shape: str, route: str) -> None:
    hook = client.post(
        "/v1/webhooks",
        json={"url": "https://hooks.example/in",
              "events": ["instance.started", "instance.completed"]},
    ).json()["id"]
    source = _SHAPES[shape][0](_REFUSES)
    before = _stored()

    for _ in range(3):
        res = _start(route, source)

        assert res.status_code == 409, res.text
        assert res.json()["detail"]["code"] == "EX.follow-up-condition"
    assert _stored() == before
    assert client.delete(f"/v1/webhooks/{hook}").status_code == 204


@pytest.mark.parametrize("route", ["plain", "v1"])
@pytest.mark.parametrize("shape", list(_SHAPES))
def test_the_same_model_starts_with_a_condition_that_holds(shape: str, route: str) -> None:
    build, cases = _SHAPES[shape]
    source = build("1 + 1 == 2")
    known = set(api_module._instances.list_ids())

    res = _start(route, source)

    assert res.status_code == 201, res.text
    new = [i for i in api_module._instances.list_ids() if i not in known]
    assert len(new) == cases
    for case in new:
        assert api_module._instances.get(case).state.value == "COMPLETED"
        events = [e.event_type.value for e in api_module._audit.for_instance(case)]
        assert events.count("INSTANCE_CREATED") == 1
        assert events.count("INSTANCE_COMPLETED") == 1


def _with_many_conditions(condition: str) -> str:
    """Several follow-ups of one case, each with the same condition."""

    target = _release(_model("Ziel"))
    source = _model("Quelle")
    for _ in range(3):
        _follow(source, target, condition)
    return _release(source)


def _with_conditions_along_the_way(condition: str) -> str:
    """One condition in the case, one in its child, one in its follow-up."""

    target = _release(_model("Ziel"))
    child, follow_up = _model("Kind"), _model("Folge")
    _follow(child, target, condition)
    _follow(follow_up, target, condition)
    source = _model("Quelle", child=_release(child))
    _follow(source, _release(follow_up))
    _follow(source, target, condition)
    return _release(source)


@pytest.mark.parametrize("build", [_with_many_conditions, _with_conditions_along_the_way])
def test_all_conditions_of_a_start_share_one_allowance(
    build: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three conditions, room for two: refused like any other condition that
    cannot be evaluated, nothing stored. With room for all, the start succeeds."""

    condition = "1 == 2"
    one = conditions.ConditionBudget()
    conditions.evaluate_condition(condition, {}, one)
    cost = conditions.MAX_OPERATION_WORK - one.left
    source = build(condition)
    before = _stored()

    monkeypatch.setattr(conditions, "MAX_OPERATION_WORK", 3 * cost - 1)
    res = _start("plain", source)
    assert res.status_code == 409, res.text
    assert res.json()["detail"]["code"] == "EX.follow-up-condition"
    assert "steps together" in res.json()["detail"]["message"]
    assert _stored() == before

    monkeypatch.setattr(conditions, "MAX_OPERATION_WORK", 3 * cost)
    for _ in range(2):  # every operation starts with the full allowance
        res = _start("plain", source)
        assert res.status_code == 201, res.text


def test_a_refused_start_does_not_use_up_its_idempotency_key() -> None:
    refused, working = _without_a_step(_REFUSES), _without_a_step("1 > 2")

    for _ in range(2):  # refused anew each time, not replayed
        res = _start("v1", refused, key="schluessel-1")
        assert res.status_code == 409
        assert res.json()["detail"]["code"] == "EX.follow-up-condition"

    res = _start("v1", working, key="schluessel-1")
    assert res.status_code == 201, res.text
    assert res.json()["schema_id"] == working


def test_a_completion_refused_by_the_parent_leaves_child_and_parent_unchanged() -> None:
    """The step of a child finishes the child and its parent; the follow-up of
    the parent refuses -- the step stays in work and nothing is recorded."""

    target = _release(_model("Ziel"))
    parent = _model("Eltern", child=_release(_model("Kind", step="Kindschritt")))
    _follow(parent, target, _REFUSES)
    started = _start("plain", _release(parent))
    assert started.status_code == 201, started.text
    [child] = started.json()["child_instances"].values()
    [step] = [
        node for node, state in client.get(f"/instances/{child}").json()["node_states"].items()
        if state == "ACTIVATED"
    ]
    action = {"node_id": step, "agent_id": TEST_AGENT_ID}
    assert client.post(f"/instances/{child}/start", json=action).status_code == 200
    before = _stored()

    res = client.post(f"/instances/{child}/complete", json=action)

    assert res.status_code == 409, res.text
    assert res.json()["detail"]["code"] == "EX.follow-up-condition"
    assert _stored() == before
    assert client.get(f"/instances/{child}").json()["node_states"][step] == "RUNNING"


def test_the_engine_reports_a_started_case_only_when_everything_is_stored() -> None:
    """The observer learns of a started case once the whole operation stands:
    it finds every case in the store, and after a refusal it is never called."""

    store = InMemoryInstanceStore()
    seen: list[tuple[str, str, int]] = []

    def observe(spawned: ProcessInstance, origin: ProcessInstance) -> None:
        assert store.get(spawned.id) is not None and store.get(origin.id) is not None
        seen.append((spawned.schema_id, origin.schema_id, len(store.list_ids())))

    context = ExecutionContext(api_module._resolver, store, on_spawn=observe)
    refused = api_module._store.get(_after_a_child(_REFUSES))
    holds = api_module._store.get(_after_a_child("1 < 2"))
    assert refused is not None and holds is not None

    with pytest.raises(ExecutionError) as exc:
        instantiate(refused, context=context)
    assert exc.value.code == "EX.follow-up-condition"
    assert store.list_ids() == [] and seen == []

    case = instantiate(holds, context=context)
    assert store.list_ids()[0] == case.id
    assert [origin for _spawned, origin, _count in seen] == [holds.id, holds.id]
    assert {count for *_ids, count in seen} == {3}
