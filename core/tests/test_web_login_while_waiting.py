"""Solange eine Anmeldung oder ein Passwortwechsel laeuft, wird nichts doppelt gesendet.

Bei vielen Anmeldungen zugleich wartet eine Anfrage bis zu 30 Sekunden auf ihre
Antwort. Die Anmeldemaske blieb dabei unveraendert stehen: Wer ein zweites Mal
Enter drueckte oder klickte, stellte sich ein zweites Mal hinten an. Jetzt ist
der Knopf bis zur Antwort gesperrt und sagt, was geschieht; danach ist die Maske
wie zuvor bedienbar, und die Eingaben stehen noch da.

Ebenso im Dialog „Passwort ändern“. Das Anlegen eines Logins und das
Zuruecksetzen eines Passworts sperrt der gemeinsame Dialog (``openModal``); ein
Test haelt es fest.

Bleibt jede Antwort aus, endet das Warten nach einer Frist: Die Maske ist wieder
frei und sagt, was war. Nur diese beiden Sendungen haben eine Frist.

Geprueft in Node (``web_vm.py``) mit den echten Formularen.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from web_vm import needs_node, run_app_js

# ``hold()`` haelt die naechsten Antworten zurueck, ``free()`` gibt sie frei.
# ``send`` ist das Absenden des Formulars, wie Enter und Klick es ausloesen.
_SETUP = r"""
["content", "modal-root", "auth-overlay", "toast-root"].forEach((id) =>
  document.body.appendChild(byId(id)));
const overlay = byId("auth-overlay");
let answer = { body: { token: "tok" } }, free = () => {}, gate = null;
const sent = [];
const plain = (() => { respond((p, m) => { sent.push(`${m} ${p}`); return answer; });
  return globalThis.fetch; })();
globalThis.fetch = async (...a) => {
  const reply = plain(...a);
  if (gate) await gate;
  if (answer === "network") throw new TypeError("Failed to fetch");
  return reply;
};
const hold = () => { gate = new Promise((r) => { free = () => { gate = null; r(); }; }); };
let boots = 0; boot = async () => { boots += 1; };
const settle = () => new Promise((r) => setTimeout(r, 10));
let prevented = 0;
const send = () => overlay.querySelector("form")
  .dispatch("submit", { preventDefault() { prevented += 1; } });
const button = () => overlay.querySelector(".primary");
const shown = () => ({ label: textOf(button()), locked: button().hasAttribute("disabled"),
  busy: button().getAttribute("aria-busy"),
  status: textOf(overlay.querySelectorAll("span")
    .find((s) => s.getAttribute("role") === "status")) });
const values = () => overlay.querySelectorAll("input").map((i) => i.value);
const fill = (...v) => overlay.querySelectorAll("input").forEach((i, n) => { i.value = v[n]; });
const LOGIN = () => { showLoginOverlay(); fill("erika", "geheim-123"); };
const CHANGE = () => { state.token = "tok"; showChangePasswordOverlay(false);
  fill("altes-wort", "neues-wort", "neues-wort"); };
"""

_BUSY = '{ message: "busy", code: "REQ.busy", params: { busy_with: "password_checks" } }'
_REFUSALS = {
    "refused": '{ status: 401, body: { detail: "bad" } }',
    "busy": "{ status: 503, body: { detail: " + _BUSY + " } }",
    "broken": '{ status: 500, body: { detail: "x" } }',
    "network": '"network"',
}
_FORMS = {
    "LOGIN": ("POST /auth/login", "Anmelden", "Anmeldung läuft …", ["erika", "geheim-123"]),
    "CHANGE": (
        "POST /auth/change-password",
        "Speichern",
        "Wird gespeichert …",
        ["altes-wort", "neues-wort", "neues-wort"],
    ),
}


def _run(scenario: str, tmp_path: Path) -> Any:
    return run_app_js(_SETUP + scenario, tmp_path)


@needs_node
@pytest.mark.parametrize("answer", list(_REFUSALS))
@pytest.mark.parametrize("form", list(_FORMS))
def test_nothing_is_sent_twice_and_the_form_is_usable_again(
    tmp_path: Path, form: str, answer: str
) -> None:
    """Nach jeder Absage: Knopf frei, Eingaben da, Grund genannt, erneut sendbar."""
    path, label, running, values = _FORMS[form]
    if form == "CHANGE" and answer == "refused":
        refusal = "{ status: 401, body: { detail: { message: 'x', params: {}, "
        refusal += "code: 'AUTH.wrong-current-password' } } }"
    else:
        refusal = _REFUSALS[answer]
    res = _run(
        r"""
FORM(); const before = shown();
answer = ANSWER; hold();
const first = send(); await settle();
const waiting = shown();
send(); button().click(); send(); await settle();
const calls = sent.slice(), swallowed = prevented;
free(); await first; await settle();
const after = { ...shown(), values: values(), said: textOf(overlay.querySelector(".auth-err")) };
await send();
return { before, waiting, calls, swallowed, after, again: sent.length };
""".replace("FORM", form).replace("ANSWER", refusal),
        tmp_path,
    )
    idle = {"label": label, "locked": False, "busy": None, "status": ""}
    assert res["before"] == idle
    assert res["waiting"] == {"label": running, "locked": True, "busy": "true", "status": running}
    assert res["calls"] == [path]
    assert res["swallowed"] == 3, "auch ein ignoriertes Absenden laedt die Seite nicht neu"
    said = res["after"].pop("said")
    assert said, "der Grund steht da"
    assert res["after"] == {**idle, "values": values}
    assert res["again"] == 2


@needs_node
@pytest.mark.parametrize("form", list(_FORMS))
def test_success_goes_on_once(tmp_path: Path, form: str) -> None:
    res = _run(
        r"""
FORM(); hold();
const first = send(); await settle(); send(); await settle();
free(); await first; await settle();
return { sent, boots, open: overlay.children.length > 0 };
""".replace("FORM", form),
        tmp_path,
    )
    assert res == {"sent": [_FORMS[form][0]], "boots": 1, "open": False}


@needs_node
def test_the_forced_change_after_a_login_starts_unlocked(tmp_path: Path) -> None:
    res = _run(
        r"""
LOGIN(); answer = { body: { token: "tok", must_change: true } };
await send(); await settle();
return { ...shown(), fields: values().length };
""",
        tmp_path,
    )
    assert res == {"label": "Speichern", "locked": False, "busy": None, "status": "", "fields": 3}


@needs_node
@pytest.mark.parametrize(
    ("before", "meanwhile", "after"),
    [
        ("login-pw", "", "field"),
        ("button", "", "button"),
        ("button", "login-name", "name"),
        ("login-pw", "nowhere", "button"),
    ],
    ids=["enter", "click", "moved-on", "clicked-the-locked-button"],
)
def test_the_focus_stays_where_the_person_is(
    tmp_path: Path, before: str, meanwhile: str, after: str
) -> None:
    """Der Browser nimmt einem gesperrten Knopf den Fokus; er bekommt ihn zurueck --
    ausser die Person ist inzwischen in einem Feld. Ebenso, wenn erst ein Klick
    auf den gesperrten Knopf den Fokus aus dem Feld genommen hat: Danach sendet
    Enter wieder."""
    res = _run(
        r"""
LOGIN(); await settle(); answer = { status: 401, body: { detail: "bad" } }; hold();
(BEFORE === "button" ? button() : byId(BEFORE)).focus();
const first = send(); await settle();
if (document.activeElement === button()) document.activeElement = document.body;
if (MEANWHILE === "nowhere") document.activeElement = document.body;
else if (MEANWHILE) byId(MEANWHILE).focus();
free(); await first; await settle();
const a = document.activeElement;
return a === button() ? "button" : a === byId("login-pw") ? "field"
  : a === byId("login-name") ? "name" : "elsewhere";
""".replace("BEFORE", f'"{before}"').replace("MEANWHILE", f'"{meanwhile}"'),
        tmp_path,
    )
    assert res == after


@needs_node
def test_a_typing_error_in_the_repetition_locks_nothing(tmp_path: Path) -> None:
    """Grenzfall: Es wird nichts gesendet, also ist auch nichts zu erwarten."""
    res = _run(
        r"""
CHANGE(); fill("altes-wort", "neues-wort", "anderes"); button().focus();
const running = send(); const leave = overlay.querySelector(".ghost").hasAttribute("disabled");
await running;
return { ...shown(), sent, leave, focus: document.activeElement === button() };
""",
        tmp_path,
    )
    assert res == {"label": "Speichern", "locked": False, "busy": None, "status": "", "sent": [],
                   "leave": False, "focus": True}


# Eine Uhr fuer die Frist: ``deadlines`` sind die laufenden Zeitgeber ab einer
# halben Minute, ``expire()`` laesst sie ablaufen. ``fetch`` endet wie im Browser
# mit ``AbortError``, sobald sein ``signal`` abbricht; ``options`` merkt sich,
# womit gesendet wurde.
_CLOCK = r"""
const deadlines = new Map(), set = setTimeout, unset = clearTimeout; let made = 0, timers = 0;
globalThis.setTimeout = (f, ms) => { if (!(ms >= 30000)) return set(f, ms);
  timers += 1; deadlines.set(`t${timers}`, { f, ms }); return `t${timers}`; };
globalThis.clearTimeout = (id) => { if (!deadlines.delete(id)) unset(id); };
const expire = () => [...deadlines].forEach(([id, t]) => { deadlines.delete(id); t.f(); });
const Real = AbortController;
globalThis.AbortController = class extends Real { constructor() { super(); made += 1; } };
const options = [], answered = globalThis.fetch;
globalThis.fetch = (url, opts) => { options.push(opts);
  return new Promise((ok, no) => { answered(url, opts).then(ok, no);
    if (opts.signal) opts.signal.addEventListener("abort",
      () => no(Object.assign(new Error("aborted"), { name: "AbortError" }))); }); };
"""

_SILENCE = {
    "LOGIN": ["nach 60 Sekunden nicht geantwortet", "erneut anmelden"],
    "CHANGE": [
        "nach 60 Sekunden nicht geantwortet",
        "steht nicht fest",
        "erneut versuchen",
        "gilt schon das neue",
    ],
}


@needs_node
@pytest.mark.parametrize("focus", ["field", "button"])
@pytest.mark.parametrize("form", list(_FORMS))
def test_without_any_answer_the_form_is_usable_again_after_a_minute(
    tmp_path: Path, form: str, focus: str
) -> None:
    """Die Frist laeuft ab: abgebrochen, Grund genannt, Eingaben da, erneut sendbar.

    Was nach dem Abbruch noch kaeme, meldet niemanden mehr an.
    """
    path, label, _running, values = _FORMS[form]
    res = _run(
        _CLOCK
        + r"""
FORM(); await settle();
(FOCUS === "button" ? button() : overlay.querySelectorAll("input").at(-1)).focus();
const held = document.activeElement, token = state.token; hold();
const first = send(); await settle();
if (FOCUS === "button") document.activeElement = document.body;
const limits = [...deadlines.values()].map((t) => t.ms), waiting = shown().locked;
expire(); await first; await settle();
const after = { ...shown(), values: values(), said: textOf(overlay.querySelector(".auth-err")),
  marked: overlay.querySelectorAll("input")
    .filter((i) => i.getAttribute("aria-invalid") === "true").length,
  focus: document.activeElement === held, timers: deadlines.size };
free(); await settle();
const late = { boots, token: state.token === token, open: overlay.children.length > 0 };
await send(); await settle();
return { limits, waiting, aborted: options[0].signal?.aborted, after, late, sent, boots,
  left: deadlines.size };
""".replace("FORM", form).replace("FOCUS", f'"{focus}"'),
        tmp_path,
    )
    assert (res["limits"], res["waiting"], res["aborted"]) == ([60_000], True, True)
    said = res["after"].pop("said")
    for part in _SILENCE[form]:
        assert part in said
    idle = {"label": label, "locked": False, "busy": None, "status": ""}
    assert res["after"] == {**idle, "values": values, "marked": 0, "focus": True, "timers": 0}
    assert res["late"] == {"boots": 0, "token": True, "open": True}
    # Der zweite Versuch gelingt und geht weiter wie immer.
    assert (res["sent"], res["boots"], res["left"]) == ([path, path], 1, 0)


@needs_node
@pytest.mark.parametrize("answer", ["ok", *_REFUSALS])
@pytest.mark.parametrize("form", list(_FORMS))
def test_an_answer_in_time_leaves_no_timer_and_keeps_its_meaning(
    tmp_path: Path, form: str, answer: str
) -> None:
    res = _run(
        _CLOCK
        + r"""
FORM(); answer = ANSWER; await send(); await settle();
const said = textOf(overlay.querySelector(".auth-err"));
return { said, left: deadlines.size, timers, aborted: options[0].signal?.aborted };
""".replace("FORM", form).replace("ANSWER", _REFUSALS.get(answer, '{ body: { token: "tok" } }')),
        tmp_path,
    )
    assert (res["left"], res["timers"], res["aborted"]) == (0, 1, False)
    assert "60 Sekunden" not in res["said"]


@needs_node
def test_the_deadline_ends_with_the_session(tmp_path: Path) -> None:
    """Grenzfall: Die Sitzung endet, waehrend der Wechsel laeuft (anderswo
    abgemeldet). Der Zeitgeber ist sofort weg, nichts meldet sich spaeter."""
    res = _run(
        _CLOCK
        + r"""
CHANGE(); hold(); const first = send(); await settle();
closeSession(false); await first;
return { left: deadlines.size, said: textOf(overlay.querySelector(".auth-err")) };
""",
        tmp_path,
    )
    assert res == {"left": 0, "said": ""}


@needs_node
def test_no_other_request_has_a_deadline(tmp_path: Path) -> None:
    """Gesendet wird genau wie bisher: kein Abbruchsignal, kein Zeitgeber --
    auch nicht beim Rollenwechsel der Demo und beim Abmelden."""
    res = _run(
        _CLOCK
        + r"""
state.token = "tok"; state.demoPassword = "x";
await api.get("/schemas"); await api.post("/schemas", { name: "x" }); await api.put("/a", {});
await api.patch("/a", {}); await api.del("/a"); await api.post("/users", { login: "x" });
await api.post("/users/reset-password", { login: "x" }); await api.post("/auth/logout");
await demoLoginAs("erika");
return { made, timers, sent: options.length,
  keys: [...new Set(options.map((o) => Object.keys(o).join()))] };
""",
        tmp_path,
    )
    assert res == {"made": 0, "timers": 0, "sent": 9, "keys": ["method,headers,body,keepalive"]}


@needs_node
@pytest.mark.parametrize(
    ("dialog", "path"),
    [
        ('provisionLogin({ id: "a1", name: "Tom" })', "POST /users"),
        ('confirmUserPasswordReset({ login: "tom" }, () => {})', "POST /users/reset-password"),
    ],
    ids=["create", "reset"],
)
def test_creating_and_resetting_a_login_are_locked_by_their_dialog(
    tmp_path: Path, dialog: str, path: str
) -> None:
    res = _run(
        r"""
DIALOG; answer = { status: 503, body: { detail: BUSY } }; hold();
const confirm = byId("modal-root").querySelectorAll("button").at(-1);
const first = confirm.click(); await settle();
const locked = confirm.hasAttribute("disabled");
confirm.click(); await settle();
free(); await first; await settle();
return { sent, locked, open: byId("modal-root").children.length > 0,
  free: !confirm.hasAttribute("disabled") };
""".replace("DIALOG", dialog).replace("BUSY", _BUSY),
        tmp_path,
    )
    assert res == {"sent": [path], "locked": True, "open": True, "free": True}
