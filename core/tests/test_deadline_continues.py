# SPDX-License-Identifier: BUSL-1.1
"""The deadline of a step runs through whatever its worker does with it.

A step has one processing deadline per activation. It begins with the first
claim and continues when the owner puts the task back and somebody claims it
again, and when the owner restarts a step they reported as a problem: due
instant, worklist band and escalation stay where they were.

A new deadline begins only with a new activation of the step (the next round
of a loop) or when the supervision steps in (returns or restarts a step held
by somebody else).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sql_backed_api import use_sql_backend
from web_vm import needs_node, run_app_js

import procworks.api as api_module
from procworks import (
    DataType,
    StaffRule,
    StaffRuleKind,
    TimeConstraint,
    add_agent,
    add_data_element,
    add_role,
    assign_staff_rule,
    create_empty_schema,
    insert_loop,
    release,
    set_time_constraint,
    worklist_priority,
)
from procworks.api import app
from procworks.model import ProcessInstance

client = TestClient(app)

HOUR = 3600.0
#: The step is ready (and first claimed) this long before "now".
AGO = timedelta(minutes=55)


@pytest.fixture(autouse=True)
def _leave_no_overdue_case_behind() -> Iterator[None]:
    """The sweep looks at every stored case; later tests count what it fires."""

    yield
    api_module._instances.clear()


def _post(path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    resp = client.post(path, json=body or {})
    assert resp.status_code in (200, 201), resp.text
    return resp.json()  # type: ignore[no-any-return]


def _act(iid: str, act: str, node: str, agent: str | None = "anna", **extra: Any) -> dict[str, Any]:
    """One worklist act; ``agent=None`` acts as the supervision."""

    body = {"node_id": node, **extra}
    if agent is not None:
        body["agent_id"] = agent
    return _post(f"/instances/{iid}/{act}", body)


def _case(**constraint: Any) -> tuple[str, str]:
    """A running case at "Prüfen" (anna, bernd), one hour to work, then the lead is told.

    :param constraint: further fields of the time constraint.
    :returns: ``(instance id, node id)``.
    """

    sid = _post("/schemas", {"name": "Frist läuft durch"})["id"]
    for role in ("sb", "leitung"):
        _post(f"/schemas/{sid}/roles", {"name": role, "role_id": role})
    for agent, role in (("anna", "sb"), ("bernd", "sb"), ("chef", "leitung")):
        _post(f"/schemas/{sid}/agents", {"name": agent, "agent_id": agent, "role_ids": [role]})
    schema = _post(f"/schemas/{sid}/serial-insert", {"label": "Prüfen", "after_node_id": "start"})
    node = next(n["id"] for n in schema["nodes"].values() if n["label"] == "Prüfen")
    _post(f"/schemas/{sid}/staff-rule", {"node_id": node, "rule": {"kind": "ROLE", "ref": "sb"}})
    _post(
        f"/schemas/{sid}/time-constraint",
        {"node_id": node, "constraint": {"max_duration_seconds": HOUR, **constraint}},
    )
    stage = {"after_seconds": 0, "kind": "HIERARCHICAL", "rule": {"kind": "ROLE", "ref": "leitung"}}
    _post(f"/schemas/{sid}/escalation-policy", {"node_id": node, "policy": {"stages": [stage]}})
    _post(f"/schemas/{sid}/release")
    return _post(f"/schemas/{sid}/instances")["id"], node


def _stored(iid: str) -> ProcessInstance:
    instance = api_module._instances.get(iid)
    assert instance is not None
    return instance


def _backdate(iid: str, node: str, by: timedelta = AGO) -> None:
    """Let the step have become ready (and been claimed) ``by`` earlier."""

    instance = _stored(iid)
    for stamps in (instance.node_activated_at, instance.node_claimed_at):
        if node in stamps:
            stamps[node] -= by
    api_module._instances.put(instance)


def _task(iid: str, node: str) -> dict[str, Any]:
    return next(t for t in client.get(f"/instances/{iid}/tasks").json() if t["node_id"] == node)


def _due(iid: str, node: str) -> datetime:
    return datetime.fromisoformat(_task(iid, node)["due_at"])


def _fired(iid: str, node: str, at: datetime) -> int:
    """The escalation stages fired once the timer has run at ``at``."""

    api_module._escalation_sweep(now=at)
    return _stored(iid).escalated_stages.get(node, 0)


# --- the worker's own acts keep the deadline ------------------------------


@pytest.mark.parametrize("next_owner", ["anna", "bernd"])
def test_a_returned_and_reclaimed_step_keeps_its_deadline(next_owner: str) -> None:
    iid, node = _case()
    _act(iid, "claim", node)
    _backdate(iid, node)
    due = _due(iid, node)

    _act(iid, "return", node)
    before_claim = datetime.now(UTC)
    _act(iid, "claim", node, next_owner)

    task = _task(iid, node)
    assert datetime.fromisoformat(task["due_at"]) == due
    assert task["time_criticality"] == "AT_RISK"
    # Who holds the task since when stays the plain truth of this claim.
    assert task["claimed_by"] == next_owner
    assert datetime.fromisoformat(task["claimed_at"]) >= before_claim
    assert _fired(iid, node, due - timedelta(seconds=1)) == 0
    assert _fired(iid, node, due + timedelta(seconds=1)) == 1


def test_any_number_of_returns_keeps_the_deadline() -> None:
    iid, node = _case()
    _act(iid, "claim", node)
    _backdate(iid, node)
    due = _due(iid, node)

    for _ in range(3):
        _act(iid, "return", node)
        _act(iid, "start", node)  # starting claims on the way

    assert _due(iid, node) == due


def test_the_owners_own_restart_keeps_the_deadline() -> None:
    iid, node = _case()
    _act(iid, "claim", node)
    _backdate(iid, node)
    due = _due(iid, node)
    ready = _stored(iid).node_activated_at[node]

    _act(iid, "fail", node, reason="Unterlagen fehlen")
    after = _act(iid, "reset", node)

    # A fresh offer to everybody eligible, on the clock of the same activation.
    assert (after["node_states"][node], after["claimed_by"], after["node_details"]) == (
        "ACTIVATED", {}, {},
    )
    assert _stored(iid).node_activated_at[node] == ready
    assert _due(iid, node) == ready + timedelta(seconds=HOUR)
    _act(iid, "claim", node, "bernd")
    assert _due(iid, node) == due
    assert _fired(iid, node, due + timedelta(seconds=1)) == 1


def test_a_fired_stage_stays_fired_over_the_owners_own_restart() -> None:
    """The lead is told once per activation, not again after every restart."""

    iid, node = _case()
    _act(iid, "claim", node)
    late = _due(iid, node) + timedelta(seconds=1)
    assert _fired(iid, node, late) == 1

    _act(iid, "fail", node, reason="Unterlagen fehlen")
    after = _act(iid, "reset", node)

    assert after["escalated_stages"] == {node: 1}
    _fired(iid, node, late)
    events = [e["event_type"] for e in client.get(f"/instances/{iid}/audit").json()]
    assert events.count("TASK_ESCALATED") == 1


def test_a_returned_task_nobody_holds_is_due_by_its_reaction_time() -> None:
    """Unclaimed, the offer is measured from its activation -- as before."""

    iid, node = _case(target_lead_seconds=60)
    ready = _stored(iid).node_activated_at[node]
    _act(iid, "claim", node)
    assert _due(iid, node) > ready + timedelta(seconds=HOUR - 1)

    _act(iid, "return", node)

    assert _due(iid, node) == ready + timedelta(seconds=60)


# --- net time: a modelled pause credit is not lost with the return --------


@pytest.mark.parametrize("opted_in", [True, False], ids=["netto", "brutto"])
def test_a_return_keeps_exactly_the_modelled_pause_credit(opted_in: bool) -> None:
    iid, node = _case(pause_stops_clock=opted_in)
    _act(iid, "claim", node)
    _backdate(iid, node, timedelta(hours=5))
    started = _stored(iid).node_claimed_at[node]
    # One closed pause of an hour, and one that has been running for two.
    _act(iid, "suspend", node, reason="Warte auf Rückruf")
    instance = _stored(iid)
    instance.node_paused_seconds[node] = HOUR
    instance.node_suspended_at[node] -= timedelta(hours=2)
    api_module._instances.put(instance)

    _act(iid, "return", node)
    _act(iid, "claim", node, "bernd")

    credit = timedelta(hours=3) if opted_in else timedelta(0)
    expected = started + timedelta(seconds=HOUR) + credit
    assert abs(_due(iid, node) - expected) < timedelta(seconds=30)
    assert _stored(iid).node_paused_seconds == {}


# --- what does begin a new deadline ----------------------------------------


def test_a_return_by_the_supervision_begins_a_new_deadline_with_the_next_claim() -> None:
    iid, node = _case()
    _act(iid, "claim", node)
    _backdate(iid, node)

    _act(iid, "return", node, None)
    asked = datetime.now(UTC)
    _act(iid, "claim", node, "bernd")

    assert _due(iid, node) >= asked + timedelta(seconds=HOUR)
    assert _fired(iid, node, asked + AGO) == 0


def test_a_restart_by_the_supervision_begins_a_new_deadline() -> None:
    iid, node = _case()
    _act(iid, "claim", node)
    _backdate(iid, node)
    assert _fired(iid, node, _due(iid, node) + timedelta(seconds=1)) == 1

    _act(iid, "fail", node, reason="Unterlagen fehlen")
    asked = datetime.now(UTC)
    after = _act(iid, "reset", node, None)

    assert after["escalated_stages"] == {}
    assert datetime.fromisoformat(after["node_activated_at"][node]) >= asked
    _act(iid, "claim", node, "bernd")
    assert _due(iid, node) >= asked + timedelta(seconds=HOUR)
    assert _fired(iid, node, asked + timedelta(seconds=HOUR - 1)) == 0
    assert _fired(iid, node, _due(iid, node) + timedelta(seconds=1)) == 1


def test_the_kept_clock_ends_with_the_activation() -> None:
    """Completed, nothing of the clock is left for a later round of the step."""

    iid, node = _case()
    _act(iid, "claim", node)
    _act(iid, "return", node)
    assert node in _stored(iid).node_processing_since
    _act(iid, "claim", node)

    done = _act(iid, "complete", node)

    assert done["node_processing_since"] == {}


def test_the_next_round_of_a_loop_begins_a_new_deadline() -> None:
    schema = create_empty_schema("Frist je Runde")
    schema = add_role(schema, "sb", role_id="sb")
    schema = add_agent(schema, "anna", role_ids=["sb"], agent_id="anna")
    schema = add_data_element(schema, "nochmal", DataType.BOOLEAN, element_id="nochmal")
    schema = insert_loop(schema, "start", "Nacharbeit", discriminator="nochmal")
    node = next(n.id for n in schema.nodes.values() if n.label == "Nacharbeit")
    schema = assign_staff_rule(schema, node, StaffRule(kind=StaffRuleKind.ROLE, ref="sb"))
    schema = set_time_constraint(schema, node, TimeConstraint(max_duration_seconds=HOUR))
    schema = api_module._store.put(release(schema))
    iid = _post(f"/schemas/{schema.id}/instances")["id"]
    _act(iid, "claim", node)
    _backdate(iid, node)
    first = _due(iid, node)
    _act(iid, "return", node)
    _act(iid, "claim", node)
    assert _due(iid, node) == first

    asked = datetime.now(UTC)
    _act(iid, "complete", node, data={"nochmal": True})

    assert _due(iid, node) >= asked + timedelta(seconds=HOUR)
    _act(iid, "claim", node)
    assert _due(iid, node) >= asked + timedelta(seconds=HOUR)


# --- stored cases -----------------------------------------------------------


def test_a_case_stored_without_the_field_is_read_as_before() -> None:
    iid, node = _case()
    _act(iid, "claim", node)
    document = _stored(iid).model_dump(mode="json")
    del document["node_processing_since"]

    old = ProcessInstance.model_validate(document)

    assert old.node_processing_since == {}
    assert worklist_priority.processing_origins(old) == old.node_claimed_at != {}


def test_the_deadline_continues_on_a_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    use_sql_backend(monkeypatch, tmp_path)
    iid, node = _case()
    _act(iid, "claim", node)
    _backdate(iid, node)
    due = _due(iid, node)

    _act(iid, "return", node)
    _act(iid, "claim", node)
    _act(iid, "fail", node, reason="Unterlagen fehlen")
    _act(iid, "reset", node)
    _act(iid, "claim", node)

    assert _due(iid, node) == due


# --- the web client says what happens to the deadline -----------------------


@needs_node
def test_the_client_words_the_deadline_of_a_restart(tmp_path: Path) -> None:
    """Restarting one's own step keeps the deadline; the supervision renews it."""

    res = run_app_js(
        r"""
const toasts = [];
toast = (kind, title, lines) => { toasts.push((lines || []).join(" ")); };
render = () => {};
respond(() => ({}));
const task = { instance_id: "i", node_id: "n", label: "Prüfen" };
await resetTask(task, "anna");
await resetTask(task, null);
return { toasts };
""",
        tmp_path,
    )
    own, supervision = res["toasts"]
    assert "Die bisherige Frist läuft weiter" in own and "frischer Frist" not in own
    assert "mit frischer Frist" in supervision
