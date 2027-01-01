# SPDX-License-Identifier: BUSL-1.1
"""Ein Leser bekommt keine Aktionen angeboten, die der Kern ablehnt.

``vera.viewer`` sah in der Vorgangsansicht „Als Aufsicht abschließen“ und
„Daten eingeben“, füllte die Maske aus und scheiterte erst dann mit 403. Die
Oberfläche zeigt jetzt nur, was die Rollenregeln des Kerns zulassen; ob ein
Eingriff im Einzelfall erlaubt ist, entscheidet weiter allein der Kern.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from web_source import app_js_source
from web_vm import needs_node, run_app_js

_CASE = r"""
const inst = { id: "i1", state: "RUNNING", is_test: false };
const schema = { staff_rules: { n1: { kind: "ROLE", ref: "r" } } };
const label = (x) => (x ? textOf(x) : null);
const out = {};
for (const [who, roles, agent] of [["viewer", ["viewer"], null],
    ["operator", ["operator"], "a1"], ["admin", ["admin"], null]]) {
  state.principal = { subject: who, roles, agent_id: agent };
  out[who] = {
    staffed: label(completionActionFor(inst, "n1", { label: "Prüfen" }, ["a1"], schema)),
    unstaffed: label(completionActionFor(inst, "n1", { label: "Prüfen" }, [], schema)),
  };
}
return out;
"""


@needs_node
def test_viewer_gets_no_completion_action(tmp_path: Path) -> None:
    res = run_app_js(_CASE, tmp_path)
    assert res["viewer"] == {"staffed": None, "unstaffed": None}
    # Gegenproben: Bearbeiter schließt eigene Aufgabe ab, Admin als Aufsicht.
    assert res["operator"]["staffed"] == "Abschließen"
    assert res["admin"]["staffed"] == "Als Aufsicht abschließen"
    assert res["admin"]["unstaffed"] == "Als Aufsicht abschließen"


def test_data_entry_button_follows_the_core_roles() -> None:
    src = app_js_source()
    start = src.index("const canEditData =")
    guard = src[start:src.index(";", start)]
    assert 'hasRole("operator", "modeler", "admin")' in guard  # Schreibrolle
    assert ('hasRole("modeler", "admin") || inst.is_test || mayActForOthers() || ownOpenStep'
            in guard)  # wie _authorize_data_write: Aufsicht, Test, Token/Integration, eigene
    own = src[src.index("const ownOpenStep ="):start]
    assert 'hasRole("operator")' in own and "includes(meAgent)" in own


_DATA_ENTRY = r"""
const inst = { id: "i1", schema_id: "s", state: "RUNNING", is_test: false, node_states: {},
  data_values: {} };
state.schema = { id: "s", name: "P", version: 1, lifecycle_state: "RELEASED", edges: [],
  nodes: { n1: { id: "n1", type: "ACTIVITY", label: "Prüfen" } }, staff_rules: {},
  data_elements: { betrag: { id: "betrag", name: "Betrag", data_type: "INTEGER",
    source: "INSTANCE" } }, data_accesses: [] };
state.schemaId = "s"; state.instance = inst; state.authMode = "password";
state.worklist = { ready_activities: ["n1"] };
let tasks = null;   // null: die Aufgabenliste laesst sich nicht laden
respond((p) => {
  if (p === "/instances/i1/tasks") return tasks ? { body: tasks } : { status: 503, body: {} };
  return { body: p.endsWith("/migration-target") ? null : [] };
});
const offered = async () => {
  const box = el("div");
  await renderInstanceDetail(box, true);
  return box.querySelectorAll("button").some((b) => textOf(b) === "Daten eingeben");
};
"""


@needs_node
@pytest.mark.parametrize(
    ("tasks", "operator"),
    [
        ('[{ node_id: "n1", eligible_agents: ["a1", "a2"] }]', True),
        ('[{ node_id: "n1", eligible_agents: ["a1", "a2"], claimed_by: "a1" }]', True),
        ('[{ node_id: "n1", eligible_agents: ["a2"], claimed_by: "a1" }]', True),
        ('[{ node_id: "n1", eligible_agents: ["a1", "a2"], claimed_by: "a2" }]', False),
        ('[{ node_id: "n1", eligible_agents: ["a2"] }]', False),
        ("[]", False),
        ("null", True),  # unbekannt: der Knopf bleibt, der Kern erklaert
    ],
)
def test_data_entry_is_offered_for_own_open_steps_only(
    tmp_path: Path, tasks: str, operator: bool
) -> None:
    res = run_app_js(
        _DATA_ENTRY
        + f"tasks = {tasks};"
        + r"""
const out = {};
for (const [who, roles, agent] of [["operator", ["operator"], "a1"], ["viewer", ["viewer"], null],
    ["modeler", ["modeler"], null], ["admin", ["admin"], null]]) {
  state.principal = { subject: who, roles, agent_id: agent };
  out[who] = await offered();
}
return out;
""",
        tmp_path,
    )
    # Leser nie, Modellierer und Admin (mit Begruendung) immer.
    assert res == {"operator": operator, "viewer": False, "modeler": True, "admin": True}
