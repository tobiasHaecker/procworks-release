# SPDX-License-Identifier: BUSL-1.1
"""Nach dem Ende einer Sitzung steht nichts aus ihr mehr in der Seite.

``test_web_session_reset.py`` prueft die geladenen Vorgaenge und den
Browserspeicher; hier geht es um den Rest der Klasse: jedes Element der Seite
(auch die Kopfzeile, die unter der Anmeldemaske weiterlebt) und jedes Feld von
``state``. Ein neues Feld schlaegt hier fehl, bis es verworfen oder als
Einstellung des Geraets bzw. des Servers eingeordnet ist.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from web_source import app_js_source
from web_vm import needs_node, run_app_js

INDEX = Path(__file__).resolve().parents[2] / "web" / "index.html"

# Felder von ``state``, die das Ende der Sitzung ueberleben -- je mit Grund.
KEPT = {
    "apiBase": "Serveradresse des Geraets",
    "token": "leert, wer die Sitzung beendet",
    "principal": "setzt, wer die Sitzung beendet oder wechselt",
    "theme": "Farbschema",
    "sidebarCollapsed": "Menue-Modus",
    "modelUx": "gewaehlte Modellier-Oberflaeche",
    "cardOpen": "aufgeklappte Abschnitte der Schritt-Karte",
    "paletteTab": "aufgeklappte Palette",
    "graphMaximized": "Vollbild; endet beim Verlassen der Sicht",
    "view": "gewaehlte Sicht (traegt keine Daten)",
    "schemaId": "gewaehlter Prozess (wird mit den Rechten der neuen Person geladen)",
    "authMode": "Auskunft des Servers", "passwordLogin": "Auskunft des Servers",
    "oidc": "Auskunft des Servers", "demo": "Auskunft des Servers",
    "demoPassword": "Auskunft des Servers", "demoAutologin": "Auskunft des Servers",
    "demoLogins": "Auskunft des Servers", "demoFeedbackUrl": "Auskunft des Servers",
    "demoAutologinTried": "je Seitenaufruf ein Versuch",
    "connected": "Erreichbarkeit des Servers",
    "startPending": "Start im Ausfall",
    "_claimPolling": "Sperre eines laufenden Abrufs; er gibt sie selbst frei",
}

_WORLD = r"""
state.passwordLogin = true; state.token = "t"; state.demo = true;
state.demoLogins = []; state.demoPassword = "";
localStorage.setItem("sessionOwner", "erika");
state.principal = { subject: "erika", roles: ["admin", "modeler"],
  display_name: "Erika Geheim" };
respond((p, m) => {
  if (m !== "GET") return { status: 204 };
  if (p === "/schemas/s1") return { body: { id: "s1", name: "Geheimprojekt", version: 1,
    lifecycle_state: "ENTWURF", nodes: {}, edges: [], data_elements: {}, data_accesses: [],
    forms: {}, staff_rules: {}, org_model: null, follow_up_links: [] } };
  if (p === "/schemas/s1/validation") return { body: { correct: true, findings: [] } };
  return { body: [] };
});
state.schemaIds = ["s1"]; state.schemaId = "s1"; state.view = "org";
state.schemaNames = Object.assign(idMap(), { s1: "Geheimprojekt" });
const settle = async () => {
  for (let i = 0; i < 200 && (i < 3 || renderBusy); i += 1) {
    await new Promise((r) => setTimeout(r, 2));
  }
};
render(); renderUser(); mountDemoBanner(); toast("ok", "Geheimprojekt gespeichert");
await settle();
const seen = () => IDS.concat(["demo-banner"]).filter((id) => {
  const n = byId(id);
  if (!n) return false;
  const all = [n].concat(n.querySelectorAll("*"));
  return /[Gg]eheim/.test(textOf(n)) || all.some((x) => ["title", "aria-label", "value"]
    .some((a) => /[Gg]eheim/.test((x.getAttribute && x.getAttribute(a)) || "")));
});
const before = seen();
"""

_ENDINGS = {
    "abmelden": "await logout();\n",
    "abgelaufen": "expireSession();\n",
    "andere-person": (
        'respond((p) => p === "/auth/me"\n'
        '  ? { body: { subject: "tom", roles: ["operator"], display_name: "Tom" } }\n'
        "  : { status: 404 });\nawait loadPrincipal();\n"
    ),
}


def _ids() -> list[str]:
    return re.findall(r'\bid="([a-z-]+)"', INDEX.read_text(encoding="utf-8"))


@needs_node
@pytest.mark.parametrize("ending", list(_ENDINGS))
def test_no_element_of_the_page_names_the_former_session(tmp_path: Path, ending: str) -> None:
    res = run_app_js(
        f"const IDS = {_ids()!r};\n" + _WORLD + _ENDINGS[ending]
        + "await settle();\nreturn { before, after: seen() };",
        tmp_path,
    )
    # Die Probe sieht die Stellen, solange die Sitzung laeuft.
    assert {"schema-picker", "user-pill", "auth-user", "demo-banner", "toast-root"} <= set(
        res["before"]
    )
    assert res["after"] == []


def _state_fields() -> set[str]:
    """Jedes Feld, das der Client an ``state`` liest oder schreibt."""

    return set(re.findall(r"\bstate\.([A-Za-z_]+)", app_js_source()))


@needs_node
@pytest.mark.parametrize("ending", list(_ENDINGS))
def test_every_field_of_the_state_is_discarded_or_classified(tmp_path: Path, ending: str) -> None:
    fields = sorted(_state_fields())
    left = run_app_js(
        f"const FIELDS = {fields!r}, KEPT = {sorted(KEPT)!r}, IDS = [];\n"
        "const every = [...new Set(FIELDS.concat(Object.keys(state)))];\n"
        + _WORLD
        + r"""
// Jedes nicht eingeordnete Feld traegt jetzt etwas aus der Sitzung.
every.filter((k) => !KEPT.includes(k)).forEach((k) => {
  state[k] = Array.isArray(state[k]) ? ["Geheim"]
    : typeof state[k] === "number" ? 4711 : Object.assign(idMap(), { x: "Geheim" });
});
"""
        + _ENDINGS[ending]
        + r"""
return every.filter((k) => !KEPT.includes(k)
  && /Geheim|4711/.test(JSON.stringify(state[k] === undefined ? null : state[k])));
""",
        tmp_path,
    )
    assert left == [], (
        f"nach dem Ende der Sitzung noch belegt: {left} -- in resetSessionState (app.js) "
        "leeren oder hier in KEPT mit Grund einordnen"
    )


def test_the_classification_names_only_existing_fields() -> None:
    assert set(KEPT) <= _state_fields()
