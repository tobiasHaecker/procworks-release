# SPDX-License-Identifier: BUSL-1.1
"""A reset of the installation leaves a record of itself.

The record takes those of earlier resets along -- the most recent ones one by
one, all of them as a number.

``POST /admin/reset`` removes every model, case and audit event. The new
audit chain therefore begins with one event about the reset: who did it, how
much was removed, and where the removed chain ended (its last sequence number
and hash) -- so a copy of the old chain kept elsewhere can be matched to it.
The same facts go to the server log as a warning.

The endpoint itself is unchanged: same request, same answer, and the demo
loads after it as before.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import UTC
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sql_backed_api import use_sql_backend

import procworks.api as api_module
from procworks import api_admin
from procworks.api import app
from procworks.audit import (
    CHAIN_PSEUDO_ID,
    NON_PROCESS_EVENTS,
    AuditEvent,
    EventType,
    check_chain,
    compute_kpis,
)
from procworks.auth_password import InMemoryCredentialStore, PasswordAuthBackend, hash_password

client = TestClient(app)


def _post(path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    resp = client.post(path, json=body or {})
    assert resp.status_code in (200, 201), resp.text
    return resp.json()  # type: ignore[no-any-return]


def _some_history() -> None:
    """Two models, one of them released with a running case (open mode)."""

    _post("/schemas", {"name": "Reset – Entwurf"})
    sid = _post("/schemas", {"name": "Reset – freigegeben"})["id"]
    _post(f"/schemas/{sid}/release")
    _post(f"/schemas/{sid}/instances")


def _before_the_reset() -> dict[str, str]:
    """What the record of the next reset has to say about the present state."""

    state = api_module._audit.chain_state()
    return {
        "events": str(len(api_module._audit.list_all())),
        "instances": str(len(api_module._instances.list_ids())),
        "schemas": str(len(api_module._store.list_ids())),
        "head_seq": str(state.head_seq),
        "head_hash": state.head_hash,
    }


@pytest.fixture
def admin() -> Iterator[Any]:
    """``admin(name)`` -> headers of an administrator; password mode from the first call."""

    backend = PasswordAuthBackend(InMemoryCredentialStore())
    original = api_module._auth_backend

    def _login(name: str) -> dict[str, str]:
        api_module._auth_backend = backend
        backend.create_user(subject=name, login=name, roles=["admin"], agent_id=None)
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


def test_a_reset_begins_the_new_chain_with_its_own_record(
    admin: Any, caplog: pytest.LogCaptureFixture
) -> None:
    api_module._audit.clear()  # an installation that was never reset
    _some_history()
    expected = _before_the_reset()
    assert int(expected["events"]) >= 2 and expected["head_hash"]
    ada = admin("ada")

    with caplog.at_level(logging.WARNING, logger="procworks.api"):
        resp = client.post("/admin/reset", json={}, headers=ada)

    assert resp.status_code == 200, resp.text
    [record] = api_module._audit.list_all()
    assert record.event_type is EventType.SYSTEM_RESET
    assert (record.seq, record.prev_hash) == (1, "")
    assert (record.instance_id, record.schema_id) == (CHAIN_PSEUDO_ID, CHAIN_PSEUDO_ID)
    assert record.agent_id is None
    assert record.detail == {**expected, "actor": "ada", "resets": "1"}
    assert check_chain(api_module._audit).status == "intact"
    # The same facts outlive the database in the server log.
    [line] = [r for r in caplog.records if r.levelno == logging.WARNING and "reset" in r.message]
    for fact in ("ada", expected["head_hash"], f"{expected['events']} audit events"):
        assert fact in line.getMessage()


def test_the_reset_keeps_its_request_and_its_answer(admin: Any) -> None:
    """No new mandatory field, no new field in the answer."""

    ada = admin("ada")

    resp = client.post("/admin/reset", json={}, headers=ada)

    assert resp.status_code == 200, resp.text
    assert sorted(resp.json()) == [
        "demo_loaded", "example_logins", "example_password", "instances",
        "o2c_loaded", "org_models", "schemas", "users",
    ]
    assert (resp.json()["schemas"], resp.json()["instances"]) == (0, 0)


def test_the_record_is_written_for_an_empty_installation_too() -> None:
    """Also in the open mode, which has nobody to name."""

    api_module._audit.clear()
    client.post("/admin/reset", json={})
    before = _before_the_reset()

    assert client.post("/admin/reset", json={}).status_code == 200

    [record] = api_module._audit.list_all()
    assert record.event_type is EventType.SYSTEM_RESET
    # The chain that ended was the record of the reset before.
    assert before["events"] == "1" and before["head_seq"] == "1"
    [earlier] = json.loads(record.detail["earlier_resets"])
    assert {k: v for k, v in record.detail.items() if k != "earlier_resets"} == {
        **before, "instances": "0", "schemas": "0", "resets": "2",
    }
    assert "actor" not in record.detail and "actor" not in earlier


def test_the_demo_loads_after_a_reset_and_its_figures_do_not_count_the_record() -> None:
    _some_history()

    resp = client.post("/admin/reset", json={"load_demo": True})

    assert resp.status_code == 200, resp.text
    assert resp.json()["demo_loaded"] is True and resp.json()["schemas"] > 0
    events = api_module._audit.list_all()
    assert events[0].event_type is EventType.SYSTEM_RESET and events[0].seq == 1
    assert [e.event_type for e in events].count(EventType.SYSTEM_RESET) == 1
    assert check_chain(api_module._audit).status == "intact"
    # The record is no process step: the figures see the seeded cases only.
    started = {e.instance_id for e in events if e.event_type is EventType.INSTANCE_CREATED}
    assert compute_kpis(events).total_instances == len(started) > 0
    assert EventType.SYSTEM_RESET in NON_PROCESS_EVENTS
    client.post("/admin/reset", json={})  # leave nothing of the demo behind


def test_on_a_database_the_record_is_the_first_event_of_the_new_chain(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Clearing and recording happen in the one transaction of the request."""

    use_sql_backend(monkeypatch, tmp_path)
    _some_history()
    expected = _before_the_reset()
    assert int(expected["events"]) >= 2

    resp = client.post("/admin/reset", json={"load_demo": True})

    assert resp.status_code == 200, resp.text
    events = api_module._audit.list_all()
    assert events[0].event_type is EventType.SYSTEM_RESET
    assert (events[0].seq, events[0].prev_hash) == (1, "")
    assert events[0].detail == {**expected, "resets": "1"}
    assert [e.seq for e in events] == list(range(1, len(events) + 1))
    report = check_chain(api_module._audit)
    assert (report.status, report.defects) == ("intact", [])


# --- several resets in a row --------------------------------------------------


@pytest.fixture(params=["memory", "database"])
def fresh_log(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> str:
    """An installation that was never reset, in memory and on a database."""

    if request.param == "database":
        use_sql_backend(monkeypatch, tmp_path)
    else:
        api_module._audit.clear()
    return str(request.param)


def _reset(headers: dict[str, str]) -> AuditEvent:
    """Reset the installation and return the record it left."""

    resp = client.post("/admin/reset", json={}, headers=headers)
    assert resp.status_code == 200, resp.text
    [record] = api_module._audit.list_all()
    assert record.event_type is EventType.SYSTEM_RESET
    report = check_chain(api_module._audit)
    assert (report.status, report.defects) == ("intact", [])
    return record


def _as_earlier(record: AuditEvent) -> dict[str, str]:
    """What a later record has to say about this one."""

    facts = ("actor", "events", "instances", "schemas", "head_seq", "head_hash")
    return {
        "at": record.timestamp.astimezone(UTC).isoformat(),
        **{k: record.detail[k] for k in facts},
    }


def test_each_record_takes_the_earlier_ones_along(fresh_log: str, admin: Any) -> None:
    _some_history()

    # A reset removes every login but the acting one: each one is new.
    first = _reset(admin("ada"))
    second = _reset(admin("ben"))
    third = _reset(admin("ada"))

    assert (first.detail["resets"], "earlier_resets" in first.detail) == ("1", False)
    assert int(first.detail["events"]) >= 2  # the extent worth keeping
    assert second.detail["resets"] == "2"
    assert json.loads(second.detail["earlier_resets"]) == [_as_earlier(first)]
    assert third.detail["resets"] == "3"
    # Newest first, each with who, when, how much and where its chain ended.
    assert json.loads(third.detail["earlier_resets"]) == [
        _as_earlier(second), _as_earlier(first),
    ]
    assert [e["actor"] for e in json.loads(third.detail["earlier_resets"])] == ["ben", "ada"]


def test_the_list_stays_bounded_and_the_counter_counts_on(
    fresh_log: str, admin: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api_admin, "MAX_EARLIER_RESETS", 2)
    ada = admin("ada")

    records = [_reset(ada) for _ in range(5)]

    last = records[-1]
    assert last.detail["resets"] == "5"
    assert json.loads(last.detail["earlier_resets"]) == [
        _as_earlier(records[3]), _as_earlier(records[2]),
    ]


def test_a_record_from_before_resets_were_counted_is_carried_on(
    fresh_log: str, admin: Any
) -> None:
    ada = admin("ada")
    api_module._audit.append(
        EventType.SYSTEM_RESET, CHAIN_PSEUDO_ID, CHAIN_PSEUDO_ID,
        detail={"events": "76", "instances": "3", "schemas": "2",
                "head_seq": "76", "head_hash": "abc", "actor": "eva"},
    )

    record = _reset(ada)

    assert record.detail["resets"] == "2"
    [earlier] = json.loads(record.detail["earlier_resets"])
    assert (earlier["actor"], earlier["events"], earlier["head_hash"]) == ("eva", "76", "abc")


@pytest.mark.parametrize("carried", ["{", '"text"', "[1, null]"])
def test_an_unreadable_list_does_not_keep_the_installation_from_being_reset(
    admin: Any, carried: str
) -> None:
    api_module._audit.clear()
    ada = admin("ada")
    api_module._audit.append(
        EventType.SYSTEM_RESET, CHAIN_PSEUDO_ID, CHAIN_PSEUDO_ID,
        detail={"events": "5", "resets": "viele", "earlier_resets": carried},
    )

    record = _reset(ada)

    assert record.detail["resets"] == "2"
    [earlier] = json.loads(record.detail["earlier_resets"])
    assert earlier["events"] == "5"


def test_the_demo_loaded_with_a_later_reset_keeps_the_earlier_record(
    fresh_log: str, admin: Any
) -> None:
    ada = admin("ada")
    first = _reset(ada)

    resp = client.post("/admin/reset", json={"load_demo": True}, headers=ada)

    assert resp.status_code == 200, resp.text
    events = api_module._audit.list_all()
    assert json.loads(events[0].detail["earlier_resets"]) == [_as_earlier(first)]
    assert check_chain(api_module._audit).status == "intact"
    client.post("/admin/reset", json={}, headers=ada)  # leave nothing of the demo behind
