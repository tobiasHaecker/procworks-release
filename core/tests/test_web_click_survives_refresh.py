# SPDX-License-Identifier: BUSL-1.1
"""Eine Laufzeit-Sicht tauscht ihren Inhalt nie zwischen Druecken und Loslassen aus.

Ein Klick entsteht nur, wenn beide dasselbe Element treffen. Die automatische
Aktualisierung wartet deshalb mit dem Austausch, bis der Klick angekommen ist --
aber nie laenger als eine feste Zeit, falls das Loslassen ausbleibt.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_web_instance_model import _WORLD
from web_vm import needs_node, run_app_js

_SETUP = (
    _WORLD
    + r"""
["nav", "content"].forEach((id) => document.body.appendChild(byId(id)));
wireNav();
state.view = "monitor"; render(); await settle();
const pause = (ms) => new Promise((r) => setTimeout(r, ms));
const row = () => byId("content").querySelectorAll("tr.clickable")[0];
const press = (type, target, extra) => document.dispatch(type, { target, ...extra });
if (!row().isConnected) throw new Error("Zeile steht nicht im Dokument");
"""
)


def _run(scenario: str, tmp_path: Path) -> Any:
    """Fuehrt ``scenario`` aus, waehrend das Monitoring gezeichnet steht."""
    return run_app_js(_SETUP + scenario, tmp_path)


@needs_node
def test_a_row_pressed_during_a_refresh_still_takes_the_click(tmp_path: Path) -> None:
    res = _run(
        r"""
const pressed = row();
press("pointerdown", pressed);
render({ keepScroll: true }); await pause(80);
const heldWhileDown = pressed.isConnected;
press("pointerup", pressed);
await pause(0);                       // der Klick folgt auf das Loslassen
const heldForClick = pressed.isConnected;
await pressed.click();
await settle();
return { heldWhileDown, heldForClick, chosen: state.instanceId, redrawn: !pressed.isConnected };
""",
        tmp_path,
    )
    assert res == {
        "heldWhileDown": True,
        "heldForClick": True,
        "chosen": "i1",
        "redrawn": True,
    }


@needs_node
@pytest.mark.parametrize(
    "before",
    [
        "",  # nichts gedrueckt
        'press("pointerdown", byId("nav"));',  # ausserhalb des Inhalts
        'press("pointerdown", old, { button: 2 });',  # Kontextmenue
        'press("pointerdown", old); press("pointercancel", old);',  # Wischen
    ],
)
def test_without_a_press_in_the_content_nothing_waits(tmp_path: Path, before: str) -> None:
    res = _run(
        "const old = row();"
        + before
        + r"""
render({ keepScroll: true });
await pause(40);
return { redrawn: !old.isConnected, busy: renderBusy };
""",
        tmp_path,
    )
    assert res == {"redrawn": True, "busy": False}


@needs_node
def test_a_release_that_never_comes_does_not_stop_the_view(tmp_path: Path) -> None:
    res = _run(
        r"""
const old = row(), clock = Date.now;
press("pointerdown", old);
render({ keepScroll: true }); await pause(40);
const waiting = old.isConnected;
Date.now = () => clock() + 10000;
await pause(60);
Date.now = clock;
return { waiting, redrawn: !old.isConnected, busy: renderBusy };
""",
        tmp_path,
    )
    assert res == {"waiting": True, "redrawn": True, "busy": False}


@needs_node
def test_signing_out_during_a_press_leaves_nothing_behind(tmp_path: Path) -> None:
    """Der wartende Stand gehoert zur alten Sitzung und erscheint nicht mehr."""
    res = _run(
        r"""
const old = row();
press("pointerdown", old);
render({ keepScroll: true }); await pause(40);
resetSessionState();
press("pointerup", old); await settle();
return textOf(byId("content"));
""",
        tmp_path,
    )
    assert res == ""


@needs_node
def test_a_view_change_never_waits_for_a_release(tmp_path: Path) -> None:
    """Wer waehrend eines Drucks per Tastatur die Sicht wechselt, sieht sofort
    die neue -- der Druck gilt dem Inhalt, den es gleich nicht mehr gibt."""
    res = _run(
        r"""
const old = row();
press("pointerdown", old);
render({ keepScroll: true }); await pause(40);
const waiting = old.isConnected;
state.view = "help"; render(); await pause(60);
return { waiting, title: textOf(byId("view-title")), gone: !old.isConnected, busy: renderBusy };
""",
        tmp_path,
    )
    assert res == {"waiting": True, "title": "Hilfe", "gone": True, "busy": False}


# Ein Knopf im Inhalt; ``key`` sendet die Taste wie der Browser ans Dokument.
_BUTTON = r"""
const button = byId("content").querySelectorAll("button")[0];
const key = (type, target, extra) => document.dispatch(type, { target, key: " ", ...extra });
"""


@needs_node
def test_a_button_pressed_with_the_space_bar_during_a_refresh_still_acts(tmp_path: Path) -> None:
    """Die Leertaste loest einen Knopf erst beim Loslassen aus -- wie die Maus."""
    res = _run(
        _BUTTON
        + r"""
key("keydown", button);
render({ keepScroll: true }); await pause(80);
const heldWhileDown = button.isConnected;
key("keyup", button); await pause(0);
const heldForClick = button.isConnected;
await settle();
return { heldWhileDown, heldForClick, redrawn: !button.isConnected, busy: renderBusy };
""",
        tmp_path,
    )
    assert res == {"heldWhileDown": True, "heldForClick": True, "redrawn": True, "busy": False}


@needs_node
@pytest.mark.parametrize(
    "before",
    [
        'key("keydown", button, { key: "Enter" });',  # wirkt schon beim Druecken
        'key("keydown", button, { repeat: true });',  # gehaltene Taste verlaengert nichts
        'key("keydown", byId("nav"));',  # ausserhalb des Inhalts
        'const f = el("input", { type: "text" }); button.parentNode.appendChild(f);'
        'key("keydown", f);',  # ein Leerzeichen im Textfeld ist eine Eingabe
    ],
)
def test_other_keys_never_hold_the_view(tmp_path: Path, before: str) -> None:
    res = _run(
        _BUTTON
        + before
        + r"""
render({ keepScroll: true }); await pause(40);
return { redrawn: !button.isConnected, busy: renderBusy };
""",
        tmp_path,
    )
    assert res == {"redrawn": True, "busy": False}
