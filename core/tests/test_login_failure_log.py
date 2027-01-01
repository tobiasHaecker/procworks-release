# SPDX-License-Identifier: BUSL-1.1
"""A failed login leaves a log line that names where it came from.

Behind the bundled proxy the access log of the API server only shows the
proxy. So exactly the security events name the client address themselves --
the address the login throttle counts, i.e. the ``X-Forwarded-For`` header
is believed only from a trusted proxy (``PROCWORKS_TRUSTED_PROXIES``):

* a failed login writes one line with the address, and the login name if such
  a login exists. A name that does not exist is not written: people type
  their password into the name field by mistake;
* the line of a lock names the address of the last failure;
* everything else -- a successful login, an attempt refused while a lock
  runs -- writes no line with an address.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

import procworks.api as api_module
from procworks.api import TrustedProxies
from procworks.auth_password import InMemoryCredentialStore, PasswordAuthBackend

PASSWORD = "Ein-gutes-Passwort-1"
#: Public addresses (``is_private`` also counts the documentation networks).
CLIENT = "8.8.4.4"
PROXY = "172.18.0.5"


@pytest.fixture
def backend() -> Iterator[PasswordAuthBackend]:
    """Password mode with one login, ``erika``."""

    pw = PasswordAuthBackend(InMemoryCredentialStore())
    _, initial = pw.create_user(subject="erika", login="erika", roles=["operator"])
    pw.change_password("erika", initial, PASSWORD)
    original = api_module._auth_backend
    api_module._auth_backend = pw
    try:
        yield pw
    finally:
        api_module._auth_backend = original


def _login(login: str, password: str, *, peer: str = PROXY, forwarded: str | None = CLIENT) -> int:
    """Log in from ``peer``, with ``forwarded`` as ``X-Forwarded-For``; the status."""

    client = TestClient(api_module.app, client=(peer, 40000))
    headers = {"X-Forwarded-For": forwarded} if forwarded is not None else {}
    resp = client.post(
        "/auth/login", json={"login": login, "password": password}, headers=headers
    )
    return resp.status_code


def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The lines a server shows by default (warnings) of the login's logger."""

    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "procworks.auth" and record.levelno >= logging.WARNING
    ]


def test_a_failed_login_names_login_and_client_address(
    backend: PasswordAuthBackend, caplog: pytest.LogCaptureFixture
) -> None:
    assert _login("erika", "falsch-getippt") == 401

    assert _lines(caplog) == [f"login failed: login 'erika' from address '{CLIENT}'"]


def test_a_name_that_does_not_exist_is_not_written(
    backend: PasswordAuthBackend, caplog: pytest.LogCaptureFixture
) -> None:
    """Neither the text of the name field nor the password reaches the log."""

    assert _login(PASSWORD, "erika") == 401

    assert _lines(caplog) == [f"login failed: unknown login name from address '{CLIENT}'"]
    assert PASSWORD not in caplog.text


def test_the_password_is_never_part_of_the_line(
    backend: PasswordAuthBackend, caplog: pytest.LogCaptureFixture
) -> None:
    for _ in range(6):
        _login("erika", "falsch-getippt")

    assert "falsch-getippt" not in caplog.text


def test_the_header_counts_only_from_a_trusted_proxy(
    backend: PasswordAuthBackend,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The log names the address the throttle counts, never a claimed one."""

    assert _login("erika", "falsch", peer="8.8.8.8", forwarded="9.9.9.9") == 401
    monkeypatch.setattr(api_module, "_TRUSTED_PROXIES", TrustedProxies.parse("none"))
    assert _login("erika", "falsch", peer=PROXY, forwarded="9.9.9.9") == 401

    assert _lines(caplog) == [
        "login failed: login 'erika' from address '8.8.8.8'",
        f"login failed: login 'erika' from address '{PROXY}'",
    ]


def test_a_garbled_header_never_shapes_the_line(
    backend: PasswordAuthBackend, caplog: pytest.LogCaptureFixture
) -> None:
    assert _login("erika", "falsch", forwarded="irgendein text") == 401

    assert _lines(caplog) == [f"login failed: login 'erika' from address '{PROXY}'"]


def test_the_lock_line_of_a_login_names_the_address_of_the_last_failure(
    backend: PasswordAuthBackend, caplog: pytest.LogCaptureFixture
) -> None:
    for _ in range(5):
        _login("erika", "falsch", forwarded="8.8.8.8")
    caplog.clear()

    assert _login("erika", "falsch", forwarded=CLIENT) == 401

    assert (
        f"login throttled: login 'erika' locked for 0:00:30 (last from address '{CLIENT}')"
        in _lines(caplog)
    )


def test_an_attempt_refused_during_a_lock_writes_no_further_line(
    backend: PasswordAuthBackend, caplog: pytest.LogCaptureFixture
) -> None:
    """Lines come from failures the throttle counts; during a lock none is counted."""

    for _ in range(6):
        _login("erika", "falsch")
    caplog.clear()

    assert [_login("erika", "falsch") for _ in range(5)] == [429] * 5
    assert _lines(caplog) == []


def test_a_successful_login_writes_no_address(
    backend: PasswordAuthBackend, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG, logger="procworks"):
        assert _login("erika", PASSWORD) == 200

    assert CLIENT not in caplog.text
