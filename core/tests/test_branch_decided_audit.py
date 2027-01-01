# SPDX-License-Identifier: BUSL-1.1
"""Every XOR decision a case passes leaves one ``BRANCH_DECIDED`` in its history.

The event type was defined and translated in the client, but nothing wrote
it: the history showed which step came next, never *why* that branch was
taken. The engine now hands each decision it takes over to the boundary
(``ProcessInstance.unaudited_decisions``); the boundary writes one
``BRANCH_DECIDED`` per decision -- with the chosen branch, the element, its
value and the branch condition -- after the event that triggered the advance,
and empties the hand-over before the instance is stored. Test instances write
nothing; KPIs and the process map ignore the event type.

The same hand-over carries one more decision: a loop the engine leaves because
its bound is reached, although its data still say "repeat", writes one
``LOOP_LIMIT_REACHED`` -- on every path on which the engine moves a case on. The
flow is that of any other exit; only the history tells them apart.
"""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sql_backed_api import use_sql_backend
from staffing import TEST_ROLE_ID, staff_via_api, staffed
from web_vm import needs_node, run_app_js

from procworks import (
    BranchSpec,
    DataType,
    LoopCell,
    ProcessSchema,
    add_data_element,
    assign_service,
    conditional_insert,
    create_empty_schema,
    insert_loop,
    insert_subprocess,
    release,
    serial_insert,
    set_automation,
)
from procworks import api as api_module
from procworks.audit import EventType, compute_kpis, conformance, discover_process_map
from procworks.model import AutomationKind, NodeType

client = TestClient(api_module.app)


def _schema(name: str) -> tuple[str, dict[str, str]]:
    """Draft: Erfassen (writes betrag) → XOR [betrag < 1000: Klein | sonst: Groß] → end.

    Returns the schema id and a label → node id map.
    """

    sid = client.post("/schemas", json={"name": name}).json()["id"]
    schema = client.post(
        f"/schemas/{sid}/serial-insert", json={"label": "Erfassen", "after_node_id": "start"}
    ).json()
    act = next(n["id"] for n in schema["nodes"].values() if n["label"] == "Erfassen")
    client.post(
        f"/schemas/{sid}/data-elements",
        json={"name": "Betrag", "data_type": "INTEGER", "element_id": "betrag"},
    )
    client.post(
        f"/schemas/{sid}/data-access",
        json={"node_id": act, "element_id": "betrag", "mode": "WRITE", "mandatory": True},
    )
    split = client.post(
        f"/schemas/{sid}/conditional-insert",
        json={
            "after_node_id": act,
            "discriminator": "betrag",
            "branches": [{"label": "Klein", "upper": 1000}, {"label": "Groß"}],
        },
    )
    assert split.status_code == 200, split.text
    staff_via_api(client, sid)
    nodes = client.get(f"/schemas/{sid}").json()["nodes"]
    ids = {n.get("label") or n["type"]: nid for nid, n in nodes.items()}
    return sid, ids


def _branch_events(iid: str) -> list[dict[str, Any]]:
    return [
        e for e in client.get(f"/instances/{iid}/audit").json()
        if e["event_type"] == "BRANCH_DECIDED"
    ]


def test_one_event_per_decision_with_branch_value_and_condition() -> None:
    sid, ids = _schema("Verzweigung Verlauf")
    assert client.post(f"/schemas/{sid}/release").status_code == 200
    iid = client.post(f"/schemas/{sid}/instances").json()["id"]

    done = client.post(
        f"/instances/{iid}/complete", json={"node_id": ids["Erfassen"], "data": {"betrag": 1000}}
    )
    assert done.status_code == 200, done.text

    [event] = _branch_events(iid)
    assert event["node_id"] == ids["XOR_SPLIT"]
    assert event["detail"]["branch"] == "Groß"
    assert event["detail"]["element"] == "Betrag"
    assert json.loads(event["detail"]["value"]) == 1000
    assert event["detail"]["condition"] == "Betrag >= 1000"  # the lower bound is inclusive
    # Written after the completion that triggered the advance, never before.
    kinds = [e["event_type"] for e in client.get(f"/instances/{iid}/audit").json()]
    assert kinds.index("ACTIVITY_COMPLETED") < kinds.index("BRANCH_DECIDED")
    # The hand-over is emptied before the instance is stored and answered.
    assert done.json()["unaudited_decisions"] == []
    stored = api_module._instances.get(iid)
    assert stored is not None and stored.unaudited_decisions == []


def test_the_other_branch_is_named_too() -> None:
    sid, ids = _schema("Verzweigung klein")
    assert client.post(f"/schemas/{sid}/release").status_code == 200
    iid = client.post(f"/schemas/{sid}/instances").json()["id"]
    client.post(
        f"/instances/{iid}/complete", json={"node_id": ids["Erfassen"], "data": {"betrag": 999}}
    )
    [event] = _branch_events(iid)
    assert event["detail"]["branch"] == "Klein"
    assert event["detail"]["condition"] == "Betrag < 1000"


def test_a_test_instance_writes_no_decision() -> None:
    sid, ids = _schema("Verzweigung Prüfinstanz")  # stays a draft: test instance
    created = client.post(f"/schemas/{sid}/instances")
    assert created.status_code == 201, created.text
    assert created.json()["is_test"] is True
    iid = created.json()["id"]
    done = client.post(
        f"/instances/{iid}/complete", json={"node_id": ids["Erfassen"], "data": {"betrag": 5}}
    )
    assert done.status_code == 200, done.text
    assert _branch_events(iid) == []
    assert done.json()["unaudited_decisions"] == []


def test_kpis_and_process_map_ignore_the_decision_events() -> None:
    sid, ids = _schema("Verzweigung Kennzahlen")
    assert client.post(f"/schemas/{sid}/release").status_code == 200
    iid = client.post(f"/schemas/{sid}/instances").json()["id"]
    client.post(
        f"/instances/{iid}/complete", json={"node_id": ids["Erfassen"], "data": {"betrag": 7}}
    )
    events = api_module._audit.for_instance(iid)
    without = [e for e in events if e.event_type is not EventType.BRANCH_DECIDED]
    assert len(without) == len(events) - 1
    assert compute_kpis(events, sid) == compute_kpis(without, sid)
    assert discover_process_map(events) == discover_process_map(without)


def test_a_parent_deciding_after_its_sub_process_records_the_decision() -> None:
    """The engine advances the parent when the child ends -- no request held
    the parent, so the boundary picks the decision up from the stored parent."""

    child = client.post("/schemas", json={"name": "Verzweigung Kind"}).json()["id"]
    created = client.post(
        f"/schemas/{child}/serial-insert", json={"label": "Rechnen", "after_node_id": "start"}
    ).json()
    calc = next(n["id"] for n in created["nodes"].values() if n["type"] == "ACTIVITY")
    client.post(
        f"/schemas/{child}/data-elements",
        json={"name": "Ergebnis", "data_type": "INTEGER", "element_id": "ergebnis"},
    )
    client.post(
        f"/schemas/{child}/data-access",
        json={"node_id": calc, "element_id": "ergebnis", "mode": "WRITE"},
    )
    staff_via_api(client, child)
    assert client.post(f"/schemas/{child}/release").status_code == 200

    parent = client.post("/schemas", json={"name": "Verzweigung Eltern"}).json()["id"]
    created = client.post(
        f"/schemas/{parent}/serial-insert", json={"label": "Teil", "after_node_id": "start"}
    ).json()
    step = next(n["id"] for n in created["nodes"].values() if n["type"] == "ACTIVITY")
    client.post(
        f"/schemas/{parent}/data-elements",
        json={"name": "Summe", "data_type": "INTEGER", "element_id": "summe"},
    )
    converted = client.post(
        f"/schemas/{parent}/convert-to-subprocess",
        json={
            "node_id": step,
            "target_schema_id": child,
            "target_version": 1,
            "output_mapping": {"ergebnis": "summe"},
        },
    )
    assert converted.status_code == 200, converted.text
    split = client.post(
        f"/schemas/{parent}/conditional-insert",
        json={
            "after_node_id": step,
            "discriminator": "summe",
            "branches": [{"label": "Wenig", "upper": 10}, {"label": "Viel"}],
        },
    )
    assert split.status_code == 200, split.text
    staff_via_api(client, parent)
    assert client.post(f"/schemas/{parent}/release").status_code == 200
    pid = client.post(f"/schemas/{parent}/instances").json()["id"]
    cid = client.get(f"/instances/{pid}").json()["child_instances"][step]

    done = client.post(
        f"/instances/{cid}/complete", json={"node_id": calc, "data": {"ergebnis": 42}}
    )
    assert done.status_code == 200, done.text

    [event] = _branch_events(pid)
    assert (event["detail"]["branch"], json.loads(event["detail"]["value"])) == ("Viel", 42)
    kinds = [e["event_type"] for e in client.get(f"/instances/{pid}/audit").json()]
    assert kinds.index("ACTIVITY_COMPLETED") < kinds.index("BRANCH_DECIDED")
    stored = api_module._instances.get(pid)
    assert stored is not None and stored.unaudited_decisions == []


@needs_node
def test_the_history_shows_branch_condition_and_value(tmp_path: Path) -> None:
    texts = run_app_js(
        "return ["
        "auditDetailText({event_type: 'BRANCH_DECIDED', label: 'Entscheidung', detail: "
        "{branch: 'Groß', element: 'Betrag', value: '1000', condition: 'Betrag >= 1000'}}),"
        "auditDetailText({event_type: 'BRANCH_DECIDED', label: 'Entscheidung', detail: "
        "{branch: 'leerer Zweig', value: 'true'}}),"
        "];",
        tmp_path,
    )
    assert texts == [
        "Entscheidung: Zweig „Groß“ (Betrag >= 1000, Wert 1000)",
        "Entscheidung: Zweig „leerer Zweig“ (Wert Ja)",
    ]


# --- a loop left at its bound ----------------------------------------------

_numbers = itertools.count(1)


@pytest.fixture
def on_sql(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run the test on a fresh database instead of the in-memory stores."""

    use_sql_backend(monkeypatch, tmp_path)


def _node(schema: ProcessSchema, label: str) -> str:
    return next(n.id for n in schema.nodes.values() if n.label == label)


def _loop_end(schema: ProcessSchema) -> str:
    return next(n.id for n in schema.nodes.values() if n.type is NodeType.LOOP_END)


def _draft_loop(limit: int | None, *, then: str | None = "Auszahlen") -> ProcessSchema:
    """Draft: Erfassen → [loop "Prüfen", repeats while Nacharbeit] → ``then`` → end."""

    number = next(_numbers)
    schema = create_empty_schema(f"Grenze {number}", schema_id=f"loop-limit-{number}")
    schema = serial_insert(schema, "Erfassen", "start")
    schema = add_data_element(schema, "Nacharbeit", DataType.BOOLEAN, element_id="na")
    schema = insert_loop(
        schema, _node(schema, "Erfassen"), "Prüfen", discriminator="na", max_iterations=limit
    )
    if then is not None:
        schema = serial_insert(schema, then, _loop_end(schema))
    return schema


def _store(schema: ProcessSchema) -> ProcessSchema:
    """Staff, release and store a draft for the API."""

    released = release(staffed(schema), resolver=api_module._resolver)
    api_module._store.put(released)
    return released


def _start(schema: ProcessSchema) -> str:
    """Start a case and complete "Erfassen"; the loop body is ready then."""

    created = client.post(f"/schemas/{schema.id}/instances")
    assert created.status_code == 201, created.text
    iid = str(created.json()["id"])
    _do(iid, _node(schema, "Erfassen"))
    return iid


def _do(iid: str, node_id: str, **data: object) -> dict[str, Any]:
    done = client.post(f"/instances/{iid}/complete", json={"node_id": node_id, "data": data})
    assert done.status_code == 200, done.text
    return dict(done.json())


def _history(iid: str) -> list[dict[str, Any]]:
    return list(client.get(f"/instances/{iid}/audit").json())


def _limits(iid: str) -> list[dict[str, Any]]:
    return [e for e in _history(iid) if e["event_type"] == "LOOP_LIMIT_REACHED"]


@pytest.mark.parametrize("limit", [2, 3])
def test_a_loop_left_at_its_bound_writes_one_event(limit: int) -> None:
    schema = _store(_draft_loop(limit))
    iid = _start(schema)
    body, after = _node(schema, "Prüfen"), _node(schema, "Auszahlen")

    for _ in range(limit - 1):  # below the bound the loop repeats, without an event
        state = _do(iid, body, na=True)
        assert state["node_states"][body] == "ACTIVATED"
        assert _limits(iid) == []
    left = _do(iid, body, na=True)

    assert left["node_states"][after] == "ACTIVATED"  # the flow goes on as documented
    assert left["unaudited_decisions"] == []
    [event] = _limits(iid)
    assert (event["node_id"], event["label"]) == (_loop_end(schema), "Bis erfüllt")
    # Exactly these facts -- no data value, and nobody is said to have decided it.
    assert event["detail"] == {
        "element": "Nacharbeit", "max_iterations": str(limit), "rounds": str(limit)
    }
    assert event["agent_id"] is None
    kinds = [e["event_type"] for e in _history(iid)]
    assert kinds[-2:] == ["ACTIVITY_COMPLETED", "LOOP_LIMIT_REACHED"]
    _do(iid, after)
    assert len(_limits(iid)) == 1  # once, not again with the next progress


def test_the_value_that_said_repeat_is_not_recorded() -> None:
    number = next(_numbers)
    schema = create_empty_schema(f"Grenze {number}", schema_id=f"loop-limit-{number}")
    schema = serial_insert(schema, "Erfassen", "start")
    schema = add_data_element(schema, "Betrag", DataType.INTEGER, element_id="betrag")
    schema = _store(insert_loop(
        schema, _node(schema, "Erfassen"), "Prüfen", discriminator="betrag", max_iterations=2,
        cells=[LoopCell(repeat=False, upper=10), LoopCell(repeat=True)],
    ))
    iid = _start(schema)
    for _ in range(2):
        _do(iid, _node(schema, "Prüfen"), betrag=471147)

    [event] = _limits(iid)
    assert event["detail"] == {"element": "Betrag", "max_iterations": "2", "rounds": "2"}
    assert "471147" not in json.dumps(event["detail"])


def test_a_loop_its_data_release_writes_no_event() -> None:
    """Also in the last round the bound allows: the data decided, not the bound."""

    schema = _store(_draft_loop(2))
    body = _node(schema, "Prüfen")
    at_once, in_the_last_round = _start(schema), _start(schema)
    _do(at_once, body, na=False)
    _do(in_the_last_round, body, na=True)
    done = _do(in_the_last_round, body, na=False)

    assert done["node_states"][_node(schema, "Auszahlen")] == "ACTIVATED"
    assert _limits(at_once) == [] and _limits(in_the_last_round) == []


def test_a_loop_without_a_bound_never_writes_the_event() -> None:
    schema = _store(_draft_loop(None))
    iid = _start(schema)
    for _ in range(12):  # beyond the default bound of 10
        _do(iid, _node(schema, "Prüfen"), na=True)
    _do(iid, _node(schema, "Prüfen"), na=False)
    assert _limits(iid) == []


def test_a_branch_behind_the_loop_catches_the_forced_exit() -> None:
    """The pattern the guide recommends: branch on the same element."""

    draft = _draft_loop(2, then=None)
    draft = conditional_insert(
        draft,
        _loop_end(draft),
        discriminator="na",
        branches=[BranchSpec("Klären", bool_value=True), BranchSpec("Auszahlen", bool_value=False)],
    )
    schema = _store(draft)
    forced, released = _start(schema), _start(schema)
    for value in (True, True):
        state = _do(forced, _node(schema, "Prüfen"), na=value)
    assert state["node_states"][_node(schema, "Klären")] == "ACTIVATED"
    assert state["node_states"][_node(schema, "Auszahlen")] == "SKIPPED"
    # In the order in which the engine decided.
    kinds = [e["event_type"] for e in _history(forced)]
    assert kinds[-3:] == ["ACTIVITY_COMPLETED", "LOOP_LIMIT_REACHED", "BRANCH_DECIDED"]

    state = _do(released, _node(schema, "Prüfen"), na=False)
    assert state["node_states"][_node(schema, "Auszahlen")] == "ACTIVATED"


@pytest.mark.parametrize("sql", [False, True], ids=["memory", "sql"])
def test_a_refused_completion_leaves_no_event(sql: bool, request: pytest.FixtureRequest) -> None:
    """The loop is the last thing of the case, and its follow-up refuses."""

    if sql:
        request.getfixturevalue("on_sql")
    target = _store(_draft_loop(None))
    draft = _draft_loop(2, then=None)
    api_module._store.put(staffed(draft))
    link = {"target_schema_id": target.id, "target_version": 1,
            "trigger": "CONDITIONAL", "condition": "1/0 > 1"}
    assert client.post(f"/schemas/{draft.id}/follow-up", json=link).status_code == 200
    assert client.post(f"/schemas/{draft.id}/release").status_code == 200
    iid, body = _start(draft), _node(draft, "Prüfen")
    _do(iid, body, na=True)
    before = (_history(iid), client.get(f"/instances/{iid}").json())

    refused = client.post(
        f"/instances/{iid}/complete", json={"node_id": body, "data": {"na": True}}
    )

    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "EX.follow-up-condition"
    assert (_history(iid), client.get(f"/instances/{iid}").json()) == before


def test_figures_and_process_map_ignore_the_forced_exit(on_sql: None) -> None:
    schema = _store(_draft_loop(2))
    iid = _start(schema)
    for _ in range(2):
        _do(iid, _node(schema, "Prüfen"), na=True)
    _do(iid, _node(schema, "Auszahlen"))

    events = api_module._audit.for_instance(iid)
    without = [e for e in events if e.event_type is not EventType.LOOP_LIMIT_REACHED]
    assert len(without) == len(events) - 1
    assert compute_kpis(events, schema.id) == compute_kpis(without, schema.id)
    assert discover_process_map(events) == discover_process_map(without)
    report = conformance(schema, events)
    assert report == conformance(schema, without)
    assert report.deviations == []
    chain = client.get("/admin/audit-chain").json()
    assert (chain["status"], chain["defects"]) == ("intact", [])


def test_the_forced_exit_announces_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """No webhook of its own: the same messages as for a released loop."""

    seen: list[str] = []
    monkeypatch.setattr(api_module, "_emit_event", lambda kind, payload: seen.append(kind))
    schema = _store(_draft_loop(2))
    body = _node(schema, "Prüfen")
    told = []
    for last in (True, False):
        iid = _start(schema)
        _do(iid, body, na=True)
        seen.clear()
        _do(iid, body, na=last)
        told.append(list(seen))
    assert told[0] == told[1]


def test_a_test_instance_writes_no_forced_exit() -> None:
    draft = staffed(_draft_loop(2))
    api_module._store.put(draft)
    iid = _start(draft)
    for _ in range(2):
        state = _do(iid, _node(draft, "Prüfen"), na=True)
    assert state["is_test"] is True
    assert state["node_states"][_node(draft, "Auszahlen")] == "ACTIVATED"
    assert state["unaudited_decisions"] == []
    assert _history(iid) == []


def test_an_external_worker_reaching_the_bound_writes_the_event() -> None:
    draft = _draft_loop(2)
    body, topic = _node(draft, "Prüfen"), f"{draft.id}-topic"
    draft = assign_service(draft, body, "Dienst", automatic=True)
    schema = _store(set_automation(draft, body, AutomationKind.EXTERNAL_TASK, topic=topic))
    iid = _start(schema)
    for _ in range(2):
        [task] = client.post(
            "/v1/external-tasks/fetch-and-lock",
            json={"worker_id": "w1", "topics": [topic], "lock_ms": 300_000},
        ).json()
        done = client.post(
            f"/v1/external-tasks/{task['id']}/complete",
            json={"worker_id": "w1", "variables": {"na": True}},
        )
        assert done.status_code == 200, done.text
    [event] = _limits(iid)
    assert event["node_id"] == _loop_end(schema)


def test_a_case_changed_ad_hoc_writes_the_event() -> None:
    schema = _store(_draft_loop(2))
    iid, body = _start(schema), _node(schema, "Prüfen")
    _do(iid, body, na=True)
    inserted = client.post(
        f"/instances/{iid}/adhoc/insert",
        json={"after_node_id": _loop_end(schema), "label": "Zusatz", "reason": "Einzelfall",
              "staff_rule": {"kind": "ROLE", "ref": TEST_ROLE_ID}},
    )
    assert inserted.status_code == 200, inserted.text
    assert _limits(iid) == []  # the change itself moves no loop on
    _do(iid, body, na=True)
    [event] = _limits(iid)
    assert event["detail"]["element"] == "Nacharbeit"


def _child() -> ProcessSchema:
    """Released sub-process with the single step "Kind"."""

    number = next(_numbers)
    schema = create_empty_schema(f"Kind {number}", schema_id=f"loop-limit-child-{number}")
    return _store(serial_insert(schema, "Kind", "start"))


def _finish_child(iid: str, node_id: str, child: ProcessSchema) -> None:
    cid = client.get(f"/instances/{iid}").json()["child_instances"][node_id]
    _do(cid, _node(child, "Kind"))


@pytest.mark.parametrize("released", [True, False], ids=["case", "test-instance"])
def test_a_parent_reaching_the_bound_after_its_sub_process(released: bool) -> None:
    """The step that ends the round belongs to another case, the sub-process."""

    child = _child()
    draft = _draft_loop(2)
    draft = insert_subprocess(
        draft, _node(draft, "Prüfen"), child.id, 1, label="Teil", resolver=api_module._resolver
    )
    schema = _store(draft) if released else staffed(draft)
    api_module._store.put(schema)
    iid, part = _start(schema), _node(schema, "Teil")
    for _ in range(2):
        assert _limits(iid) == []
        _do(iid, _node(schema, "Prüfen"), na=True)
        _finish_child(iid, part, child)

    assert len(_limits(iid)) == (1 if released else 0)
    stored = api_module._instances.get(iid)
    assert stored is not None and stored.unaudited_decisions == []
    assert stored.node_states[_node(schema, "Auszahlen")].value == "ACTIVATED"


def test_an_outer_loop_beginning_anew_does_not_hold_the_event_back() -> None:
    """The inner loop is left at its bound and the outer one repeats at once:
    the sub-process step is reset already when the boundary looks at the case,
    and the event is written with the request that caused it all the same."""

    child = _child()
    draft = _draft_loop(5, then=None)
    draft = add_data_element(draft, "Korrektur", DataType.BOOLEAN, element_id="ko")
    draft = insert_loop(
        draft, _node(draft, "Prüfen"), "Korrigieren", discriminator="ko", max_iterations=2
    )
    inner = next(k for k, d in draft.loop_decisions.items() if d.discriminator == "ko")
    draft = insert_subprocess(
        draft, _node(draft, "Korrigieren"), child.id, 1, label="Teil",
        resolver=api_module._resolver,
    )
    schema = _store(draft)
    iid, part = _start(schema), _node(schema, "Teil")
    _do(iid, _node(schema, "Prüfen"), na=True)
    for _ in range(2):
        _do(iid, _node(schema, "Korrigieren"), ko=True)
        _finish_child(iid, part, child)

    state = client.get(f"/instances/{iid}").json()
    assert state["node_states"][_node(schema, "Prüfen")] == "ACTIVATED"  # outer round 2
    [event] = _limits(iid)
    assert (event["node_id"], event["detail"]["element"]) == (inner, "Korrektur")
    assert state["unaudited_decisions"] == []


def test_an_inner_loop_writes_one_event_per_outer_round() -> None:
    """Each of them after the full number of rounds the bound allows."""

    draft = _draft_loop(4, then=None)
    draft = add_data_element(draft, "Korrektur", DataType.BOOLEAN, element_id="ko")
    draft = insert_loop(
        draft, _node(draft, "Prüfen"), "Korrigieren", discriminator="ko", max_iterations=3
    )
    inner = next(k for k, d in draft.loop_decisions.items() if d.discriminator == "ko")
    schema = _store(draft)
    iid = _start(schema)
    for number in range(1, 5):
        _do(iid, _node(schema, "Prüfen"), na=True)
        for _ in range(3):
            state = _do(iid, _node(schema, "Korrigieren"), ko=True)
        assert [e["node_id"] for e in _limits(iid)].count(inner) == number

    assert state["state"] == "COMPLETED"
    inner_exits = [e["detail"] for e in _limits(iid) if e["node_id"] == inner]
    assert inner_exits == [{"element": "Korrektur", "max_iterations": "3", "rounds": "3"}] * 4
    [outer_exit] = [e["detail"] for e in _limits(iid) if e["node_id"] != inner]
    assert outer_exit == {"element": "Nacharbeit", "max_iterations": "4", "rounds": "4"}


@needs_node
def test_the_history_words_the_forced_exit(tmp_path: Path) -> None:
    res = run_app_js(
        "const ev = (detail) => ({event_type: 'LOOP_LIMIT_REACHED', label: 'Bis erfüllt',"
        " agent_id: null, detail});"
        "const full = ev({element: 'Nacharbeit', max_iterations: '2', rounds: '2'});"
        "return [eventLabel(full.event_type), auditActorLabel(full),"
        " auditDetailText(full), auditDetailText(ev({}))];",
        tmp_path,
    )
    assert res == [
        "Höchstzahl der Durchläufe erreicht",
        "System",
        "Schleife verlassen, obwohl noch „wiederholen“ galt"
        " (Schleifenende „Bis erfüllt“, Merkmal „Nacharbeit“, Höchstzahl 2)",
        "Schleife verlassen, obwohl noch „wiederholen“ galt (Schleifenende „Bis erfüllt“)",
    ]
