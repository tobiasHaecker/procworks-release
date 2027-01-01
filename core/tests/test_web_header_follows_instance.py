# SPDX-License-Identifier: BUSL-1.1
"""Die Kopfzeile nennt das Modell des Vorgangs, der zuletzt geoeffnet wurde.

Ein Modell, das noch fuer eine fruehere Wahl laedt, verfaellt, sobald jemand
einen Vorgang oeffnet oder startet -- auch wenn dessen Modell schon gewaehlt ist
und deshalb nichts zu laden bleibt. Eine Wahl **danach** gilt weiter.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_web_instance_model import _WORLD
from web_vm import needs_node, run_app_js

# Vorgang i1 nach s1, i2 nach s2; ``hold(pfad)`` haelt eine Antwort an und
# liefert die Freigabe. ``head`` ist, was die Kopfzeile als gewaehlt zeigt.
_SETUP = (
    _WORLD
    + r"""
instances.i2.schema_id = "s2"; instances.i2.schema_version = 2;
const held = {};
const hold = (path) => { let free; held[path] = new Promise((r) => { free = r; });
  return () => { delete held[path]; free(); }; };
const inner = globalThis.fetch;
let startAnswer = { status: 200, body: instances.i1 };
globalThis.fetch = async (url, o) => {
  const path = String(url).replace(/^https?:\/\/[^/]+(\/api)?/, "");
  if (held[path]) await held[path];
  if (o && o.method === "POST" && /\/schemas\/s\d\/instances$/.test(path)) {
    return { ok: startAnswer.status < 300, status: startAnswer.status,
      text: async () => JSON.stringify(startAnswer.body) };
  }
  return inner(url, o);
};
const tick = () => new Promise((r) => setTimeout(r, 15));
const head = () => byId("schema-picker").querySelector("select").querySelectorAll("option")
  .filter((o) => o.selected).map((o) => o.textContent)[0];
const detailOf = () => byId("content").querySelectorAll("span")
  .map((s) => s.getAttribute("title") || "").filter((t) => t.startsWith("Kennung: "))
  .map((t) => t.slice("Kennung: ".length))[0] || null;
const now = () => ({ ...selection(), head: head(), detail: detailOf() });
state.view = "monitor";
await openInstanceFromMonitor("i1"); await settle();
"""
)

_ON_FIRST = {"id": "s1", "model": "s1", "head": "Antrag (v1)", "detail": "i1"}


def _run(scenario: str, tmp_path: Path) -> Any:
    """Fuehrt ``scenario`` aus, nachdem Vorgang ``i1`` im Monitoring offen ist."""
    return run_app_js(_SETUP + scenario, tmp_path)


@needs_node
@pytest.mark.parametrize(
    "earlier", ["openInstanceFromMonitor('i2')", "selectSchema('s2')"]
)
def test_going_back_to_an_instance_drops_the_model_still_loading(
    tmp_path: Path, earlier: str
) -> None:
    res = _run(
        f"const free = hold('/schemas/s2'); const earlier = {earlier};"
        + r"""
await tick();
await openInstanceFromMonitor("i1"); await settle();
const back = now();
free(); await earlier; await tick(); await settle();
return { back, later: now() };
""",
        tmp_path,
    )
    assert res == {"back": _ON_FIRST, "later": _ON_FIRST}


@needs_node
def test_the_header_does_not_change_in_between_while_the_instance_loads(tmp_path: Path) -> None:
    """Die ueberholte Antwort kommt, waehrend der Vorgang selbst noch laedt."""
    res = _run(
        r"""
const free = hold("/schemas/s2");
const earlier = openInstanceFromMonitor("i2"); await tick();
const freeInstance = hold("/instances/i1");
const back = openInstanceFromMonitor("i1"); await tick();
free(); await earlier; await tick();
const between = selection();
freeInstance(); await back; await settle();
return { between, after: now() };
""",
        tmp_path,
    )
    assert res["between"] == {"id": "s1", "model": "s1"}
    assert res["after"] == _ON_FIRST


@needs_node
def test_a_model_chosen_after_opening_the_instance_still_arrives(tmp_path: Path) -> None:
    """Negativ: Die spaetere Wahl in der Kopfzeile ist nicht ueberholt."""
    res = _run(
        r"""
const freeInstance = hold("/instances/i1"), free = hold("/schemas/s2");
const opening = openInstanceFromMonitor("i1"); await tick();
const choosing = selectSchema("s2"); await tick();
freeInstance(); await opening; await settle();
free(); await choosing; await settle();
return now();
""",
        tmp_path,
    )
    assert res == {"id": "s2", "model": "s2", "head": "Antrag (v2)", "detail": "i1"}


@needs_node
@pytest.mark.parametrize("arrives", ["after", "during"])
def test_a_started_instance_keeps_its_model_in_the_header(tmp_path: Path, arrives: str) -> None:
    """Gestartet neben dem gezeigten Modell, waehrend ein anderes laedt."""
    res = _run(
        f"const during = {'true' if arrives == 'during' else 'false'};"
        + r"""
state.view = "run"; render(); await settle();
const free = hold("/schemas/s2"), freeStart = hold("/schemas/s1/instances");
const choosing = selectSchema("s2"); await tick();
const starting = startInstance(models.s1); await tick();
if (during) { free(); await choosing; await settle(); }
freeStart(); await starting; await settle();
if (!during) { free(); await choosing; await tick(); await settle(); }
return now();
""",
        tmp_path,
    )
    assert res == _ON_FIRST


@needs_node
def test_a_refused_start_leaves_the_choice_alone(tmp_path: Path) -> None:
    """Negativ: Nichts geoeffnet, also gilt die Wahl weiter."""
    res = _run(
        r"""
startAnswer = { status: 409, body: { detail: "abgelehnt" } };
const free = hold("/schemas/s2");
const choosing = selectSchema("s2"); await tick();
await startInstance(models.s1);
free(); await choosing; await settle();
return { ...selection(), toasts: textOf(byId("toast-root")) };
""",
        tmp_path,
    )
    assert (res["id"], res["model"]) == ("s2", "s2")
    assert "abgelehnt" in res["toasts"]


# Ein drittes Modell, damit eine spaetere Wahl weder das gezeigte noch das des
# geoeffneten Vorgangs trifft. ``START``/``OPEN`` beginnen am Modell s1 einen
# Vorgang; ``LATE`` haelt dessen Antwort an, bis die Wahl getroffen ist.
_THIRD = r"""
models.s3 = { ...models.s1, id: "s3", version: 3 };
state.schemaIds.push("s3"); state.schemaNames.s3 = "Antrag"; state.schemaVersions.s3 = 3;
"""
_WAYS = {
    # Weg: (Aufruf, angehaltene Antwort, geoeffneter Vorgang)
    "open": ("openInstanceFromMonitor('i2')", "/instances/i2", "i2"),
    "start": ("startInstance(models.s1)", "/instances/i1", "i1"),
    "start-not-yet-confirmed": ("startInstance(models.s1)", "/schemas/s1/instances", "i1"),
}


@needs_node
@pytest.mark.parametrize("chosen", ["s3", "s1"])
@pytest.mark.parametrize("arrives", ["before", "after"])
@pytest.mark.parametrize("way", sorted(_WAYS))
def test_a_model_chosen_while_the_instance_loads_stays_chosen(
    tmp_path: Path, way: str, arrives: str, chosen: str
) -> None:
    """Die Wahl gilt, ob ihr Modell vor oder nach dem Vorgang ankommt -- auch
    wenn es das schon gezeigte ist. Der Vorgang steht mit seinem Modell da."""
    call, path, opened = _WAYS[way]
    res = _run(
        _THIRD
        + f"const freeInstance = hold('{path}'), choice = '{chosen}';"
        + f"const opening = {call}; await tick();"
        + f"const early = {'true' if arrives == 'before' else 'false'};"
        + r"""
const free = early ? () => {} : hold(`/schemas/${choice}`);
const choosing = selectSchema(choice); await tick();
if (early) { await choosing; await tick(); }
freeInstance(); await opening; await tick();
const between = selection();
free(); await choosing; await tick(); await settle();
return { between, after: now(), opened: state.instance.id };
""",
        tmp_path,
    )
    assert res["between"]["id"] in ({chosen} if arrives == "before" else {"s1", chosen})
    assert res["after"] == {
        "id": chosen, "model": chosen, "head": f"Antrag (v{chosen[1]})", "detail": opened,
    }
    assert res["opened"] == opened


@needs_node
def test_a_choice_whose_model_fails_to_load_does_not_hold_the_header(tmp_path: Path) -> None:
    """Negativ: Die Wahl kam nie an (die Meldung sagt es), also folgt die
    Kopfzeile dem geoeffneten Vorgang."""
    res = _run(
        _THIRD
        + r"""
schemaAnswer = (id) => (id === "s3" ? { status: 409, body: { detail: "nicht lesbar" } } : null);
const freeInstance = hold("/instances/i2");
const opening = openInstanceFromMonitor("i2"); await tick();
await selectSchema("s3"); await tick();
freeInstance(); await opening; await settle();
return { ...now(), toasts: textOf(byId("toast-root")) };
""",
        tmp_path,
    )
    assert "nicht lesbar" in res.pop("toasts")
    assert res == {"id": "s2", "model": "s2", "head": "Antrag (v2)", "detail": "i2"}


@needs_node
def test_a_choice_made_just_before_the_start_is_still_replaced_by_it(tmp_path: Path) -> None:
    """Wahl und Start in derselben Sekunde: Es gilt, was zuletzt kam -- hier der
    Start. Danach gewaehlt gilt wieder die Wahl."""
    res = _run(
        r"""
const choosing = selectSchema("s2"), starting = startInstance(models.s1);
await starting; await choosing; await settle();
const start = now();
const again = startInstance(models.s1), choice = selectSchema("s2");
await again; await choice; await settle();
return { start, choice: now() };
""",
        tmp_path,
    )
    assert res["start"] == _ON_FIRST
    assert res["choice"] == {"id": "s2", "model": "s2", "head": "Antrag (v2)", "detail": "i1"}
