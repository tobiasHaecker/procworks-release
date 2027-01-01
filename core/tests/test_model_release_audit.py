# SPDX-License-Identifier: BUSL-1.1
"""The release of a model and the start of a new revision stay on record.

Which rules a case follows is decided by the model it runs on. Releasing a
model and starting its next revision therefore each leave one event in the
audit log: the model, its version and the acting login. The events belong to
no case -- figures, process map and the history of a case do not change --
and request, answer and rights of both endpoints are what they were.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

import procworks.api as api_module
from procworks.api import app
from procworks.audit import (
    MODEL_PSEUDO_ID,
    NON_PROCESS_EVENTS,
    AuditEvent,
    EventType,
    check_chain,
    compute_kpis,
    discover_process_map,
)
from procworks.auth_password import InMemoryCredentialStore, PasswordAuthBackend, hash_password

client = TestClient(app)

MODEL_EVENTS = {EventType.SCHEMA_RELEASED, EventType.SCHEMA_REVISED}


def _post(path: str, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    resp = client.post(path, json=body or {}, **kwargs)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()  # type: ignore[no-any-return]


def _model_events(*schema_ids: str) -> list[AuditEvent]:
    return [
        e for e in api_module._audit.list_all()
        if e.event_type in MODEL_EVENTS and e.schema_id in schema_ids
    ]


@pytest.fixture
def modeller() -> Iterator[dict[str, str]]:
    """Headers of the modeller ``mod``; the API runs in password mode."""

    backend = PasswordAuthBackend(InMemoryCredentialStore())
    original = api_module._auth_backend
    api_module._auth_backend = backend
    backend.create_user(subject="mod", login="mod", roles=["modeler"], agent_id=None)
    user = backend.store.get_user("mod")
    assert user is not None
    backend.store.put_user(
        user.model_copy(update={"password_hash": hash_password("secret-pw1"), "must_change": False})
    )
    try:
        yield {"Authorization": f"Bearer {backend.login('mod', 'secret-pw1').token}"}
    finally:
        api_module._auth_backend = original


def test_release_and_revision_name_the_model_and_the_login(modeller: dict[str, str]) -> None:
    v1 = _post("/schemas", {"name": "Antrag prüfen"}, headers=modeller)["id"]
    _post(f"/schemas/{v1}/release", headers=modeller)
    v2 = _post(f"/schemas/{v1}/revision", headers=modeller)["id"]
    _post(f"/schemas/{v2}/release", headers=modeller)

    events = _model_events(v1, v2)
    assert [(e.event_type, e.schema_id, e.schema_version) for e in events] == [
        (EventType.SCHEMA_RELEASED, v1, 1),
        (EventType.SCHEMA_REVISED, v2, 2),
        (EventType.SCHEMA_RELEASED, v2, 2),
    ]
    assert [e.detail for e in events] == [
        {"actor": "mod"},
        {"source_schema_id": v1, "actor": "mod"},
        {"actor": "mod"},
    ]
    assert {(e.instance_id, e.label, e.agent_id) for e in events} == {
        (MODEL_PSEUDO_ID, "Antrag prüfen", None)
    }
    assert check_chain(api_module._audit).status == "intact"


def test_the_open_mode_names_nobody() -> None:
    sid = _post("/schemas", {"name": "Offen"})["id"]
    _post(f"/schemas/{sid}/release")

    [event] = _model_events(sid)
    assert event.detail == {}


def test_a_refused_release_or_revision_leaves_no_event() -> None:
    sid = _post("/schemas", {"name": "Einmal"})["id"]
    refused = client.post(f"/schemas/{sid}/revision", json={})  # a draft has no revision
    assert refused.status_code == 422, refused.text
    _post(f"/schemas/{sid}/release")
    again = client.post(f"/schemas/{sid}/release")
    assert again.status_code == 422, again.text

    assert [e.event_type for e in _model_events(sid)] == [EventType.SCHEMA_RELEASED]


def test_the_events_are_no_process_steps() -> None:
    assert MODEL_EVENTS <= NON_PROCESS_EVENTS
    sid = _post("/schemas", {"name": "Kennzahlen"})["id"]
    _post(f"/schemas/{sid}/release")
    events = api_module._audit.list_all()

    assert compute_kpis(events, sid).total_instances == 0
    without = [e for e in events if e.event_type not in MODEL_EVENTS]
    assert compute_kpis(events) == compute_kpis(without)
    assert discover_process_map(events) == discover_process_map(without)
    iid = _post(f"/schemas/{sid}/instances")["id"]
    history = client.get(f"/instances/{iid}/audit").json()
    assert not {e["event_type"] for e in history} & {t.value for t in MODEL_EVENTS}
