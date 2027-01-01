# SPDX-License-Identifier: BUSL-1.1
"""Jede Auswahl einer Datei wird gelesen, auch dieselbe noch einmal.

Der Browser meldet eine Auswahl nur, wenn sich der Wert des Dateifelds aendert.
Wer eine abgelehnte Datei berichtigt und unter demselben Namen erneut waehlte,
schickte deshalb den alten Inhalt noch einmal ab.
"""

from __future__ import annotations

from pathlib import Path

from web_source import app_js_source
from web_vm import needs_node, run_app_js

# Dateifeld wie im Browser: Dieselbe Datei meldet nur dann eine Aenderung, wenn
# das Feld vorher geleert wurde. ``FileReader`` liefert den Text der Attrappe.
_DIALOG = r"""
globalThis.FileReader = class { readAsText(file) { setTimeout(() => {
  if (file.text === null) { this.onerror(); return; }
  this.result = file.text; this.onload(); }, 0); } };
["modal-root", "toast-root"].forEach((id) => document.body.appendChild(byId(id)));
const pause = () => new Promise((r) => setTimeout(r, 10));
await importBpmn();
const input = byId("modal-root").querySelector(".bpmn-file");
const choose = async (name, text) => {
  if (input.value === name) return;
  input.files = [{ name, text }]; input.value = name;
  await input.dispatch("change"); await pause(); };
const xml = () => byId("modal-root").querySelector("textarea").value;
const shown = () => textOf(byId("modal-root"));
"""


@needs_node
def test_a_corrected_file_of_the_same_name_is_read_again(tmp_path: Path) -> None:
    res = run_app_js(
        _DIALOG
        + r"""
await choose("probe.bpmn", "<alt/>"); const first = [xml(), shown()];
await choose("probe.bpmn", "<neu/>");
return { first, second: xml(), shown: shown() };
""",
        tmp_path,
    )
    assert res["first"][0] == "<alt/>" and res["second"] == "<neu/>"
    # Das Feld ist wieder leer -- welche Datei gelesen ist, steht darunter.
    assert "probe.bpmn" in res["first"][1] and "probe.bpmn" in res["shown"]


@needs_node
def test_a_file_that_cannot_be_read_can_be_chosen_again(tmp_path: Path) -> None:
    """Negativ: Lesefehler -- die Meldung nennt die Datei, der Dialog behauptet
    nicht, sie sei gelesen, und derselbe Name geht danach."""
    res = run_app_js(
        _DIALOG
        + r"""
await choose("vorher.bpmn", ""); await choose("probe.bpmn", null);
const failed = { xml: xml(), shown: shown(), toast: textOf(byId("toast-root")) };
await choose("probe.bpmn", "<neu/>");
return { failed, second: xml() };
""",
        tmp_path,
    )
    assert "probe.bpmn" in res["failed"]["toast"] and ".bpmn" not in res["failed"]["shown"].replace(
        "(.bpmn, .xml)", ""
    )
    assert res["failed"]["xml"] == "" and res["second"] == "<neu/>"


def test_every_file_field_of_the_client_is_covered() -> None:
    """Waechter: Wer ein weiteres Dateifeld baut, leert es nach der Auswahl
    ebenso und prueft es hier."""
    assert app_js_source().count('type: "file"') == 1
