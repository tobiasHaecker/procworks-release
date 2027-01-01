# SPDX-License-Identifier: BUSL-1.1
"""Was unter einer Anmeldung begonnen wurde, endet mit ihr.

Antworten, Meldungen und Nachfragen einer Sicht gehoeren zu der Anmeldung, unter
der sie begonnen wurde. Meldet sich jemand ab (oder endet die Sitzung am Server)
und eine andere Person an, kommt davon nichts bei ihr an: keine verspaetete
Antwort, auch keine erfolgreiche, keine Nachfrage mit ihrem Token, keine Meldung.
Was die neue Anmeldung selbst braucht, geht dabei nie verloren.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from web_vm import INDEX_HTML, needs_node, run_app_js

# Ein kleiner Server: Sitzungen je Token, Rechte wie im Kern (fremde Listen nur
# fuer die Aufsicht). ``hold(regex)`` haelt eine fertige Antwort zurueck, bis die
# gelieferte Funktion sie freigibt. ``log`` nennt je Anfrage, wem ihr Token gehoert.
_SERVER = r"""
const people = {
  mara: { subject: "mara", display_name: "Mara", roles: ["modeler"], agent_id: null },
  erika: { subject: "erika", display_name: "Erika", roles: ["operator"], agent_id: "a-erika" },
  tom: { subject: "tom", display_name: "Tom", roles: ["operator"], agent_id: "a-tom" } };
let demo = false, company = false, loginWorks = true, count = 0;
let broken = null;                          // Pfad (RegExp) mit eigener ``answer``
const sessions = {}, log = [], held = [];
const task = { instance_id: "i1", node_id: "n1", label: "Pruefen", schema_id: "s1",
  schema_version: 1, eligible_agents: ["a-erika"] };
const model = { id: "s1", name: "Antrag", version: 1, lifecycle_state: "RELEASED",
  nodes: { start: { id: "start", type: "START", label: "Start" },
           n1: { id: "n1", type: "ACTIVITY", label: "Pruefen" },
           end: { id: "end", type: "END", label: "Ende" } },
  edges: [{ source: "start", target: "n1", type: "CONTROL" },
          { source: "n1", target: "end", type: "CONTROL" }],
  data_elements: {}, data_accesses: [], staff_rules: {},
  org_model: { roles: {}, org_units: {},
    agents: { "a-erika": { id: "a-erika", name: "Erika" } } } };
const instance = { id: "i1", schema_id: "s1", schema_version: 1, state: "RUNNING", data_values: {},
  node_states: { start: "COMPLETED", n1: "ACTIVATED", end: "NOT_ACTIVATED" } };
const answer = (method, path, who, body) => {
  if (path === "/health") return [200, { status: "ok", version: "t" }];
  if (path === "/auth/config" && company) return [200, { mode: "jwt", password_login: false,
    oidc_authorize_url: "https://idp.invalid/a", oidc_token_url: "https://idp.invalid/t",
    oidc_client_id: "web" }];
  if (path === "/auth/config") return [200, { mode: "password", password_login: true,
    ...(demo ? { demo: true, demo_password: "x", demo_autologin: "mara", demo_logins: [] } : {}) }];
  if (path === "/auth/login") {
    if (!loginWorks) return [401, { detail: "invalid credentials" }];
    const token = `tok-${body.login}-${++count}`;
    sessions[token] = body.login;
    return [200, { token }];
  }
  if (!who) return [401, { detail: "missing session token" }];
  if (who === "?") return [401, { detail: "invalid session" }];
  if (path === "/auth/me") return [200, people[who]];
  if (/^\/agents\//.test(path) && people[who].agent_id
      && !path.includes(people[who].agent_id)) return [403, { detail: "forbidden" }];
  if (path === "/directory/agents") return [200, [{ agent_id: "a-erika", name: "Erika" }]];
  if (path === "/me/tasks" || /^\/agents\/[^/]+\/tasks$/.test(path)) return [200, [task]];
  if (path === "/monitoring/revision") return [200, { revision: 0 }];
  if (path === "/schema-summaries") return [200, [model]];
  if (path === "/schemas/s1") return [200, model];
  if (path === "/schemas/s1/validation") return [200, { correct: true, findings: [] }];
  if (/^\/schemas\/s1\/(metrics|migration-report)$/.test(path))
    return [200, { hints: [], candidates: [] }];
  if (path === "/instances/i1") return [200, instance];
  if (path === "/instances/i1/worklist") return [200, { ready_activities: ["n1"] }];
  if (path === "/monitoring/instances") return [200, [instance]];
  if (path === "/instance-titles") return [200, {}];
  if (/migration-target$/.test(path)) return [200, null];
  if (/^\/monitoring\/(kpis|process-map)$/.test(path)) return [404, { detail: "none" }];
  return [200, []];
};
globalThis.fetch = async (url, o) => {
  const path = String(url).replace(/^https?:\/\/[^/]+(\/api)?/, "");
  const method = (o && o.method) || "GET";
  const token = ((o && o.headers && o.headers.Authorization) || "").replace("Bearer ", "");
  const who = token ? sessions[token] || "?" : "";
  if (path === "/auth/logout") delete sessions[token];
  else log.push(`${who || "-"} ${method} ${path}`);
  const [status, body] = path === "/auth/logout" ? [204, undefined]
    : broken && broken.test(path) ? broken.answer
      : answer(method, path, who, o && o.body ? JSON.parse(o.body) : null);
  const i = held.findIndex((h) => h.re.test(`${method} ${path}`));
  if (i >= 0) await held.splice(i, 1)[0].gate;
  if (!status) throw new TypeError("Failed to fetch");
  return { ok: status < 300, status,
    text: async () => (body === undefined ? "" : JSON.stringify(body)) };
};
const hold = (re) => { let free; const gate = new Promise((r) => { free = r; });
  held.push({ re, gate }); return free; };
const pause = (ms = 15) => new Promise((r) => setTimeout(r, ms));
// Begrenzt: Eine haengende Sicht soll als ``busy`` auffallen, nicht den Lauf anhalten.
const settle = async () => { await pause();
  for (let i = 0; renderBusy && i < 100; i += 1) await pause(2);
  await pause(); };
["content", "modal-root", "auth-overlay", "toast-root"].forEach((id) => {
  if (!byId(id).isConnected) document.body.appendChild(byId(id)); });
const signIn = async (login) => {           // ueber die Anmeldemaske
  const [name, password] = byId("auth-overlay").querySelectorAll("input");
  name.value = login; password.value = "x";
  await byId("auth-overlay").querySelector("form").dispatch("submit", { preventDefault() {} });
  await settle();
};
// „Ausführung“ mit einem Vorgang, der noch zu laden ist -- sonst fragt sie nichts.
const begin = (view) => { state.view = view;
  if (view === "run") { state.instanceId = "i1"; state.instance = null; }
  render(); };
const open = async (view) => { begin(view); await settle(); };
// Die naechste Anmeldung beginnt in „Meine Aufgaben“.
const startInTasks = () => { state.view = "tasks"; location.hash = "#/tasks"; };
const masks = () => byId("auth-overlay").querySelectorAll(".auth-card").length;
const now = () => ({ who: state.principal && state.principal.subject,
  tokenOf: sessions[state.token] || null,
  masks: masks(), toasts: textOf(byId("toast-root")), busy: renderBusy || livePollBusy
    || !!agentDirectoryLoad.pending || (typeof openAnswers !== "undefined" && openAnswers.size > 0),
  dialog: byId("modal-root").children.length });
"""

_PASSWORD = _SERVER + 'state.token = ""; await boot();\n'
_DEMO = _SERVER + 'demo = true; state.token = ""; await boot(); await settle();\n'


def _fine(who: str) -> dict[str, Any]:
    """Der Stand, wenn ``who`` angemeldet ist und nichts Fremdes sieht."""
    return {"who": who, "tokenOf": who, "masks": 0, "toasts": "", "busy": False, "dialog": 0}


@needs_node
@pytest.mark.parametrize(
    ("late", "begin"),
    [
        ("GET /auth/me", "loadPrincipal()"),
        ("POST /instances/i1/claim", "claimTask(task, 'a-erika')"),
        ("GET /me/tasks", "render()"),
        ("GET /monitoring/revision", "pollLiveUpdates()"),
        ("GET /schema-summaries", "boot()"),
    ],
)
def test_a_late_success_of_the_old_session_is_dropped(
    tmp_path: Path, late: str, begin: str
) -> None:
    """Erika hat gewartet, Mara ist angemeldet: Name, Rolle und Meldungen
    bleiben Maras, und nichts bleibt haengen."""
    res = run_app_js(
        _PASSWORD
        + r"""
await signIn("erika"); await open("tasks");
const first = now(), free = hold(new RegExp("LATE$"));
const begun = BEGIN; await pause();
await logout(); await signIn("mara"); await settle();
const before = now(); free(); await begun; await settle();
return { first, before, after: now(), roles: currentRoles() };
""".replace("LATE", late).replace("BEGIN", begin),
        tmp_path,
    )
    assert res["first"] == _fine("erika")
    assert res["before"] == _fine("mara")
    assert res["after"] == _fine("mara")
    assert res["roles"] == ["modeler"]


@needs_node
@pytest.mark.parametrize("view", ["tasks", "monitor", "run", "org", "integration", "admin"])
@pytest.mark.parametrize("answered", ["before", "after"])
def test_an_old_view_asks_nothing_with_the_token_of_the_next_person(
    tmp_path: Path, view: str, answered: str
) -> None:
    """Jede Sicht, an jeder ihrer Anfragen angehalten: Nach dem Wechsel von Tom
    zu Erika gehen nur Anfragen hinaus, die ihr eigener Start auch sonst stellt
    -- keine nach Toms Abwesenheiten, die der Kern ihr verweigert."""
    res = run_app_js(
        _PASSWORD
        + r"""
people.tom.roles = ["operator", "modeler", "admin"];
await signIn("tom"); await open("help"); await logout();
startInTasks(); log.length = 0; await signIn("erika"); await settle();
const own = new Set(log.filter((l) => l.startsWith("erika "))), out = [];
await logout(); await signIn("tom"); await open("help");
log.length = 0; await open("VIEW");
const asked = [...new Set(log)].map((l) => l.replace("tom ", ""));
for (const line of asked) {
  await open("help");
  const free = hold(new RegExp("^" + line.replace(/[?.*]/g, "\\$&") + "$"));
  agentDirectoryLoad.at = 0;
  begin("VIEW"); await pause();
  if (held.length) { held.length = 0; await settle(); continue; }  // diesmal nicht gefragt
  await logout();
  if (LATE) { free(); await settle(); }
  startInTasks(); log.length = 0; await signIn("erika");
  free(); await settle();
  out.push({ line, stand: now(), foreign: log.filter((l) => !own.has(l) && !l.startsWith("- ")) });
  await logout(); await signIn("tom");
}
return out;
""".replace("VIEW", view).replace("LATE", "true" if answered == "before" else "false"),
        tmp_path,
    )
    assert res  # die Sicht fragt etwas, und es liess sich anhalten
    for case in res:
        assert case["foreign"] == [], case["line"]
        assert case["stand"] == _fine("erika"), case["line"]


@needs_node
@pytest.mark.parametrize("view", ["tasks", "monitor", "run", "org"])
def test_a_session_ended_on_the_server_is_reported_once(tmp_path: Path, view: str) -> None:
    """Genau ein Grund, in der Maske: keine Meldung daneben, kein englischer
    Satz, und keine Anfrage ohne Token hinterher."""
    res = run_app_js(
        _PASSWORD
        + r"""
people.erika.roles = ["operator", "modeler"];
await signIn("erika"); await open("help");
delete sessions[state.token]; log.length = 0;
await open("VIEW");
return { ...now(), without: log.filter((l) => l.startsWith("- ")),
  notice: textOf(byId("auth-overlay")).split("Sitzung ist abgelaufen").length - 1 };
""".replace("VIEW", view),
        tmp_path,
    )
    assert res["masks"] == 1 and res["notice"] == 1
    assert res["toasts"] == "" and res["without"] == []
    assert res["who"] is None and res["busy"] is False and res["dialog"] == 0


@needs_node
def test_nothing_of_the_ended_session_opens_over_the_login(tmp_path: Path) -> None:
    """Eine Aktion, die ihren Fehler verschluckt und weitermacht: Weder ihr
    Dialog noch ihre Meldung erscheint; nach der Anmeldung geht beides wieder."""
    res = run_app_js(
        _PASSWORD
        + r"""
await signIn("erika");
delete sessions[state.token];
const action = async () => {
  try { await api.get("/me/tasks"); } catch (_e) { /* best effort */ }
  toast("info", "Weiter"); openModal("Alt", el("input"), () => true);
};
await action(); await settle();
const ended = now(), mask = masks();
await signIn("mara"); toast("info", "Neu"); openModal("Neu", el("input"), () => true);
return { ended, mask, next: now() };
""",
        tmp_path,
    )
    assert res["mask"] == 1 and res["ended"]["toasts"] == "" and res["ended"]["dialog"] == 0
    assert res["next"]["toasts"] == "Neu" and res["next"]["dialog"] == 1


@needs_node
@pytest.mark.parametrize("slow", ["GET /auth/me", "POST /auth/login", "GET /schema-summaries"])
def test_of_two_quick_role_changes_the_last_one_counts(tmp_path: Path, slow: str) -> None:
    """Demo: Die Antwort zum ersten Wechsel kommt nach dem zweiten."""
    res = run_app_js(
        _DEMO
        + r"""
const free = hold(new RegExp("SLOW$"));
const first = switchDemoRole("erika"); await pause();
const second = switchDemoRole("tom"); await second; await settle();
free(); await first; await settle();
return { ...now(), roles: currentRoles() };
""".replace("SLOW", slow),
        tmp_path,
    )
    assert res.pop("roles") == ["operator"]
    assert res == _fine("tom")


@needs_node
@pytest.mark.parametrize("view", ["tasks", "monitor", "model"])
def test_a_lost_demo_session_is_restored_with_one_login_and_one_message(
    tmp_path: Path, view: str
) -> None:
    res = run_app_js(
        _DEMO
        + r"""
await open("VIEW");
delete sessions[state.token]; log.length = 0;
render(); pollLiveUpdates(); api.get("/schemas").catch(toastError); await settle();
const toasts = byId("toast-root").querySelectorAll(".toast").map((t) => textOf(t));
return { ...now(), toasts, logins: log.filter((l) => /auth\/login/.test(l)).length };
""".replace("VIEW", view),
        tmp_path,
    )
    assert res["logins"] == 1
    assert len(res["toasts"]) == 1
    assert "Demo wurde nach einer Pause neu gestartet" in res["toasts"][0]
    assert (res["who"], res["tokenOf"], res["masks"], res["busy"]) == ("mara", "mara", 0, False)


@needs_node
def test_a_demo_that_cannot_sign_in_again_shows_the_login_with_the_reason(
    tmp_path: Path,
) -> None:
    """Grenzfall: Sonst stuende die Seite ohne Anmeldung und ohne Hinweis da."""
    res = run_app_js(
        _DEMO
        + r"""
await open("tasks");
loginWorks = false; delete sessions[state.token];
render(); await settle();
return { ...now(), notice: textOf(byId("auth-overlay")) };
""",
        tmp_path,
    )
    assert res["masks"] == 1 and "Sitzung ist abgelaufen" in res["notice"]
    assert res["toasts"] == "" and res["busy"] is False


@needs_node
@pytest.mark.parametrize(
    "change",
    [
        "state.passwordLogin = false; await setToken(tokenOfTom);",
        "await adoptSession(tokenOfTom); await boot();",
        "const starting = boot(); await adoptSession(tokenOfTom); await boot(); await starting;",
    ],
)
def test_a_new_token_loads_everything_the_new_person_needs(tmp_path: Path, change: str) -> None:
    """Positiv: Nichts, was die neue Anmeldung selbst fragt, faellt weg."""
    res = run_app_js(
        _PASSWORD
        + r"""
await signIn("erika"); sessions["tok-tom"] = "tom";
const tokenOfTom = "tok-tom"; log.length = 0;
"""
        + change
        + r"""
await settle();
return { stand: now(), stored: localStorage.getItem("authToken"),
  asked: log.filter((l) => l.startsWith("tom ")), list: textOf(byId("content")) };
""",
        tmp_path,
    )
    assert res["stand"] == _fine("tom") and res["stored"] == "tok-tom"
    for path in ("/auth/me", "/schema-summaries", "/directory/agents", "/me/tasks"):
        assert f"tom GET {path}" in res["asked"]
    assert "Pruefen" in res["list"] and "nicht geladen" not in res["list"]


@needs_node
@pytest.mark.parametrize("presses", [1, 2])
def test_a_late_sign_out_ends_only_its_own_session(tmp_path: Path, presses: int) -> None:
    """„Abmelden“ wirkt sofort und auf die Anmeldung, unter der es gedrueckt
    wurde: Die Antwort des Servers kommt erst, als Mara schon arbeitet."""
    res = run_app_js(
        _PASSWORD
        + r"""
await signIn("erika"); const old = state.token;
const free = [], pressed = [];
for (let i = 0; i < PRESSES; i += 1) { free.push(hold(/auth\/logout/)); pressed.push(logout()); }
await pause();
const out = { ...now(), stored: localStorage.getItem("authToken"),
  content: textOf(byId("content")) };
await signIn("mara"); const before = now();
free.forEach((f) => f()); await Promise.all(pressed); await settle();
return { out, before, after: now(), ended: !(old in sessions) };
""".replace("PRESSES", str(presses)),
        tmp_path,
    )
    assert res["out"] == {
        "who": None, "tokenOf": None, "masks": 1, "toasts": "", "busy": False, "dialog": 0,
        "stored": None, "content": "",
    }
    assert res["before"] == _fine("mara") and res["after"] == _fine("mara")
    assert res["ended"] is True


@needs_node
def test_a_second_press_keeps_what_was_typed_into_the_login(tmp_path: Path) -> None:
    res = run_app_js(
        _PASSWORD
        + r"""
await signIn("erika"); await logout();
const name = byId("auth-overlay").querySelectorAll("input")[0]; name.value = "mara";
await logout();
return { masks: masks(), typed: byId("auth-overlay").querySelectorAll("input")[0].value };
""",
        tmp_path,
    )
    assert res == {"masks": 1, "typed": "mara"}


@needs_node
@pytest.mark.parametrize(
    "begun",
    [
        # Die Absage kommt nach dem Abmelden.
        'const begun = api.get("/me/tasks").catch(() => 0);',
        # Waehrend der Rollenwechsel bzw. die Wiederanmeldung noch laeuft.
        'const begun = switchDemoRole("tom");',
        'const begun = api.get("/health").then(() => recoverDemoSession());',
    ],
)
def test_the_demo_stays_signed_out_after_signing_out(tmp_path: Path, begun: str) -> None:
    """Negativ: Neu angemeldet wird nur, wenn die Sitzung verloren ging."""
    res = run_app_js(
        _DEMO
        + r"""
await open("help"); delete sessions[state.token];
const free = [hold(/me\/tasks/), hold(/auth\/login/)];
"""
        + begun
        + r"""
await pause(); const logins = log.filter((l) => /auth\/login/.test(l)).length;
await logout(); free.forEach((f) => f()); await begun; await settle();
return { ...now(), more: log.filter((l) => /auth\/login/.test(l)).length - logins };
""",
        tmp_path,
    )
    assert res == {
        "who": None, "tokenOf": None, "masks": 1, "toasts": "", "busy": False, "dialog": 0,
        "more": 0,
    }


@needs_node
@pytest.mark.parametrize("reloaded", [False, True])
def test_a_lost_demo_session_brings_back_the_person_who_was_signed_in(
    tmp_path: Path, reloaded: bool
) -> None:
    """In der Leiste Tom gewaehlt, dann ueber die Maske als Erika angemeldet."""
    res = run_app_js(
        _DEMO
        + r"""
await switchDemoRole("tom"); await logout(); await signIn("erika"); await settle();
const first = now(); delete sessions[state.token];
if (RELOADED) { state.principal = null; await boot(); } else render();
await settle();
return { first, after: now() };
""".replace("RELOADED", "true" if reloaded else "false"),
        tmp_path,
    )
    assert res["first"] == _fine("erika")
    after = res["after"]
    assert (after["who"], after["tokenOf"], after["masks"]) == ("erika", "erika", 0)


@needs_node
@pytest.mark.parametrize("known", [True, False])
def test_the_demo_never_signs_in_somebody_else(tmp_path: Path, known: bool) -> None:
    """Eigenes Passwort (die Demo kennt es nicht) oder gar keine bekannte
    Person: die Maske mit dem Grund, nie die Startperson."""
    res = run_app_js(
        _DEMO
        + r"""
await logout(); await signIn("erika"); await settle();
delete sessions[state.token];
broken = { test: (p) => p === "/auth/login", answer: [401, { detail: "invalid credentials" }] };
if (!KNOWN) { broken = null; state.principal = null; localStorage.removeItem("sessionOwner"); }
await api.get("/schemas").catch(() => 0); await settle();
return { ...now(), notice: textOf(byId("auth-overlay")) };
""".replace("KNOWN", "true" if known else "false"),
        tmp_path,
    )
    assert res["who"] is None and res["masks"] == 1 and res["toasts"] == ""
    assert "Sitzung ist abgelaufen" in res["notice"]


@needs_node
@pytest.mark.parametrize("end", ["expired", "logout", "token"])
@pytest.mark.parametrize("other", [True, False])
def test_only_the_own_saved_sign_in_is_forgotten(tmp_path: Path, end: str, other: bool) -> None:
    """Der Speicher gilt fuer alle Tabs: Hat sich im anderen Tab Erika
    angemeldet, bleibt ihre Anmeldung stehen; die eigene verschwindet."""
    res = run_app_js(
        _PASSWORD
        + r"""
await signIn("mara");
if (OTHER) { localStorage.setItem("authToken", "tok-tab2");
  localStorage.setItem("sessionOwner", "erika"); }
if ("END" === "logout") await logout();
else if ("END" === "token") await adoptSession("");
else { delete sessions[state.token]; await api.get("/schemas").catch(() => 0); }
return { mine: state.token, saved: localStorage.getItem("authToken"),
  owner: localStorage.getItem("sessionOwner") };
""".replace("OTHER", "true" if other else "false").replace("END", end),
        tmp_path,
    )
    assert res["mine"] == ""
    if other:
        assert (res["saved"], res["owner"]) == ("tok-tab2", "erika")
    else:
        assert res["saved"] is None


@needs_node
def test_a_second_tab_of_the_same_sign_in_ends_with_it(tmp_path: Path) -> None:
    """Gegenrichtung: Tab 1 meldet sich ab. Tab 2 bekommt die Absage des
    Servers, und nach dem Neuladen ist nichts Gemerktes mehr da."""
    res = run_app_js(
        _PASSWORD
        + r"""
await signIn("mara"); await open("tasks");
delete sessions[state.token];                      // Tab 1: Server und Speicher
localStorage.removeItem("authToken"); localStorage.removeItem("sessionOwner");
render(); await settle();
return { ...now(), notice: textOf(byId("auth-overlay")), saved: localStorage.getItem("authToken"),
  content: textOf(byId("content")) };
""",
        tmp_path,
    )
    assert res["masks"] == 1 and "Sitzung ist abgelaufen" in res["notice"]
    assert (res["who"], res["saved"], res["content"]) == (None, None, "")


# Was ``/auth/me`` antwortet, waehrend der Server die Anmeldung nicht pruefen kann.
_UNCONFIRMED = [
    "[0]",  # keine Antwort
    "[500, { detail: 'boom' }]",
    "[503, { detail: { code: 'DB.unavailable', params: {}, message: 'no database' } }]",
    "[502, undefined]",  # der Proxy, ohne Rumpf des Kerns
    "[200, null]",
]
# Der Stand, solange der Server die Anmeldung nicht bestaetigt.
_WAITING = r"""
const waiting = () => ({ ...now(), mine: state.token, saved: localStorage.getItem("authToken"),
  text: textOf(byId("content")), foot: textOf(byId("auth-user")), planned: !!bootRetry.timer,
  signOut: byId("logout-btn").style.display !== "none",
  logins: log.filter((l) => /auth\/login/.test(l)).length });
broken = { test: (p) => p === "/auth/me", answer: FAILURE };
"""


@needs_node
@pytest.mark.parametrize("failure", _UNCONFIRMED)
@pytest.mark.parametrize("begin", ["sign-in", "demo sign-in", "reload"])
def test_an_unconfirmed_sign_in_says_so_and_goes_on_without_a_password(
    tmp_path: Path, begin: str, failure: str
) -> None:
    """Kann der Server die Person gerade nicht nennen, bleibt die Anmeldung
    gemerkt, der Schirm sagt es, und ist er wieder da, geht es mit dem Token
    weiter -- das Passwort wird nie noch einmal gesendet."""
    reload = r"""
await signIn("erika"); state.principal = null; state.token = localStorage.getItem("authToken");
"""
    res = run_app_js(
        (_DEMO + "await logout();" if begin == "demo sign-in" else _PASSWORD)
        + "startInTasks();\n"
        + (reload if begin == "reload" else "")
        + _WAITING.replace("FAILURE", failure)
        + "log.length = 0;\n"
        + ("await boot();" if begin == "reload" else 'await signIn("erika");')
        + r"""
await settle(); render(); await settle();
const first = waiting(); await retryBoot(); const second = waiting();
broken = null; await retryBoot(); await settle();
return { first, second, next: now(), after: waiting(), content: textOf(byId("content")) };
""",
        tmp_path,
    )
    for stand in (res["first"], res["second"]):
        assert "Der Server kann Ihre Anmeldung gerade nicht bestätigen" in stand["text"]
        assert "Offene Aufgaben" not in stand["text"]
        assert stand["who"] is None and stand["masks"] == 0 and stand["toasts"] == ""
        assert stand["mine"] and stand["saved"] == stand["mine"] and stand["planned"] is True
        assert stand["signOut"] is True and stand["busy"] is False
    assert res["next"] == _fine("erika")
    assert res["after"]["mine"] == res["first"]["mine"] and res["after"]["planned"] is False
    assert res["after"]["logins"] == (0 if begin == "reload" else 1)
    assert "Pruefen" in res["content"] and "bestätigen" not in res["content"]


@needs_node
def test_retries_of_an_unconfirmed_sign_in_back_off(tmp_path: Path) -> None:
    """Grenzfall: ``/health`` antwortet, ``/auth/me`` nicht -- der Abstand waechst
    trotzdem und beginnt nach der Bestaetigung von vorn."""
    res = run_app_js(
        _PASSWORD
        + _WAITING.replace("FAILURE", _UNCONFIRMED[2])
        + r"""
const delays = []; await signIn("erika");
for (let i = 0; i < 5; i += 1) { delays.push(bootRetry.delay); await retryBoot(); }
broken = null; await retryBoot();
return { delays, after: bootRetry.delay, first: BOOT_RETRY_FIRST_MS, max: BOOT_RETRY_MAX_MS };
""",
        tmp_path,
    )
    assert res["delays"] == sorted(res["delays"]) and res["delays"][-1] == res["max"]
    assert res["after"] == res["first"]


@needs_node
def test_a_refused_token_is_dropped_even_while_waiting(tmp_path: Path) -> None:
    """Negativ: Die 401 gilt dem Token -- Maske mit dem Grund, nichts gemerkt."""
    res = run_app_js(
        _PASSWORD
        + _WAITING.replace("FAILURE", _UNCONFIRMED[1])
        + r"""
await signIn("erika"); broken = null; delete sessions[state.token]; await retryBoot();
return { ...waiting(), notice: textOf(byId("auth-overlay")) };
""",
        tmp_path,
    )
    assert res["masks"] == 1 and "Sitzung ist abgelaufen" in res["notice"]
    assert res["mine"] == "" and res["saved"] is None and res["planned"] is False


@needs_node
@pytest.mark.parametrize("is_demo", [False, True])
def test_somebody_else_can_sign_in_instead_of_the_unconfirmed(
    tmp_path: Path, is_demo: bool
) -> None:
    """„Abmelden“ fuehrt aus dem Warten zur Maske; danach gilt allein die neue
    Anmeldung, und von der unbestaetigten kommt nichts mehr."""
    res = run_app_js(
        (_DEMO + 'await open("model");' if is_demo else _PASSWORD)
        + _WAITING.replace("FAILURE", _UNCONFIRMED[2])
        + ('await switchDemoRole("erika");' if is_demo else 'await signIn("erika");')
        + r"""
const unconfirmed = state.token, picker = textOf(byId("schema-picker"));
const free = hold(/auth\/me/); const retry = retryBoot(); await pause();
await logout(); const out = waiting();
broken = null; startInTasks(); await signIn("tom"); free(); await retry; await settle();
return { picker, out, next: now(), pending: state.startPending, planned: !!bootRetry.timer,
  ended: !(unconfirmed in sessions) };
""",
        tmp_path,
    )
    assert res["picker"] == ""  # auch die Kopfzeile zeigt nichts der vorigen Person
    assert res["out"]["masks"] == 1 and res["out"]["text"] == ""
    assert res["out"]["planned"] is False and res["out"]["saved"] is None
    assert res["next"] == _fine("tom")
    assert (res["pending"], res["planned"], res["ended"]) == (False, False, True)


@needs_node
def test_a_restored_demo_session_waits_for_its_person(tmp_path: Path) -> None:
    """Grenzfall: Die Wiederanmeldung gelingt, die Folgeabfrage erst spaeter."""
    res = run_app_js(
        _DEMO
        + 'await open("tasks"); delete sessions[state.token];'
        + _WAITING.replace("FAILURE", _UNCONFIRMED[1])
        + r"""
render(); await settle(); const first = waiting();
broken = null; await retryBoot(); await settle();
return { first, after: now() };
""",
        tmp_path,
    )
    assert "Anmeldung gerade nicht bestätigen" in res["first"]["text"]
    assert res["first"]["masks"] == 0 and res["first"]["planned"] is True
    assert (res["after"]["who"], res["after"]["tokenOf"]) == ("mara", "mara")


@needs_node
@pytest.mark.parametrize("view", ["tasks", "monitor", "run", "org", "integration", "admin"])
def test_nothing_stands_behind_the_login_after_signing_out(tmp_path: Path, view: str) -> None:
    """Abmelden waehrend des Starts und waehrend eine Sicht laedt, je an jeder
    Anfrage angehalten: Hinter der Maske ist der Inhalt leer."""
    res = run_app_js(
        _PASSWORD
        + r"""
people.mara.roles = ["modeler", "admin"];
const out = [];
for (const how of ["start", "view"]) {
  const enter = async () => { state.view = "VIEW"; location.hash = "#/VIEW";
    if (how === "view") { begin("VIEW"); return; }
    boot(); };
  await signIn("mara"); await open("help"); log.length = 0; await enter(); await settle();
  const asked = [...new Set(log)].map((l) => l.replace("mara ", "")); await logout();
  for (const line of asked) {
    await signIn("mara"); await open("help"); agentDirectoryLoad.at = 0;
    const free = hold(new RegExp("^" + line.replace(/[?.*]/g, "\\$&") + "$"));
    await enter(); await pause();
    await logout(); await pause(); free(); await settle();
    held.length = 0;
    out.push([how, line, textOf(byId("content")), masks(), renderBusy]);
  }
}
return out;
""".replace("VIEW", view),
        tmp_path,
    )
    assert {how for how, *_ in res} == {"start", "view"}
    assert [case for case in res if case[2:] != ["", 1, False]] == []


# --- Wem eine Anmeldung gehoert ---------------------------------------------

_LOST = r"""
const lose = async () => { broken = null; delete sessions[state.token];
  await (bootRetry.timer ? retryBoot() : api.get("/schemas").catch(() => 0)); await settle(); };
const stand = () => ({ ...now(), toasts: undefined, notice: textOf(byId("auth-overlay")),
  owner: localStorage.getItem("sessionOwner") });
"""


@needs_node
@pytest.mark.parametrize("password", ["known", "own"])
@pytest.mark.parametrize("failure", [_UNCONFIRMED[0], _UNCONFIRMED[2]])
@pytest.mark.parametrize(
    "way",
    [
        'await switchDemoRole("tom");',
        'await logout(); await signIn("tom");',
        # Neu geladen, bevor der Server die Person nennen konnte.
        'await switchDemoRole("tom"); cancelBootRetry(); state.principal = null; await boot();',
        # Schon die Wiederanmeldung selbst blieb unbestaetigt.
        'broken = null; await switchDemoRole("tom"); broken = down; delete sessions[state.token];'
        ' await api.get("/schemas").catch(() => 0); await settle();',
    ],
)
def test_a_lost_unconfirmed_sign_in_never_brings_back_the_person_before(
    tmp_path: Path, way: str, failure: str, password: str
) -> None:
    """Demo: Mara wechselt zu Tom, der Server nennt die Person nicht, und danach
    ist die Sitzung weg. Wieder angemeldet wird Tom -- oder niemand."""
    res = run_app_js(
        _DEMO
        + _LOST
        + f"const down = {{ test: (p) => p === '/auth/me', answer: {failure} }}; broken = down;\n"
        + way
        + f"loginWorks = {'true' if password == 'known' else 'false'}; await lose();\n"
        + "return stand();",
        tmp_path,
    )
    if password == "known":
        assert (res["who"], res["tokenOf"], res["masks"]) == ("tom", "tom", 0)
        assert res["owner"] == "tom"
    else:
        assert (res["who"], res["masks"], res["owner"]) == (None, 1, None)
        assert "Sitzung ist abgelaufen" in res["notice"]


@needs_node
def test_a_session_refused_right_after_the_role_change_is_not_the_old_person(
    tmp_path: Path,
) -> None:
    """Grenzfall: Schon die erste Folgeabfrage wird abgelehnt -- da stand die
    vorige Person noch als angemeldet da."""
    res = run_app_js(
        _DEMO
        + _LOST
        + r"""
const free = hold(/GET \/health/); const change = switchDemoRole("tom"); await pause();
delete sessions[state.token]; free(); await change; await settle();
return { ...stand(), logins: log.filter((l) => /auth\/login/.test(l)).length };
""",
        tmp_path,
    )
    assert (res["who"], res["tokenOf"], res["masks"], res["logins"]) == ("tom", "tom", 0, 3)


@needs_node
def test_the_sign_in_of_another_tab_never_restores_this_one(tmp_path: Path) -> None:
    """Grenzfall: Hier wartet Erika auf ihre Bestaetigung, im anderen Tab hat
    sich Tom angemeldet. Geht Erikas Sitzung verloren, wird hier nicht Tom
    angemeldet, und seine gemerkte Anmeldung bleibt."""
    res = run_app_js(
        _DEMO
        + _LOST
        + "broken = { test: (p) => p === '/auth/me', answer: [500, { detail: 'x' }] };\n"
        + r"""
await switchDemoRole("erika");
localStorage.setItem("authToken", "tok-tab2"); localStorage.setItem("sessionOwner", "tom");
await lose(); return { ...stand(), saved: localStorage.getItem("authToken") };
""",
        tmp_path,
    )
    assert (res["who"], res["masks"]) == (None, 1) and "Sitzung ist abgelaufen" in res["notice"]
    assert (res["saved"], res["owner"]) == ("tok-tab2", "tom")


@needs_node
def test_a_new_start_never_renames_the_saved_sign_in_of_another_tab(tmp_path: Path) -> None:
    res = run_app_js(
        _PASSWORD
        + _LOST
        + r"""
await signIn("mara");
localStorage.setItem("authToken", "tok-tab2"); localStorage.setItem("sessionOwner", "erika");
await boot(); await settle(); return stand();
""",
        tmp_path,
    )
    assert (res["who"], res["owner"]) == ("mara", "erika")


@needs_node
@pytest.mark.parametrize("login", ["tom", "mara"])
def test_only_the_same_person_keeps_the_work_of_the_session(tmp_path: Path, login: str) -> None:
    """Der Name steht jetzt schon vor der Bestaetigung fest: Trotzdem erbt die
    naechste Person nichts, und dieselbe verliert nichts."""
    res = run_app_js(
        _DEMO
        + r"""
state.instanceId = "i1"; state.testInstanceId = "i9"; localStorage.setItem("agentId", "a-erika");
const free = hold(/auth\/me/);
const change = demoLoginAs("LOGIN").then(() => boot()); await pause();
const early = [state.instanceId, state.testInstanceId, localStorage.getItem("agentId")];
free(); await change; await settle();
return { early, late: [state.testInstanceId, localStorage.getItem("agentId")], who: now().who };
""".replace("LOGIN", login),
        tmp_path,
    )
    same = login == "mara"
    assert res["who"] == login
    assert res["early"] == (["i1", "i9", "a-erika"] if same else [None, None, None])
    assert res["late"] == (["i9", "a-erika"] if same else [None, None])


# --- Eine Abfrage, die gar nicht antwortet ----------------------------------

# Zeitgeber mit 3 s (Warteschirm, erste Wiederholung) laufen erst ab, wenn
# ``due`` es sagt. ``begin`` meldet an und haelt ``/auth/me`` zurueck.
_HANGING = r"""
const waits = [], realSet = setTimeout, realClear = clearTimeout;
setTimeout = (fn, ms, ...rest) => {
  if (ms !== 3000) return realSet(fn, ms, ...rest);
  const wait = { fn }; waits.push(wait); return wait; };
clearTimeout = (t) => { const i = waits.indexOf(t);
  if (i >= 0) waits.splice(i, 1); else realClear(t); };
const due = async () => { waits.splice(0).forEach((w) => w.fn()); await pause(); };
const side = () => ({ text: textOf(byId("content")), foot: textOf(byId("auth-user")),
  pill: textOf(byId("user-pill")), signOut: byId("logout-btn").style.display !== "none",
  asked: log.filter((l) => /GET \/auth\/me/.test(l)).length, planned: !!bootRetry.timer });
startInTasks();
"""
_SAYS = "Der Server kann Ihre Anmeldung gerade nicht bestätigen"
_WAYS = {
    "sign-in": _PASSWORD + _HANGING + 'const enter = () => signIn("erika");',
    "role change": _DEMO + _HANGING + 'const enter = () => switchDemoRole("erika");',
    "reload": _PASSWORD
    + _HANGING
    + 'await signIn("erika"); state.principal = null; clear(byId("content"));'
    + ' byId("auth-user").textContent = byId("user-pill").textContent = "";'
    + " const enter = () => boot();",
    "company login": _SERVER
    + _HANGING
    + 'company = true; sessions["jwt-1"] = "erika"; const enter = () => setToken("jwt-1");',
}
_ENTER = r"""
log.length = 0; const free = hold(/GET \/auth\/me/); const entered = enter(); await pause(40);
"""


@needs_node
@pytest.mark.parametrize("way", sorted(_WAYS))
def test_a_silent_confirmation_shows_the_waiting_screen(tmp_path: Path, way: str) -> None:
    """Nach rund drei Sekunden sagt der Schirm, worauf er wartet -- mit
    „Abmelden“, ohne die Abfrage abzubrechen oder eine zweite zu stellen. Kommt
    die Antwort, geht es weiter. Bis dahin nennt der Fuss niemanden."""
    res = run_app_js(
        _WAYS[way]
        + _ENTER
        + r"""
render(); await pause(); const early = side(); await due(); const waiting = side();
free(); await entered; await settle();
return { early, waiting, next: now(), after: side() };
""",
        tmp_path,
    )
    assert res["early"]["text"] == ""  # auch keine Sicht mit ungeprueften Rechten
    for stand in (res["early"], res["waiting"]):
        for wrong in ("offen", "icht angemeldet", "Mara", "Erika"):
            assert wrong not in stand["foot"] + stand["pill"], stand
        assert stand["asked"] == 1 and stand["planned"] is False
    assert _SAYS in res["waiting"]["text"] and res["waiting"]["signOut"] is True
    assert res["next"] == _fine("erika")
    assert "Pruefen" in res["after"]["text"] and _SAYS not in res["after"]["text"]
    assert res["after"]["asked"] == 1 and "Erika" in res["after"]["foot"]


@needs_node
@pytest.mark.parametrize("way", sorted(_WAYS))
@pytest.mark.parametrize("answer", ["401", "500"])
def test_a_late_refusal_or_failure_goes_the_usual_way(
    tmp_path: Path, way: str, answer: str
) -> None:
    """401: die Anmeldung mit dem Grund (die Demo meldet Erika wieder an);
    Fehler: Der Schirm bleibt, und die Wiederholung laeuft."""
    failure = f"[{answer}, {{ detail: 'invalid session' }}]"
    res = run_app_js(
        _WAYS[way]
        + f"broken = {{ test: (p) => p === '/auth/me', answer: {failure} }};\n"
        + _ENTER
        + r"""
await due(); const waiting = side(); broken = null; free(); await entered; await settle();
const first = { ...now(), ...side(), notice: textOf(byId("auth-overlay")),
  saved: localStorage.getItem("authToken") };
if (first.planned) await retryBoot(); await settle();
return { waiting, first, last: now() };
""",
        tmp_path,
    )
    first = res["first"]
    assert _SAYS in res["waiting"]["text"]
    if answer == "500":
        assert _SAYS in first["text"] and first["planned"] is True and first["masks"] == 0
        assert first["saved"] and first["signOut"] is True
        assert res["last"] == _fine("erika")
    elif way == "role change":
        assert (first["who"], first["tokenOf"], first["masks"]) == ("erika", "erika", 0)
    else:
        assert first["masks"] == 1 and "Sitzung ist abgelaufen" in first["notice"]
        assert first["saved"] is None and first["planned"] is False and first["text"] == ""


@needs_node
@pytest.mark.parametrize("way", ["sign-in", "role change", "reload"])
@pytest.mark.parametrize("answered", ["before", "after"])
@pytest.mark.parametrize("shown", [True, False])
def test_signing_out_of_a_silent_confirmation_is_final(
    tmp_path: Path, way: str, answered: str, shown: bool
) -> None:
    """Die spaete Antwort meldet niemanden mehr an -- weder vor noch nach der
    Anmeldung der naechsten Person. Endet die Anmeldung, bevor der Warteschirm
    da ist, erscheint er auch danach nicht hinter der Maske."""
    late = "free(); await entered; await settle();"
    res = run_app_js(
        _WAYS[way]
        + _ENTER
        + ("await due(); " if shown else "")
        + "await logout();\n"
        + (late if answered == "before" else "")
        + "const out = { ...now(), ...side() }; await due(); const still = side().text;\n"
        + 'startInTasks(); await signIn("tom");\n'
        + (late if answered == "after" else "")
        + "await due(); return { out, still, next: now(), after: side() };",
        tmp_path,
    )
    assert (res["out"]["who"], res["out"]["masks"], res["out"]["text"]) == (None, 1, "")
    assert res["out"]["foot"] == "Nicht angemeldet" and res["out"]["signOut"] is False
    assert res["still"] == ""  # kein Warteschirm hinter der Maske
    assert res["next"] == _fine("tom") and _SAYS not in res["after"]["text"]


@needs_node
@pytest.mark.parametrize("way", sorted(_WAYS))
def test_the_waiting_screen_never_appears_after_an_answer(tmp_path: Path, way: str) -> None:
    """Negativ: Ist die Antwort da, bleibt kein Zeitgeber zurueck, und auch
    waehrend die erste Sicht noch laedt, erscheint der Schirm nicht."""
    res = run_app_js(
        _WAYS[way]
        + r"""
const free = hold(/GET \/schema-summaries/); const entered = enter(); await pause(40);
await due(); const loading = side(); free(); await entered; await settle(); await due();
return { loading, stand: now(), after: side() };
""",
        tmp_path,
    )
    assert _SAYS not in res["loading"]["text"] and "Erika" in res["loading"]["foot"]
    assert res["stand"] == _fine("erika") and _SAYS not in res["after"]["text"]


@needs_node
def test_a_waiting_screen_keeps_its_promise_to_try_again(tmp_path: Path) -> None:
    """Grenzfall: Schon ``/health`` haengt und scheitert dann ohne Ausfall-Kennung
    (500). Der Schirm sagt „neue Versuche laufen automatisch“ -- also laufen sie."""
    res = run_app_js(
        _WAYS["reload"]
        + r"""
broken = { test: (p) => p === "/health", answer: [500, { detail: "x" }] };
const free = hold(/GET \/health/); const entered = enter(); await pause();
await due(); const waiting = side(); free(); await entered; const failed = side();
broken = null; await retryBoot(); await settle();
return { waiting, failed, who: now().who, after: side() };
""",
        tmp_path,
    )
    assert _SAYS in res["waiting"]["text"]
    assert _SAYS in res["failed"]["text"] and res["failed"]["planned"] is True
    assert res["who"] == "erika" and "Pruefen" in res["after"]["text"]


def test_the_page_itself_claims_no_sign_in() -> None:
    """Bis der Kern geantwortet hat, steht der Text aus ``index.html`` da."""
    page = INDEX_HTML.read_text("utf-8")
    foot = page.split('id="auth-user"')[1].split("</div>")[0]
    pill = page.split('id="user-pill"')[1].split("</span>")[0]
    assert "wird geprüft" in foot and "wird geprüft" in pill


@needs_node
def test_the_company_login_recovers_from_a_short_outage(tmp_path: Path) -> None:
    """Derselbe Weg fuer jede Anmeldung mit Token: Der Schirm sagt es, die
    Wiederholung laeuft, und „Abmelden“ fuehrt zur Anmeldekarte."""
    res = run_app_js(
        _WAYS["company login"]
        + r"""
broken = { test: (p) => p === "/auth/me", answer: [503, { detail: "x" }] };
await enter(); await settle(); render(); await settle(); const first = side();
broken = null; await retryBoot(); await settle();
const back = { ...now(), ...side(), saved: localStorage.getItem("authToken") };
broken = { test: (p) => p === "/auth/me", answer: [503, { detail: "x" }] };
await boot(); await logout(); await settle();
return { first, back, card: textOf(byId("auth-overlay")), mine: state.token,
  saved: localStorage.getItem("authToken"), planned: side().planned };
""",
        tmp_path,
    )
    assert _SAYS in res["first"]["text"] and "keinem Bearbeiter" not in res["first"]["text"]
    assert res["first"]["planned"] is True and res["first"]["signOut"] is True
    assert (res["back"]["who"], res["back"]["saved"]) == ("erika", "jwt-1")
    assert res["back"]["signOut"] is False and "Pruefen" in res["back"]["text"]
    assert "Firmenkonto" in res["card"]
    assert (res["mine"], res["saved"], res["planned"]) == ("", None, False)


@needs_node
def test_a_refused_token_typed_by_hand_is_no_outage(tmp_path: Path) -> None:
    """Negativ: Im Token-Betrieb bleibt eine 401 eine Absage -- keine
    Wiederholung, kein Warteschirm."""
    res = run_app_js(
        _SERVER
        + _HANGING
        + r"""
broken = { test: (p) => p === "/auth/config",
  answer: [200, { mode: "token", password_login: false }] };
await setToken("tok-falsch"); await settle();
return { ...now(), ...side(), pending: state.startPending };
""",
        tmp_path,
    )
    assert "bitte erneut anmelden" in res["toasts"] and _SAYS not in res["text"]
    assert res["planned"] is False and res["pending"] is False and res["pill"] == "nicht angemeldet"


# --- Abmelden beim Verlassen der Seite --------------------------------------


@needs_node
def test_signing_out_is_sent_even_if_the_page_is_left(tmp_path: Path) -> None:
    """Der Browser schickt nur diese Anfrage auch nach dem Verlassen der Seite
    noch ab, und sie ist schon beim Klick unterwegs -- genau einmal."""
    res = run_app_js(
        _PASSWORD
        + r"""
const sent = [], inner = globalThis.fetch;
globalThis.fetch = (url, o) => { sent.push([String(url).replace(/^.*?(?=\/auth)/, ""),
  !!(o && o.keepalive), (o && o.body) || "", !!(o && o.headers.Authorization)]);
  return inner(url, o); };
await signIn("erika"); const others = sent.filter((s) => s[1]).length; sent.length = 0;
const done = logout(); const atOnce = sent.slice(); await done; await settle();
return { others, atOnce, all: sent.filter((s) => s[0] === "/auth/logout").length };
""",
        tmp_path,
    )
    assert res == {"others": 0, "atOnce": [["/auth/logout", True, "{}", True]], "all": 1}


# --- „wird geprueft“ nur, solange etwas geprueft wird -----------------------

# Beginnt mit dem Text aus ``index.html`` und merkt sich alles, was danach in der
# Kopfzeile stand -- auch, was nur einen Augenblick lang da war.
_HEADER = r"""
const pill = byId("user-pill"), said = ["wird geprüft"];
byId("auth-user").textContent = "Anmeldung wird geprüft …";
Object.defineProperty(pill, "textContent", { get: () => said[said.length - 1],
  set: (v) => { if (v !== said[said.length - 1]) said.push(v); } });
const header = () => ({ said, foot: textOf(byId("auth-user")), masks: masks() });
"""


@needs_node
@pytest.mark.parametrize(
    "start",
    [
        "company = true; await boot();",
        "await boot();",
        # Die stille Anmeldung der Demo misslingt.
        "demo = true; loginWorks = false; await boot();",
    ],
)
def test_without_a_sign_in_the_header_says_so(tmp_path: Path, start: str) -> None:
    """Kein Token, also wird nichts geprueft: Das steht schon da, wenn die
    Anmeldekarte bzw. die Maske erscheint."""
    res = run_app_js(_SERVER + _HEADER + start + " await settle(); return header();", tmp_path)
    assert res == {
        "said": ["wird geprüft", "nicht angemeldet"], "foot": "Nicht angemeldet", "masks": 1,
    }


@needs_node
def test_going_on_without_a_company_sign_in_claims_no_check(tmp_path: Path) -> None:
    res = run_app_js(
        _SERVER
        + _HEADER
        + r"""
company = true; await boot(); await byId("auth-overlay").querySelector("a").click();
await open("tasks"); await open("monitor"); return header();
""",
        tmp_path,
    )
    assert res["said"] == ["wird geprüft", "nicht angemeldet"]
    assert res["foot"] == "Nicht angemeldet" and res["masks"] == 0


@needs_node
def test_a_start_in_an_outage_without_a_sign_in_ends_at_the_login(tmp_path: Path) -> None:
    """Der Hinweis auf den Ausfall bleibt, wie er ist, und verschwindet mit ihm."""
    res = run_app_js(
        _SERVER
        + _HEADER
        + r"""
company = true; broken = { test: () => true, answer: [0] }; await boot(); const down = header();
const before = [...said]; broken = null; await retryBoot();
return { before, foot: down.foot, after: header() };
""",
        tmp_path,
    )
    assert res["before"] == ["wird geprüft", "nicht geprüft"]
    assert "Server nicht erreichbar" in res["foot"]
    assert res["after"]["said"][-1] == "nicht angemeldet" and res["after"]["masks"] == 1


@needs_node
@pytest.mark.parametrize(
    ("start", "said"),
    [
        ("demo = true; await boot();", ["wird geprüft", "Mara"]),
        (
            # Offener Betrieb: zwei Auskuenfte, je nach Pfad.
            "let asked; broken = { test: (p) => { asked = p; return /^.auth/.test(p); },"
            " get answer() { return [200, asked === '/auth/me' ? { subject: 'anonymous',"
            " roles: ['admin', 'modeler', 'operator', 'viewer'] } : { mode: 'open' }]; } };"
            " await boot();",
            ["wird geprüft", "offen"],
        ),
        (
            'await boot(); await signIn("erika"); await logout();',
            ["wird geprüft", "nicht angemeldet", "wird geprüft", "Erika", "nicht angemeldet"],
        ),
        (
            'await boot(); await signIn("erika"); delete sessions[state.token];'
            ' await api.get("/schemas").catch(() => 0);',
            ["wird geprüft", "nicht angemeldet", "wird geprüft", "Erika", "nicht angemeldet"],
        ),
    ],
)
def test_the_header_never_claims_signed_out_on_the_way_to_a_person(
    tmp_path: Path, start: str, said: list[str]
) -> None:
    """Gegenrichtung: stille Anmeldung der Demo und offener Betrieb ohne
    Zwischenzustand; nach dem Abmelden und nach dem Sitzungsende wie bisher."""
    res = run_app_js(_SERVER + _HEADER + start + " await settle(); return header();", tmp_path)
    assert res["said"] == said


@needs_node
def test_a_start_ended_by_signing_out_asks_nothing_more(tmp_path: Path) -> None:
    """Firmen-Login: „Abmelden“, waehrend die Bestaetigung haengt. Der beendete
    Start laedt nichts mehr ohne Token, und ueber der Karte steht keine Absage."""
    res = run_app_js(
        _WAYS["company login"]
        + _ENTER
        + r"""
await due(); log.length = 0; await logout(); await settle(); free(); await entered; await settle();
return { ...now(), card: textOf(byId("auth-overlay")), asked: log };
""",
        tmp_path,
    )
    assert "Firmenkonto" in res["card"] and res["toasts"] == "" and res["who"] is None
    assert res["asked"] == ["- GET /health", "- GET /auth/config"]
