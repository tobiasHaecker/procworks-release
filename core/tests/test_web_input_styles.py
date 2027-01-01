# SPDX-License-Identifier: BUSL-1.1
"""Jedes Eingabefeld der Oberflaeche traegt ihre Gestaltung.

Das Stylesheet nennt die Feldtypen einzeln. Ein Typ, der dort fehlt, erscheint
in der Grundform des Browsers: weiss im dunklen Schema und schmaler als seine
Nachbarn.
"""

from __future__ import annotations

import re

import pytest
from web_source import app_js_source
from web_vm import APP_JS

_CSS = re.sub(
    r"/\*.*?\*/", "", (APP_JS.parent / "styles.css").read_text(encoding="utf-8"), flags=re.S
)
#: Typen ohne Textfeld: Haken, Knoepfe und die Dateiauswahl haben eigene Regeln.
_NOT_TYPED_INTO = {"checkbox", "radio", "file", "submit", "button", "hidden"}


def _used_types() -> set[str]:
    """Die Typen aller Textfelder, die Skripte und Startseite anlegen."""
    html = (APP_JS.parent / "index.html").read_text(encoding="utf-8")
    found = set(re.findall(r'el\("input",\s*\{[^}]*?\btype: "([a-z-]+)"', app_js_source()))
    found |= set(re.findall(r'<input\b[^>]*\btype="([a-z-]+)"', html))
    return found - _NOT_TYPED_INTO


@pytest.mark.parametrize("declaration", ["background: var(--bg)", "font-size: 16px"])
def test_every_field_type_in_use_is_styled(declaration: str) -> None:
    """Grundregel (Flaeche, Rahmen, Schrift) und mobile Schriftgroesse."""
    used = _used_types()
    assert {"text", "url", "email", "date"} <= used  # die Suche findet die Felder
    selectors = [
        rule[0]
        for rule in re.findall(r"([^{}]+)\{([^{}]*)\}", _CSS)
        if declaration in rule[1] and "input[type=text]," in rule[0]
    ]
    assert len(selectors) == 1
    styled = set(re.findall(r"input\[type=([a-z-]+)\]", selectors[0]))
    assert used - styled == set()


def test_the_calendar_symbol_follows_the_theme() -> None:
    """Der Browser zeichnet es selbst; ohne Angabe stuende es dunkel auf Dunkel."""
    assert "input[type=date] { color-scheme: dark; }" in _CSS
    assert ':root[data-theme="light"] input[type=date] { color-scheme: light; }' in _CSS
