# SPDX-License-Identifier: BUSL-1.1
"""The password dialog says when it is locked, and for how long.

After several wrong current passwords the core locks the password change for
a while (429 with a code and the remaining seconds). The dialog showed only
"Änderung fehlgeschlagen." for it -- a person kept trying and extended the
lock. It now shows the text of the message catalogue: why, how long to wait,
and the way out when the password is forgotten. No field is marked: the
refusal says nothing about what was typed this time.

Checked in Node (``web_vm.py``), not by regex.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from web_vm import needs_node, run_app_js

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


@needs_node
def test_the_catalogue_words_the_wait_in_seconds_and_minutes(tmp_path: Path) -> None:
    res = _run(
        r"""
const word = (params) => findingText(
  { message: "too many wrong current passwords", code: "AUTH.change-throttled", params },
  { withHint: true });
return {
  half: word({ seconds: 30 }), one: word({ seconds: 1 }), edge: word({ seconds: 119 }),
  two: word({ seconds: 120 }), odd: word({ seconds: 121 }), max: word({ seconds: 900 }),
  text: word({ seconds: "45" }), bare: word({}), zero: word({ seconds: 0 }),
};
""",
        tmp_path,
    )
    start = "Zu viele Fehlversuche mit dem aktuellen Passwort – bitte "
    assert res["half"].startswith(start + "in 30 Sekunden erneut versuchen.")
    assert res["one"].startswith(start + "in 1 Sekunde erneut versuchen.")
    assert res["edge"].startswith(start + "in 119 Sekunden erneut versuchen.")
    assert res["two"].startswith(start + "in 2 Minuten erneut versuchen.")
    assert res["odd"].startswith(start + "in 3 Minuten erneut versuchen.")  # never too short
    assert res["max"].startswith(start + "in 15 Minuten erneut versuchen.")
    assert res["text"].startswith(start + "in 45 Sekunden erneut versuchen.")
    # Without a usable number the sentence still stands.
    for key in ("bare", "zero"):
        assert res[key].startswith(start + "später erneut versuchen."), key
        assert "undefined" not in res[key] and "NaN" not in res[key]
    # ... and it names the way out.
    assert "Administrator" in res["half"] and "zurücksetzen" in res["half"]


_CHANGE = r"""
state.token = "tok"; localStorage.setItem("authToken", "tok");
state.principal = { subject: "erika.sander", roles: ["operator"] };
showChangePasswordOverlay(FORCED);
const inputs = byId("auth-overlay").querySelectorAll("input");
inputs[0].value = "altes-passwort";
inputs[1].value = "neues-passwort"; inputs[2].value = "neues-passwort";
await byId("auth-overlay").querySelectorAll("form")[0].dispatch("submit", { preventDefault() {} });
await settle();
return { overlay: textOf(byId("auth-overlay")),
         stillOpen: !byId("auth-overlay").classList.contains("hidden"),
         token: state.token,
         current: inputs[0].getAttribute("aria-invalid") === "true",
         fresh: inputs[1].getAttribute("aria-invalid") === "true" };
"""

@needs_node
def test_a_second_request_meanwhile_is_worded_and_marks_no_field(tmp_path: Path) -> None:
    """A double click: the first request is still being checked."""
    busy = (
        '{ status: 429, body: { detail: { message: "a password change of this session is '
        'still being checked", code: "AUTH.change-in-progress", params: {} } } }'
    )
    snap = _run(f"answer = {busy};" + _CHANGE.replace("FORCED", "false"), tmp_path)

    assert "Der Passwortwechsel wird gerade geprüft." in snap["overlay"]
    assert "still being checked" not in snap["overlay"]
    assert (snap["current"], snap["fresh"]) == (False, False)
    assert snap["stillOpen"] is True


_THROTTLED = (
    '{ status: 429, body: { detail: { message: "too many wrong current passwords; '
    'the password change is locked for 30 more seconds", '
    'code: "AUTH.change-throttled", params: { seconds: 30 } } } }'
)


@needs_node
@pytest.mark.parametrize("forced", ["false", "true"])
def test_the_dialog_shows_the_wait_and_marks_no_field(tmp_path: Path, forced: str) -> None:
    """The same for a change of one's own accord and for the forced first one."""
    snap = _run(f"answer = {_THROTTLED};" + _CHANGE.replace("FORCED", forced), tmp_path)

    assert "Zu viele Fehlversuche mit dem aktuellen Passwort" in snap["overlay"]
    assert "in 30 Sekunden erneut versuchen." in snap["overlay"]
    assert "Änderung fehlgeschlagen." not in snap["overlay"]
    assert "too many" not in snap["overlay"]  # never the English base text
    assert "Ein Administrator kann es" in snap["overlay"]  # the way out
    assert (snap["current"], snap["fresh"]) == (False, False)
    # The session is still valid: the dialog stays, nobody is logged out.
    assert snap["stillOpen"] is True
    assert snap["token"] == "tok"


@needs_node
def test_a_wrong_current_password_is_still_worded_and_marked_as_before(tmp_path: Path) -> None:
    wrong = (
        '{ status: 401, body: { detail: { message: "invalid credentials", '
        'code: "AUTH.wrong-current-password", params: {} } } }'
    )
    snap = _run(f"answer = {wrong};" + _CHANGE.replace("FORCED", "false"), tmp_path)

    assert "Aktuelles Passwort ist falsch." in snap["overlay"]
    assert (snap["current"], snap["fresh"]) == (True, False)
    assert snap["token"] == "tok"
