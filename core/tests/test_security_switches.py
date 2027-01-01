# SPDX-License-Identifier: BUSL-1.1
"""A security switch with an unreadable value never falls to the unsafe side.

``PROCWORKS_AUTH`` selects the authentication backend,
``PROCWORKS_EGRESS_DENY`` locks all outbound deliveries, and
``PROCWORKS_SECRET_REFS`` lists the permitted signing-secret references. The
promises guarded here:

* the open mode is entered only without the variable or with ``open``, and
  the start says loudly that authentication is off;
* any other unknown value stops the start, naming the variable, the value and
  the permitted values;
* blanks and letter case around a known value are tolerated;
* the egress lock reads an unknown value as locked, and the start refuses it;
* the list of signing-secret references is in force as soon as it is set to
  anything: a value that names no usable variable permits nothing, and the
  start refuses every entry that is no variable name or names a setting of
  the server.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import procworks.api as api_module
import procworks.outbox as outbox_module
from procworks import OpenAuthBackend, WebhookError, create_auth_backend
from procworks.auth_password import PasswordAuthBackend
from procworks.auth_token import TokenAuthBackend
from procworks.outbox import (
    check_egress_switch,
    check_secret_refs_list,
    resolve_target,
    secret_ref_allowed,
)

_AUTH = "PROCWORKS_AUTH"
_EGRESS = "PROCWORKS_EGRESS_DENY"
_SECRET_REFS = "PROCWORKS_SECRET_REFS"


# --- PROCWORKS_AUTH ---------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["passwort", "Password1", "oidc", "jwt,", "open,password", "none", "0", "false",
     '"password"', "pass word", "", "   "],
)
def test_an_unknown_auth_mode_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(_AUTH, value)

    with pytest.raises(ValueError) as refused:
        create_auth_backend()

    message = str(refused.value)
    assert message.startswith(f"Invalid {_AUTH}")
    assert repr(value) not in message
    # The operator learns what is permitted ...
    for mode in ("'open'", "'token'", "'password'", "'jwt'"):
        assert mode in message
    # ... and why the API does not simply start.
    assert "without authentication" in message


def test_without_the_variable_the_development_mode_is_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(_AUTH, raising=False)

    assert isinstance(create_auth_backend(), OpenAuthBackend)


@pytest.mark.parametrize("value", ["open", " OPEN ", "Open\n"])
def test_the_open_mode_can_be_asked_for_by_name(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(_AUTH, value)

    assert isinstance(create_auth_backend(), OpenAuthBackend)


@pytest.mark.parametrize("value", ["password", " Password ", "PASSWORD\t"])
def test_blanks_and_case_around_a_known_mode_are_tolerated(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv(_AUTH, value)

    assert isinstance(create_auth_backend(), PasswordAuthBackend)


def test_the_token_mode_is_still_selected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_AUTH, " Token ")
    monkeypatch.setenv(
        "PROCWORKS_TOKENS_JSON", json.dumps({"t": {"subject": "s", "roles": ["viewer"]}})
    )

    assert isinstance(create_auth_backend(), TokenAuthBackend)


def test_the_start_says_loudly_that_authentication_is_off(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(api_module, "_auth_backend", OpenAuthBackend())

    with caplog.at_level("WARNING", logger="procworks.api"), TestClient(api_module.app):
        pass

    [warning] = [r for r in caplog.records if "AUTHENTICATION IS OFF" in r.getMessage()]
    assert warning.levelname == "WARNING"
    assert "every role" in warning.getMessage() and _AUTH in warning.getMessage()


def test_a_start_with_logins_does_not_warn(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from procworks.auth_password import InMemoryCredentialStore

    monkeypatch.setattr(
        api_module, "_auth_backend", PasswordAuthBackend(InMemoryCredentialStore())
    )

    with caplog.at_level("WARNING", logger="procworks.api"), TestClient(api_module.app):
        pass

    assert "AUTHENTICATION IS OFF" not in caplog.text


# --- PROCWORKS_EGRESS_DENY --------------------------------------------------


@pytest.mark.parametrize("value", ["1", "true", "YES", " on ", "On"])
def test_the_egress_lock_is_on_for_a_yes(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(_EGRESS, value)

    check_egress_switch()  # a readable value: the start goes on
    assert outbox_module._egress_denied() is True


@pytest.mark.parametrize("value", ["0", "false", "NO", " off ", "", "  "])
def test_the_egress_lock_is_off_for_a_no_or_nothing(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(_EGRESS, value)

    check_egress_switch()
    assert outbox_module._egress_denied() is False


def test_the_egress_lock_is_off_without_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_EGRESS, raising=False)

    check_egress_switch()
    assert outbox_module._egress_denied() is False
    assert resolve_target("https://hooks.example.net/in").host == "hooks.example.net"


@pytest.mark.parametrize("value", ["enable", "enabled", "ja", "2", "deny", "tru", "1,"])
def test_an_unreadable_egress_value_locks_and_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(_EGRESS, value)

    # Whoever wrote something here wanted the lock: nothing goes out ...
    assert outbox_module._egress_denied() is True
    with pytest.raises(WebhookError) as locked:
        resolve_target("https://hooks.example.net/in")
    assert locked.value.code == "WH.egress-locked"
    # ... and the start names the variable and what is permitted.
    with pytest.raises(ValueError) as refused:
        check_egress_switch()
    message = str(refused.value)
    assert message.startswith(f"Invalid {_EGRESS}: expected")
    assert repr(value) not in message
    assert "1, true, yes, on" in message and "0, false, no, off" in message


def test_the_api_start_refuses_an_unreadable_egress_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_EGRESS, "enable")

    with pytest.raises(ValueError, match=f"Invalid {_EGRESS}: expected"), TestClient(
        api_module.app
    ):
        pass


# --- PROCWORKS_SECRET_REFS --------------------------------------------------


def _reads_as_unset() -> bool:
    """Does the list currently stand aside, so that the naming rule decides?

    Without a list a new reference is permitted by its name and a stored one
    under any name; with a list in force, neither of these two unlisted
    names is.
    """

    return secret_ref_allowed("OTHER_SECRET") and secret_ref_allowed("HOOK_KEY_ALT", stored=True)


def test_an_empty_variable_is_no_list_of_secret_references(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Compose hands an unset ``${VAR:-}`` over as the empty string; blanks are
    # already something (see the unreadable lists below).
    monkeypatch.setenv(_SECRET_REFS, "")

    check_secret_refs_list()
    assert _reads_as_unset() is True


def test_without_the_variable_there_is_no_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_SECRET_REFS, raising=False)

    check_secret_refs_list()
    assert _reads_as_unset() is True


@pytest.mark.parametrize(
    ("value", "permitted"),
    [
        ("WH_SECRET", ["WH_SECRET"]),
        (" WH_SECRET , ERP_KEY ", ["WH_SECRET", "ERP_KEY"]),
        ("hook_key_alt,_K9", ["hook_key_alt", "_K9"]),
        ("PROCWORKS_WEBHOOK_SECRET,PROCWORKS_ERP_PUSH_SECRET", ["PROCWORKS_WEBHOOK_SECRET"]),
        # A trailing or doubled comma is no entry.
        ("WH_SECRET,", ["WH_SECRET"]),
        ("WH_SECRET,,ERP_KEY", ["WH_SECRET", "ERP_KEY"]),
    ],
)
def test_a_readable_list_lets_the_start_go_on_and_is_exhaustive(
    monkeypatch: pytest.MonkeyPatch, value: str, permitted: list[str]
) -> None:
    monkeypatch.setenv(_SECRET_REFS, value)

    check_secret_refs_list()
    for name in permitted:
        assert secret_ref_allowed(name) is True
        assert secret_ref_allowed(name, stored=True) is True
    assert _reads_as_unset() is False


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (" ", "it is set but names no variable"),
        ("\t", "it is set but names no variable"),
        ("\n  ", "it is set but names no variable"),
        (",", "it is set but names no variable"),
        (" , ", "it is set but names no variable"),
        (",,,", "it is set but names no variable"),
        ('"WH_SECRET"', "entry 1 of 1 is not a variable name (it contains '\"')"),
        ("'WH_SECRET'", 'entry 1 of 1 is not a variable name (it contains "\'")'),
        ("WH_SECRET;ERP_KEY", "entry 1 of 1 is not a variable name (it contains ';')"),
        ("WH_SECRET ERP_KEY", "entry 1 of 1 is not a variable name (it contains ' ')"),
        ("WH_SECRET,ERP-KEY", "entry 2 of 2 is not a variable name (it contains '-')"),
        ("WH_SECRET=abc", "entry 1 of 1 is not a variable name (it contains '=')"),
        (
            "A_SECRET,B_SECRET,9LIVES",
            "entry 3 of 3 is not a variable name (it starts with a digit)",
        ),
        ("WH_SECRÉT", "entry 1 of 1 is not a variable name (it contains 'É')"),
        ("$WH_SECRET", "entry 1 of 1 is not a variable name (it contains '$')"),
        (
            "WH_SECRET,PROCWORKS_ADMIN_PASSWORD",
            "entry 2 of 2 (PROCWORKS_ADMIN_PASSWORD) is a setting of the server itself",
        ),
        ("database_url", "entry 1 of 1 (DATABASE_URL) is a setting of the server itself"),
        ("PGPASSWORD,WH_SECRET", "entry 1 of 2 (PGPASSWORD) is a setting of the server itself"),
        (
            "PROCWORKS_SECRET_REFS",
            "entry 1 of 1 (PROCWORKS_SECRET_REFS) is a setting of the server itself",
        ),
    ],
)
def test_an_unreadable_list_locks_and_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, value: str, reason: str
) -> None:
    monkeypatch.setenv(_SECRET_REFS, value)
    monkeypatch.setenv("PROCWORKS_ADMIN_PASSWORD", "Start-Passwort-1")

    # Whoever wrote something here wanted a list: it never reads as "no
    # list", and an entry that cannot be used permits nothing ...
    assert _reads_as_unset() is False
    for name in ("PROCWORKS_ADMIN_PASSWORD", "DATABASE_URL", "PGPASSWORD", '"WH_SECRET"'):
        assert secret_ref_allowed(name) is False
        assert secret_ref_allowed(name, stored=True) is False
    # ... and the start names the variable, the entry and the rule.
    with pytest.raises(ValueError) as refused:
        check_secret_refs_list()
    message = str(refused.value)
    assert message.startswith(f"Invalid {_SECRET_REFS}: {reason}")
    assert "separated by commas" in message or "Remove it" in message


def test_the_usable_entries_of_an_unreadable_list_still_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process that runs anyway permits what is plainly listed, nothing more."""

    monkeypatch.setenv(_SECRET_REFS, "WH_SECRET,ERP-KEY,PROCWORKS_TOKENS")

    assert secret_ref_allowed("WH_SECRET") is True
    assert secret_ref_allowed("ERP-KEY", stored=True) is False
    assert secret_ref_allowed("ERP_KEY", stored=True) is False
    assert secret_ref_allowed("PROCWORKS_TOKENS", stored=True) is False


def test_the_refusal_does_not_repeat_an_entry_that_is_no_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A value pasted into the list by mistake must not end up in the log."""

    monkeypatch.setenv(_SECRET_REFS, "WH_SECRET,gEh3im/Wert+x9==")

    with pytest.raises(ValueError) as refused:
        check_secret_refs_list()
    message = str(refused.value)
    assert "entry 2 of 2 is not a variable name (it contains '/')" in message
    assert "gEh3im" not in message and "x9" not in message


@pytest.mark.parametrize("value", [" , ", " "])
def test_the_api_start_refuses_an_unreadable_list_of_secret_references(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(_SECRET_REFS, value)

    refusal = f"Invalid {_SECRET_REFS}: it is set but names no variable"
    with pytest.raises(ValueError, match=refusal), TestClient(api_module.app):
        pass


def test_the_api_starts_with_a_readable_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_SECRET_REFS, "WH_SECRET, PROCWORKS_WEBHOOK_SECRET")

    with TestClient(api_module.app) as started:
        assert started.get("/health").status_code == 200
