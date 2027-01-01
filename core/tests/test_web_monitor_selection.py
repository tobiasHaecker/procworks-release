# SPDX-License-Identifier: BUSL-1.1
"""Der angezeigte Vorgang ist immer der, auf den seine Knoepfe wirken.

Wechselt die Auswahl, muessen Vorgang und Modell erst geladen werden. Bis
dahin steht das bisherige Detail noch da -- seine Knoepfe gelten weiter dem
Vorgang, den es zeigt. Scheitert das Laden, steht an seiner Stelle der Grund,
nie das Detail eines anderen Vorgangs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_web_instance_model import _WORLD
from web_vm import needs_node, run_app_js

# Ein zweiter Vorgang nach einem anderen Modell, einstellbare Ausfaelle je
# Pfad (``fail[pfad]`` = Zahl der noch scheiternden Abrufe) und anhaltbare
# Antworten (``hold[pfad]`` = Promise, auf das die Antwort wartet).
_SETUP = (
    _WORLD
    + r"""
instances.i2.schema_id = "s2"; instances.i2.schema_version = 2;
const fail = {}, hold = {}, failWith = { status: 503, detail: "x" };
const sent = [];
const inner = globalThis.fetch;
globalThis.fetch = async (url, o) => {
  const path = String(url).replace(/^https?:\/\/[^/]+(\/api)?/, "");
  if (o && o.method === "POST" && path.endsWith("/complete")) sent.push(path);
  const broken = fail[path] > 0;
  if (broken) fail[path] -= 1;
  if (hold[path]) await hold[path];
  if (broken) {
    return { ok: false, status: failWith.status,
      text: async () => JSON.stringify({ detail: failWith.detail }) };
  }
  return inner(url, o);
};
const finds = (test) => byId("content").querySelectorAll("button").filter(test);
const completeButton = () => finds((b) => b.textContent === "Abschließen")[0] || null;
const detailOf = () => byId("content").querySelectorAll("span")
  .map((s) => s.getAttribute("title") || "").filter((t) => t.startsWith("Kennung: "))
  .map((t) => t.slice("Kennung: ".length))[0] || null;
// Druecken und den Dialog bestaetigen; liefert die gesendeten Abschluesse.
const completeShown = async () => {
  await completeButton().click();
  const ok = byId("modal-root").querySelectorAll("button")
    .filter((b) => b.textContent === "Abschließen")[0];
  await ok.click(); await settle();
  return sent.slice();
};
state.view = "monitor";
await openInstanceFromMonitor("i1"); await settle();
"""
)


def _run(scenario: str, tmp_path: Path) -> Any:
    """Fuehrt ``scenario`` aus, nachdem Vorgang ``i1`` im Monitoring offen ist."""
    return run_app_js(_SETUP + scenario, tmp_path)


@needs_node
def test_after_a_single_failed_model_request_the_detail_is_the_chosen_instance(
    tmp_path: Path,
) -> None:
    res = _run(
        r"""
const before = detailOf();
fail["/schemas/s2"] = 1;
await openInstanceFromMonitor("i2"); await settle();
return { before, after: detailOf(), text: shown(), sent: await completeShown() };
""",
        tmp_path,
    )
    assert res["before"] == "i1"
    assert res["after"] == "i2"
    assert "Neu pruefen" in res["text"]
    assert res["sent"] == ["/instances/i2/complete"]


@needs_node
@pytest.mark.parametrize(
    "failing", ["/schemas/s2", "/instances/i2", "/instances/i2/worklist"]
)
def test_while_the_requests_keep_failing_the_reason_replaces_the_detail(
    tmp_path: Path, failing: str
) -> None:
    res = _run(
        f"const failing = {failing!r};\n"
        + r"""
fail[failing] = 1000;
await openInstanceFromMonitor("i2"); await settle();
const down = { detail: detailOf(), button: !!completeButton(), text: shown() };
fail[failing] = 0; render(); await settle();
return { down, healed: detailOf(), sent: await completeShown() };
""",
        tmp_path,
    )
    assert res["down"]["detail"] is None
    assert res["down"]["button"] is False
    assert "Der gewählte Vorgang konnte nicht geladen werden: " in res["down"]["text"]
    # Der gewaehlte Vorgang bleibt gewaehlt und erscheint nach der Wiederkehr.
    assert res["healed"] == "i2"
    assert res["sent"] == ["/instances/i2/complete"]


@needs_node
@pytest.mark.parametrize("chosen", ["i2", "i1"])  # another one, the open one again
def test_a_chosen_instance_that_is_gone_leaves_no_other_detail_behind(
    tmp_path: Path, chosen: str
) -> None:
    res = _run(
        f"const chosen = {chosen!r};\n"
        + r"""
failWith.status = 404; failWith.detail = "unknown instance";
fail["/instances/" + chosen] = 1000;
await openInstanceFromMonitor(chosen); await settle();
return { detail: detailOf(), id: state.instanceId, toast: textOf(byId("toast-root")) };
""",
        tmp_path,
    )
    assert res["detail"] is None
    assert res["id"] is None
    assert res["toast"].count("Vorgang nicht mehr verfügbar") == 1
    assert "unknown instance" not in res["toast"]


@needs_node
def test_a_button_acts_on_the_instance_its_detail_shows_while_another_one_loads(
    tmp_path: Path,
) -> None:
    """Der Klick auf einen anderen Vorgang laedt noch; das bisherige Detail
    steht da, und „Abschliessen“ gilt ihm."""
    res = _run(
        r"""
let go; hold["/schemas/s2"] = new Promise((r) => { go = r; });
const opening = openInstanceFromMonitor("i2");
await new Promise((r) => setTimeout(r, 5));
const shownThen = detailOf();
const clicked = completeButton().click();
go(); await clicked; delete hold["/schemas/s2"];
const ok = byId("modal-root").querySelectorAll("button")
  .filter((b) => b.textContent === "Abschließen")[0];
const title = textOf(byId("modal-root"));
await ok.click(); await opening; await settle();
return { shownThen, title, sent };
""",
        tmp_path,
    )
    assert res["shownThen"] == "i1"
    assert "Alt pruefen" in res["title"]
    assert res["sent"] == ["/instances/i1/complete"]


@needs_node
@pytest.mark.parametrize("failing", [False, True])
def test_a_late_answer_does_not_replace_the_instance_chosen_since(
    tmp_path: Path, failing: bool
) -> None:
    """Auch ein spaetes „nicht gefunden“ gilt nur dem Vorgang, den es betrifft."""
    res = _run(
        ('failWith.status = 404; fail["/instances/i3"] = 1;' if failing else "")
        + r"""
state.view = "run";
let go; hold["/instances/i3"] = new Promise((r) => { go = r; });
const slow = openInstanceFromMonitor("i3");
await openInstanceFromMonitor("i2"); await settle();
go(); await slow; render(); await settle();
return { detail: detailOf(), id: state.instanceId, loaded: state.instance.id };
""",
        tmp_path,
    )
    assert res == {"detail": "i2", "id": "i2", "loaded": "i2"}


@needs_node
def test_the_run_view_names_the_reason_instead_of_another_instance(tmp_path: Path) -> None:
    """Gestartet, aber nicht geladen: kein Detail des vorigen Vorgangs."""
    res = _run(
        r"""
state.view = "run"; render(); await settle();
const before = detailOf();
const answer = globalThis.fetch;
const starts = (url, o) => o && o.method === "POST" && /\/schemas\/s\d\/instances$/.test(url);
globalThis.fetch = async (url, o) => (starts(url, o)
  ? { ok: true, status: 200, text: async () => JSON.stringify(instances.i2) } : answer(url, o));
fail["/instances/i2"] = 1000;
await startInstance(); await settle();
const down = { detail: detailOf(), text: shown() };
fail["/instances/i2"] = 0; render(); await settle();
return { before, down, healed: detailOf() };
""",
        tmp_path,
    )
    assert res["before"] == "i1"
    assert res["down"]["detail"] is None
    assert "Der gewählte Vorgang konnte nicht geladen werden: " in res["down"]["text"]
    assert res["healed"] == "i2"
