# SPDX-License-Identifier: BUSL-1.1
"""Every audit entry has one canonical form, and the check says so if not.

The hash of an entry covers its fields joined by two separator characters
(U+001F between fields, U+001E between ``detail`` entries) and ``=`` between
a ``detail`` key and its value. Pinned here:

* **New entries are unique by construction.** Whatever text a caller hands
  in, the entry is stored and hashed with the visible signs of the two
  separators -- in memory, in the database, at once and collected in a unit
  of work. Nothing is refused, and every other character stays as it is.
* **Existing hashes stay what they are**: the hash function is unchanged, so
  entries without separators have the hash they always had.
* **The check names a stored entry that holds a separator**
  (``ambiguous_entries``): the chain is then ``open``, not ``intact``. An
  anchor records the entry's fields; from then on a change of them, or
  another such entry before the anchor, is a defect.
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from database_url import fresh_database_url
from fastapi.testclient import TestClient
from sql_backed_api import use_sql_backend
from sqlalchemy import create_engine, update

import procworks.api as api_module
from procworks import (
    NodeType,
    StaffRule,
    StaffRuleKind,
    add_agent,
    add_role,
    assign_staff_rule,
    create_empty_schema,
    release,
    serial_insert,
    unit_of_work,
)
from procworks import audit as audit_module
from procworks.api import app
from procworks.audit import (
    AuditEvent,
    ChainReport,
    ChainState,
    EventType,
    InMemoryAuditLog,
    ambiguity_record,
    anchor_record,
    chain_hash,
    check_chain,
    fields_with_separator,
    separator_free,
    separator_free_detail,
    verify_chain,
)
from procworks.db import AuditEventRow, SqlAlchemyAuditLog

RS, US = "\x1e", "\x1f"
_T0 = datetime(2026, 9, 1, 8, 0, tzinfo=UTC)
_HASHED = (
    "seq", "timestamp", "event_type", "instance_id", "schema_id",
    "schema_version", "node_id", "label", "agent_id", "detail",
)

#: Pairs of field contents with the same canonical form: the first one
#: uniquely written, the second one holding a separator (or ``=`` in a key),
#: and the fields the check names for the second one.
PAIRS: dict[str, tuple[dict[str, Any], dict[str, Any], list[str]]] = {
    "detail entry": (
        {"detail": {"reason": "x", "zweitfreigabe": "chef"}},
        {"detail": {"reason": f"x{RS}zweitfreigabe=chef"}},
        ["detail.reason"],
    ),
    "detail key": (
        {"detail": {"a": "1=2"}},
        {"detail": {"a=1": "2"}},
        ["detail.a=1"],
    ),
}

#: The number of fields is fixed, so a field boundary can only move between
#: two entries that *both* hold a separator: each is named by the check.
BOUNDARY_PAIRS: dict[str, tuple[dict[str, Any], dict[str, Any], list[str], list[str]]] = {
    "label and agent": (
        {"label": f"A{US}bert"}, {"label": "A", "agent_id": f"bert{US}"}, ["label"], ["agent_id"],
    ),
    "label and node": (
        {"label": f"A{US}bert"}, {"node_id": f"{US}A", "label": "bert"}, ["label"], ["node_id"],
    ),
}


def _event(seq: int, prev_hash: str, **changes: Any) -> AuditEvent:
    """One entry with exactly these fields and the hash of its fields."""

    fields: dict[str, Any] = {
        "seq": seq, "timestamp": _T0 + timedelta(minutes=seq),
        "event_type": EventType.ACTIVITY_SUSPENDED, "instance_id": "instance_1",
        "schema_id": "schema_1", "schema_version": 1, "node_id": None,
        "label": None, "agent_id": None, "detail": {}, **changes,
    }
    return AuditEvent(**fields, prev_hash=prev_hash, entry_hash=chain_hash(prev_hash, **fields))


def _chain(*changes: dict[str, Any]) -> list[AuditEvent]:
    events: list[AuditEvent] = []
    for number, change in enumerate(changes, start=1):
        events.append(_event(number, events[-1].entry_hash if events else "", **change))
    return events


def _state(events: list[AuditEvent]) -> ChainState:
    return ChainState(
        head_hash=events[-1].entry_hash, head_seq=events[-1].seq, serialized_since=0
    )


def _check(events: list[AuditEvent]) -> ChainReport:
    return verify_chain(events, _state(events))


def _anchored(events: list[AuditEvent]) -> list[AuditEvent]:
    """``events`` with the anchor the endpoint would write after them."""

    report = _check(events)
    detail = {**anchor_record(events, report), **ambiguity_record(events, report),
              "checked_through": str(events[-1].seq), "reason": "geprüft"}
    return [*events, _event(events[-1].seq + 1, events[-1].entry_hash,
                            event_type=EventType.CHAIN_ANCHOR, detail=detail)]


def _hash_of(event: AuditEvent) -> str:
    return chain_hash(event.prev_hash, **{name: getattr(event, name) for name in _HASHED})


# --- the stored form --------------------------------------------------------------


@pytest.fixture(params=["memory", "database"])
def log(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    if request.param == "memory":
        return InMemoryAuditLog()
    return SqlAlchemyAuditLog(fresh_database_url(tmp_path, "audit"), create_tables=True)


@pytest.mark.parametrize(
    "text", ["", "Prüfen", "Zeile 1\nZeile 2\tSpalte", "a=b", "␞ ␟", "\x1d\x00", "{}\"'"]
)
def test_a_text_without_separator_stays_as_it_is(text: str) -> None:
    assert separator_free(text) == text
    assert separator_free_detail({"reason": text}) == {"reason": text}


def test_the_separators_become_their_visible_signs() -> None:
    assert separator_free(f"a{RS}b{US}c") == "a␞b␟c"


def test_a_detail_key_holds_no_separator_and_no_entry_is_lost() -> None:
    assert separator_free_detail({"a=1": "2", f"b{RS}": "3"}) == {"a＝1": "2", "b␞": "3"}
    assert separator_free_detail({"a=": "1", "a＝": "2"}) == {"a＝": "1", "a＝_": "2"}


_RAW: dict[str, Any] = {
    "node_id": f"n{US}1", "label": f"L{US}x", "agent_id": f"a{RS}1",
    "detail": {"reason": f"Rückruf{RS}freigabe=chef\nZeile 2"},
}


def _assert_stored_form(event: AuditEvent) -> None:
    assert (event.instance_id, event.schema_id) == ("i␟1", "s␞1")
    assert (event.node_id, event.label, event.agent_id) == ("n␟1", "L␟x", "a␞1")
    assert event.detail == {"reason": "Rückruf␞freigabe=chef\nZeile 2"}
    assert fields_with_separator(event) == []


def test_an_entry_is_stored_and_hashed_without_separators(log: Any) -> None:
    returned = log.append(EventType.ACTIVITY_SUSPENDED, f"i{US}1", f"s{RS}1", **_RAW)

    (stored,) = log.list_all()
    _assert_stored_form(returned)
    _assert_stored_form(stored)
    assert check_chain(log).status == "intact"


@pytest.mark.parametrize("immediate", [False, True])
def test_entries_of_a_unit_of_work_are_stored_the_same_way(log: Any, immediate: bool) -> None:
    """Collected until the commit or chained at once: the unit reads the
    stored form already, and that form is what ends up in the log."""

    seen: list[AuditEvent] = []

    def unit() -> None:
        seen.append(log.append(
            EventType.ACTIVITY_SUSPENDED, f"i{US}1", f"s{RS}1", immediate=immediate, **_RAW
        ))
        seen.extend(log.list_all())

    unit_of_work.run(unit)

    for event in [*seen, *log.list_all()]:
        _assert_stored_form(event)
    assert len(log.list_all()) == 1
    assert check_chain(log).status == "intact"


def test_a_checked_append_is_stored_the_same_way(log: Any) -> None:
    log.append_checked(
        lambda _events, _state: {"reason": f"a{RS}b=c"}, EventType.CHAIN_ANCHOR, "x", "x"
    )

    assert log.list_all()[0].detail == {"reason": "a␞b=c"}


def test_a_reason_with_a_separator_is_accepted_and_recorded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Recording never stops a step: the request succeeds, the entry is unique."""

    use_sql_backend(monkeypatch, tmp_path)
    client = TestClient(app)
    schema = serial_insert(create_empty_schema("Pause"), f"Prüfen{US}x", after_node_id="start")
    node = next(n.id for n in schema.nodes.values() if n.type is NodeType.ACTIVITY)
    schema = add_agent(add_role(schema, "SB", role_id="sb"), "Ada", role_ids=["sb"], agent_id="a")
    schema = release(
        assign_staff_rule(schema, node, StaffRule(kind=StaffRuleKind.ROLE, ref="sb"))
    )
    api_module._store.put(schema)
    iid = client.post(f"/schemas/{schema.id}/instances").json()["id"]

    resp = client.post(
        f"/instances/{iid}/suspend",
        json={"node_id": node, "agent_id": "a", "reason": f"Rückruf{RS}freigabe=chef"},
    )

    assert resp.status_code == 200, resp.text
    (entry,) = [e for e in api_module._audit.for_instance(iid)
                if e.event_type is EventType.ACTIVITY_SUSPENDED]
    assert (entry.label, entry.detail["reason"]) == ("Prüfen␟x", "Rückruf␞freigabe=chef")
    report = client.get("/admin/audit-chain").json()

    assert report["status"] == "intact"
    assert report["ambiguous_entries"] == []


# --- the hash itself is unchanged ----------------------------------------------------


def test_the_hash_of_an_entry_is_what_it_always_was() -> None:
    """Pinned value: stored chains of every version keep verifying."""

    event = _event(7, "ab" * 32, node_id="act_1", label="Prüfen", agent_id="agent_1",
                   detail={"reason": "a\tb\nc", "actor": "ada"})

    assert event.entry_hash == PINNED_HASH


PINNED_HASH = "bc750167daa6896c3ff4ed6949d4c3f905b4c9e9d50e2b9c8610e3783097003f"


# --- two uniquely written entries never share a form ----------------------------------


@pytest.mark.parametrize("name", PAIRS)
def test_of_two_entries_with_one_hash_the_check_names_the_other_one(name: str) -> None:
    """The entry was written uniquely; replaced by its twin with the same
    hash, the check names exactly that entry and what is in it."""

    unique, twin, fields = PAIRS[name]
    events = _chain({}, unique, {})
    twin_event = events[1].model_copy(
        update={"node_id": None, "label": None, "agent_id": None, "detail": {}, **twin}
    )
    assert _hash_of(twin_event) == events[1].entry_hash, "the pair must share the hash"
    assert _check(events).status == "intact"

    report = _check([events[0], twin_event, events[2]])

    assert report.status == "open"
    assert [(e.seq, e.fields, e.anchored_by) for e in report.ambiguous_entries] == [
        (2, fields, None)
    ]


@pytest.mark.parametrize("name", BOUNDARY_PAIRS)
def test_a_moved_field_boundary_is_named_on_either_side(name: str) -> None:
    one, other, one_fields, other_fields = BOUNDARY_PAIRS[name]
    first, second = _event(1, "", **one), _event(1, "", **other)
    assert first.entry_hash == second.entry_hash, "the pair must share the hash"

    for event, fields in ((first, one_fields), (second, other_fields)):
        report = _check([event])
        assert report.status == "open"
        assert [e.fields for e in report.ambiguous_entries] == [fields]


_REPLACED = [(twin, unique) for unique, twin, _ in PAIRS.values()] + [
    (one, other) for one, other, _, _ in BOUNDARY_PAIRS.values()
]


@pytest.mark.parametrize(("twin", "unique"), _REPLACED)
def test_what_is_stored_for_the_twin_does_not_share_the_hash(
    twin: dict[str, Any], unique: dict[str, Any], log: Any
) -> None:
    """Handed in with a separator, the entry is stored uniquely -- replaced by
    the other entry of the pair, its own hash no longer matches."""

    stored = log.append(EventType.ACTIVITY_SUSPENDED, "i", "s", **twin)
    replaced = stored.model_copy(
        update={"node_id": None, "label": None, "agent_id": None, "detail": {}, **unique}
    )

    report = verify_chain([replaced], log.chain_state())

    assert report.status == "defective"
    assert [d.kind for d in report.defects] == ["entry-altered"]


# --- entries of earlier versions and the anchor ------------------------------------------


_OLD = {"detail": {"reason": f"Rückruf{RS}zweitfreigabe=chef"}}


def test_an_old_entry_with_a_separator_is_open_until_an_anchor_records_it() -> None:
    events = _chain({}, _OLD, {})
    assert _check(events).status == "open"

    events = _anchored(events)
    events.append(_event(5, events[-1].entry_hash))
    report = _check(events)

    assert (report.status, report.defects) == ("intact", [])
    assert [(e.seq, e.anchored_by) for e in report.ambiguous_entries] == [(2, 4)]


def test_an_entry_an_older_process_adds_after_the_anchor_is_open_again_not_a_defect() -> None:
    events = _anchored(_chain({}, _OLD))
    events.append(_event(4, events[-1].entry_hash, **_OLD))

    report = _check(events)
    assert (report.status, report.defects) == ("open", [])

    report = _check(_anchored(events))
    assert (report.status, report.defects) == ("intact", [])
    assert [(e.seq, e.anchored_by) for e in report.ambiguous_entries] == [(2, 3), (4, 5)]


@pytest.mark.parametrize(
    ("recorded", "form"),
    [
        (_OLD, {"detail": {"reason": "Rückruf", "zweitfreigabe": "chef"}}),
        ({"label": f"A{US}bert"}, {"label": "A", "agent_id": f"bert{US}"}),
    ],
)
def test_an_anchored_entry_keeps_its_fields(
    recorded: dict[str, Any], form: dict[str, Any]
) -> None:
    """The same hash is not enough for an entry an anchor recorded."""

    events = _anchored(_chain({}, recorded, {}))
    events[1] = events[1].model_copy(update=form)

    report = _check(events)

    assert report.status == "defective"
    assert [(d.kind, d.seq) for d in report.defects] == [("anchored-entry-changed", 2)]
    assert report.ambiguous_entries == []


def test_an_anchored_entry_that_is_gone_is_a_defect() -> None:
    events = _anchored(_chain({}, _OLD, {}))
    del events[1]

    kinds = [(d.kind, d.seq) for d in _check(events).defects]

    assert ("anchored-entry-changed", 2) in kinds


def test_an_entry_before_a_recording_anchor_that_does_not_name_it_is_a_defect() -> None:
    unique, twin, _ = PAIRS["detail entry"]
    events = _anchored(_chain({}, unique, {}))
    assert _check(events).status == "intact"
    events[1] = events[1].model_copy(update=twin)

    report = _check(events)

    assert report.status == "defective"
    assert [(d.kind, d.seq) for d in report.defects] == [("ambiguous-not-anchored", 2)]


def test_an_anchor_of_an_earlier_version_says_nothing_about_such_entries() -> None:
    """It could not name them, so they are open -- not a defect."""

    events = _chain({}, _OLD)
    events.append(_event(3, events[-1].entry_hash, event_type=EventType.CHAIN_ANCHOR,
                         detail={"branches": "", "dead_ends": "", "reason": "alt"}))

    report = _check(events)

    assert (report.status, report.defects) == ("open", [])


def test_the_recorded_fields_do_not_depend_on_the_zone_the_database_answers_in() -> None:
    events = _anchored(_chain({}, _OLD))
    local = timezone(timedelta(hours=2))
    for form in (lambda t: t.astimezone(local), lambda t: t.replace(tzinfo=None)):
        read_back = [e.model_copy(update={"timestamp": form(e.timestamp)}) for e in events]
        assert _check(read_back).status == "intact"


def test_the_endpoint_lists_and_anchors_a_stored_entry_with_a_separator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A stored entry changed to its twin: open with the entry named; the
    anchor closes it; a further change behind the anchor refuses the next one."""

    url = use_sql_backend(monkeypatch, tmp_path)
    client = TestClient(app)
    unique, twin, _ = PAIRS["detail entry"]
    api_module._audit.append(EventType.ACTIVITY_SUSPENDED, "i1", "s1", **unique)
    assert client.get("/admin/audit-chain").json()["status"] == "intact"
    nothing = client.post("/admin/audit-chain/anchor", json={"reason": "geprüft"})
    assert nothing.status_code == 409
    assert nothing.json()["detail"]["code"] == "AUD.chain-nothing-open"

    def rewrite(detail: dict[str, str]) -> None:
        engine = create_engine(url)
        with engine.begin() as connection:
            connection.execute(
                update(AuditEventRow).where(AuditEventRow.seq == 1).values(detail=detail)
            )
        engine.dispose()

    rewrite(twin["detail"])
    report = client.get("/admin/audit-chain").json()
    assert report["status"] == "open"
    assert [(e["seq"], e["fields"]) for e in report["ambiguous_entries"]] == [
        (1, ["detail.reason"])
    ]

    anchored = client.post("/admin/audit-chain/anchor", json={"reason": f"geprüft{RS}x"})
    assert anchored.status_code == 200, anchored.text
    assert anchored.json()["status"] == "intact"
    assert anchored.json()["ambiguous_entries"][0]["anchored_by"] == 2

    rewrite(unique["detail"])
    refused = client.post("/admin/audit-chain/anchor", json={"reason": "noch einmal"})
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "AUD.chain-defective"


# --- the detail keys of the code --------------------------------------------------------


def _detail_keys(tree: ast.AST) -> list[tuple[int, ast.expr]]:
    """Every key written into a ``detail``: ``detail[<key>] = …``, a dict
    literal assigned to a name ``detail`` or passed as ``detail=``."""

    keys: list[tuple[int, ast.expr]] = []

    def of_dict(value: ast.expr | None) -> None:
        if isinstance(value, ast.Dict):
            keys.extend((key.lineno, key) for key in value.keys if key is not None)

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id == "detail":
                    of_dict(node.value)
                elif (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "detail"
                ):
                    keys.append((target.lineno, target.slice))
        elif isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg == "detail":
                    of_dict(keyword.value)
    return keys


def test_every_detail_key_is_a_plain_name_chosen_by_the_code() -> None:
    """A key never comes from what a user typed (a data element's name is a
    value, ``element``), and none contains a separator."""

    sources = sorted(Path(audit_module.__file__).parent.glob("*.py"))
    found = [
        (f"{path.name}:{line}", key)
        for path in sources
        for line, key in _detail_keys(ast.parse(path.read_text(encoding="utf-8")))
    ]
    assert len(found) > 50, "the guard must see the audit calls"

    computed = [where for where, key in found
                if not (isinstance(key, ast.Constant) and isinstance(key.value, str))]
    unusable = [where for where, key in found
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
                and separator_free_detail({key.value: ""}) != {key.value: ""}]

    assert (computed, unusable) == ([], [])
