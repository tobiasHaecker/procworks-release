# SPDX-License-Identifier: BUSL-1.1
"""Im Masken-Designer wirkt der erste Klick nach einer Eingabe.

Das Feld „Gruppe“ baute bei ``change`` den ganzen Designer neu. ``change``
feuert beim Verlassen des Felds -- also schon beim Drücken auf „+ Feld
hinzufügen“; der Knopf wurde vor dem Loslassen ersetzt, der Klick ging ins
Leere. Jetzt erneuert die Gruppe nur die Vorschau -- und zwar beim Tippen:
Erneuerte erst das Verlassen des Felds sie, wüchse der Dialog um die neue
Überschrift, und „Speichern“ rückte unter dem Mauszeiger weg.
"""

from __future__ import annotations

from pathlib import Path

from web_vm import needs_node, run_app_js


@needs_node
def test_group_change_keeps_the_add_button_and_updates_the_preview(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
state.schema = { id: "s", name: "P", version: 1, lifecycle_state: "ENTWURF",
  nodes: { a: { id: "a", type: "ACTIVITY", label: "Erfassen" } }, edges: [],
  data_elements: { betrag: { id: "betrag", name: "Betrag", data_type: "INTEGER",
    source: "INSTANCE" } },
  data_accesses: [], forms: {}, staff_rules: {}, service_bindings: {} };
state.schemaId = "s";
openFormDesigner("a");
const root = byId("modal-root");
const addBtn = () => root.querySelectorAll("button").find((b) => textOf(b).includes("Feld hinzuf"));
if (!root.querySelector(".fd-field")) await addBtn().click();
const before = addBtn();
const group = root.querySelectorAll(".fd-cell").find((c) => textOf(c).startsWith("Gruppe"))
  .querySelector("input");
group.value = "Kopfdaten";
await group.dispatch("input");
await group.dispatch("change");      // Fokus verlässt das Feld (Mausdruck auf den Knopf)
const same = addBtn() === before;     // der Knopf wurde nicht ersetzt
await before.click();
return { same, fields: root.querySelectorAll(".fd-field").length,
  preview: textOf(root.querySelector(".fd-preview")) };
""",
        tmp_path,
    )
    assert res["same"] is True
    assert res["fields"] == 2
    assert "Kopfdaten" in res["preview"]


@needs_node
def test_leaving_the_group_field_changes_nothing_in_the_dialog(tmp_path: Path) -> None:
    """Die Vorschau zeigt die Gruppe beim Tippen; das Verlassen des Felds
    zeichnet nichts mehr, was einen Knopf verschieben koennte."""
    res = run_app_js(
        r"""
state.schema = { id: "s", name: "P", version: 1, lifecycle_state: "ENTWURF",
  nodes: { a: { id: "a", type: "ACTIVITY", label: "Erfassen" } }, edges: [],
  data_elements: { betrag: { id: "betrag", name: "Betrag", data_type: "INTEGER",
    source: "INSTANCE" } },
  data_accesses: [], staff_rules: {}, service_bindings: {},
  forms: { a: { title: "", columns: 1, fields: [{ element_id: "betrag", widget: "NUMBER",
    label: "Betrag", mode: "WRITE", required: true, options: [], group: "" }] } } };
state.schemaId = "s";
openFormDesigner("a");
const root = byId("modal-root");
const everything = () => root.querySelectorAll("*");
const preview = () => textOf(root.querySelector(".fd-preview"));
const group = root.querySelectorAll(".fd-cell").find((c) => textOf(c).startsWith("Gruppe"))
  .querySelector("input");
const shown = [preview()];
for (const text of ["K", "Kopf", " "]) {
  group.value = text; await group.dispatch("input"); shown.push(preview());
}
group.value = "Kopf"; await group.dispatch("input");
const before = everything();
await group.dispatch("change"); await group.dispatch("blur");
const after = everything();
return { shown, same: before.length === after.length && before.every((n, i) => n === after[i]) };
""",
        tmp_path,
    )
    empty, one, more, blank = res["shown"]
    assert one == empty.replace("Vorschau", "VorschauK", 1)
    assert "Kopf" in more
    assert blank == empty  # nur Leerzeichen: keine Gruppe
    assert res["same"] is True


@needs_node
def test_the_preview_follows_label_required_mark_and_options(tmp_path: Path) -> None:
    """Jede dieser Eingaben erscheint sofort in der Vorschau, ohne dass ein
    Eingabefeld oder Knopf ersetzt wird; das Feld behaelt den Fokus."""
    res = run_app_js(
        r"""
state.schema = { id: "s", name: "P", version: 1, lifecycle_state: "ENTWURF",
  nodes: { a: { id: "a", type: "ACTIVITY", label: "Erfassen" } }, edges: [],
  data_elements: { art: { id: "art", name: "Art", data_type: "STRING", source: "INSTANCE" } },
  data_accesses: [], staff_rules: {}, service_bindings: {},
  forms: { a: { title: "", columns: 1, fields: [{ element_id: "art", widget: "DROPDOWN",
    label: "Art", mode: "WRITE", required: true, options: ["A"], group: "" }] } } };
state.schemaId = "s";
document.body.appendChild(byId("modal-root"));
openFormDesigner("a");
const root = byId("modal-root");
const preview = () => root.querySelector(".fd-preview");
const label = () => textOf(preview().querySelector("label")).split("–")[0];
const options = () => preview().querySelectorAll("option").map((o) => textOf(o)).slice(1);
const cell = (name) => root.querySelectorAll(".fd-cell").find((c) => textOf(c).startsWith(name))
  .querySelector("input");
const controls = () => root.querySelectorAll("input, select, button")
  .filter((x) => !preview().contains(x));
const before = controls(), seen = {};
const drawnAt = preview().getBoundingClientRect().height;
seen.start = [label(), options()];
const name = cell("Beschriftung"); name.focus();
name.value = "Antragsart"; await name.dispatch("input"); seen.label = label();
name.value = ""; await name.dispatch("input"); seen.empty = label();
name.value = "Antragsart"; await name.dispatch("input");
seen.focus = document.activeElement === name;
const opts = cell("Optionen"); opts.value = "Neu, Folge,"; await opts.dispatch("input");
seen.options = options();
const req = cell("Pflicht"); req.checked = false; await req.dispatch("change");
seen.optional = label();
seen.height = [preview().style.height === `${drawnAt}px`, preview().style.overflow];
const after = controls();
seen.same = before.length === after.length && before.every((n, i) => n === after[i]);
return seen;
""",
        tmp_path,
    )
    assert res["start"] == ["Art *", ["A"]]
    assert res["label"] == "Antragsart *"
    assert res["empty"] == "Art *"  # ohne Beschriftung gilt der Name des Datenelements
    assert res["options"] == ["Neu", "Folge"]
    assert res["optional"] == "Antragsart"
    assert res["focus"] is True and res["same"] is True
    # Feste Hoehe: Auch eine umbrechende Beschriftung verschiebt keinen Knopf.
    assert res["height"] == [True, "auto"]
