# SPDX-License-Identifier: BUSL-1.1
"""Ein Fehler in einer Sicht haelt die Oberflaeche nie an.

Wirft eine Sicht -- sofort oder erst nach dem Laden --, steht in dieser Sicht
eine verstaendliche Meldung, und jede andere Sicht zeichnet weiter.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from web_vm import needs_node, run_app_js

_SETUP = r"""
state.principal = { subject: "mara", roles: ["modeler"] };
const settle = async () => {      // begrenzt: eine haengende Sperre ist ein Befund, kein Warten
  for (let i = 0; i < 100; i += 1) {
    await new Promise((r) => setTimeout(r, 2));
    if (!renderBusy) return;
  }
};
const panel = () => byId("content").querySelector(".view-failure");
const boom = () => { const missing = undefined; return missing.fields; };
VIEW_META.help.fn = () => {
  clear(byId("content")); byId("content").appendChild(el("p", null, "Hilfeseite"));
};
"""


@needs_node
@pytest.mark.parametrize("view", ["model", "org", "run", "monitor"])
@pytest.mark.parametrize("when", ["sync", "async"])
def test_a_throwing_view_says_so_and_the_next_view_draws(
    tmp_path: Path, view: str, when: str
) -> None:
    """Modellier- und Laufzeit-Sichten (mit Zwischenbehaelter), beide Arten."""
    thrower = "() => boom()" if when == "sync" else "async () => { await null; boom(); }"
    res = run_app_js(
        _SETUP
        + f"VIEW_META.{view}.fn = {thrower};\n"
        + f"state.view = {view!r};\n"
        + r"""
let escaped = null;
try { render(); } catch (e) { escaped = String(e); }
await settle();
const failed = { text: textOf(panel()), role: panel() && panel().getAttribute("role"),
  toast: textOf(byId("toast-root")), busy: byId("content").getAttribute("aria-busy") };
state.view = "help"; render(); await settle();
return { escaped, failed, next: textOf(byId("content")), locked: renderBusy };
""",
        tmp_path,
    )
    assert res["escaped"] is None
    assert "Diese Ansicht konnte nicht angezeigt werden" in res["failed"]["text"]
    assert "Die übrigen Ansichten" in res["failed"]["text"]
    assert res["failed"]["role"] == "alert"
    assert res["failed"]["busy"] is None
    # Ein Fehler, eine Meldung: kein roher englischer Text als Kurzmeldung.
    assert res["failed"]["toast"] == ""
    assert res["locked"] is False
    assert res["next"] == "Hilfeseite"


@needs_node
def test_the_failed_view_shows_nothing_of_the_previous_one(tmp_path: Path) -> None:
    """Unter dem neuen Titel steht nie der Inhalt der alten Sicht."""
    res = run_app_js(
        _SETUP
        + r"""
state.view = "help"; render(); await settle();
VIEW_META.model.fn = () => boom();
state.view = "model"; render(); await settle();
return textOf(byId("content"));
""",
        tmp_path,
    )
    assert "Hilfeseite" not in res
    assert "Diese Ansicht konnte nicht angezeigt werden" in res


@needs_node
def test_a_view_that_recovers_draws_again_with_the_offered_button(tmp_path: Path) -> None:
    res = run_app_js(
        _SETUP
        + r"""
const good = VIEW_META.help.fn;
VIEW_META.help.fn = () => boom();
state.view = "help"; render(); await settle();
VIEW_META.help.fn = good;
await panel().querySelector("button").click(); await settle();
return textOf(byId("content"));
""",
        tmp_path,
    )
    assert res == "Hilfeseite"


@needs_node
def test_a_refused_request_names_the_reason_of_the_server(tmp_path: Path) -> None:
    """Eine Ablehnung ist kein Fehler der Anwendung: Der Grund steht in der Sicht."""
    res = run_app_js(
        _SETUP
        + r"""
VIEW_META.org.fn = async () => {
  clear(byId("content")); await null;
  throw { status: 403, detail: "forbidden" };
};
state.view = "org"; render(); await settle();
return { text: textOf(byId("content")), failure: !!panel() };
""",
        tmp_path,
    )
    assert "Dafür fehlt dir die Berechtigung." in res["text"]
    assert "Fehler der Anwendung" not in res["text"]


@needs_node
def test_an_ended_session_leaves_no_message_behind_the_login(tmp_path: Path) -> None:
    res = run_app_js(
        _SETUP
        + r"""
VIEW_META.org.fn = async () => {
  await null; resetSessionState();
  throw { status: 401, sessionExpired: true, noticeShown: true,
    detail: { code: "AUTH.session-expired", params: {} } };
};
state.view = "org"; render(); await settle();
return textOf(byId("content"));
""",
        tmp_path,
    )
    assert res == ""


@needs_node
def test_a_failing_frame_does_not_lock_the_app(tmp_path: Path) -> None:
    """Auch ein Fehler vor der Sicht (Kopfzeile) gibt die Sperre frei."""
    res = run_app_js(
        _SETUP
        + r"""
const picker = globalThis.renderSchemaPicker;
globalThis.renderSchemaPicker = () => boom();
state.view = "org"; VIEW_META.org.fn = () => {};
let escaped = null;
try { render(); } catch (e) { escaped = String(e); }
await settle();
const text = textOf(panel());
globalThis.renderSchemaPicker = picker;
state.view = "help"; render(); await settle();
return { escaped, text, next: textOf(byId("content")) };
""",
        tmp_path,
    )
    assert res["escaped"] is None
    assert "Diese Ansicht konnte nicht angezeigt werden" in res["text"]
    assert res["next"] == "Hilfeseite"
