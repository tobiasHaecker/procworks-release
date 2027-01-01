# SPDX-License-Identifier: BUSL-1.1
"""Ein Vorgang wird immer mit seinem eigenen Modell gezeigt.

Der Client haelt zwei Modelle auseinander: das in der Kopfzeile gewaehlte
(``state.schemaId`` und ``state.schema`` gehoeren immer zusammen) und das, nach
dem der geoeffnete Vorgang laeuft (``instanceModel``). Eine Sicht, die einen
Vorgang zeigt, ruehrt die Auswahl nicht an -- sonst zeigte die Modellierung
danach ein anderes Modell, als die Kopfzeile nennt. „Server nicht erreichbar“
steht nur da, wenn der Server wirklich nicht geantwortet hat.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from web_vm import needs_node, run_app_js

# Zwei Versionen desselben Prozesses und drei Vorgaenge der alten Version.
# ``instances`` ist veraenderlich, damit ein Test einen Vorgang migrieren kann.
_WORLD = r"""
const model = (id, version, step) => ({ id, name: "Antrag", version, lifecycle_state: "RELEASED",
  nodes: { start: { id: "start", type: "START", label: "Start" },
           a1: { id: "a1", type: "ACTIVITY", label: step },
           end: { id: "end", type: "END", label: "Ende" } },
  edges: [{ source: "start", target: "a1", type: "CONTROL" },
          { source: "a1", target: "end", type: "CONTROL" }],
  data_elements: {}, data_accesses: [], staff_rules: {},
  org_model: { roles: {}, org_units: {}, agents: {} } });
const models = { s1: model("s1", 1, "Alt pruefen"), s2: model("s2", 2, "Neu pruefen") };
const inst = (id) => ({ id, schema_id: "s1", schema_version: 1, state: "RUNNING",
  node_states: { start: "COMPLETED", a1: "ACTIVATED", end: "NOT_ACTIVATED" }, data_values: {} });
const instances = { i1: inst("i1"), i2: inst("i2"), i3: inst("i3") };
let schemaAnswer = null;   // (id) => Antwort statt des Modells, oder null
state.principal = { subject: "mara", roles: ["modeler"] };
state.schemaIds = ["s1", "s2"]; state.schemaId = "s1"; state.schema = models.s1;
state.schemaNames = { s1: "Antrag", s2: "Antrag" }; state.schemaVersions = { s1: 1, s2: 2 };
respond((p) => {
  let m = /^\/schemas\/(s\d)$/.exec(p);
  if (m) return (schemaAnswer && schemaAnswer(m[1])) || { body: models[m[1]] };
  m = /^\/schemas\/(s\d)\/validation$/.exec(p);
  if (m) return { body: { correct: true, findings: [], for: m[1] } };
  if (/^\/schemas\/s\d\/metrics$/.test(p)) return { body: { hints: [] } };
  if (/^\/schemas\/s\d\/migration-report$/.test(p)) return { body: { candidates: [] } };
  if (/^\/schemas\/s\d\/conformance$/.test(p)) return { status: 404, body: { detail: "none" } };
  m = /^\/instances\/(i\d)$/.exec(p);
  if (m) return { body: JSON.parse(JSON.stringify(instances[m[1]])) };
  if (/^\/instances\/i\d\/worklist$/.test(p)) return { body: { ready_activities: ["a1"] } };
  if (p === "/monitoring/instances") return { body: Object.values(instances) };
  if (p === "/instance-titles") return { body: {} };
  if (/migration-target$/.test(p)) return { body: null };
  if (p === "/monitoring/kpis" || p === "/monitoring/process-map") {
    return { status: 404, body: { detail: "none" } };
  }
  return { body: [] };
});
const settle = async () => { while (renderBusy) await new Promise((r) => setTimeout(r, 1)); };
const migrate = async (id) => {      // wie der Migrationsassistent nach dem Wechsel
  instances[id].schema_id = "s2"; instances[id].schema_version = 2;
  await loadInstance(id); await refreshSchema(); render(); await settle();
};
const shown = () => textOf(byId("content"));
const selection = () => ({ id: state.schemaId, model: state.schema && state.schema.id });
"""


@needs_node
def test_other_instances_of_the_old_version_open_after_a_migration(tmp_path: Path) -> None:
    res = run_app_js(
        _WORLD
        + r"""
state.view = "monitor";
await openInstanceFromMonitor("i1"); await settle();
const before = shown();
await migrate("i1");
const migrated = { text: shown(), sel: selection() };
await openInstanceFromMonitor("i2"); await settle();
return { before, migrated, after: shown(), sel: selection() };
""",
        tmp_path,
    )
    assert "Alt pruefen" in res["before"]
    # Der migrierte Vorgang zeigt die neue Version, die Auswahl bleibt ein Paar.
    assert "Neu pruefen" in res["migrated"]["text"]
    assert res["migrated"]["sel"] == {"id": "s1", "model": "s1"}
    # Jeder andere Vorgang der alten Version zeigt seine Details.
    assert "Alt pruefen" in res["after"]
    assert "nicht erreichbar" not in res["after"]
    assert "konnte nicht geladen werden: " not in res["after"].split("Engpässe")[0]
    assert res["sel"] == {"id": "s1", "model": "s1"}


@needs_node
def test_choosing_another_process_in_the_header_keeps_the_open_instance_intact(
    tmp_path: Path,
) -> None:
    """Monitoring mit offenem Vorgang, dann in der Kopfzeile ein anderer Prozess:
    Das Detail bleibt der Vorgang, die Modellierung bekommt die Auswahl."""
    res = run_app_js(
        _WORLD
        + r"""
state.view = "monitor";
await openInstanceFromMonitor("i1"); await settle();
await selectSchema("s2"); await settle();
return { text: shown(), sel: selection() };
""",
        tmp_path,
    )
    assert "Alt pruefen" in res["text"]
    assert res["sel"] == {"id": "s2", "model": "s2"}


@needs_node
def test_the_run_view_draws_an_instance_with_its_own_model(tmp_path: Path) -> None:
    res = run_app_js(
        _WORLD
        + r"""
state.view = "run";
await loadInstance("i1"); await selectSchema("s2"); await settle();
const other = shown();
await completeActivity("a1", instanceModel(state.instance).nodes.a1);
return { other, dialog: textOf(byId("modal-root")) };
""",
        tmp_path,
    )
    assert "Alt pruefen" in res["other"] and "Neu pruefen" not in res["other"]
    assert "Alt pruefen" in res["dialog"]


@needs_node
@pytest.mark.parametrize(
    ("answer", "expected", "outage"),
    [
        ('{ status: 404, body: { detail: "schema gone" } }', "schema gone", False),
        ('{ status: 502 }', "Server nicht erreichbar", True),
    ],
)
def test_a_missing_model_names_its_reason_and_an_outage_only_when_there_is_one(
    tmp_path: Path, answer: str, expected: str, outage: bool
) -> None:
    res = run_app_js(
        _WORLD
        + "state.view = 'monitor';\n"
        + "await openInstanceFromMonitor('i1'); await settle();\n"
        + "schemaAnswer = (id) => (id === 's2' ? "
        + answer
        + " : null);\n"
        + "instances.i1.schema_id = 's2'; instances.i1.schema_version = 2;\n"
        + "await loadInstance('i1'); render(); await settle();\n"
        + "return { text: shown(), sel: selection() };",
        tmp_path,
    )
    assert "Der gewählte Vorgang konnte nicht geladen werden: " in res["text"]
    assert expected in res["text"]
    assert ("nicht erreichbar" in res["text"]) is outage
    assert res["sel"] == {"id": "s1", "model": "s1"}


@needs_node
@pytest.mark.parametrize("failing", ["/schemas/s2", "/schemas/s2/validation"])
def test_a_failed_switch_keeps_selection_and_model_together(
    tmp_path: Path, failing: str
) -> None:
    """Scheitert das Laden (Modell oder Pruefergebnis), bleibt der bisherige
    Prozess gewaehlt und geladen -- nie die neue Kennung mit dem alten Modell."""
    res = run_app_js(
        _WORLD
        + f"const failing = {failing!r};\n"
        + r"""
const inner = globalThis.fetch;
globalThis.fetch = async (url, o) => {
  if (String(url).endsWith(failing)) {
    return { ok: false, status: 500, text: async () => JSON.stringify({ detail: "broken" }) };
  }
  return inner(url, o);
};
state.view = "monitor";
await selectSchema("s2"); await settle();
return { sel: selection(), toast: textOf(byId("toast-root")) };
""",
        tmp_path,
    )
    assert res["sel"] == {"id": "s1", "model": "s1"}
    assert "broken" in res["toast"]


@needs_node
@pytest.mark.parametrize(
    ("answer", "connected"),
    [
        ('{ status: 500, body: { detail: { code: "DB.unexpected", params: {} } } }', True),
        ("{ status: 502 }", False),
    ],
)
def test_start_calls_only_a_missing_answer_an_outage(
    tmp_path: Path, answer: str, connected: bool
) -> None:
    """Ein Fehler, mit dem der Server antwortet, ist kein Ausfall."""
    res = run_app_js(
        "const answer = () => ("
        + answer
        + ");\n"
        + r"""
respond((p) => {
  if (p === "/health") return { body: { status: "ok", version: "1" } };
  if (p === "/auth/config") return { body: { mode: "open" } };
  if (p === "/auth/me") {
    return { body: { subject: "a", roles: ["admin", "modeler", "operator", "viewer"] } };
  }
  if (p === "/schema-summaries") return answer();
  return { body: [] };
});
state.view = "help";
await boot();
while (renderBusy) await new Promise((r) => setTimeout(r, 1));
return { connected: state.connected, text: textOf(byId("content")) };
""",
        tmp_path,
    )
    assert res["connected"] is connected
    assert ("Server nicht erreichbar" in res["text"]) is not connected
