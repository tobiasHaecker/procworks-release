# SPDX-License-Identifier: BUSL-1.1
"""The web client words an over-long login name or password in plain German.

The core refuses a login name or a password beyond its upper length with a
code and the limit. The login mask and the password dialog showed only
"Anmeldung fehlgeschlagen." / "Änderung fehlgeschlagen." for anything but a
wrong password -- a person could not tell what to do. Both now show the text
of the message catalogue for a refusal that carries a code: what is wrong,
the limit, and what to do. The user administration words its own refusal of
an over-long login the same way.

Checked in Node (``web_vm.py``), not by regex.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from web_vm import needs_node, run_app_js

from procworks.auth_password import MAX_LOGIN_LENGTH, MAX_PASSWORD_LENGTH

_SETUP = r"""
state.passwordLogin = true; state.authMode = "password";
document.body.appendChild(byId("content"));
document.body.appendChild(byId("modal-root"));
document.body.appendChild(byId("auth-overlay"));
let answer = { status: 204 };
respond(() => answer);
const settle = () => new Promise((r) => setTimeout(r, 5));
"""


def _run(scenario: str, tmp_path: Path) -> dict[str, Any]:
    result = run_app_js(_SETUP + scenario, tmp_path)
    assert isinstance(result, dict)
    return result


def _coded(status: int, code: str, params: str) -> str:
    """JS literal of a coded refusal with an English ``message``."""

    return (
        f'{{ status: {status}, body: {{ detail: {{ message: "the value is too long", '
        f'code: "{code}", params: {params} }} }} }}'
    )


@needs_node
def test_the_catalogue_words_every_length_refusal(tmp_path: Path) -> None:
    res = _run(
        r"""
const word = (code, params) => describeError({ status: 422,
  detail: { message: "the value is too long", code, params } }).title;
return {
  login: word("AUTH.login-too-long", { max: MAX_LOGIN }),
  password: word("AUTH.password-too-long", { max: MAX_PW, field: "password" }),
  current: word("AUTH.password-too-long", { max: MAX_PW, field: "current_password" }),
  fresh: word("AUTH.password-too-long", { max: MAX_PW, field: "new_password" }),
  bare: word("AUTH.password-too-long", {}),
  created: word("USERS.login-too-long", { max: "MAX_LOGIN" }),
};
""".replace("MAX_LOGIN", str(MAX_LOGIN_LENGTH)).replace("MAX_PW", str(MAX_PASSWORD_LENGTH)),
        tmp_path,
    )
    assert res["login"].startswith("Der Login-Name ist zu lang (höchstens 254 Zeichen).")
    assert "Bitte" in res["login"]  # says what to do
    assert res["password"].startswith("Das Passwort ist zu lang (höchstens 1.024 Zeichen).")
    assert res["current"].startswith(
        "Das aktuelle Passwort ist zu lang (höchstens 1.024 Zeichen)."
    )
    assert res["fresh"].startswith("Das neue Passwort ist zu lang (höchstens 1.024 Zeichen).")
    assert "Bitte" in res["fresh"]
    # Without parameters the sentence still stands (no "undefined", no English).
    assert res["bare"].startswith("Das Passwort ist zu lang.")
    assert res["created"].startswith("Der Login-Name ist zu lang (höchstens 254 Zeichen).")
    for text in res.values():
        assert "undefined" not in text and "too long" not in text, text


_LOGIN = r"""
showLoginOverlay();
const inputs = byId("auth-overlay").querySelectorAll("input");
inputs[0].value = "erika.sander"; inputs[1].value = "geheim";
await byId("auth-overlay").querySelectorAll("form")[0].dispatch("submit", { preventDefault() {} });
await settle();
return { overlay: textOf(byId("auth-overlay")),
         marked: inputs[1].getAttribute("aria-invalid") === "true" };
"""


@needs_node
def test_the_login_mask_names_an_over_long_name_or_password(tmp_path: Path) -> None:
    for code, params, start in (
        ("AUTH.login-too-long", "{ max: 254 }", "Der Login-Name ist zu lang"),
        ("AUTH.password-too-long", '{ max: 1024, field: "password" }',
         "Das Passwort ist zu lang"),
    ):
        snap = _run(f"answer = {_coded(422, code, params)};" + _LOGIN, tmp_path)
        assert start in snap["overlay"], code
        assert "Anmeldung fehlgeschlagen." not in snap["overlay"], code
        assert "too long" not in snap["overlay"], code
        # Nothing was said about the password being wrong.
        assert snap["marked"] is False, code


@needs_node
def test_the_login_mask_keeps_its_other_messages(tmp_path: Path) -> None:
    """Unchanged: wrong password, throttling, and an answer without a code."""

    wrong = _run('answer = { status: 401, body: { detail: "invalid credentials" } };' + _LOGIN,
                 tmp_path)
    assert "Login oder Passwort ist falsch." in wrong["overlay"] and wrong["marked"] is True

    wait = "Zu viele fehlgeschlagene Anmeldeversuche. Bitte in 30 Sekunden erneut versuchen."
    throttled = _run(f'answer = {{ status: 429, body: {{ detail: "{wait}" }} }};' + _LOGIN,
                     tmp_path)
    assert wait in throttled["overlay"] and throttled["marked"] is False

    plain = _run('answer = { status: 500, body: { detail: "Internal Server Error" } };' + _LOGIN,
                 tmp_path)
    assert "Anmeldung fehlgeschlagen." in plain["overlay"]
    assert "Internal Server Error" not in plain["overlay"]


_CHANGE = r"""
state.token = "tok"; localStorage.setItem("authToken", "tok");
state.principal = { subject: "erika.sander", roles: ["operator"] };
showChangePasswordOverlay(false);
const inputs = byId("auth-overlay").querySelectorAll("input");
inputs[0].value = "altes-passwort";
inputs[1].value = "neues-passwort"; inputs[2].value = "neues-passwort";
await byId("auth-overlay").querySelectorAll("form")[0].dispatch("submit", { preventDefault() {} });
await settle();
return { overlay: textOf(byId("auth-overlay")),
         current: inputs[0].getAttribute("aria-invalid") === "true",
         fresh: inputs[1].getAttribute("aria-invalid") === "true" };
"""


@needs_node
def test_the_password_dialog_names_and_marks_the_over_long_field(tmp_path: Path) -> None:
    for field, start, marks in (
        ("current_password", "Das aktuelle Passwort ist zu lang", (True, False)),
        ("new_password", "Das neue Passwort ist zu lang", (False, True)),
    ):
        params = f'{{ max: 1024, field: "{field}" }}'
        snap = _run(f"answer = {_coded(422, 'AUTH.password-too-long', params)};" + _CHANGE,
                    tmp_path)
        assert start in snap["overlay"], field
        assert "Änderung fehlgeschlagen." not in snap["overlay"], field
        assert (snap["current"], snap["fresh"]) == marks, field


@needs_node
def test_the_password_dialog_keeps_its_other_messages(tmp_path: Path) -> None:
    """Unchanged: the policy refusal marks the new password, a plain error says so."""

    too_short = _coded(400, "PW.too-short", '{ min: "8" }')
    short = _run(f"answer = {too_short};" + _CHANGE, tmp_path)
    assert "mindestens 8 Zeichen" in short["overlay"]
    assert (short["current"], short["fresh"]) == (False, True)

    plain = _run('answer = { status: 500, body: { detail: "Internal Server Error" } };' + _CHANGE,
                 tmp_path)
    assert "Änderung fehlgeschlagen." in plain["overlay"]
    assert (plain["current"], plain["fresh"]) == (False, False)
