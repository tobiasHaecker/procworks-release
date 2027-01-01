# SPDX-License-Identifier: BUSL-1.1
"""Releasing somebody else's claim names who did it and whose claim it was.

A modeller or administrator may put a claimed task back into the offer, or
restart a step its owner reported as failed. Both take work out of a person's
hands, so the history of the case records them like every other supervision
act: the acting login (``detail.actor``) where no agent stands behind the
request, and the agent whose claim was released (``detail.released_from``).

The owner's own return and restart, and every other worklist act, keep the
events they always wrote; the new fields are additive, so the hash chain and
the figures computed from the history are untouched.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

import procworks.api as api_module
from procworks.api import app
from procworks.audit import AuditEvent, EventType, check_chain, compute_kpis
from procworks.auth_password import InMemoryCredentialStore, PasswordAuthBackend, hash_password
from procworks.auth_token import TokenAuthBackend

client = TestClient(app)

ROLE_SB = {"kind": "ROLE", "ref": "sb"}


def _post(path: str, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    """POST and return the JSON body (asserting success)."""

    resp = client.post(path, json=body or {}, **kwargs)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()  # type: ignore[no-any-return]


def _case(name: str) -> tuple[str, str]:
    """A running case waiting at "Bearbeiten" (role sb: anna, bernd, mara).

    Built in the open mode, before any login exists.

    :returns: ``(instance id, node "Bearbeiten")``.
    """

    sid = _post("/schemas", {"name": name})["id"]
    _post(f"/schemas/{sid}/roles", {"name": "sb", "role_id": "sb"})
    for agent in ("anna", "bernd", "mara"):
        _post(f"/schemas/{sid}/agents", {"name": agent, "agent_id": agent, "role_ids": ["sb"]})
    schema = _post(
        f"/schemas/{sid}/serial-insert", {"label": "Bearbeiten", "after_node_id": "start"}
    )
    node = next(n["id"] for n in schema["nodes"].values() if n["label"] == "Bearbeiten")
    _post(f"/schemas/{sid}/staff-rule", {"node_id": node, "rule": ROLE_SB})
    _post(f"/schemas/{sid}/release")
    return _post(f"/schemas/{sid}/instances")["id"], node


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


def _events(iid: str, kind: EventType) -> list[AuditEvent]:
    return [e for e in api_module._audit.for_instance(iid) if e.event_type is kind]


def _act(iid: str, act: str, node: str, headers: dict[str, str], **body: str) -> Any:
    return client.post(f"/instances/{iid}/{act}", json={"node_id": node, **body}, headers=headers)


def test_forced_return_and_reset_name_the_supervisor(login: Any) -> None:
    iid, node = _case("Aufsicht – fremde Übernahme")
    bernd = login("bernd", ["operator"], "bernd")
    mod = login("mod", ["modeler"])
    mara = login("mara", ["modeler"], "mara")
    root = login("root", ["admin"])

    # A modeller without an agent binding returns bernd's claim ...
    assert _act(iid, "claim", node, bernd).status_code == 200
    assert _act(iid, "return", node, mod).status_code == 200
    # ... a modeller who is an agent herself does the same ...
    assert _act(iid, "claim", node, bernd).status_code == 200
    assert _act(iid, "return", node, mara).status_code == 200
    # ... and an administrator restarts the step bernd reported as failed.
    assert _act(iid, "fail", node, bernd, reason="Unterlagen fehlen").status_code == 200
    reset = _act(iid, "reset", node, root)
    assert reset.status_code == 200, reset.text

    by_mod, by_mara = _events(iid, EventType.ACTIVITY_RETURNED)
    assert by_mod.agent_id is None
    assert by_mod.detail == {"actor": "mod", "released_from": "bernd"}
    # The bound modeller is named as the agent she is; no login beside it.
    assert by_mara.agent_id == "mara"
    assert by_mara.detail == {"released_from": "bernd"}
    [by_root] = _events(iid, EventType.ACTIVITY_RESET)
    assert by_root.agent_id is None
    assert by_root.detail == {"actor": "root", "released_from": "bernd"}
    # The task is an open offer again, for everybody eligible.
    assert reset.json()["claimed_by"] == {}
    assert check_chain(api_module._audit).defects == []


def test_the_owners_own_return_and_restart_write_the_events_they_always_wrote(
    login: Any,
) -> None:
    iid, node = _case("Aufsicht – eigene Übernahme")
    bernd = login("bernd", ["operator"], "bernd")

    assert _act(iid, "claim", node, bernd).status_code == 200
    assert _act(iid, "return", node, bernd).status_code == 200
    assert _act(iid, "fail", node, bernd, reason="Unterlagen fehlen").status_code == 200
    assert _act(iid, "reset", node, bernd).status_code == 200

    for kind in (EventType.ACTIVITY_RETURNED, EventType.ACTIVITY_RESET):
        [event] = _events(iid, kind)
        assert event.agent_id == "bernd"
        assert event.detail == {}


def test_an_operator_cannot_release_a_colleagues_claim(login: Any) -> None:
    """The act stays what it was: supervision, not a colleague's choice."""

    iid, node = _case("Aufsicht – Kollegin")
    bernd = login("bernd", ["operator"], "bernd")
    anna = login("anna", ["operator"], "anna")
    assert _act(iid, "claim", node, bernd).status_code == 200

    refused = _act(iid, "return", node, anna)

    assert refused.status_code == 403, refused.text
    assert _events(iid, EventType.ACTIVITY_RETURNED) == []
    assert client.get(f"/instances/{iid}", headers=bernd).json()["claimed_by"] == {node: "bernd"}


def test_the_open_mode_records_whose_claim_was_released_but_no_login() -> None:
    """Without logins there is nobody to name -- the released owner still is."""

    iid, node = _case("Aufsicht – offener Modus")
    _post(f"/instances/{iid}/claim", {"node_id": node, "agent_id": "bernd"})
    _post(f"/instances/{iid}/return", {"node_id": node})
    _post(f"/instances/{iid}/claim", {"node_id": node, "agent_id": "bernd"})
    _post(f"/instances/{iid}/return", {"node_id": node, "agent_id": "anna"})

    unnamed, as_anna = _events(iid, EventType.ACTIVITY_RETURNED)
    assert unnamed.agent_id is None and unnamed.detail == {"released_from": "bernd"}
    assert as_anna.agent_id == "anna" and as_anna.detail == {"released_from": "bernd"}


def test_a_connected_system_releasing_a_claim_is_named_beside_the_agent() -> None:
    iid, node = _case("Aufsicht – Dienst")
    _post(f"/instances/{iid}/claim", {"node_id": node, "agent_id": "bernd"})
    original = api_module._auth_backend
    api_module._auth_backend = TokenAuthBackend(
        {"tok-svc": {"subject": "svc", "roles": ["operator"]}}
    )
    try:
        svc = {"Authorization": "Bearer tok-svc"}
        assert _act(iid, "return", node, svc, agent_id="anna").status_code == 200
    finally:
        api_module._auth_backend = original

    [event] = _events(iid, EventType.ACTIVITY_RETURNED)
    assert event.agent_id == "anna"
    assert event.detail == {"actor": "svc", "released_from": "bernd"}


def test_the_figures_of_the_process_do_not_change_with_the_trace(login: Any) -> None:
    """Return and restart are no process steps -- with or without the trace."""

    iid, node = _case("Aufsicht – Kennzahlen")
    bernd = login("bernd", ["operator"], "bernd")
    mod = login("mod", ["modeler"])
    before = compute_kpis(api_module._audit.for_instance(iid))

    assert _act(iid, "claim", node, bernd).status_code == 200
    assert _act(iid, "return", node, mod).status_code == 200

    after = compute_kpis(api_module._audit.for_instance(iid))
    assert after == before
    assert (after.total_instances, after.running, after.activity_stats) == (1, 1, [])
