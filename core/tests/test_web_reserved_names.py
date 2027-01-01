# SPDX-License-Identifier: BUSL-1.1
"""Vom Nutzer gewaehlte Namen und Kennungen sind im Client nur Daten.

Ein gewoehnliches JavaScript-Objekt kennt schon Eigenschaften wie
``constructor``. Der Client haelt jede Zuordnung nach Kennung oder Name
deshalb in Objekten ohne Prototyp: Antworten des Servers verlieren ihn an der
einen Stelle, an der sie ankommen (``ownKeysOnly`` in ``request``), eigene
Zuordnungen entstehen mit ``idMap()``. Geprueft wird das Verhalten mit einem
gespeicherten Modell, dessen Schritt, Merkmal, Rolle, Person und Maskengruppe
alle so heissen -- und der Quelltext, damit keine neue Stelle dazukommt.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from web_source import app_scripts
from web_vm import needs_node, run_app_js

NAMES = ["__proto__", "constructor", "toString", "hasOwnProperty", "valueOf"]

# Ein Entwurf mit genau einem Schritt; alles heisst NAME. Die Antworten gehen
# als JSON durch ``request`` wie im Betrieb.
_WORLD = r"""
const own = (v) => ({ [NAME]: v });
const agent = { id: NAME, name: "Erika", role_ids: [NAME], org_unit_id: NAME, deputy_id: null };
const model = (form) => ({ id: "s1", name: "Antrag", version: 1, lifecycle_state: "ENTWURF",
  nodes: { start: { id: "start", type: "START", label: "Start" },
           ...own({ id: NAME, type: "ACTIVITY", label: "Pruefen" }),
           end: { id: "end", type: "END", label: "Ende" } },
  edges: [{ source: "start", target: NAME, type: "CONTROL" },
          { source: NAME, target: "end", type: "CONTROL" }],
  data_elements: own({ id: NAME, name: "Betrag", data_type: "INTEGER", source: "INSTANCE" }),
  data_accesses: [{ node_id: NAME, element_id: NAME, mode: "WRITE", mandatory: true }],
  forms: form ? own({ title: "Maske", columns: 1, fields: [{ element_id: NAME, widget: "NUMBER",
    label: "Betrag", mode: "WRITE", required: true, options: [], group: NAME }] }) : {},
  staff_rules: own({ kind: "ROLE", ref: NAME, operands: [] }),
  service_bindings: {}, sub_process_bindings: {}, time_constraints: {}, node_priorities: {},
  mail_bindings: {}, escalation_policies: {}, loop_decisions: {}, follow_up_links: [],
  org_model: { roles: own({ id: NAME, name: "Pruefer" }),
    org_units: own({ id: NAME, name: "Einkauf", parent_id: null, manager_id: NAME }),
    agents: own(agent) } });
let withForm = true;
const sent = [];
const instance = { id: "i1", schema_id: "s1", schema_version: 1, state: "RUNNING",
  node_states: { start: "COMPLETED", ...own("ACTIVATED") }, data_values: {}, claimed_by: {},
  node_details: {}, performed_by: {} };
respond((p, method, body) => {
  if (method !== "GET") { sent.push([p, body]); return { body: {} }; }
  if (p === "/schemas/s1") return { body: model(withForm) };
  if (p === "/schemas/s1/validation") return { body: { correct: true, findings: [] } };
  if (p === "/schemas/s1/metrics") return { body: { hints: [] } };
  if (p === "/instances/i1") return { body: instance };
  if (p === "/instances/i1/worklist") return { body: { ready_activities: [NAME] } };
  if (p === "/instances/i1/tasks") return { body: [{ node_id: NAME, eligible_agents: [NAME] }] };
  if (p === "/directory/agents") {
    return { body: [{ agent_id: NAME, name: "Erika", org_model_id: "o1" }] };
  }
  if (p === "/instance-titles" || p.startsWith("/license")) return { body: {} };
  return { body: [] };
});
state.principal = { subject: "mara", roles: ["modeler"] };
state.schemaIds = ["s1"]; state.schemaId = "s1";
const settle = async () => {
  for (let i = 0; i < 200; i += 1) {
    await new Promise((r) => setTimeout(r, 2));
    if (!renderBusy) return;
  }
  throw new Error("Zeichnen haengt");
};
const show = async (view) => { state.view = view; render(); await settle(); };
const shown = () => textOf(byId("content"));
const failed = () => !!byId("content").querySelector(".view-failure");
const dialog = () => byId("modal-root");
"""


def _world(name: str) -> str:
    return f"const NAME = {name!r};\n" + _WORLD


@needs_node
@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("form", ["true", "false"])
@pytest.mark.parametrize("ux", ["card", "classic"])
def test_both_modelling_surfaces_draw_the_selected_step(
    tmp_path: Path, name: str, form: str, ux: str
) -> None:
    res = run_app_js(
        _world(name)
        + f"withForm = {form}; state.modelUx = {ux!r};\n"
        + r"""
await refreshSchema();
state.selectedNode = NAME;
await show("model");
return { failed: failed(), text: shown() };
""",
        tmp_path,
    )
    assert res["failed"] is False, res["text"]
    assert "Pruefen" in res["text"]
    assert "Pruefer" in res["text"]      # Bearbeiterregel ueber den Rollennamen
    assert "Betrag" in res["text"]


@needs_node
@pytest.mark.parametrize("name", NAMES)
def test_designer_opens_previews_the_group_and_saves(tmp_path: Path, name: str) -> None:
    res = run_app_js(
        _world(name)
        + r"""
await refreshSchema();
openFormDesigner(NAME);
const text = textOf(dialog());
await dialog().querySelector(".modal-f").querySelector(".btn.primary").click();
return { text, sent, title: textOf(dialog()) };
""",
        tmp_path,
    )
    assert "Eingabemaske bearbeiten" in res["text"]
    assert name in res["text"].split("Vorschau")[1]     # Ueberschrift der Gruppe
    (path, body), = res["sent"]
    assert path == f"/schemas/s1/nodes/{name}/form"
    assert body["fields"][0]["group"] == name


@needs_node
@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("form", ["true", "false"])
def test_the_step_can_be_completed_with_its_value(
    tmp_path: Path, name: str, form: str
) -> None:
    """„Erledigen“ oeffnet die Maske, und der Wert kommt beim Server an."""
    res = run_app_js(
        _world(name)
        + f"withForm = {form};\n"
        + r"""
await refreshSchema(); await loadInstance("i1"); await show("run");
const view = { failed: failed(), text: shown() };
await completeActivity(NAME, null);
const field = dialog().querySelector("input");
field.value = "7";
await dialog().querySelector(".modal-f").querySelector(".btn.primary").click();
return { view, sent: sent.map(([p, b]) => [p, Object.entries(b.data)]) };
""",
        tmp_path,
    )
    assert res["view"]["failed"] is False, res["view"]["text"]
    assert "Erika" in res["view"]["text"]
    assert res["sent"] == [["/instances/i1/complete", [[name, 7]]]]


@needs_node
@pytest.mark.parametrize("name", NAMES)
def test_every_other_view_draws_the_stored_model(tmp_path: Path, name: str) -> None:
    res = run_app_js(
        _world(name)
        + r"""
await refreshSchema(); await loadAgentDirectory(); await loadInstance("i1");
const out = {};
for (const view of ["data", "org", "integration", "tasks", "monitor", "testrun", "run"]) {
  await show(view);
  out[view] = failed() ? "FAILED: " + shown() : shown();
}
return { out, simulation: textOf(simulationPanel(state.schema)),
  prefill: simulationPanel(state.schema).querySelector("input").value };
""",
        tmp_path,
    )
    assert not [v for v, t in res["out"].items() if t.startswith("FAILED")], res["out"]
    assert "Einkauf" in res["out"]["org"] and "Pruefer" in res["out"]["org"]
    assert res["prefill"] == ""


@needs_node
@pytest.mark.parametrize("name", NAMES)
def test_a_missing_entry_is_missing(tmp_path: Path, name: str) -> None:
    """Kein Eintrag heisst kein Eintrag: keine Maske, keine Regel, kein Name."""
    res = run_app_js(
        f"const NAME = {name!r};\n"
        + r"""
respond(() => ({ body: { org: null, deep: [{ forms: {} }] } }));
const data = await api.get("/x");
state.schemaNames = idMap();
return { deep: data.deep[0].forms[NAME] === undefined, top: data[NAME] === undefined,
  role: describeRule({ kind: "ROLE", ref: NAME, operands: [] }, { org_model: null }),
  label: schemaLabel(NAME), finding: findingText({ code: NAME, message: "Klartext" }),
  type: typeName(NAME), view: hasRole(...(VIEW_ROLES[NAME] || [])) };
""",
        tmp_path,
    )
    assert res["deep"] is True and res["top"] is True
    assert name in res["role"]
    assert res["label"] == name
    assert res["finding"] == "Klartext"
    assert res["type"] == name


@needs_node
def test_values_that_are_objects_are_still_shown_as_text(tmp_path: Path) -> None:
    """Grenzfall: Ein Beispieldatensatz mit geschachteltem Wert (Datenquelle)."""
    res = run_app_js(
        r"""
respond(() => ({ body: [{ id: 1, adresse: { ort: "Ulm" }, tags: [{ a: 1 }] }] }));
const box = el("div");
renderSampleRecords(box, "Kunden", await api.get("/x"));
return { text: textOf(box), value: formatValue(null, (await api.get("/x"))[0].adresse) };
""",
        tmp_path,
    )
    assert '{"ort":"Ulm"}' in res["text"]
    assert '{"a":1}' in res["text"]
    assert res["value"] == '{"ort":"Ulm"}'


def _code_lines() -> list[tuple[str, int, str]]:
    """Alle Codezeilen des Clients (ohne reine Kommentarzeilen)."""
    out = []
    for script in app_scripts():
        for i, line in enumerate(script.read_text(encoding="utf-8").splitlines(), 1):
            if not line.lstrip().startswith(("//", "*", "/*")):
                out.append((script.name, i, line))
    return out


@pytest.mark.parametrize(
    ("what", "pattern"),
    [
        ("Zuordnung mit {} angelegt -- idMap() verwenden", r"(?<!\}) = \{\}(?=[;,)]| *$)"),
        ("Ersatzobjekt {} nach Schluessel gelesen -- idMap() verwenden",
         r'\|\| \{\}\)+\[(?!["\'])'),
        ("Tabelle ohne `__proto__: null` als ersten Eintrag",
         r"^const [A-Z][A-Z_]+ = \{(?! __proto__: null,)(?=.*\S)"),
    ],
)
def test_no_new_lookup_on_an_ordinary_object(what: str, pattern: str) -> None:
    """Waechter ueber die Klasse: Zuordnungen nach Name oder Kennung haben
    nie einen Prototyp."""
    hits = [f"{f}:{i}: {ln.strip()[:100]}" for f, i, ln in _code_lines() if re.search(pattern, ln)]
    assert not hits, what + "\n" + "\n".join(hits)


def test_every_label_table_starts_without_a_prototype() -> None:
    """Mehrzeilige Tabellen: die Zeile nach der Klammer ist `__proto__: null`."""
    lines = _code_lines()
    missing = [
        f"{f}:{i}: {ln}"
        for (f, i, ln), (_, _, following) in zip(lines, lines[1:], strict=False)
        if re.search(r"^const [A-Z][A-Z_]+ = \{$", ln) and following.strip() != "__proto__: null,"
    ]
    assert not missing, "\n".join(missing)
