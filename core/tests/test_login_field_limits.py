# SPDX-License-Identifier: BUSL-1.1
"""Login name and passwords have an upper length at the boundary.

The limits are generous -- the longest e-mail address for the name, 1024
characters for a password, so every passphrase fits -- and they are checked
first of all: before the password is hashed and before the throttle counts,
a longer value costs nothing and leaves nothing behind. The refusal carries
a code of its own, so the client names the reason, and it names the limit --
never what was typed.

A login longer than the limit could never log in, so none can be created.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

import procworks.api as api_module
from procworks.api import app
from procworks.auth_password import (
    MAX_LOGIN_LENGTH,
    MAX_PASSWORD_LENGTH,
    InMemoryCredentialStore,
    PasswordAuthBackend,
    hash_password,
)

client = TestClient(app)

PASSWORD = "richtig-123"


@pytest.fixture
def backend() -> Iterator[PasswordAuthBackend]:
    """Password mode with one ready administrator (``admin``)."""

    pw = PasswordAuthBackend(InMemoryCredentialStore())
    pw.create_user(subject="admin", login="admin", roles=["admin"])
    _set_password(pw, "admin", PASSWORD)
    original = api_module._auth_backend
    api_module._auth_backend = pw
    try:
        yield pw
    finally:
        api_module._auth_backend = original


def _set_password(pw: PasswordAuthBackend, login: str, password: str) -> None:
    user = pw.store.get_user(login)
    assert user is not None
    pw.store.put_user(
        user.model_copy(update={"password_hash": hash_password(password), "must_change": False})
    )


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _login(login: str, password: str) -> Any:
    return client.post("/auth/login", json={"login": login, "password": password})


@pytest.fixture
def no_hashing(backend: PasswordAuthBackend, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make every key derivation of the backend a test failure; lists what ran."""

    ran: list[str] = []

    def refuse(name: str) -> Any:
        def _call(*_args: Any, **_kwargs: Any) -> Any:
            ran.append(name)
            raise AssertionError(f"{name} must not run for an over-long input")

        return _call

    for name in ("verify_login", "prepare_password_change"):
        monkeypatch.setattr(backend, name, refuse(name))
    return ran


def _throttle_records() -> int:
    return len(api_module._login_throttle._strikes)


def test_the_limits_are_the_documented_ones() -> None:
    assert MAX_LOGIN_LENGTH == 254  # the longest e-mail address
    assert MAX_PASSWORD_LENGTH == 1024


# --- login --------------------------------------------------------------------------


def test_an_over_long_login_name_is_refused_before_anything_is_checked(
    backend: PasswordAuthBackend, no_hashing: list[str]
) -> None:
    resp = _login("a" * (MAX_LOGIN_LENGTH + 1), "irgendwas")
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "AUTH.login-too-long"
    assert detail["params"] == {"max": MAX_LOGIN_LENGTH}
    assert no_hashing == []
    assert _throttle_records() == 0


def test_an_over_long_password_is_refused_unhashed_and_the_answer_never_carries_it(
    backend: PasswordAuthBackend, no_hashing: list[str]
) -> None:
    typed = "KENNZEICHEN-" + "p" * MAX_PASSWORD_LENGTH
    resp = _login("admin", typed)
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "AUTH.password-too-long"
    assert detail["params"] == {"max": MAX_PASSWORD_LENGTH, "field": "password"}
    assert "KENNZEICHEN" not in resp.text
    assert no_hashing == []
    assert _throttle_records() == 0


def test_a_very_long_login_name_leaves_nothing_behind(
    backend: PasswordAuthBackend, no_hashing: list[str]
) -> None:
    for i in range(30):
        resp = _login(f"{i}-" + "x" * 900_000, "irgendwas")
        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == "AUTH.login-too-long"
    assert _throttle_records() == 0
    assert no_hashing == []


def test_refused_lengths_do_not_count_against_the_address(
    backend: PasswordAuthBackend,
) -> None:
    """Thirty refused requests are no failed logins: the right password still works."""

    for _ in range(30):
        assert _login("admin", "p" * (MAX_PASSWORD_LENGTH + 1)).status_code == 422
    assert _login("admin", PASSWORD).status_code == 200


def test_name_and_password_at_the_limit_are_checked_like_any_other(
    backend: PasswordAuthBackend,
) -> None:
    """Boundary: exactly the limit is an ordinary (here: wrong) login."""

    resp = _login("a" * MAX_LOGIN_LENGTH, "p" * MAX_PASSWORD_LENGTH)
    assert resp.status_code == 401, resp.text
    assert resp.json()["detail"] == "invalid credentials"
    assert _throttle_records() == 2  # the name and the address


def test_a_long_passphrase_logs_in(backend: PasswordAuthBackend) -> None:
    passphrase = "korrekt pferd batterie heftklammer " * 29  # 1015 characters
    assert MAX_PASSWORD_LENGTH - 20 < len(passphrase) <= MAX_PASSWORD_LENGTH
    _set_password(backend, "admin", passphrase)
    resp = _login("admin", passphrase)
    assert resp.status_code == 200, resp.text


def test_a_login_at_the_limit_can_be_created_and_logs_in(
    backend: PasswordAuthBackend,
) -> None:
    admin = backend.login("admin", PASSWORD).token
    longest = "e" * (MAX_LOGIN_LENGTH - len("@example.org")) + "@example.org"
    created = client.post(
        "/users", json={"login": longest, "roles": ["viewer"]}, headers=_bearer(admin)
    )
    assert created.status_code == 201, created.text
    resp = _login(longest, created.json()["initial_password"])
    assert resp.status_code == 200, resp.text


def test_a_login_beyond_the_limit_cannot_be_created(backend: PasswordAuthBackend) -> None:
    admin = backend.login("admin", PASSWORD).token
    resp = client.post(
        "/users",
        json={"login": "e" * (MAX_LOGIN_LENGTH + 1), "roles": ["viewer"]},
        headers=_bearer(admin),
    )
    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "USERS.login-too-long"
    assert detail["params"] == {"max": str(MAX_LOGIN_LENGTH)}
    assert [u.login for u in backend.store.list_users()] == ["admin"]


def test_a_name_that_suggests_an_over_long_login_is_refused_as_well(
    backend: PasswordAuthBackend,
) -> None:
    """Without a login the name suggests one -- it is held to the same limit."""

    admin = backend.login("admin", PASSWORD).token
    resp = client.post(
        "/users",
        json={"display_name": "Anna " + "Lang " * 60, "roles": ["viewer"]},
        headers=_bearer(admin),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["code"] == "USERS.login-too-long"
    assert [u.login for u in backend.store.list_users()] == ["admin"]


# --- password change ----------------------------------------------------------------


def _change(token: str, current: str, new: str) -> Any:
    return client.post(
        "/auth/change-password",
        json={"current_password": current, "new_password": new},
        headers=_bearer(token),
    )


@pytest.mark.parametrize(
    ("field", "current", "new"),
    [
        ("current_password", "KENNZEICHEN-" + "c" * MAX_PASSWORD_LENGTH, "neues-passwort-1"),
        ("new_password", PASSWORD, "KENNZEICHEN-" + "n" * MAX_PASSWORD_LENGTH),
    ],
)
def test_an_over_long_password_in_a_change_is_refused_before_hashing(
    backend: PasswordAuthBackend, monkeypatch: pytest.MonkeyPatch,
    field: str, current: str, new: str,
) -> None:
    session = backend.login("admin", PASSWORD).token
    ran: list[str] = []
    monkeypatch.setattr(
        backend, "prepare_password_change", lambda *_a, **_k: ran.append("prepare")
    )

    resp = _change(session, current, new)

    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "AUTH.password-too-long"
    assert detail["params"] == {"max": MAX_PASSWORD_LENGTH, "field": field}
    assert "KENNZEICHEN" not in resp.text
    assert ran == []
    # Nothing changed: the old password still logs in.
    assert _login("admin", PASSWORD).status_code == 200


def test_a_new_password_at_the_limit_is_accepted_and_logs_in(
    backend: PasswordAuthBackend,
) -> None:
    session = backend.login("admin", PASSWORD).token
    longest = "s" * MAX_PASSWORD_LENGTH
    assert _change(session, PASSWORD, longest).status_code == 204
    assert _login("admin", longest).status_code == 200


def test_the_change_still_needs_a_session_before_any_length_is_judged(
    backend: PasswordAuthBackend,
) -> None:
    """Without a session the answer stays the plain 401, whatever was sent."""

    resp = client.post(
        "/auth/change-password",
        json={"current_password": "c" * (MAX_PASSWORD_LENGTH + 1), "new_password": "x"},
    )
    assert resp.status_code == 401
    assert resp.json()["detail"] == "missing session token"


# --- other auth modes -------------------------------------------------------------------


def test_without_password_login_the_endpoint_stays_unknown() -> None:
    """Open mode: there is no password login, over-long input or not."""

    resp = _login("a" * (MAX_LOGIN_LENGTH + 1), "p" * (MAX_PASSWORD_LENGTH + 1))
    assert resp.status_code == 404
    assert resp.json()["detail"] == "password login is not enabled"
