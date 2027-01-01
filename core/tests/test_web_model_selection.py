# SPDX-License-Identifier: BUSL-1.1
"""Eine Aktion wirkt immer auf das Modell, das gerade zu sehen ist.

Wechselt die Auswahl, muss das Modell erst geladen werden. Bis es da ist, gilt
das bisherige weiter: Es ist noch zu sehen, und seine Knoepfe und Dialoge
gelten ihm. Scheitert das Laden, bleibt es dabei. Eine Antwort, die nicht mehr
gebraucht wird (spaetere Wahl, Abmeldung), verfaellt.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_web_instance_model import _WORLD
from test_web_tour_logout import _TOUR_SRC
from web_vm import needs_node, run_app_js

# Drei Modelle, anhaltbare Antworten (``hold(pfad)`` liefert die Freigabe),
# einstellbare Ausfaelle (``fail``) und jeder Schreib- und Exportaufruf in ``sent``.
_SETUP = (
    _WORLD
    + r"""
models.s1.name = "Alfa"; models.s2.name = "Bravo";
models.s3 = model("s3", 1, "Dritter Schritt"); models.s3.name = "Charlie";
state.schemaIds = ["s1", "s2", "s3"];
state.schemaNames = { s1: "Alfa", s2: "Bravo", s3: "Charlie" };
state.schemaVersions = { s1: 1, s2: 2, s3: 1 };
const sent = [], held = {}, fail = new Set();
const hold = (path) => { let free; held[path] = new Promise((r) => { free = r; }); return free; };
const inner = globalThis.fetch;
globalThis.fetch = async (url, o) => {
  const path = String(url).replace(/^https?:\/\/[^/]+(\/api)?/, "");
  const writes = !!(o && o.method && o.method !== "GET");
  if (writes || path.endsWith("/bpmn")) sent.push(path);
  if (held[path]) await held[path];
  if (writes && !/\/(x|simulate)$/.test(path)) {
    return { ok: false, status: 409, text: async () => '{"detail":"abgelehnt"}' };
  }
  if (fail.has(path)) return { ok: false, status: 503, text: async () => '{"detail":"x"}' };
  return inner(url, o);
};
const tick = () => new Promise((r) => setTimeout(r, 15));
const press = async (text, root) => {
  const b = byId(root || "content").querySelectorAll("button")
    .filter((x) => x.textContent.includes(text))[0];
  if (!b) throw new Error("kein Knopf " + text);
  b.click(); await tick();
};
const step = () => (/(Alt|Neu) pruefen|Dritter Schritt/.exec(textOf(byId("content"))) || [])[0];
const now = () => ({ ...selection(), checked: state.validation && state.validation.for,
  step: step() });
const picker = () => {
  const s = byId("schema-picker").querySelector("select");
  return s.querySelectorAll("option").filter((o) => o.selected).map((o) => o.textContent)[0];
};
const pickerHint = () => byId("schema-picker").querySelector("select").getAttribute("title");
const toasts = () => textOf(byId("toast-root"));
state.view = "model"; await refreshSchema(); render(); await settle();
"""
)

_PARTS = ["", "/validation", "/metrics", "/migration-report"]


def _run(scenario: str, tmp_path: Path, before: str = "") -> Any:
    """Fuehrt ``scenario`` aus, nachdem Modell ``s1`` in der Modellierung steht."""
    return run_app_js(before + _SETUP + scenario, tmp_path)


@needs_node
@pytest.mark.parametrize("ux", ["card", "classic"])
@pytest.mark.parametrize("part", _PARTS)
def test_while_another_model_loads_the_buttons_belong_to_the_one_shown(
    tmp_path: Path, ux: str, part: str
) -> None:
    """Welche der Antworten auch fehlt: gewechselt wird erst mit der letzten."""
    res = _run(
        f"const free = hold('/schemas/s2{part}');"
        + r"""
const choosing = selectSchema("s2"); await tick();
const during = now();
await press("BPMN-Export"); await press("Neue Revision");
const early = sent.slice();
free(); await choosing; await settle();
return { during, early, after: now() };
""",
        tmp_path,
        before=f"state.modelUx = '{ux}';\n",
    )
    assert res["during"] == {"id": "s1", "model": "s1", "checked": "s1", "step": "Alt pruefen"}
    assert res["early"] == ["/schemas/s1/bpmn", "/schemas/s1/revision"]
    assert res["after"] == {"id": "s2", "model": "s2", "checked": "s2", "step": "Neu pruefen"}


@needs_node
@pytest.mark.parametrize("ux", ["card", "classic"])
def test_after_the_answer_everything_is_the_chosen_model(tmp_path: Path, ux: str) -> None:
    res = _run(
        r"""
const free = hold("/schemas/s2");
const choosing = selectSchema("s2"); await tick();
const during = picker(), hint = pickerHint();
free(); await choosing; await settle();
await press("BPMN-Export");
return { during, hint, after: now(), picker: picker(), hintAfter: pickerHint(), sent,
  stored: localStorage.getItem("schemaId") };
""",
        tmp_path,
        before=f"state.modelUx = '{ux}';\n",
    )
    # „lädt“ steht vorn: Abgeschnitten wird hinten; ganz steht es im Tooltip.
    assert res["during"] == "lädt: Bravo (v2) … – bisher Alfa (v1)"
    assert res["hint"] == res["during"] and res["hintAfter"] is None
    assert res["after"] == {"id": "s2", "model": "s2", "checked": "s2", "step": "Neu pruefen"}
    assert res["picker"] == "Bravo (v2)"
    assert res["sent"] == ["/schemas/s2/bpmn"] and res["stored"] == "s2"


@needs_node
def test_without_a_previous_model_the_header_names_only_the_one_loading(tmp_path: Path) -> None:
    res = _run(
        r"""
state.schemaId = null; adoptSchema(null); render(); await settle();
const free = hold("/schemas/s2");
const choosing = selectSchema("s2"); await tick();
const during = [picker(), pickerHint()];
free(); await choosing; await settle();
return { during, picker: picker() };
""",
        tmp_path,
    )
    assert res == {"during": ["lädt: Bravo (v2) …"] * 2, "picker": "Bravo (v2)"}


@needs_node
@pytest.mark.parametrize("fails", [False, True])
def test_a_dialog_opened_meanwhile_keeps_the_model_it_was_opened_for(
    tmp_path: Path, fails: bool
) -> None:
    """Die Antwort kommt bei offenem Dialog: Er speichert ins sichtbare Modell."""
    res = _run(
        ("fail.add('/schemas/s2');" if fails else "")
        + r"""
models.s1.lifecycle_state = "ENTWURF"; await refreshSchema(); render(); await settle();
const free = hold("/schemas/s2");
const choosing = selectSchema("s2"); await tick();
await press("Freigeben");
free(); await choosing; await settle();
const behind = now();
await press("Freigeben", "modal-root"); await settle();
return { behind, sent, picker: picker(), toasts: toasts() };
""",
        tmp_path,
    )
    assert res["behind"] == {"id": "s1", "model": "s1", "checked": "s1", "step": "Alt pruefen"}
    assert res["sent"] == ["/schemas/s1/release"]
    assert res["picker"] == "Alfa (v1)"
    assert ("Modell nicht gewechselt" in res["toasts"]) is not fails


@needs_node
def test_a_dialog_that_starts_the_change_does_not_stop_it(tmp_path: Path) -> None:
    res = _run(
        r"""
openModal("Neues Schema", el("p", null, "x"),
  async () => { await openCreatedSchema("s2"); }, "Anlegen");
await press("Anlegen", "modal-root"); await tick(); await settle();
return { after: now(), open: byId("modal-root").children.length };
""",
        tmp_path,
    )
    assert res["after"]["id"] == res["after"]["model"] == "s2" and res["open"] == 0


@needs_node
@pytest.mark.parametrize("part", ["", "/validation"])
def test_a_model_that_cannot_be_loaded_leaves_the_shown_one_chosen(
    tmp_path: Path, part: str
) -> None:
    res = _run(
        f"fail.add('/schemas/s2{part}');"
        + r"""
await selectSchema("s2"); await settle();
await press("BPMN-Export");
return { after: now(), picker: picker(), sent, toasts: toasts(),
  stored: localStorage.getItem("schemaId") };
""",
        tmp_path,
    )
    assert res["after"] == {"id": "s1", "model": "s1", "checked": "s1", "step": "Alt pruefen"}
    assert res["picker"] == "Alfa (v1)" and res["stored"] == "s1"
    assert res["sent"] == ["/schemas/s1/bpmn"]
    assert "x" in res["toasts"]


@needs_node
@pytest.mark.parametrize("late_fails", [False, True])
@pytest.mark.parametrize("last", ["s3", "s1"])  # eine dritte Wahl, zurueck zum bisherigen
def test_only_the_last_choice_counts(tmp_path: Path, last: str, late_fails: bool) -> None:
    res = _run(
        ("fail.add('/schemas/s2');" if late_fails else "")
        + f"const last = {last!r};"
        + r"""
const free = hold("/schemas/s2");
const first = selectSchema("s2"); await tick();
await selectSchema(last); await settle();
const chosen = now();
free(); await first; await settle();
return { chosen, later: now(), picker: picker(), toasts: toasts() };
""",
        tmp_path,
    )
    assert res["chosen"]["id"] == res["chosen"]["model"] == last
    assert res["later"] == res["chosen"]
    assert res["picker"].startswith({"s1": "Alfa", "s3": "Charlie"}[last])
    assert res["toasts"] == ""


@needs_node
def test_an_action_on_the_shown_model_neither_stops_nor_undoes_the_change(
    tmp_path: Path,
) -> None:
    """Das Nachladen nach der Aktion gilt dem alten Modell und verfaellt, wenn
    inzwischen das neue da ist."""
    res = _run(
        r"""
const freeNew = hold("/schemas/s2");
const choosing = selectSchema("s2"); await tick();
const freeOld = hold("/schemas/s1/validation");
const action = commitSchemaChange(() => api.post(`/schemas/${state.schemaId}/x`, {}), "Fertig");
await tick();
freeNew(); await choosing; await settle();
freeOld(); await action; await settle();
return { after: now(), sent };
""",
        tmp_path,
    )
    assert res["after"] == {"id": "s2", "model": "s2", "checked": "s2", "step": "Neu pruefen"}
    assert res["sent"] == ["/schemas/s1/x"]


@needs_node
@pytest.mark.parametrize("start", ["selectSchema('s2')", "refreshSchema()"])
def test_a_model_arriving_after_the_session_ended_is_dropped(tmp_path: Path, start: str) -> None:
    res = _run(
        "const free = [hold('/schemas/s1'), hold('/schemas/s2')];"
        + f"const loading = {start};"
        + r"""
await tick();
resetSessionState();
free.forEach((f) => f()); await loading; await tick();
return { model: state.schema, checked: state.validation, content: textOf(byId("content")),
  picker: textOf(byId("schema-picker")) };
""",
        tmp_path,
    )
    assert res == {"model": None, "checked": None, "content": "", "picker": ""}


@needs_node
@pytest.mark.parametrize(
    ("opener", "path"),
    [
        ("openSubprocessBinding(state.schema.nodes.a1, 'convert')", "/subprocess-library"),
        ("manageSharedOrg()", "/org-models"),
    ],
)
def test_a_dialog_that_was_still_loading_does_not_open_over_another_model(
    tmp_path: Path, opener: str, path: str
) -> None:
    res = _run(
        f"const open = () => {opener}; const path = {path!r};"
        + r"""
models.s4 = Object.assign(model("s4", 1, "Teil"), { data_elements: [] });
const base = globalThis.fetch;
globalThis.fetch = async (url, o) => (String(url).endsWith("/subprocess-library")
  ? (await held[path], { ok: true, status: 200, text: async () =>
      JSON.stringify([{ id: "s4", name: "Teil", version: 1, data_elements: [] }]) })
  : base(url, o));
const dialogs = () => byId("modal-root").children.length;
await open(); const usual = dialogs(); clear(byId("modal-root"));
const free = hold(path);
const opening = open(); await tick();
await selectSchema("s2"); await settle();
free(); await opening;
return { usual, after: dialogs(), id: state.schemaId };
""",
        tmp_path,
    )
    assert res == {"usual": 1, "after": 0, "id": "s2"}


@needs_node
def test_when_the_chosen_model_is_gone_its_picture_goes_too(tmp_path: Path) -> None:
    """Die neu geladene Liste nennt es nicht mehr: nie altes Bild, neue Kennung."""
    res = _run(
        r"""
const base = globalThis.fetch;
globalThis.fetch = async (url, o) => (String(url).endsWith("/schema-summaries")
  ? { ok: true, status: 200, text: async () => JSON.stringify(
      [{ id: "s2", name: "Bravo", version: 2, lifecycle_state: "RELEASED" }]) } : base(url, o));
await loadSchemas();
const between = selection();
await refreshSchema(); render(); await settle();
return { between, after: now() };
""",
        tmp_path,
    )
    assert res["between"] == {"id": "s2", "model": None}
    assert res["after"]["model"] == "s2"


@needs_node
def test_an_instance_is_started_for_the_model_next_to_the_button(tmp_path: Path) -> None:
    """In „Ausfuehrung“ steht der bisherige Inhalt, bis der neue geladen ist."""
    res = _run(
        r"""
await loadInstance("i1"); state.view = "run"; render(); await settle();
const free = hold("/instances/i1/migration-target"); state.migrationTargetCache = null;
await selectSchema("s2"); await tick();
const shownModel = /Alfa|Bravo/.exec(textOf(byId("content")))[0];
await press("Instanz starten");
free(); await settle();
return { shownModel, chosen: state.schemaId, sent };
""",
        tmp_path,
    )
    assert res["chosen"] == "s2"
    assert (res["shownModel"], res["sent"]) == ("Alfa", ["/schemas/s1/instances"])


@needs_node
def test_a_simulation_runs_the_model_its_panel_shows(tmp_path: Path) -> None:
    res = _run(
        r"""
const panel = simulationPanel(models.s3); byId("content").appendChild(panel);
panel.querySelectorAll("button").filter((b) => b.textContent === "Simulieren")[0].click();
await tick();
return sent;
""",
        tmp_path,
    )
    assert res == ["/schemas/s3/simulate"]


@needs_node
def test_the_tour_example_is_not_replaced_by_a_model_still_loading(tmp_path: Path) -> None:
    res = _run(
        r"""
const free = hold("/schemas/s2");
const choosing = selectSchema("s2"); await tick();
const tour = Tour.availableTours().filter((t) => t.sandbox)[0];
document.body.appendChild(byId("tour-root"));
Tour.start(tour.id); await tick();
const inTour = selection();
free(); await choosing; await tick();
const still = selection();
Tour.stop(); await tick(); await settle();
return { inTour, still, after: selection() };
""",
        tmp_path,
        before="(0, eval)(" + json.dumps(_TOUR_SRC) + ");\n",
    )
    assert res["still"] == res["inTour"] and res["inTour"]["id"] == res["inTour"]["model"]
    assert res["inTour"]["id"] not in {"s1", "s2"}
    assert res["after"] == {"id": "s1", "model": "s1"}
