# SPDX-License-Identifier: BUSL-1.1
"""Der freiwillige Dialog „Passwort ändern“ laesst sich verlassen.

„Abbrechen“ und Escape schliessen ihn wie jeden anderen Dialog: Es wird nichts
gesendet und nichts neu geladen, die Arbeit dahinter steht unveraendert da, und
der Fokus kehrt zum Ausloeser zurueck. Das gilt auch, solange der Kern den
Wechsel nach mehreren falschen Eingaben gesperrt haelt.

Nur solange ein Wechsel unterwegs ist, bleibt der Dialog offen (hoechstens bis
zur Frist der Sendung): Sein Ergebnis steht immer in dieser Karte. Kam keine
klare Antwort, sagt sie, dass offen ist, ob das Passwort geaendert wurde -- es
kann dann schon gelten.

Der Pflichtwechsel nach der ersten Anmeldung hat kein „Abbrechen“: Ohne eigenes
Passwort gibt es nichts, wohin man zurueck koennte.

Geprueft in Node (``web_vm.py``) mit den echten Lauschern des Dokuments.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from web_vm import needs_node, run_app_js

# Angemeldet, in „Modellieren“ mit gewaehltem Schritt; der Dialog wird ueber den
# Eintrag „Passwort ändern“ im Fuss geoeffnet. ``free()`` gibt die Antwort des
# Kerns frei, ``answer`` ist sie.
_SETUP = r"""
["content", "modal-root", "auth-overlay", "toast-root", "auth-user"].forEach((id) =>
  document.body.appendChild(byId(id)));
state.passwordLogin = true; state.authMode = "password"; state.token = "tok";
state.principal = { subject: "erika", display_name: "Erika", roles: ["operator"] };
state.view = "model"; state.selectedNode = "n1";
byId("content").appendChild(el("div", null, "Meine Arbeit"));
let answer = { status: 204 }, free = () => {}, gate = null;
const sent = [];
respond((p, m) => { sent.push(`${m} ${p}`);
  return p === "/auth/change-password" ? answer : { body: [] }; });
const plain = globalThis.fetch;
globalThis.fetch = async (...a) => { if (gate) await gate; return plain(...a); };
const hold = () => { gate = new Promise((r) => { free = () => { gate = null; r(); }; }); };
let boots = 0; boot = async () => { boots += 1; };
const settle = () => new Promise((r) => setTimeout(r, 10));
wireNav(); renderUser(); sent.length = 0;
const link = byId("auth-user").querySelector("a");
const open = async () => { link.focus(); await link.click(); await settle(); };
const overlay = byId("auth-overlay");
const button = (label) => overlay.querySelectorAll("button").find((b) => textOf(b) === label);
const type = (current) => { const i = overlay.querySelectorAll("input");
  i[0].value = current; i[1].value = i[2].value = "neues-passwort"; };
const save = () => overlay.querySelector("form").dispatch("submit", { preventDefault() {} });
const WAYS = { button: () => button("Abbrechen").click(),
  escape: () => document.dispatch("keydown", { key: "Escape", preventDefault() {} }) };
const now = () => ({ open: overlay.children.length > 0, shown: overlay.style.display !== "none",
  focus: document.activeElement === link, boots, sent: sent.slice(), view: state.view,
  node: state.selectedNode, token: state.token, content: textOf(byId("content")),
  toasts: textOf(byId("toast-root")) });
"""

_UNTOUCHED = {
    "open": False, "shown": False, "focus": True, "boots": 0, "view": "model",
    "node": "n1", "token": "tok", "content": "Meine Arbeit", "toasts": "",
}


def _run(scenario: str, tmp_path: Path) -> Any:
    return run_app_js(_SETUP + scenario, tmp_path)


@needs_node
@pytest.mark.parametrize("focus", ["field", "save", "body"])
@pytest.mark.parametrize("way", ["button", "escape"])
def test_cancelling_leaves_everything_as_it_was(tmp_path: Path, way: str, focus: str) -> None:
    """Wo immer der Fokus steht -- auch neben dem Dialog -- und trotz Eingaben."""
    res = _run(
        r"""
await open(); type("getippt");
({ field: () => overlay.querySelector("input").focus(), save: () => button("Speichern").focus(),
   body: () => document.activeElement.blur() }).FOCUS();
await WAYS.WAY(); await settle();
return now();
""".replace("FOCUS", focus).replace("WAY();", way + "();"),
        tmp_path,
    )
    assert res == {**_UNTOUCHED, "sent": []}


@needs_node
def test_a_locked_dialog_can_be_left_and_says_so_again(tmp_path: Path) -> None:
    res = _run(
        r"""
answer = { status: 429, body: { detail: { message: "locked", code: "AUTH.change-throttled",
  params: { seconds: 60 } } } };
await open(); type("falsch"); await save(); await settle();
const locked = textOf(overlay);
await button("Abbrechen").click(); await settle();
const left = now();
answer.body.detail.params.seconds = 40;
await open(); const fresh = textOf(overlay);
type("falsch"); await save(); await settle();
return { locked, left, fresh, again: textOf(overlay) };
""",
        tmp_path,
    )
    assert "in 60 Sekunden" in res["locked"]
    assert res["left"] == {**_UNTOUCHED, "sent": ["POST /auth/change-password"]}
    assert "Zu viele Fehlversuche" not in res["fresh"]
    assert "in 40 Sekunden" in res["again"]


# Wie ein Wechsel endet, ohne dass eine lesbare Absage des Kerns vorliegt.
# ``expire()`` laesst die Frist der Sendung ablaufen; ``fetch`` endet dann wie im
# Browser. ``reply`` ist, was ``fetch`` statt der Antwort des Kerns liefert.
_OPEN = {
    "no_answer": "expire();",
    "connection_lost": "drop();",
    "proxy_page": "page(502, '<html>Bad Gateway</html>');",
    "proxy_json": "page(504, '{}');",
    # Keine lesbare Antwort: Fehlerseite einer Zwischenstation, Klartext einer
    # unbehandelten Ausnahme, unvollstaendiges JSON.
    "foreign_page_520": "page(520, '<html>Unknown Error</html>');",
    "foreign_page_524": "page(524, '<html>A Timeout</html>');",
    "plain_500": "page(500, 'Internal Server Error');",
    "cut_off_json": """page(500, '{"detail": {"message": "the da');""",
    # Lesbar, aber ohne Absage des Kerns.
    "empty_500": "page(500, '');",
    "empty_520": "page(520, '');",
    "foreign_json": """page(500, '{"error": "upstream"}');""",
    "foreign_409": "page(409, '');",
    # Die Verbindung reisst, waehrend der Rumpf gelesen wird.
    "torn_body": "page(500, null);",
    "commit_broke_off": """answer = { status: 503, body: { detail: { message: "may or may not",
  code: "DB.outcome-unknown", params: {} } } }; free();""",
}

# Was der Kern ablehnt, bevor er etwas speichert (oder zuruecknimmt): Status,
# Code, Parameter, markiertes Feld (0 aktuelles, 1 neues Passwort).
_REFUSALS: dict[str, tuple[int, str, dict[str, object], list[int]]] = {
    "wrong_password": (401, "AUTH.wrong-current-password", {}, [0]),
    "policy": (400, "PW.unchanged", {}, [1]),
    "too_large": (413, "REQ.too-large", {"limit_bytes": 1048576}, []),
    "too_long": (422, "AUTH.password-too-long", {"field": "new_password", "max": 1024}, [1]),
    "throttled": (429, "AUTH.change-throttled", {"seconds": 60}, []),
    "in_progress": (429, "AUTH.change-in-progress", {}, []),
    "busy": (503, "REQ.busy", {"busy_with": "password_checks"}, []),
    "database_away": (503, "DB.unavailable", {}, []),
    "conflict": (409, "DB.conflict", {"kind": "instance"}, []),
    "database_error": (500, "DB.unexpected", {}, []),
}


def _refusal(name: str) -> str:
    """Die Antwort des Kerns zu einer Absage, freigegeben an die Sendung."""
    status, code, params, _marked = _REFUSALS[name]
    detail = {"message": "refused", "code": code, "params": params}
    return f"answer = {json.dumps({'status': status, 'body': {'detail': detail}})}; free();"


_ENDINGS = r"""
const deadlines = new Map(), set = setTimeout, unset = clearTimeout; let timer = 0;
globalThis.setTimeout = (f, ms) => { if (ms !== 60000) return set(f, ms);
  timer += 1; deadlines.set(`t${timer}`, f); return `t${timer}`; };
globalThis.clearTimeout = (id) => { if (!deadlines.delete(id)) unset(id); };
const expire = () => [...deadlines.values()].forEach((f) => f());
let reply = null; const drops = [];
const drop = () => drops.splice(0).forEach((no) => no(new TypeError("Failed to fetch")));
const page = (status, text) => { reply = { ok: false, status, text: async () => {
  if (text === null) throw new TypeError("network error"); return text; } }; free(); };
const answered = globalThis.fetch; let sends = 0;
globalThis.fetch = (url, opts) => new Promise((ok, no) => { sends += 1; drops.push(no);
  if (opts.signal) opts.signal.addEventListener("abort", () => no(new Error("aborted")));
  answered(url, opts).then((r) => ok(reply || r), no); });
const card = () => overlay.children[0];
const shown = () => { const i = overlay.querySelectorAll("input"); return {
  said: textOf(overlay.querySelector(".auth-err")), values: i.map((x) => x.value),
  marked: i.map((x, n) => (x.getAttribute("aria-invalid") === "true" ? n : -1))
    .filter((n) => n >= 0) }; };
const locked = () => button("Abbrechen").hasAttribute("disabled");
const say = (code, params) => findingText({ code, params }, { withHint: true });
const OPEN_TEXT = say("AUTH.change-outcome-open", {});
"""

_TYPED = ["altes", "neues-passwort", "neues-passwort"]


@needs_node
@pytest.mark.parametrize("focus", ["field", "save"])
@pytest.mark.parametrize("ending", ["refused", "open", "late", "ok"])
def test_a_running_change_keeps_its_dialog_until_the_answer(
    tmp_path: Path, ending: str, focus: str
) -> None:
    """Klick und Escape wirken nicht, solange die Anfrage laeuft -- und sofort
    danach wieder, wie immer sie endet. Der Fokus liegt nie auf ``<body>``; lag
    er auf „Speichern“, steht er danach wieder dort."""
    end = {
        "refused": _refusal("wrong_password"),
        "open": _OPEN["connection_lost"],
        "late": _OPEN["no_answer"],
        "ok": "free();",
    }[ending]
    res = _run(
        _ENDINGS
        + r"""
await open(); type("altes"); const before = locked(); hold();
const held = FOCUS === "save" ? button("Speichern") : overlay.querySelectorAll("input")[2];
held.focus();
const running = save(); await settle();
const during = { locked: locked(), inCard: card().contains(document.activeElement),
  onLocked: document.activeElement.hasAttribute("disabled"),
  field: document.activeElement === held };
await WAYS.escape(); await button("Abbrechen").click(); save(); await settle();
await button("Abbrechen").dispatch("click"); await settle();  // auch am Attribut vorbei
const tried = { ...now(), ...shown(), toasts: textOf(byId("toast-root")) };
END await running; await settle();
const open_ = overlay.children.length > 0;
const after = open_ ? { locked: locked(), focus: document.activeElement === held } : null;
if (open_) { await WAYS.escape(); await settle(); }
return { before, during, tried, after, sends, left: now() };
""".replace("FOCUS", f'"{focus}"').replace("END", end),
        tmp_path,
    )
    assert res["before"] is False
    assert res["during"] == {
        "locked": True, "inCard": True, "onLocked": False, "field": focus == "field",
    }
    tried = res["tried"]
    assert (tried["open"], tried["boots"], tried["toasts"]) == (True, 0, "")
    assert (tried["said"], tried["values"], tried["marked"]) == ("", _TYPED, [])
    assert res["sends"] == 1
    if ending == "ok":
        assert res["after"] is None and res["left"]["boots"] == 1
    else:
        assert res["after"] == {"locked": False, "focus": True}
        left = {k: v for k, v in res["left"].items() if k != "sent"}
        assert left == _UNTOUCHED


@needs_node
@pytest.mark.parametrize("outcome", [*_OPEN, *_REFUSALS])
def test_after_every_outcome_the_dialog_can_be_left(tmp_path: Path, outcome: str) -> None:
    end = _OPEN[outcome] if outcome in _OPEN else _refusal(outcome)
    res = _run(
        _ENDINGS
        + r"""
await open(); type("altes"); hold(); const running = save(); await settle();
const during = locked(); END await running; await settle();
const free_ = locked(); await button("Abbrechen").click(); await settle();
return { during, free_, left: now() };
""".replace("END", end),
        tmp_path,
    )
    assert (res["during"], res["free_"]) == (True, False)
    assert {k: v for k, v in res["left"].items() if k != "sent"} == _UNTOUCHED


@needs_node
@pytest.mark.parametrize("forced", [False, True])
@pytest.mark.parametrize("outcome", list(_OPEN))
def test_an_open_outcome_is_said_as_such_in_the_card(
    tmp_path: Path, outcome: str, forced: bool
) -> None:
    """Weder „fehlgeschlagen“ noch „konnte nicht gespeichert werden“: Das neue
    Passwort kann schon gelten. Kein Feld ist falsch, nichts steht daneben."""
    res = _run(
        _ENDINGS
        + r"""
if (FORCED) showChangePasswordOverlay(true); else await open();
type("altes"); hold(); const running = save(); await settle();
END await running; await settle();
return { ...shown(), toasts: textOf(byId("toast-root")), open: OPEN_TEXT,
  late: say("AUTH.change-no-answer", { seconds: 60 }), boots };
""".replace("FORCED", "true" if forced else "false").replace("END", _OPEN[outcome]),
        tmp_path,
    )
    assert res["said"] == res["late" if outcome == "no_answer" else "open"]
    assert "steht nicht fest" in res["said"] and "gilt schon das neue" in res["said"]
    assert (res["marked"], res["values"]) == ([], _TYPED)
    assert (res["toasts"], res["boots"]) == ("", 0)


@needs_node
@pytest.mark.parametrize("forced", [False, True])
@pytest.mark.parametrize("refusal", list(_REFUSALS))
def test_a_refusal_keeps_its_reason_and_its_mark(
    tmp_path: Path, refusal: str, forced: bool
) -> None:
    """Eine lesbare Absage heisst: nichts geaendert -- mit ihrem eigenen Text."""
    _status, code, params, marked = _REFUSALS[refusal]
    if code == "REQ.too-large":  # hier kann nur ein Feld zu viel enthalten
        code, params = "AUTH.input-too-large", {}
    res = _run(
        _ENDINGS
        + r"""
if (FORCED) showChangePasswordOverlay(true); else await open();
type("altes"); hold(); const running = save(); await settle();
END await running; await settle();
return { ...shown(), expected: say(CODE, PARAMS), toasts: textOf(byId("toast-root")) };
""".replace("FORCED", "true" if forced else "false")
        .replace("END", _refusal(refusal))
        .replace("CODE", json.dumps(code))
        .replace("PARAMS", json.dumps(params)),
        tmp_path,
    )
    assert res["said"] == res["expected"] != ""
    assert "steht nicht fest" not in res["said"]
    assert (res["marked"], res["toasts"]) == (marked, "")


@needs_node
@pytest.mark.parametrize("forced", [False, True])
@pytest.mark.parametrize("body", ["", '{"error": "too large"}', "<html>413</html>"])
def test_too_large_is_a_refusal_whatever_its_body(
    tmp_path: Path, body: str, forced: bool
) -> None:
    """Wer 413 antwortet, hat die Anfrage nicht angenommen: Auch ohne lesbaren
    Grund ist nichts geaendert. Der Text ist derselbe wie zur Fehlerseite."""
    res = _run(
        _ENDINGS
        + r"""
if (FORCED) showChangePasswordOverlay(true); else await open();
type("altes"); hold(); const running = save(); await settle();
page(413, BODY); await running; await settle();
return { ...shown(), expected: say("AUTH.input-too-large", {}), boots,
  toasts: textOf(byId("toast-root")), locked: overlay.querySelectorAll("[disabled]").length,
  buttons: overlay.querySelectorAll("button").length };
""".replace("FORCED", "true" if forced else "false").replace("BODY", json.dumps(body)),
        tmp_path,
    )
    assert res.pop("said") == res.pop("expected") != ""
    assert res == {"values": _TYPED, "marked": [], "boots": 0, "toasts": "", "locked": 0,
                   "buttons": 1 if forced else 2}


@needs_node
def test_only_a_readable_refusal_says_that_nothing_changed(tmp_path: Path) -> None:
    """Grenzfall: Was ``request`` nie gesehen hat, ist offen -- auch eine
    gewoehnliche Ausnahme und ein Fehler, der nur wie eine Absage aussieht.
    Ohne lesbaren Grund ist allein die 413 eine Absage."""
    res = _run(
        r"""
const refusal = { status: 409, detail: { code: "DB.conflict", params: {} } };
return { refused: [refusal, { status: 404, detail: "not here" }, { status: 413, detail: null },
    { status: 413 }].map(passwordChangeMayBeStored),
  open: [undefined, null, new TypeError("x"), {}, { status: 500 }, { status: 400, detail: null },
    { detail: "x" }, { status: 0, detail: { code: "x" } }, { ...refusal, unreachable: true },
    { ...refusal, notProcWorks: true }].map(passwordChangeMayBeStored) };
""",
        tmp_path,
    )
    assert res == {"refused": [False] * 4, "open": [True] * 10}


@needs_node
def test_the_end_of_the_session_still_replaces_the_dialog(tmp_path: Path) -> None:
    """Die Sitzung endete waehrend der Anfrage: Die Anmeldemaske nennt den Grund
    und ist frei, keine Meldung daneben."""
    res = _run(
        _ENDINGS
        + r"""
await open(); type("altes"); hold(); const running = save(); await settle();
page(401, '{"detail": "invalid session"}'); await running; await settle();
return { toasts: textOf(byId("toast-root")), mask: textOf(overlay), fields: shown().values.length,
  busy: overlay.querySelectorAll("[aria-busy]").length,
  locked: overlay.querySelectorAll("[disabled]").length };
""",
        tmp_path,
    )
    assert "Ihre Sitzung ist abgelaufen" in res.pop("mask")
    assert res == {"toasts": "", "fields": 2, "busy": 0, "locked": 0}


# Der echte Start (``boot`` ersetzt das Geruest durch einen Zaehler). Die Person
# ist ``state.principal``; ``restart()`` laesst ihn durchlaufen, waehrend die
# Antwort auf einen Wechsel noch zurueckgehalten wird.
_RESTART = r"""
respond((p) => (p === "/auth/change-password" ? answer
  : p === "/auth/config" ? { body: { mode: "password", password_login: true } }
  : p === "/auth/me" ? { body: state.principal } : { body: [] }));
startLiveUpdates = () => {};
const restart = async () => { const wait = gate; gate = null; await start(); gate = wait; };
"""


@needs_node
@pytest.mark.parametrize("running", [False, True])
def test_a_restart_in_the_background_never_takes_a_waiting_dialog(
    tmp_path: Path, running: bool
) -> None:
    """Ein Start, der nach einem Ausfall wiederholt wird, raeumt Karten weg --
    aber keine, die auf ihre Antwort wartet: Das Ergebnis haette keinen Ort."""
    res = run_app_js(
        "const start = boot;\n" + _SETUP + _ENDINGS + _RESTART
        + r"""
await open(); type("altes"); let done = null;
if (RUNNING) { hold(); done = save(); await settle(); }
await restart();
const during = overlay.children.length > 0, told = [];
if (RUNNING) { page(500, ""); await done; await settle(); told.push(shown().said === OPEN_TEXT); }
return { during, told };
""".replace("RUNNING", "true" if running else "false"),
        tmp_path,
    )
    assert res == {"during": running, "told": [True] if running else []}


@needs_node
@pytest.mark.parametrize("ending", ["open", "refused", "ok"])
def test_a_restart_never_replaces_a_waiting_forced_change(tmp_path: Path, ending: str) -> None:
    """Der Start zeigt den Pflichtdialog, solange das Erstpasswort gilt. Wartet
    der schon auf seine Antwort, bleibt genau diese Karte -- das Ergebnis kommt
    in ihr an."""
    end = {
        "open": _OPEN["empty_500"], "refused": _refusal("wrong_password"), "ok": "free();",
    }[ending]
    res = run_app_js(
        "const start = boot;\n" + _SETUP + _ENDINGS + _RESTART
        + r"""
state.principal = { ...state.principal, must_change: true };
await restart(); const first = card(); type("altes");
hold(); const running = save(); await settle();
await restart(); const kept = card() === first, waiting = shown();
END await running; await settle();
const after = overlay.children.length ? { same: card() === first, ...shown() } : null;
return { kept, waiting, after, open: OPEN_TEXT, boots, toasts: textOf(byId("toast-root")) };
""".replace("END", end),
        tmp_path,
    )
    assert res["kept"] is True
    assert res["waiting"] == {"said": "", "values": _TYPED, "marked": []}
    if ending == "ok":
        assert (res["after"], res["boots"]) == (None, 1)
        assert "Passwort geändert" in res["toasts"]
        return
    said = res["after"].pop("said")
    assert said == res["open"] if ending == "open" else "ist falsch" in said
    marked = [] if ending == "open" else [0]
    assert res["after"] == {"same": True, "values": _TYPED, "marked": marked}


@needs_node
def test_a_restart_shows_the_forced_change_when_none_is_waiting(tmp_path: Path) -> None:
    """Auch an der Stelle eines unbenutzten freiwilligen Dialogs."""
    res = run_app_js(
        "const start = boot;\n" + _SETUP + _ENDINGS + _RESTART
        + r"""
await open(); state.principal = { ...state.principal, must_change: true };
await restart();
return overlay.querySelectorAll("button").map(textOf);
""",
        tmp_path,
    )
    assert res == ["Speichern"]


@needs_node
def test_a_change_without_cancelling_is_as_before(tmp_path: Path) -> None:
    res = _run("await open(); type('altes'); await save(); await settle(); return now();", tmp_path)
    assert res["open"] is False and res["boots"] == 1
    assert "Sie sind jetzt angemeldet." in res["toasts"]


@needs_node
def test_enter_saves_and_never_cancels(tmp_path: Path) -> None:
    """Enter in einem Feld loest den ersten Absende-Knopf des Formulars aus --
    das ist „Speichern“, „Abbrechen“ sendet das Formular nie ab."""
    res = _run(
        r"""
await open();
return overlay.querySelector("form").querySelectorAll("button")
  .map((b) => [textOf(b), b.getAttribute("type")]);
""",
        tmp_path,
    )
    assert res == [["Abbrechen", "button"], ["Speichern", "submit"]]


@needs_node
def test_the_forced_change_has_no_way_back(tmp_path: Path) -> None:
    """Auch ein vorher offener freiwilliger Dialog hinterlaesst keinen Ausweg."""
    res = _run(
        r"""
await open(); showChangePasswordOverlay(true);
await WAYS.escape(); await settle();
return { ...now(), labels: overlay.querySelectorAll("button").map(textOf) };
""",
        tmp_path,
    )
    assert res["labels"] == ["Speichern"]
    assert res["open"] is True and res["shown"] is True and res["node"] == "n1"


@needs_node
def test_escape_leaves_the_login_mask_alone(tmp_path: Path) -> None:
    res = _run(
        "await open(); showLoginOverlay(); await WAYS.escape(); await settle(); return now();",
        tmp_path,
    )
    assert res["open"] is True and res["shown"] is True


@needs_node
def test_arrow_keys_do_not_move_the_selection_behind_the_dialog(tmp_path: Path) -> None:
    res = _run(
        r"""
let moved = 0; moveSelection = () => { moved += 1; return true; };
const arrow = () => document.dispatch("keydown", { key: "ArrowDown", preventDefault() {} });
await open(); button("Speichern").focus(); await arrow(); const behind = moved;
await button("Abbrechen").click(); await arrow();
return { behind, after: moved };
""",
        tmp_path,
    )
    assert res == {"behind": 0, "after": 1}
