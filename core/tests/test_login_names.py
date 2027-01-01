# SPDX-License-Identifier: BUSL-1.1
"""Every login that exists can be reset and removed, whatever its name.

A new login gets a name that is one step of an address in every setup
(:func:`~procworks.auth_password.login_name_problem`). A login stored before
that rule keeps its name: its owner still logs in, and an administrator
manages it through the endpoints that take the name in the body -- a name
with a slash or of dots only never arrives in a path. Checked on both store
backends and, for the user administration, in the web client.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sql_backed_api import use_sql_backend
from web_vm import needs_node, run_app_js

import procworks.api as api_module
from procworks import db
from procworks.audit import EventType
from procworks.auth_password import (
    InMemoryCredentialStore,
    InMemorySessionStore,
    PasswordAuthBackend,
    User,
    hash_password,
    login_name_problem,
    suggest_login,
)

client = TestClient(api_module.app)

#: Names an earlier version stored: each fails to arrive as one path step.
STORED_NAMES = [
    ".", "..", "a/b", "/", "x\\y", " erika ", "a%2Fb", "erika?x=1#top", "zeile\numbruch",
]

_ADMIN_PW = "admin-pw-12345"
_OLD_PW = "altes-passwort-1"


@pytest.fixture(params=["memory", "sql"])
def backend(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[PasswordAuthBackend]:
    """The API in password mode with the administrator ``chef``."""

    store: Any = InMemoryCredentialStore()
    sessions: Any = InMemorySessionStore()
    if request.param == "sql":
        url = use_sql_backend(monkeypatch, tmp_path)
        store = db.SqlAlchemyCredentialStore(url, create_tables=True)
        sessions = db.SqlAlchemySessionStore(url, create_tables=True)
    pw = PasswordAuthBackend(store, sessions=sessions)
    _put(pw, "chef", _ADMIN_PW, roles=("admin",))
    monkeypatch.setattr(api_module, "_auth_backend", pw)
    yield pw


def _put(
    pw: PasswordAuthBackend, login: str, password: str, roles: tuple[str, ...] = ("operator",)
) -> None:
    """Store a login directly -- the way an older version left it."""

    pw.store.put_user(
        User(login=login, subject=login, password_hash=hash_password(password),
             roles=frozenset(roles), must_change=False)
    )


def _headers(login: str, password: str) -> dict[str, str]:
    res = client.post("/auth/login", json={"login": login, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['token']}"}


# --- the name of a new login --------------------------------------------------


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        (".", "dots"), ("..", "dots"), ("....", "dots"),
        ("a/b", "slash"), ("/", "slash"), ("a\\b", "slash"),
        (" erika", "space"), ("erika ", "space"), ("   ", "space"), ("erika\u00a0", "space"),
        ("a\tb", "control"), ("a\nb", "control"), ("a\u202eb", "control"), ("a\u2028b", "control"),
        ("a%2Fb", "percent"), ("%2e%2E", "percent"),
    ],
)
def test_a_name_that_is_no_single_path_step_is_refused(
    backend: PasswordAuthBackend, name: str, reason: str
) -> None:
    before = {u.login for u in backend.store.list_users()}

    res = client.post(
        "/users", json={"login": name, "roles": ["operator"]},
        headers=_headers("chef", _ADMIN_PW),
    )

    assert res.status_code == 400, res.text
    detail = res.json()["detail"]
    assert detail["code"] == "USERS.login-characters"
    assert detail["params"] == {"reason": reason}
    assert {u.login for u in backend.store.list_users()} == before


@pytest.mark.parametrize(
    "name",
    ["erika.musterfrau", "erika@example.org", "jörg-bäcker", "Erika Muster", "a", ".a", "a..b",
     "100%", "50%ig", "o'neil+test", "Ελένη", "name_1", "a:b", "x?y#z&w"],
)
def test_an_ordinary_name_is_created_reset_and_removed(
    backend: PasswordAuthBackend, name: str
) -> None:
    """The former way through the path keeps working for every new login."""

    headers = _headers("chef", _ADMIN_PW)
    assert client.post(
        "/users", json={"login": name, "roles": ["operator"]}, headers=headers
    ).status_code == 201
    step = "/users/" + "".join(f"%{b:02X}" for b in name.encode())

    reset = client.post(f"{step}/reset-password", headers=headers)
    assert reset.status_code == 200, reset.text
    assert reset.json()["login"] == name
    assert client.delete(step, headers=headers).status_code == 204
    assert backend.store.get_user(name) is None


@pytest.mark.parametrize("person", ["...", "/", "Erika / Paul", "%2F", "李雷", "\u202e"])
def test_a_suggested_name_always_fits(person: str) -> None:
    assert login_name_problem(suggest_login(person)) is None


# --- a stored login outside of it ----------------------------------------------


@pytest.mark.parametrize("name", STORED_NAMES)
def test_a_stored_login_is_reset_and_removed_by_its_name_in_the_body(
    backend: PasswordAuthBackend, name: str
) -> None:
    _put(backend, name, _OLD_PW)
    own = _headers(name, _OLD_PW)  # its owner still logs in
    headers = _headers("chef", _ADMIN_PW)

    reset = client.post("/users/reset-password", json={"login": name}, headers=headers)
    assert reset.status_code == 200, reset.text
    assert reset.json()["login"] == name
    assert client.get("/auth/me", headers=own).status_code == 401  # sessions ended
    fresh = _headers(name, reset.json()["initial_password"])

    assert client.post(
        "/users/delete", json={"login": name}, headers=headers
    ).status_code == 204
    assert backend.store.get_user(name) is None
    assert client.get("/auth/me", headers=fresh).status_code == 401
    kinds = [e.event_type for e in api_module._audit.list_all()][-2:]
    assert kinds == [EventType.USER_PASSWORD_RESET, EventType.USER_DELETED]


def test_the_body_endpoints_refuse_what_the_path_endpoints_refuse(
    backend: PasswordAuthBackend,
) -> None:
    _put(backend, "ute", _OLD_PW)
    admin, ute = _headers("chef", _ADMIN_PW), _headers("ute", _OLD_PW)

    for path in ("/users/reset-password", "/users/delete"):
        body = {"login": "chef"}
        assert client.post(path, json=body, headers=ute).status_code == 403
        assert client.post(path, json=body).status_code == 401
        assert client.post(path, json={}, headers=admin).status_code == 422
    own = client.post("/users/delete", json={"login": "chef"}, headers=admin)
    assert (own.status_code, own.json()["detail"]["code"]) == (409, "USERS.delete-self")
    gone = client.post("/users/reset-password", json={"login": "niemand"}, headers=admin)
    assert (gone.status_code, gone.json()["detail"]["code"]) == (404, "USERS.unknown-login")
    assert client.post(
        "/users/delete", json={"login": "niemand"}, headers=admin
    ).status_code == 204
    assert backend.store.get_user("chef") is not None


def test_the_last_administrator_stays_whatever_the_endpoint(
    backend: PasswordAuthBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller without a stored login (machine) meets the same rule."""

    from procworks.auth import Principal

    admin = Principal(subject="extern", roles=frozenset({"admin"}))
    monkeypatch.setitem(
        api_module.app.dependency_overrides, api_module.get_principal, lambda: admin
    )
    res = client.post("/users/delete", json={"login": "chef"})
    assert (res.status_code, res.json()["detail"]["code"]) == (409, "USERS.last-admin")


# --- the user administration in the web client ----------------------------------


@needs_node
@pytest.mark.parametrize("name", STORED_NAMES)
def test_the_user_administration_manages_every_listed_login(tmp_path: Path, name: str) -> None:
    """Reset and delete reach the server with exactly the listed name; no
    request carries it in its path."""

    res = run_app_js(
        f"const NAME = {json.dumps(name)};\n"
        + r"""
state.principal = { subject: "chef", roles: ["admin"] };
const got = [];
let gone = false;
respond((p, m, b) => {
  if (m === "GET" && p === "/users") {
    return { body: gone ? [] : [{ login: NAME, subject: NAME, agent_id: null,
      roles: ["operator"], display_name: null, must_change: false }] };
  }
  got.push([m, p, b && b.login]);
  if (p === "/users/reset-password") return { body: { login: NAME, initial_password: "Init-77" } };
  if (p === "/users/delete") { gone = true; return { status: 204 }; }
  return { status: 404, body: { detail: "Not Found" } };
});
const box = el("div");
await loadUsersPanel(box);
const press = async (label) => {
  await box.querySelectorAll("button").find((b) => b.textContent === label).click();
  await byId("modal-root").querySelector("button.btn.danger").click();
  await new Promise((r) => setTimeout(r, 5));
};
await press("Passwort zurücksetzen");
const shown = byId("modal-root").querySelectorAll("input").map((i) => i.getAttribute("value"));
await press("Löschen");
return { got, shown, list: textOf(box), toasts: textOf(byId("toast-root")) };
""",
        tmp_path,
    )
    assert res["got"] == [
        ["POST", "/users/reset-password", name], ["POST", "/users/delete", name]
    ]
    assert "Init-77" in res["shown"]
    assert "Keine Logins" in res["list"]
    assert "Not Found" not in res["toasts"]
