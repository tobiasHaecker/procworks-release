# SPDX-License-Identifier: BUSL-1.1
"""A step that a sub-process hands on is offered like any other step.

When a sub-process ends, the engine moves the waiting case on by itself. The
steps that become ready there start their clock at that moment -- so they have
a due date, a band and an escalation --, announce themselves by the modelled
mail and, if automatic, reach their worker or tool: once each, exactly as if a
step of the same case had been completed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sql_backed_api import use_sql_backend

import procworks.api as api_module
from procworks.api import app

client = TestClient(app)

Json = dict[str, Any]

LEAD = 3600.0


def _post(path: str, **body: object) -> Json:
    """POST that must succeed; returns the answer."""

    response = client.post(path, json=body)
    assert response.status_code in (200, 201), f"{path}: {response.text}"
    return dict(response.json())


def _step(document: Json, label: str) -> str:
    """The id of the step called ``label`` in a schema."""

    return next(i for i, node in document["nodes"].items() if node["label"] == label)


def _draft(name: str) -> str:
    """A draft with the people its steps need; its first step is "Beginn"."""

    schema_id = str(_post("/schemas", name=name)["id"])
    for role, person in (("clerk", "Erika"), ("lead", "Lena")):
        _post(f"/schemas/{schema_id}/roles", name=role, role_id=role)
        email = f"{person.lower()}@example.org"
        body: Json = {"name": person, "role_ids": [role], "agent_id": person, "email": email}
        _post(f"/schemas/{schema_id}/agents", **body)
    _add(schema_id, "start", "Beginn")
    return schema_id


def _add(schema_id: str, after: str, label: str, *, runs: str | None = None) -> str:
    """Append a step: a sub-process of ``runs``, else a person's step.

    A person's step has a lead time, an escalation when it is over, and a mail.
    """

    path = f"/schemas/{schema_id}"
    if runs is not None:
        body: Json = {"label": label, "after_node_id": after, "target_schema_id": runs}
        return _step(_post(f"{path}/subprocess", target_version=1, **body), label)
    model = _post(f"{path}/serial-insert", label=label, after_node_id=after)
    return _attend(schema_id, _step(model, label))


def _attend(schema_id: str, node: str) -> str:
    path = f"/schemas/{schema_id}"
    _post(f"{path}/staff-rule", node_id=node, rule={"kind": "ROLE", "ref": "clerk"})
    _post(f"{path}/time-constraint", node_id=node, constraint={"target_lead_seconds": LEAD})
    stage = {"after_seconds": 0, "kind": "HIERARCHICAL", "rule": {"kind": "ROLE", "ref": "lead"}}
    _post(f"{path}/escalation-policy", node_id=node, policy={"stages": [stage]})
    _post(f"{path}/mail-binding", node_id=node, binding={"subject": "Neue Aufgabe"})
    return node


def _automate(schema_id: str, after: str, label: str, **automation: object) -> str:
    """Append an automatic step driven from outside."""

    path = f"/schemas/{schema_id}"
    model = _post(f"{path}/serial-insert", label=label, after_node_id=after)
    node = _step(model, label)
    _post(f"{path}/service", node_id=node, name=label, automatic=True)
    _post(f"{path}/automation", node_id=node, **automation)
    return node


def _release(schema_id: str) -> str:
    _post(f"/schemas/{schema_id}/release")
    return schema_id


def _child_process() -> str:
    """The sub-process: one person's step."""

    return _release(_draft("Kind"))


def _start(schema_id: str) -> str:
    return str(_post(f"/schemas/{schema_id}/instances")["id"])


def _case(instance_id: str) -> Json:
    return dict(client.get(f"/instances/{instance_id}").json())


def _model(case: Json) -> Json:
    """The model the case runs on: its variant, else the released one."""

    return dict(case["ad_hoc_schema"] or client.get(f"/schemas/{case['schema_id']}").json())


def _do(instance_id: str, label: str = "Beginn", **data: object) -> None:
    """Complete the open step ``label`` of a case."""

    node = _step(_model(_case(instance_id)), label)
    _post(f"/instances/{instance_id}/complete", node_id=node, data=data)


def _child(instance_id: str, label: str = "T") -> str:
    case = _case(instance_id)
    return str(case["child_instances"][_step(_model(case), label)])


def _mails(instance_id: str, label: str) -> list[Any]:
    """The "step is ready" mails queued for the step ``label`` of a case."""

    node = _step(_model(_case(instance_id)), label)
    entries = api_module._mail_outbox_store.list_entries()
    return [
        e
        for e in entries
        if (e.instance_id, e.node_id, e.subject) == (instance_id, node, "Neue Aufgabe")
    ]


def _assert_offered(instance_id: str, label: str, since: datetime, *, mails: int = 1) -> datetime:
    """The step ``label`` was offered just now: clock, due date, band and mail.

    :param since: a moment before the request that made it ready.
    :param mails: how many offers of the step there have been so far.
    :returns: its activation time.
    """

    case = _case(instance_id)
    node = _step(_model(case), label)
    assert case["node_states"][node] == "ACTIVATED"
    assert node in case["node_activated_at"], f"{label}: no activation time"
    ready = datetime.fromisoformat(case["node_activated_at"][node])
    assert since <= ready <= datetime.now(UTC)
    tasks = client.get(f"/instances/{instance_id}/tasks").json()
    task = next(t for t in tasks if t["node_id"] == node)
    assert datetime.fromisoformat(task["due_at"]) == ready + timedelta(seconds=LEAD)
    assert task["time_criticality"] == "ON_TRACK"
    assert len(_mails(instance_id, label)) == mails
    return ready


@pytest.fixture(params=["memory", "sql"])
def backend(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> str:
    """Run the test against the stores in memory and in a database."""

    if request.param == "sql":
        use_sql_backend(monkeypatch, tmp_path)
    return str(request.param)


@pytest.mark.usefixtures("backend")
def test_the_step_behind_a_subprocess_has_its_clock_and_escalates() -> None:
    parent = _draft("Eltern")
    node = _step(client.get(f"/schemas/{parent}").json(), "Beginn")
    _add(parent, _add(parent, node, "T", runs=_child_process()), "N")
    instance = _start(_release(parent))
    _do(instance)
    since = datetime.now(UTC)
    _do(_child(instance))

    ready = _assert_offered(instance, "N", since)
    due = ready + timedelta(seconds=LEAD)
    step = _step(_model(_case(instance)), "N")
    api_module._escalation_sweep(now=due - timedelta(seconds=1))
    assert _case(instance)["escalated_stages"] == {}
    api_module._escalation_sweep(now=due + timedelta(seconds=1))
    assert _case(instance)["escalated_stages"] == {step: 1}

    _do(instance, "N")
    events = client.get(f"/instances/{instance}/audit").json()
    (done,) = [e for e in events if (e["event_type"], e["label"]) == ("ACTIVITY_COMPLETED", "N")]
    assert datetime.fromisoformat(done["detail"]["ready_at"]) == ready
    assert [e["event_type"] for e in events].count("TASK_ESCALATED") == 1


@pytest.mark.usefixtures("backend")
def test_every_level_a_subprocess_ends_offers_its_next_step() -> None:
    """The innermost case ends the middle one, which hands on to the outer one."""

    middle = _draft("Mitte")
    node = _step(client.get(f"/schemas/{middle}").json(), "Beginn")
    _add(middle, node, "T", runs=_child_process())
    outer = _draft("Außen")
    node = _step(client.get(f"/schemas/{outer}").json(), "Beginn")
    _add(outer, _add(outer, node, "T", runs=_release(middle)), "N")
    instance = _start(_release(outer))
    _do(instance)
    _do(_child(instance))
    since = datetime.now(UTC)
    _do(_child(_child(instance)))

    assert _case(_child(instance))["state"] == "COMPLETED"
    _assert_offered(instance, "N", since)


def test_a_join_behind_two_subprocesses_offers_once_and_keeps_other_clocks() -> None:
    child = _child_process()
    parent = _draft("Eltern")
    node = _step(client.get(f"/schemas/{parent}").json(), "Beginn")
    path = f"/schemas/{parent}/parallel-insert"
    model = _post(path, branch_labels=["P", "Q", "R"], after_node_id=node)
    for branch in "PQR":
        _attend(parent, _step(model, branch))
    for branch, label in (("P", "T1"), ("Q", "T2")):
        _add(parent, _step(model, branch), label, runs=child)
    join = next(i for i, n in model["nodes"].items() if n["type"] == "AND_JOIN")
    _add(parent, join, "N")
    instance = _start(_release(parent))
    _do(instance)
    waiting = _case(instance)["node_activated_at"][_step(model, "R")]
    for branch in "PQ":
        _do(instance, branch)

    _do(_child(instance, "T1"))
    assert _case(instance)["node_activated_at"][_step(model, "R")] == waiting
    assert len(_mails(instance, "R")) == 1
    _do(instance, "R")
    since = datetime.now(UTC)
    _do(_child(instance, "T2"))
    _assert_offered(instance, "N", since)


@pytest.mark.usefixtures("backend")
def test_a_round_the_subprocess_ends_starts_the_clock_anew() -> None:
    """Its last step is the sub-process: every round has its own full deadline."""

    parent = _draft("Eltern")
    node = _step(client.get(f"/schemas/{parent}").json(), "Beginn")
    element = {"name": "nochmal", "data_type": "BOOLEAN", "element_id": "nochmal"}
    _post(f"/schemas/{parent}/data-elements", **element)
    body = {"label": "B", "after_node_id": node, "discriminator": "nochmal"}
    body_step = _step(_post(f"/schemas/{parent}/loop-insert", **body), "B")
    _attend(parent, body_step)
    _add(parent, body_step, "T", runs=_child_process())
    instance = _start(_release(parent))
    _do(instance)
    first = _case(instance)["node_activated_at"][body_step]
    _do(instance, "B", nochmal=True)
    since = datetime.now(UTC)
    _do(_child(instance))

    assert _assert_offered(instance, "B", since, mails=2) > datetime.fromisoformat(first)


def test_a_step_added_behind_a_running_subprocess() -> None:
    parent = _draft("Eltern")
    node = _step(client.get(f"/schemas/{parent}").json(), "Beginn")
    _add(parent, _add(parent, node, "T", runs=_child_process()), "N")
    instance = _start(_release(parent))
    _do(instance)
    step = _step(_model(_case(instance)), "T")
    rule = {"kind": "ROLE", "ref": "clerk"}
    body = {"after_node_id": step, "label": "Zusatz", "staff_rule": rule, "reason": "Anlass"}
    _post(f"/instances/{instance}/adhoc/insert", **body)
    since = datetime.now(UTC)
    _do(_child(instance))
    case = _case(instance)
    ready = case["node_activated_at"][_step(_model(case), "Zusatz")]
    assert datetime.fromisoformat(ready) >= since

    since = datetime.now(UTC)
    _do(instance, "Zusatz")
    _assert_offered(instance, "N", since)


@pytest.mark.usefixtures("backend")
@pytest.mark.parametrize("kind", ["EXTERNAL_TASK", "HTTP_PUSH"])
def test_an_automatic_step_behind_a_subprocess_is_handed_out_once(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    pushed: list[Json] = []

    def push(_binding: object, payload: Json) -> bool:
        pushed.append(payload)
        return True

    monkeypatch.setattr(api_module, "_push_external", push)
    topic = f"behind-{kind}"
    how: Json = {"automation": kind, "topic": topic}
    if kind == "HTTP_PUSH":
        api_module._push_endpoints.register(topic, "https://tool.example.com/push", "")
        how = {"automation": kind, "endpoint_ref": topic}
    parent = _draft("Eltern")
    node = _step(client.get(f"/schemas/{parent}").json(), "Beginn")
    node = _add(parent, node, "T", runs=_child_process())
    automatic = _automate(parent, node, "S", **how)
    _add(parent, automatic, "N")
    instance = _start(_release(parent))
    _do(instance)
    _do(_child(instance))

    fetch = {"worker_id": "w", "topics": [topic]}
    for _ in range(2):
        client.post("/v1/external-tasks/fetch-and-lock", json=fetch)
        _start(_release(_draft("Anderer")))  # any further progress drives the pushes again
    (task,) = [
        t for t in api_module._external_tasks.list_tasks() if t.instance_id == instance
    ]
    assert task.node_id == automatic
    assert len([p for p in pushed if p["instance_id"] == instance]) == (kind == "HTTP_PUSH")

    since = datetime.now(UTC)
    report = {"worker_id": task.worker_id, "variables": {}}
    _post(f"/v1/external-tasks/{task.id}/complete", **report)
    _assert_offered(instance, "N", since)


def test_a_last_automatic_step_of_the_subprocess_hands_on_as_well() -> None:
    """The sub-process is ended by a worker, not by a person."""

    child = _draft("Kind")
    node = _step(client.get(f"/schemas/{child}").json(), "Beginn")
    _automate(child, node, "S", automation="EXTERNAL_TASK", topic="ends-the-child")
    parent = _draft("Eltern")
    node = _step(client.get(f"/schemas/{parent}").json(), "Beginn")
    _add(parent, _add(parent, node, "T", runs=_release(child)), "N")
    instance = _start(_release(parent))
    _do(instance)
    _do(_child(instance))
    fetch = {"worker_id": "w", "topics": ["ends-the-child"]}
    (task,) = client.post("/v1/external-tasks/fetch-and-lock", json=fetch).json()
    since = datetime.now(UTC)
    _post(f"/v1/external-tasks/{task['id']}/complete", worker_id="w", variables={})
    _assert_offered(instance, "N", since)


def test_a_test_case_offers_nothing_to_anybody() -> None:
    parent = _draft("Eltern")
    node = _step(client.get(f"/schemas/{parent}").json(), "Beginn")
    _add(parent, _add(parent, node, "T", runs=_child_process()), "N")
    instance = str(_post(f"/schemas/{parent}/instances?test=true")["id"])
    assert _case(instance)["is_test"]
    _do(instance)
    _do(_child(instance))
    case = _case(instance)
    assert case["node_states"][_step(_model(case), "N")] == "ACTIVATED"
    assert _mails(instance, "N") == []
    assert case["node_activated_at"] == {}


def test_a_step_offered_without_a_clock_stays_without_one() -> None:
    """A case from before: its step has no activation time, and none is made up."""

    parent = _draft("Eltern")
    node = _step(client.get(f"/schemas/{parent}").json(), "Beginn")
    path = f"/schemas/{parent}/parallel-insert"
    model = _post(path, branch_labels=["P", "Q"], after_node_id=node)
    child = _child_process()
    for branch, label in (("P", "T1"), ("Q", "T2")):
        _attend(parent, _step(model, branch))
        _add(parent, _add(parent, _step(model, branch), label, runs=child), f"N{label}")
    instance = _start(_release(parent))
    for label in ("Beginn", "P", "Q"):
        _do(instance, label)
    _do(_child(instance, "T1"))
    stored = api_module._instances.get(instance)
    assert stored is not None
    old = _step(_model(_case(instance)), "NT1")
    stored.node_activated_at.pop(old, None)
    api_module._instances.put(stored)

    since = datetime.now(UTC)
    _do(_child(instance, "T2"))
    _assert_offered(instance, "NT2", since)
    assert old not in _case(instance)["node_activated_at"]
    task = next(
        t for t in client.get(f"/instances/{instance}/tasks").json() if t["node_id"] == old
    )
    assert (task["due_at"], task["time_criticality"]) == (None, "NONE")
    api_module._escalation_sweep(now=datetime.now(UTC) + timedelta(days=365))
    assert old not in _case(instance)["escalated_stages"]
    for label in ("NT1", "NT2"):
        _do(instance, label)
    assert _case(instance)["state"] == "COMPLETED"
