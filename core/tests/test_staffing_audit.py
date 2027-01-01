# SPDX-License-Identifier: BUSL-1.1
"""Who may act is traceable: absences, the organisation and logins.

Besides the staff rule of a step, three movable things decide who may do it:
absences (a deputy stands in), the organisation (deputy, manager, roles,
department) and the login bound to a person. Every change of them leaves an
audit event that names the acting login, and a step claimed or completed as
a deputy says for whom.

The events belong to no case (``STAFFING_PSEUDO_ID``). They are part of the
hash chain but no process steps: the figures, the mined process map and the
comparison with the model do not count them. ``GET /audit`` shows each of them
to those who may read its subject directly (absences, logins, organisation).
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

import procworks.api as api_module
from procworks import execution
from procworks.api import app
from procworks.audit import (
    NON_PROCESS_EVENTS,
    STAFFING_PSEUDO_ID,
    AuditEvent,
    EventType,
    check_chain,
    compute_kpis,
    conformance,
    discover_process_map,
)
from procworks.auth_password import InMemoryCredentialStore, PasswordAuthBackend, hash_password
from procworks.auth_token import TokenAuthBackend

client = TestClient(app)
_tags = (f"sa{n}" for n in itertools.count(1))

STAFFING_EVENTS = {
    EventType.ABSENCE_SET,
    EventType.ABSENCE_DELETED,
    EventType.ORG_ASSIGNMENT_CHANGED,
    EventType.USER_CREATED,
    EventType.USER_DELETED,
    EventType.USER_PASSWORD_RESET,
}


def _post(path: str, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    """POST and return the JSON body (asserting success)."""

    resp = client.post(path, json=body or {}, **kwargs)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()  # type: ignore[no-any-return]


class _World:
    """A released process "Leitung zeichnet" (role leitung) with its people.

    ``chef`` holds the role ``leitung`` and leads the unit ``amt``; ``mara``
    and ``vera`` are clerks (role sb). The agent ids are unique per test,
    because absences are kept per agent id across all processes.
    """

    def __init__(self) -> None:
        tag = next(_tags)
        self.chef, self.mara, self.vera = (f"{tag}_{n}" for n in ("chef", "mara", "vera"))
        self.unit = f"{tag}_amt"
        self.sid = _post("/schemas", {"name": f"Vertretung {tag}"})["id"]
        for element in ("vermerk", "votum"):
            _post(
                f"/schemas/{self.sid}/data-elements",
                {"name": element, "data_type": "STRING", "element_id": element},
            )
        for role in ("sb", "leitung"):
            _post(f"/schemas/{self.sid}/roles", {"name": role, "role_id": role})
        _post(f"/schemas/{self.sid}/org-units", {"name": "Amt", "org_unit_id": self.unit})
        for agent, role in ((self.chef, "leitung"), (self.mara, "sb"), (self.vera, "sb")):
            _post(
                f"/schemas/{self.sid}/agents",
                {"name": agent, "agent_id": agent, "role_ids": [role], "org_unit_id": self.unit},
            )
        schema = _post(
            f"/schemas/{self.sid}/serial-insert",
            {"label": "Leitung zeichnet", "after_node_id": "start"},
        )
        self.node = next(
            n["id"] for n in schema["nodes"].values() if n["label"] == "Leitung zeichnet"
        )
        _post(
            f"/schemas/{self.sid}/staff-rule",
            {"node_id": self.node, "rule": {"kind": "ROLE", "ref": "leitung"}},
        )
        _post(
            f"/schemas/{self.sid}/data-access",
            {"node_id": self.node, "element_id": "vermerk", "mode": "WRITE", "mandatory": False},
        )
        self.absences: list[tuple[str, str]] = []

    def release(self) -> _World:
        _post(f"/schemas/{self.sid}/release")
        return self

    def start(self) -> str:
        return str(_post(f"/schemas/{self.sid}/instances")["id"])

    def deputy(self, agent: str, deputy: str | None, **kwargs: Any) -> Any:
        return client.post(
            f"/schemas/{self.sid}/agents/{agent}/deputy", json={"deputy_id": deputy}, **kwargs
        )

    def absent(self, agent: str, **kwargs: Any) -> Any:
        """Record an absence of ``agent`` around now (removed after the test)."""

        resp = client.post(f"/agents/{agent}/absences", json=_window(), **kwargs)
        if resp.status_code == 201:
            self.absences.append((agent, resp.json()["id"]))
        return resp


def _window(note: str = "") -> dict[str, str]:
    now = datetime.now(UTC)
    return {
        "start_at": (now - timedelta(hours=1)).isoformat(),
        "end_at": (now + timedelta(hours=1)).isoformat(),
        "note": note,
    }


@pytest.fixture
def world() -> Iterator[_World]:
    """A released world; its absences are removed again afterwards."""

    built = _World().release()
    try:
        yield built
    finally:
        for _agent, absence_id in built.absences:
            api_module._absence_store.delete_entry(absence_id)


@pytest.fixture
def login() -> Iterator[Any]:
    """``login(name, roles, agent_id)`` -> headers; password mode from the first call."""

    backend = PasswordAuthBackend(InMemoryCredentialStore())
    original = api_module._auth_backend

    def _login(name: str, roles: list[str], agent_id: str | None = None) -> dict[str, str]:
        api_module._auth_backend = backend
        backend.create_user(subject=name, login=name, roles=roles, agent_id=agent_id)
        user = backend.store.get_user(name)
        assert user is not None
        backend.store.put_user(
            user.model_copy(
                update={"password_hash": hash_password("secret-pw1"), "must_change": False}
            )
        )
        return {"Authorization": f"Bearer {backend.login(name, 'secret-pw1').token}"}

    try:
        yield _login
    finally:
        api_module._auth_backend = original


def _staffing(event_type: EventType, /, **detail: str) -> list[AuditEvent]:
    """The staffing events of one type whose detail contains ``detail``."""

    return [
        e
        for e in api_module._audit.for_instance(STAFFING_PSEUDO_ID)
        if e.event_type is event_type and detail.items() <= e.detail.items()
    ]


def _of_case(iid: str, kind: EventType) -> list[AuditEvent]:
    return [e for e in api_module._audit.for_instance(iid) if e.event_type is kind]


# --- acting as a deputy -------------------------------------------------------


def test_completion_as_deputy_names_the_represented_agent(world: _World) -> None:
    assert world.deputy(world.chef, world.mara).status_code == 200
    assert world.absent(world.chef).status_code == 201
    iid = world.start()

    _post(f"/instances/{iid}/claim", {"node_id": world.node, "agent_id": world.mara})
    _post(f"/instances/{iid}/complete", {"node_id": world.node, "agent_id": world.mara})

    [claimed] = _of_case(iid, EventType.ACTIVITY_CLAIMED)
    [completed] = _of_case(iid, EventType.ACTIVITY_COMPLETED)
    for event in (claimed, completed):
        assert event.agent_id == world.mara
        assert event.detail["deputy_for"] == world.chef
        assert "deputy_chain" not in event.detail  # one step needs no chain


def test_acting_in_ones_own_right_carries_no_deputy_note(world: _World) -> None:
    """Also while a deputy stands by: the person the rule names acts as herself."""

    assert world.deputy(world.chef, world.mara).status_code == 200
    assert world.absent(world.chef).status_code == 201
    iid = world.start()

    _post(f"/instances/{iid}/claim", {"node_id": world.node, "agent_id": world.chef})
    _post(f"/instances/{iid}/complete", {"node_id": world.node, "agent_id": world.chef})

    for kind in (EventType.ACTIVITY_CLAIMED, EventType.ACTIVITY_COMPLETED):
        [event] = _of_case(iid, kind)
        assert "deputy_for" not in event.detail


def test_a_deputy_chain_is_named_from_the_represented_agent_on(world: _World) -> None:
    assert world.deputy(world.chef, world.mara).status_code == 200
    assert world.deputy(world.mara, world.vera).status_code == 200
    assert world.absent(world.chef).status_code == 201
    assert world.absent(world.mara).status_code == 201
    iid = world.start()

    _post(f"/instances/{iid}/complete", {"node_id": world.node, "agent_id": world.vera})

    [completed] = _of_case(iid, EventType.ACTIVITY_COMPLETED)
    assert completed.detail["deputy_for"] == world.chef
    assert completed.detail["deputy_chain"] == f"{world.chef},{world.mara}"


def _absence_ends_after(
    monkeypatch: pytest.MonkeyPatch, world: _World, engine_call: str
) -> list[str]:
    """Let the absences of ``world`` end right after the engine decided.

    Wraps ``execution.<engine_call>``: once it has admitted the deputy, the
    absence entries are deleted, as a request at the same moment would do.

    :returns: a list that receives the deleted entry ids.
    """

    decide = getattr(execution, engine_call)
    ended: list[str] = []

    def _decide_then_end(*args: Any, **kwargs: Any) -> Any:
        result = decide(*args, **kwargs)
        for _agent, absence_id in world.absences:
            api_module._absence_store.delete_entry(absence_id)
            ended.append(absence_id)
        return result

    monkeypatch.setattr(execution, engine_call, _decide_then_end)
    return ended


@pytest.mark.parametrize(
    ("path", "engine_call", "event", "extra"),
    [
        ("claim", "claim_activity", EventType.ACTIVITY_CLAIMED, {}),
        ("start", "start_activity", EventType.ACTIVITY_STARTED, {}),
        ("complete", "complete_activity", EventType.ACTIVITY_COMPLETED, {}),
        ("suspend", "suspend_activity", EventType.ACTIVITY_CLAIMED, {"reason": "Rückfrage"}),
        ("fail", "fail_activity", EventType.ACTIVITY_CLAIMED, {"reason": "Beleg fehlt"}),
    ],
)
def test_the_note_names_the_absence_the_act_was_admitted_with(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    engine_call: str,
    event: EventType,
    extra: dict[str, str],
) -> None:
    """An absence that ends while the deputy acts does not take the note away."""

    assert world.deputy(world.chef, world.mara).status_code == 200
    assert world.absent(world.chef).status_code == 201
    iid = world.start()
    ended = _absence_ends_after(monkeypatch, world, engine_call)

    _post(
        f"/instances/{iid}/{path}", {"node_id": world.node, "agent_id": world.mara, **extra}
    )

    assert ended and api_module._current_absent_agents().isdisjoint({world.chef})
    [recorded] = _of_case(iid, event)
    assert recorded.detail["deputy_for"] == world.chef


def _act(iid: str, path: str, world: _World, agent: str, **extra: str) -> None:
    _post(f"/instances/{iid}/{path}", {"node_id": world.node, "agent_id": agent, **extra})


def test_every_act_of_a_deputy_on_a_step_carries_the_note(world: _World) -> None:
    """Also a start without a claim before it, and what follows until the end."""

    assert world.deputy(world.chef, world.mara).status_code == 200
    assert world.absent(world.chef).status_code == 201
    iid = world.start()

    _act(iid, "start", world, world.mara)
    _act(iid, "suspend", world, world.mara, reason="Rückfrage")
    _act(iid, "resume", world, world.mara)
    _act(iid, "return", world, world.mara)
    _act(iid, "fail", world, world.mara, reason="Beleg fehlt")
    _act(iid, "reset", world, world.mara)

    acts = [
        e for e in api_module._audit.for_instance(iid)
        if e.event_type is not EventType.INSTANCE_CREATED
    ]
    assert [e.event_type.value.removeprefix("ACTIVITY_") for e in acts] == [
        "STARTED", "SUSPENDED", "RESUMED", "RETURNED", "CLAIMED", "STARTED", "FAILED", "RESET",
    ]
    assert {(e.agent_id, e.detail.get("deputy_for")) for e in acts} == {
        (world.mara, world.chef)
    }


def test_acts_in_ones_own_right_stay_without_the_note(world: _World) -> None:
    assert world.deputy(world.chef, world.mara).status_code == 200
    assert world.absent(world.chef).status_code == 201
    iid = world.start()

    _act(iid, "start", world, world.chef)
    _act(iid, "return", world, world.chef)

    for kind in (EventType.ACTIVITY_STARTED, EventType.ACTIVITY_RETURNED):
        [event] = _of_case(iid, kind)
        assert event.agent_id == world.chef
        assert event.detail == {}


def test_a_supervisor_releasing_a_claim_stands_in_for_nobody(
    world: _World, login: Any
) -> None:
    """Even when that supervisor is the deputy of the absent agent: releasing
    somebody else's claim is a supervision act, not work in their place."""

    assert world.deputy(world.chef, world.mara).status_code == 200
    assert world.absent(world.chef).status_code == 201
    iid = world.start()
    _act(iid, "claim", world, world.chef)
    mara = login(f"{world.mara}-login", ["modeler"], world.mara)

    released = client.post(
        f"/instances/{iid}/return", json={"node_id": world.node}, headers=mara
    )

    assert released.status_code == 200, released.text
    [event] = _of_case(iid, EventType.ACTIVITY_RETURNED)
    assert event.detail == {"released_from": world.chef}


def test_data_set_as_a_deputy_names_the_represented_agent(world: _World, login: Any) -> None:
    """A value set for the step at hand is an act on that step."""

    assert world.deputy(world.chef, world.mara).status_code == 200
    assert world.absent(world.chef).status_code == 201
    iid = world.start()
    mara = login(f"{world.mara}-login", ["operator"], world.mara)
    chef = login(f"{world.chef}-login", ["operator"], world.chef)

    for headers, value in ((mara, "geprüft"), (chef, "bestätigt")):
        resp = client.put(
            f"/instances/{iid}/data", json={"values": {"vermerk": value}}, headers=headers
        )
        assert resp.status_code == 200, resp.text

    by_mara, by_chef = _of_case(iid, EventType.INSTANCE_DATA_SET)
    assert by_mara.agent_id == world.mara
    assert by_mara.detail == {
        "element": "vermerk", "old": "null", "new": '"geprüft"', "deputy_for": world.chef,
    }
    assert by_chef.agent_id == world.chef
    assert "deputy_for" not in by_chef.detail


def test_a_data_correction_with_a_reason_carries_no_note(world: _World, login: Any) -> None:
    """``votum`` belongs to no step: setting it is supervision, although the
    same login is the deputy at the open step."""

    assert world.deputy(world.chef, world.mara).status_code == 200
    assert world.absent(world.chef).status_code == 201
    iid = world.start()
    mara = login(f"{world.mara}-login", ["modeler"], world.mara)

    resp = client.put(
        f"/instances/{iid}/data",
        json={"values": {"votum": "ja", "vermerk": "nachgetragen"}, "reason": "Nachtrag"},
        headers=mara,
    )

    assert resp.status_code == 200, resp.text
    events = _of_case(iid, EventType.INSTANCE_DATA_SET)
    assert [e.detail["element"] for e in events] == ["votum", "vermerk"]
    for event in events:
        assert event.detail["reason"] == "Nachtrag"
        assert "deputy_for" not in event.detail


def test_the_note_of_a_data_write_rests_on_the_absence_it_was_admitted_with(
    world: _World, login: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert world.deputy(world.chef, world.mara).status_code == 200
    assert world.absent(world.chef).status_code == 201
    iid = world.start()
    mara = login(f"{world.mara}-login", ["operator"], world.mara)
    decide = api_module._authorize_data_write

    def _decide_then_end(*args: Any, **kwargs: Any) -> Any:
        result = decide(*args, **kwargs)
        for _agent, absence_id in world.absences:
            api_module._absence_store.delete_entry(absence_id)
        return result

    monkeypatch.setattr(api_module, "_authorize_data_write", _decide_then_end)

    resp = client.put(
        f"/instances/{iid}/data", json={"values": {"vermerk": "geprüft"}}, headers=mara
    )

    assert resp.status_code == 200, resp.text
    assert api_module._current_absent_agents().isdisjoint({world.chef})
    [event] = _of_case(iid, EventType.INSTANCE_DATA_SET)
    assert event.detail["deputy_for"] == world.chef


# --- absences -----------------------------------------------------------------


def test_absence_changes_are_audited(world: _World, login: Any) -> None:
    chef = login(f"{world.chef}-login", ["operator"], world.chef)
    mod = login(f"{world.chef}-mod", ["modeler"])

    own = client.post(
        f"/agents/{world.chef}/absences", json=_window("Arzttermin"), headers=chef
    )
    assert own.status_code == 201, own.text
    world.absences.append((world.chef, own.json()["id"]))
    foreign = world.absent(world.chef, headers=mod)
    assert foreign.status_code == 201, foreign.text

    by_chef, by_mod = _staffing(EventType.ABSENCE_SET, agent=world.chef)
    assert sorted(by_chef.detail) == ["absence", "actor", "agent", "end_at", "start_at"]
    assert by_chef.detail["absence"] == own.json()["id"]
    assert by_chef.detail["actor"] == f"{world.chef}-login"
    for bound in ("start_at", "end_at"):  # the window, as an ISO instant with its zone
        assert datetime.fromisoformat(by_chef.detail[bound]) == datetime.fromisoformat(
            own.json()[bound]
        )
    assert by_mod.detail["actor"] == f"{world.chef}-mod"
    assert by_mod.detail["absence"] == foreign.json()["id"]
    # The event belongs to no case and names nobody as the acting agent; the
    # free-text note of an absence is not part of the history.
    for event in (by_chef, by_mod):
        assert (event.instance_id, event.schema_id) == (STAFFING_PSEUDO_ID, STAFFING_PSEUDO_ID)
        assert event.agent_id is None
        assert "Arzttermin" not in event.model_dump_json()

    removed = client.delete(
        f"/agents/{world.chef}/absences/{foreign.json()['id']}", headers=mod
    )
    assert removed.status_code == 204
    world.absences.remove((world.chef, foreign.json()["id"]))

    [deleted] = _staffing(EventType.ABSENCE_DELETED, agent=world.chef)
    assert deleted.detail == {**by_mod.detail, "actor": f"{world.chef}-mod"}
    # The trace of the removed absence stays.
    assert len(_staffing(EventType.ABSENCE_SET, agent=world.chef)) == 2
    assert check_chain(api_module._audit).defects == []


def test_a_refused_absence_change_leaves_no_event(world: _World, login: Any) -> None:
    mara = login(f"{world.mara}-login", ["operator"], world.mara)
    chef = login(f"{world.chef}-login", ["operator"], world.chef)
    kept = world.absent(world.chef, headers=chef)
    assert kept.status_code == 201

    not_hers = world.absent(world.chef, headers=mara)
    backwards = client.post(
        f"/agents/{world.mara}/absences",
        json={"start_at": "2027-01-02T08:00:00Z", "end_at": "2027-01-01T08:00:00Z"},
        headers=mara,
    )
    not_hers_to_delete = client.delete(
        f"/agents/{world.chef}/absences/{kept.json()['id']}", headers=mara
    )
    unknown = client.delete(f"/agents/{world.chef}/absences/abs_unbekannt", headers=chef)

    assert [r.status_code for r in (not_hers, backwards, not_hers_to_delete, unknown)] == [
        403, 422, 403, 404,
    ]
    assert len(_staffing(EventType.ABSENCE_SET, agent=world.chef)) == 1
    assert _staffing(EventType.ABSENCE_SET, agent=world.mara) == []
    assert _staffing(EventType.ABSENCE_DELETED, agent=world.chef) == []


def test_the_open_mode_records_an_absence_without_an_actor(world: _World) -> None:
    """Without logins there is nobody to name -- the change is still recorded."""

    assert world.absent(world.chef).status_code == 201

    [event] = _staffing(EventType.ABSENCE_SET, agent=world.chef)
    assert "actor" not in event.detail


# --- the organisation ---------------------------------------------------------


def test_org_changes_on_a_released_schema_are_audited(world: _World, login: Any) -> None:
    mara = login(f"{world.mara}-login", ["modeler"], world.mara)

    assert world.deputy(world.chef, world.mara, headers=mara).status_code == 200
    again = world.deputy(world.chef, world.mara, headers=mara)
    assert again.status_code == 200
    manager = client.post(
        f"/schemas/{world.sid}/org-units/{world.unit}/manager",
        json={"manager_id": world.mara},
        headers=mara,
    )
    assert manager.status_code == 200, manager.text
    assert world.deputy(world.chef, None, headers=mara).status_code == 200

    set_, removed = _staffing(
        EventType.ORG_ASSIGNMENT_CHANGED, kind="deputy", subject=world.chef
    )
    assert set_.detail == {
        "kind": "deputy",
        "subject": world.chef,
        "old": "",
        "new": world.mara,
        "actor": f"{world.mara}-login",
    }
    assert (removed.detail["old"], removed.detail["new"]) == (world.mara, "")
    # The event is kept with the process whose organisation changed.
    assert (set_.instance_id, set_.schema_id) == (STAFFING_PSEUDO_ID, world.sid)
    [led] = _staffing(EventType.ORG_ASSIGNMENT_CHANGED, kind="manager", subject=world.unit)
    assert (led.detail["old"], led.detail["new"]) == ("", world.mara)


def test_modelling_the_organisation_of_a_draft_is_no_audit_event(login: Any) -> None:
    """A draft runs no real case; building its organisation is plain modelling."""

    draft = _World()
    mod = login(f"{draft.chef}-mod", ["modeler"])

    assert draft.deputy(draft.chef, draft.mara, headers=mod).status_code == 200

    assert _staffing(EventType.ORG_ASSIGNMENT_CHANGED, subject=draft.chef) == []


def test_a_refused_org_change_leaves_no_event(world: _World, login: Any) -> None:
    mod = login(f"{world.chef}-mod", ["modeler"])

    own_deputy = world.deputy(world.chef, world.chef, headers=mod)

    assert own_deputy.status_code == 422, own_deputy.text
    assert _staffing(EventType.ORG_ASSIGNMENT_CHANGED, subject=world.chef) == []


def _shared_org(tag: str) -> str:
    """A shared organisation: role sb/lt, units u1/u2, persons a1 (sb, u1), a2 (sb)."""

    org_id = f"org-{tag}"
    assert client.post(
        "/org-models", json={"name": "Amt", "org_model_id": org_id}
    ).status_code == 201
    base = f"/org-models/{org_id}"
    _post(f"{base}/roles", {"name": "SB", "role_id": "sb"})
    _post(f"{base}/roles", {"name": "Leitung", "role_id": "lt"})
    _post(f"{base}/org-units", {"name": "Amt", "org_unit_id": "u1"})
    _post(f"{base}/org-units", {"name": "Kasse", "org_unit_id": "u2"})
    _post(f"{base}/agents",
          {"name": "Erika", "role_ids": ["sb"], "agent_id": f"{tag}_a1", "org_unit_id": "u1"})
    _post(f"{base}/agents", {"name": "Max", "role_ids": ["sb"], "agent_id": f"{tag}_a2"})
    return org_id


def test_changes_of_a_shared_organisation_are_audited(login: Any) -> None:
    tag = next(_tags)
    org_id = _shared_org(tag)
    a1, a2, a3 = (f"{tag}_a{n}" for n in (1, 2, 3))
    base = f"/org-models/{org_id}"
    # Building the organisation up to here was done without logins.
    built = len(_staffing(EventType.ORG_ASSIGNMENT_CHANGED, org=org_id))
    mod = login(f"{tag}-mod", ["modeler"])
    changes: list[tuple[str, str, dict[str, Any]]] = [
        ("post", f"{base}/agents/{a1}/deputy", {"deputy_id": a2}),
        ("post", f"{base}/org-units/u1/manager", {"manager_id": a2}),
        ("patch", f"{base}/agents/{a2}", {"role_ids": ["sb", "lt"], "org_unit_id": "u2"}),
        ("post", f"{base}/org-units/u2/parent", {"parent_id": "u1"}),
        ("post", f"{base}/agents",
         {"name": "Neu", "role_ids": ["lt"], "agent_id": a3, "deputy_id": a1}),
        # No change of who may act: a name and a mailbox.
        ("patch", f"{base}/agents/{a2}", {"name": "Max Muster"}),
        ("put", f"{base}/roles/sb/mailbox", {"mailbox": "sb@example.org"}),
    ]

    for method, path, body in changes:
        resp = getattr(client, method)(path, json=body, headers=mod)
        assert resp.status_code in (200, 201), (path, resp.text)

    events = _staffing(EventType.ORG_ASSIGNMENT_CHANGED, org=org_id)[built:]
    assert [
        (e.detail["kind"], e.detail["subject"], e.detail["old"], e.detail["new"]) for e in events
    ] == [
        ("deputy", a1, "", a2),
        ("manager", "u1", "", a2),
        ("roles", a2, "sb", "lt,sb"),
        ("org_unit", a2, "", "u2"),
        ("parent", "u2", "", "u1"),
        ("deputy", a3, "", a1),
        ("roles", a3, "", "lt"),
    ]
    for event in events:
        assert event.detail["actor"] == f"{tag}-mod"
        assert (event.instance_id, event.schema_id) == (STAFFING_PSEUDO_ID, STAFFING_PSEUDO_ID)
        assert event.agent_id is None


# --- logins -------------------------------------------------------------------


def test_logins_bound_to_a_person_are_audited(world: _World, login: Any) -> None:
    ada = login(f"{world.chef}-ada", ["admin"])
    name = f"{world.mara}-login"

    created = client.post(
        "/users",
        json={"login": name, "roles": ["operator", "modeler"], "agent_id": world.mara},
        headers=ada,
    )
    assert created.status_code == 201, created.text
    taken = client.post(
        "/users",
        json={"login": f"{name}-2", "roles": ["operator"], "agent_id": world.mara},
        headers=ada,
    )
    assert taken.status_code == 400
    assert client.delete(f"/users/{name}", headers=ada).status_code == 204
    assert client.delete(f"/users/{name}", headers=ada).status_code == 204  # idempotent

    [made] = _staffing(EventType.USER_CREATED, login=name)
    assert made.detail == {
        "login": name,
        "agent": world.mara,
        "roles": "modeler,operator",
        "actor": f"{world.chef}-ada",
    }
    assert created.json()["initial_password"] not in made.model_dump_json()
    [gone] = _staffing(EventType.USER_DELETED, login=name)
    assert gone.detail == made.detail
    assert _staffing(EventType.USER_CREATED, login=f"{name}-2") == []


def test_a_login_without_a_person_is_audited_without_one(login: Any) -> None:
    tag = next(_tags)
    ada = login(f"{tag}-ada", ["admin"])

    created = client.post(
        "/users", json={"login": f"{tag}-mod", "roles": ["modeler"]}, headers=ada
    )

    assert created.status_code == 201, created.text
    [made] = _staffing(EventType.USER_CREATED, login=f"{tag}-mod")
    assert "agent" not in made.detail


def test_a_password_reset_by_an_administrator_is_audited(world: _World, login: Any) -> None:
    """Whoever sets a password could act as that person -- so the act is on record."""

    ada = login(f"{world.chef}-ada", ["admin"])
    mod = login(f"{world.chef}-mod", ["modeler"])
    name = f"{world.mara}-login"
    login(name, ["operator"], world.mara)

    reset = client.post(f"/users/{name}/reset-password", headers=ada)
    unknown = client.post(f"/users/{name}-2/reset-password", headers=ada)
    refused = client.post(f"/users/{name}/reset-password", headers=mod)

    assert [r.status_code for r in (reset, unknown, refused)] == [200, 404, 403]
    [event] = _staffing(EventType.USER_PASSWORD_RESET, login=name)
    assert event.detail == {
        "login": name,
        "agent": world.mara,
        "roles": "operator",
        "actor": f"{world.chef}-ada",
    }
    assert (event.instance_id, event.schema_id) == (STAFFING_PSEUDO_ID, STAFFING_PSEUDO_ID)
    assert event.agent_id is None
    assert reset.json()["initial_password"] not in event.model_dump_json()
    assert _staffing(EventType.USER_PASSWORD_RESET, login=f"{name}-2") == []
    assert check_chain(api_module._audit).defects == []


# --- who reads which event ----------------------------------------------------

ABSENCES = {EventType.ABSENCE_SET, EventType.ABSENCE_DELETED}
LOGINS = {EventType.USER_CREATED, EventType.USER_DELETED, EventType.USER_PASSWORD_RESET}
ORGANISATION = {EventType.ORG_ASSIGNMENT_CHANGED}


def _change_everything(world: _World, admin: dict[str, str]) -> None:
    """One event of every staffing type, written by the administrator."""

    name = f"{world.vera}-login"
    assert world.deputy(world.chef, world.mara, headers=admin).status_code == 200
    first = world.absent(world.chef, headers=admin)
    assert first.status_code == 201
    entry = (world.chef, first.json()["id"])
    assert client.delete(
        f"/agents/{entry[0]}/absences/{entry[1]}", headers=admin
    ).status_code == 204
    world.absences.remove(entry)
    body = {"login": name, "roles": ["operator"], "agent_id": world.vera}
    assert client.post("/users", json=body, headers=admin).status_code == 201
    assert client.post(f"/users/{name}/reset-password", headers=admin).status_code == 200
    assert client.delete(f"/users/{name}", headers=admin).status_code == 204


def _read_history(headers: dict[str, str] | None = None, **params: str) -> list[AuditEvent]:
    resp = client.get("/audit", params=params, headers=headers)
    assert resp.status_code == 200, resp.text
    return [AuditEvent.model_validate(e) for e in resp.json()]


def _staffing_types(events: list[AuditEvent]) -> set[EventType]:
    return {e.event_type for e in events} & STAFFING_EVENTS


@pytest.mark.parametrize(
    ("roles", "visible"),
    [
        (["viewer"], ORGANISATION),
        # Reading one's own absences does not open those of everybody.
        (["viewer", "operator"], ORGANISATION),
        (["modeler"], ORGANISATION | ABSENCES),
        (["admin"], ORGANISATION | ABSENCES | LOGINS),
    ],
    ids=lambda v: "+".join(v) if isinstance(v, list) else "",
)
def test_a_staffing_event_is_shown_to_those_who_may_read_its_subject(
    world: _World, login: Any, roles: list[str], visible: set[EventType]
) -> None:
    _change_everything(world, login(f"{world.chef}-ada", ["admin"]))
    reader = login(f"{world.mara}-reader", roles, world.mara)

    # What the same login reads directly, i.e. the rule the history follows.
    direct = {
        "absences": client.get(f"/agents/{world.chef}/absences", headers=reader).status_code,
        "logins": client.get("/users", headers=reader).status_code,
        "organisation": client.get("/org-models", headers=reader).status_code,
    }
    assert direct == {
        "absences": 200 if ABSENCES <= visible else 403,
        "logins": 200 if LOGINS <= visible else 403,
        "organisation": 200,
    }

    assert _staffing_types(_read_history(reader)) == visible
    assert _staffing_types(_read_history(reader, instance_id=STAFFING_PSEUDO_ID)) == visible
    by_pseudo_schema = _staffing_types(_read_history(reader, schema_id=STAFFING_PSEUDO_ID))
    assert by_pseudo_schema - ORGANISATION == visible - ORGANISATION
    assert _staffing_types(_read_history(reader, schema_id=world.sid)) == ORGANISATION


def test_everything_else_in_the_history_is_shown_unchanged(world: _World, login: Any) -> None:
    """Only the answer is narrowed: same order, same hashes, nothing removed."""

    iid = world.start()
    _post(f"/instances/{iid}/complete", {"node_id": world.node, "agent_id": world.chef})
    ada = login(f"{world.chef}-ada", ["admin"])
    _change_everything(world, ada)
    viewer = login(f"{world.mara}-viewer", ["viewer"])
    stored = api_module._audit.list_all()

    assert _read_history(ada) == stored
    assert _read_history(viewer) == [
        e for e in stored if e.event_type not in ABSENCES | LOGINS
    ]
    assert _read_history(viewer, instance_id=iid) == api_module._audit.for_instance(iid)

    # Reading changed nothing, and the check covers the whole stored chain.
    assert api_module._audit.list_all() == stored
    report = client.get("/admin/audit-chain", headers=ada).json()
    assert (report["events"], report["defects"]) == (len(stored), [])


def test_a_static_token_reads_the_history_by_its_roles(world: _World, login: Any) -> None:
    _change_everything(world, login(f"{world.chef}-ada", ["admin"]))
    api_module._auth_backend = TokenAuthBackend(  # the fixture restores the backend
        {
            "t-viewer": {"subject": "bericht", "roles": ["viewer"]},
            "t-admin": {"subject": "betrieb", "roles": ["admin"]},
        }
    )

    seen = {
        token: _staffing_types(_read_history({"Authorization": f"Bearer {token}"}))
        for token in ("t-viewer", "t-admin")
    }

    assert seen == {"t-viewer": ORGANISATION, "t-admin": STAFFING_EVENTS}


def test_the_open_mode_reads_the_whole_history(world: _World) -> None:
    assert world.absent(world.chef).status_code == 201

    assert _read_history() == api_module._audit.list_all()


def test_staffing_events_are_no_timeline_of_a_case(world: _World, login: Any) -> None:
    """The case history answers for cases only -- also for an administrator."""

    ada = login(f"{world.chef}-ada", ["admin"])
    _change_everything(world, ada)

    resp = client.get(f"/instances/{STAFFING_PSEUDO_ID}/audit", headers=ada)

    assert resp.status_code == 404
    assert resp.json()["detail"] == f"instance '{STAFFING_PSEUDO_ID}' not found"


def test_every_event_without_a_case_has_a_decided_readership(
    world: _World, login: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new type is decided on; until then administrators alone read it."""

    readers = api_module._EVENT_READER_ROLES
    assert set(readers) == set(NON_PROCESS_EVENTS)

    ada = login(f"{world.chef}-ada", ["admin"])
    mod = login(f"{world.chef}-mod", ["modeler"])
    _change_everything(world, ada)
    monkeypatch.setattr(
        api_module,
        "_EVENT_READER_ROLES",
        {k: v for k, v in readers.items() if k not in ORGANISATION},
    )

    assert _staffing_types(_read_history(mod)) == ABSENCES
    assert _staffing_types(_read_history(ada)) == STAFFING_EVENTS


# --- no process steps ---------------------------------------------------------


def test_staffing_events_are_no_process_steps(world: _World, login: Any) -> None:
    """The figures and the mined map are the same with and without them."""

    iid = world.start()
    _post(f"/instances/{iid}/complete", {"node_id": world.node, "agent_id": world.chef})
    schema = api_module._get_or_404(world.sid)

    def figures() -> tuple[Any, ...]:
        events = api_module._audit.list_all()
        return (
            compute_kpis(events),
            compute_kpis(events, world.sid),
            discover_process_map(events),
            discover_process_map(events, world.sid),
            conformance(schema, events),
        )

    before = figures()
    ada = login(f"{world.chef}-ada", ["admin"])
    name = f"{world.vera}-login"

    assert world.deputy(world.chef, world.mara, headers=ada).status_code == 200
    absence = world.absent(world.chef, headers=ada)
    assert client.delete(
        f"/agents/{world.chef}/absences/{absence.json()['id']}", headers=ada
    ).status_code == 204
    world.absences.clear()
    assert client.post(
        "/users", json={"login": name, "roles": ["operator"], "agent_id": world.vera}, headers=ada
    ).status_code == 201
    assert client.post(f"/users/{name}/reset-password", headers=ada).status_code == 200
    assert client.delete(f"/users/{name}", headers=ada).status_code == 204

    # Every kind of staffing event is in the history now ...
    assert STAFFING_EVENTS <= {e.event_type for e in api_module._audit.list_all()}
    # ... and none of them moved a figure, the map or the comparison.
    assert figures() == before
    assert STAFFING_EVENTS <= NON_PROCESS_EVENTS
    assert check_chain(api_module._audit).defects == []
