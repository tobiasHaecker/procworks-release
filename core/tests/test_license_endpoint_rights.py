# SPDX-License-Identifier: BUSL-1.1
"""Who may move the licence clock and trigger licence activation.

The licence layer judges expiry by a clock that only runs forward. A time
that enters this clock as "trusted" can never be taken back -- so it must come
from something the licensor signed. The promises guarded here:

* the API accepts no freely chosen time: a ``trusted_now`` in the request is
  refused, whoever sends it, and neither the clock nor the audit log changes;
* the only trusted time is the issue date of a pack whose signature was
  verified;
* advancing the clock from the server's own time is an administrator's act;
* fetching and activating a purchased pack is open to those who can start the
  purchase (modeller, administrator) -- not to every reader;
* reading the contingent stays open to every reader, and everything stays as
  it was in the open development mode;
* the web client words the refusal in German.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient
from web_vm import needs_node, run_app_js

import procworks.api as api_module
from procworks.api import app
from procworks.audit import EventType
from procworks.auth_password import (
    InMemoryCredentialStore,
    PasswordAuthBackend,
    hash_password,
)
from procworks.licensing import (
    InMemoryLicenseStore,
    License,
    LicenseKind,
    LicenseManager,
    _canonical_payload,
)

client = TestClient(app)

#: 2100-01-01 -- a time far beyond any pack's expiry.
FAR_FUTURE = 4102444800.0

ROLES = ("viewer", "operator", "modeler", "admin")


class _Clock:
    """A settable system clock for the licence manager."""

    def __init__(self, start: float) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value


def _signed_pack(
    priv: Ed25519PrivateKey,
    install_id: str,
    *,
    license_id: str = "pack1",
    issued_at: float = 1000.0,
    expires_at: float = 2000.0,
) -> str:
    """An activation token for a pack of five slots, signed by ``priv``."""

    lic = License(
        license_id=license_id, kind=LicenseKind.PACK, slots=5, customer_id="cust1",
        install_id=install_id, issued_at=issued_at, expires_at=expires_at,
    )
    signature = base64.b64encode(priv.sign(_canonical_payload(lic))).decode()
    signed = lic.model_copy(update={"signature": signature})
    return base64.b64encode(signed.model_dump_json().encode()).decode()


@pytest.fixture
def licence(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """An enforced licence manager with one active pack, at system time 1000.

    Yields the manager, its store, clock and the licensor's private key. The
    anchor writer is the real one, so a trusted time would show in the audit.
    """

    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()
    store = InMemoryLicenseStore()
    clock = _Clock(1000.0)
    manager = LicenseManager(
        store, pubkey_pem=pub, now=clock, anchor_writer=api_module._write_time_anchor
    )
    monkeypatch.setattr(api_module, "_license", manager)
    manager.activate(_signed_pack(priv, store.install_id()))
    yield {"manager": manager, "store": store, "clock": clock, "priv": priv}


@pytest.fixture
def login() -> Iterator[Any]:
    """Switch the API to password logins; yields ``login(role)`` -> headers."""

    backend = PasswordAuthBackend(InMemoryCredentialStore())
    original = api_module._auth_backend
    api_module._auth_backend = backend

    def _login(role: str) -> dict[str, str]:
        name = f"lizenz-{role}"
        backend.create_user(subject=name, login=name, roles=[role])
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


def _time_anchors() -> list[dict[str, str]]:
    return [
        event.detail
        for event in api_module._audit.list_all()
        if event.event_type is EventType.TIME_ANCHOR
    ]


# --- a freely chosen time is never trusted ----------------------------------


@pytest.mark.parametrize("role", ROLES)
def test_no_login_can_set_a_trusted_time(licence: dict[str, Any], login: Any, role: str) -> None:
    headers = login(role)
    before = licence["store"].get_time_anchor()
    anchors = _time_anchors()
    assert client.get("/license/status", headers=headers).json()["total_slots"] == 8

    res = client.post("/license/refresh-time", json={"trusted_now": FAR_FUTURE}, headers=headers)

    if role == "admin":
        assert res.status_code == 422, res.text
        detail = res.json()["detail"]
        assert detail["code"] == "LIC.time-unsigned"
        assert detail["params"] == {}
    else:
        assert res.status_code == 403, res.text
        assert res.json() == {"detail": "forbidden"}
    # The clock, the audit log and the contingent are untouched.
    assert licence["store"].get_time_anchor() == before
    assert _time_anchors() == anchors
    assert licence["manager"].now() == 1000.0
    assert client.get("/license/status", headers=headers).json()["total_slots"] == 8


def test_the_open_mode_cannot_set_a_trusted_time_either(licence: dict[str, Any]) -> None:
    before = licence["store"].get_time_anchor()

    res = client.post("/license/refresh-time", json={"trusted_now": FAR_FUTURE})

    assert res.status_code == 422, res.text
    assert res.json()["detail"]["code"] == "LIC.time-unsigned"
    assert licence["store"].get_time_anchor() == before
    assert client.get("/license/status").json()["total_slots"] == 8


@pytest.mark.parametrize("value", [0, 1, 999.5, 1000.0, -5])
def test_a_past_or_present_time_is_refused_like_a_future_one(
    licence: dict[str, Any], value: float
) -> None:
    """The refusal does not depend on the value: nothing unsigned is trusted."""

    before = licence["store"].get_time_anchor()

    res = client.post("/license/refresh-time", json={"trusted_now": value})

    assert res.status_code == 422, res.text
    assert res.json()["detail"]["code"] == "LIC.time-unsigned"
    assert licence["store"].get_time_anchor() == before


def test_the_manager_takes_no_time_from_its_caller() -> None:
    """Below the API as well: the manager has no way to be handed a time."""

    store = InMemoryLicenseStore()
    manager = LicenseManager(store, pubkey_pem="x", now=_Clock(1000.0))
    refresh: Any = manager.refresh_time  # called wrongly on purpose

    with pytest.raises(TypeError, match="refresh_time"):
        refresh(FAR_FUTURE)
    with pytest.raises(TypeError, match="trusted_now"):
        refresh(trusted_now=FAR_FUTURE)

    anchor = manager.refresh_time()
    assert anchor.high_water_mark == 1000.0 and anchor.trusted is False
    assert manager.now() == 1000.0


# --- what stays possible ----------------------------------------------------


def test_an_administrator_advances_the_clock_from_server_time(
    licence: dict[str, Any], login: Any
) -> None:
    licence["clock"].value = 1500.0

    res = client.post("/license/refresh-time", json={}, headers=login("admin"))

    assert res.status_code == 200, res.text
    assert res.json()["high_water_mark"] == 1500.0
    # Turning the system clock back afterwards changes nothing: the ratchet holds.
    licence["clock"].value = 10.0
    assert licence["manager"].now() == 1500.0


@pytest.mark.parametrize("role", ["viewer", "operator", "modeler"])
def test_only_an_administrator_advances_the_clock(
    licence: dict[str, Any], login: Any, role: str
) -> None:
    licence["clock"].value = 1500.0
    before = licence["store"].get_time_anchor()

    res = client.post("/license/refresh-time", json={}, headers=login(role))

    assert res.status_code == 403, res.text
    assert res.json() == {"detail": "forbidden"}
    assert licence["store"].get_time_anchor() == before


def test_the_open_mode_advances_the_clock_as_before(licence: dict[str, Any]) -> None:
    licence["clock"].value = 1700.0

    res = client.post("/license/refresh-time", json={})

    assert res.status_code == 200, res.text
    assert res.json()["high_water_mark"] == 1700.0


def test_a_verified_pack_is_the_trusted_time(licence: dict[str, Any]) -> None:
    """The issue date of a pack with a valid signature is a trusted lower bound."""

    newer = _signed_pack(
        licence["priv"], licence["store"].install_id(), issued_at=1800.0, expires_at=5000.0
    )

    assert client.post("/license/activate", json={"token": newer}).status_code == 200

    anchor = licence["store"].get_time_anchor()
    assert anchor is not None and anchor.trusted is True
    assert anchor.high_water_mark == 1800.0
    assert _time_anchors()[-1] == {"hwm": "1800.000", "trusted": "true"}
    licence["clock"].value = 10.0  # the system clock is turned back
    assert licence["manager"].now() == 1800.0


# --- fetching a purchased pack ----------------------------------------------


@pytest.mark.parametrize("role", ["modeler", "admin"])
def test_who_can_buy_can_fetch_the_purchased_pack(
    licence: dict[str, Any], login: Any, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    manager, store = licence["manager"], licence["store"]
    manager.new_claim("https://buy.example/claim", slots=5, months=12)
    second = _signed_pack(
        licence["priv"], store.install_id(), license_id="pack2", expires_at=3000.0
    )
    monkeypatch.setattr(api_module, "_claim_fetcher", lambda _url: second)

    res = client.post("/license/claims/poll", json={}, headers=login(role))

    assert res.status_code == 200, res.text
    assert res.json()["activated"] == 1 and res.json()["pending"] == 0
    assert res.json()["summary"]["total_slots"] == 3 + 5 + 5


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_a_reader_cannot_trigger_the_fetch(
    licence: dict[str, Any], login: Any, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    licence["manager"].new_claim("https://buy.example/claim", slots=5, months=12)
    fetched: list[str] = []
    monkeypatch.setattr(api_module, "_claim_fetcher", lambda url: fetched.append(url) or None)

    res = client.post("/license/claims/poll", json={}, headers=login(role))

    assert res.status_code == 403, res.text
    assert res.json() == {"detail": "forbidden"}
    assert fetched == []  # no outbound call was made
    assert len(licence["manager"].pending_claims()) == 1


@pytest.mark.parametrize("role", ROLES)
def test_every_reader_still_sees_the_contingent(
    licence: dict[str, Any], login: Any, role: str
) -> None:
    headers = login(role)

    status = client.get("/license/status", headers=headers)
    agents = client.get("/license/agents", headers=headers)

    assert status.status_code == 200 and status.json()["total_slots"] == 8
    assert agents.status_code == 200


# --- what a person sees ------------------------------------------------------


@needs_node
def test_the_web_client_words_the_refused_time_in_german(tmp_path: Path) -> None:
    """The refusal reaches the screen as a German sentence from the message
    catalogue -- not as the raw English message or the bare code."""

    refusal = client.post("/license/refresh-time", json={"trusted_now": FAR_FUTURE})
    assert refusal.status_code == 422

    scenario = (
        "const shown = describeError({ status: 422, detail: DETAIL });\n"
        "return { title: shown.title, lines: shown.lines };"
    ).replace("DETAIL", json.dumps(refusal.json()["detail"]))
    shown = run_app_js(scenario, tmp_path)

    assert shown["title"].startswith(
        "Eine frei angegebene Zeit übernimmt die Lizenzprüfung nicht"
    )
    assert "signierten Lizenz" in shown["title"]  # what to do instead
    assert "LIC.time-unsigned" not in shown["title"]
    assert "trusted time" not in shown["title"]
    assert shown["lines"] == []
