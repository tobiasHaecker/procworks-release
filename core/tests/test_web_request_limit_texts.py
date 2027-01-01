# SPDX-License-Identifier: BUSL-1.1
"""The web client words a refused request body in plain German.

A request that is too large is refused with 413 -- by the core and by the
delivered web server with the code ``REQ.too-large`` and the limit, by a
reverse proxy of the operator with a sentence of its own or with an HTML
page. In every case the person sees what happened, never an English sentence
or the claim that no ProcWorks server answers. The same holds for a body
nested too deep (``REQ.too-deep``).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from web_vm import needs_node, run_app_js

from procworks.api import DEFAULT_MAX_BODY_BYTES, MAX_JSON_DEPTH


@needs_node
def test_a_too_large_request_is_worded_from_the_catalogue(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const core = describeError({ status: 413, detail: {
  message: "the request body is larger than the permitted LIMIT bytes",
  code: "REQ.too-large", params: { limit_bytes: LIMIT } } });
return {
  core: core.title,
  lines: core.lines,
  odd: describeError({ status: 413, detail: { code: "REQ.too-large",
    params: { limit_bytes: 1572864 } } }).title,
  tiny: mebibytesLabel(65536),
  large: mebibytesLabel(1073741824),
};
""".replace("LIMIT", str(DEFAULT_MAX_BODY_BYTES)),
        tmp_path,
    )
    assert res["core"].startswith(
        "Die Anfrage ist zu groß – der Server nimmt höchstens 1 MiB je Anfrage an. "
        "Gespeichert wurde nichts."
    )
    assert "BPMN-Datei" in res["core"] and "PROCWORKS_MAX_BODY_BYTES" in res["core"]  # what to do
    assert "request body" not in res["core"]  # no raw English sentence
    assert res["lines"] == []
    assert "höchstens 1,5 MiB je Anfrage an" in res["odd"]
    assert res["tiny"] == "weniger als 0,1 MiB"
    assert res["large"] == "1.024 MiB"


@needs_node
def test_a_busy_server_is_worded_as_a_reason_to_try_again(tmp_path: Path) -> None:
    """The 503 carries a code of the core: it is no outage of the server."""

    res = run_app_js(
        r"""
respond(() => ({ status: 503, body: { detail: {
  message: "the server is receiving too many large requests", code: "REQ.busy", params: {} } } }));
let thrown = null;
try { await api.post("/bpmn-import", { xml: "<x/>" }); } catch (err) { thrown = err; }
return { unreachable: !!thrown.unreachable, title: describeError(thrown).title };
""",
        tmp_path,
    )
    assert res["unreachable"] is False
    assert res["title"].startswith(
        "Der Server nimmt gerade zu viele große Anfragen gleichzeitig entgegen – "
        "ausgeführt wurde nichts."
    )
    assert "noch einmal versuchen" in res["title"]  # what to do


@needs_node
def test_a_simulation_without_a_place_is_worded_as_one(tmp_path: Path) -> None:
    """The same code, another reason: the person reads about simulations, not about a
    large request they never sent. Anything else the server may be busy with --
    unknown, missing, or an answer without ``params`` -- keeps the general text."""

    res = run_app_js(
        r"""
const shown = (params) => describeError({ status: 503, detail: {
  message: "the server is calculating too many simulations", code: "REQ.busy", params } }).title;
return { simulation: shown({ busy_with: "simulations" }),
         others: [{ busy_with: "large_requests" }, { busy_with: "something new" },
                  { busy_with: null }, {}, null, undefined].map(shown) };
""",
        tmp_path,
    )
    assert res["simulation"].startswith(
        "Der Server rechnet gerade zu viele Simulationen gleichzeitig – "
        "deine wurde nicht ausgeführt."
    )
    assert "noch einmal starten" in res["simulation"]  # what to do
    assert "große Anfragen" not in res["simulation"]
    assert len(set(res["others"])) == 1
    assert res["others"][0].startswith(
        "Der Server nimmt gerade zu viele große Anfragen gleichzeitig entgegen – "
        "ausgeführt wurde nichts."
    )


@needs_node
@pytest.mark.parametrize("dialog", ["login", "change", "forced"])
def test_a_password_nobody_had_time_to_check_is_not_called_wrong(
    tmp_path: Path, dialog: str
) -> None:
    """The login mask and the password dialog say that the server is busy, mark no
    field and stay open; the next try goes through."""

    res = run_app_js(
        r"""
state.passwordLogin = true; state.authMode = "password";
["content", "modal-root", "auth-overlay"].forEach((id) => document.body.appendChild(byId(id)));
const dialog = "DIALOG";
if (dialog !== "login") {
  state.token = "tok"; localStorage.setItem("authToken", "tok");
  state.principal = { subject: "erika", roles: ["operator"] };
}
boot = async () => {};
let sent = 0;
respond((path) => (!/^\/auth\/(login|change-password)$/.test(path) ? { body: [] }
  : ++sent === 1
    ? { status: 503, body: { detail: { message: "the server is checking too many passwords",
        code: "REQ.busy", params: { busy_with: "password_checks" } } } }
    : dialog === "login"
      ? { body: { token: "neu", must_change: false, principal: { subject: "erika", roles: [] } } }
      : { status: 204 }));
if (dialog === "login") showLoginOverlay(); else showChangePasswordOverlay(dialog === "forced");
const overlay = byId("auth-overlay");
const inputs = overlay.querySelectorAll("input");
inputs[0].value = dialog === "login" ? "erika" : "altes-passwort";
for (let i = 1; i < inputs.length; i += 1) inputs[i].value = "neues-passwort";
const submit = async () => {
  await overlay.querySelectorAll("form")[0].dispatch("submit", { preventDefault() {} });
  await new Promise((r) => setTimeout(r, 10));
};
await submit();
const first = { text: textOf(overlay), open: overlay.children.length > 0,
  marked: inputs.filter((i) => i.getAttribute("aria-invalid") === "true").length };
await submit();
return { first, sent, openAfterwards: overlay.children.length > 0 };
""".replace("DIALOG", dialog),
        tmp_path,
    )
    first = res["first"]
    assert (
        "Der Server ist gerade stark ausgelastet – bitte in ein paar Sekunden erneut versuchen."
        in first["text"]
    )
    assert "zählt nicht als Fehlversuch" in first["text"]
    assert "falsch" not in first["text"] and "too many" not in first["text"]
    assert "fehlgeschlagen" not in first["text"]
    assert (first["open"], first["marked"]) == (True, 0)
    assert (res["sent"], res["openAfterwards"]) == (2, False)


@needs_node
def test_a_refused_simulation_leaves_the_panel_ready(tmp_path: Path) -> None:
    """The refusal appears like every other one, the values stay, and the next click
    on the same button simulates."""

    res = run_app_js(
        r"""
const texts = [];
toast = (kind, title) => { texts.push(title); };
let calls = 0;
const done = { completed: true, executed: [], findings: [], decisions: {}, node_states: {},
               loop_iterations: {}, expected_duration_seconds: null };
respond(() => (++calls === 1
  ? { status: 503, body: { detail: { message: "busy", code: "REQ.busy",
                                     params: { busy_with: "simulations" } } } }
  : { status: 200, body: done }));
const schema = { id: "s1", version: 1, nodes: {}, edges: [], data_accesses: [],
  data_elements: { betrag: { id: "betrag", name: "Betrag", data_type: "STRING",
                             source: "INSTANCE" } } };
renderGraph = () => el("div");
simulationPanel(schema);
state.simulation.values.betrag = "12";
const panel = simulationPanel(schema);
const walk = (node, found = []) => {
  if (node && node.tagName && node.tagName.toLowerCase() === "button") found.push(node);
  (node.childNodes || node.children || []).forEach((child) => walk(child, found));
  return found;
};
const button = walk(panel).find((one) => one.textContent === "Simulieren");
const press = async () => { button.click(); await new Promise((r) => setTimeout(r, 20)); };
await press();
const first = { result: state.simulation.result, disabled: !!button.disabled,
                kept: state.simulation.values.betrag };
await press();
return { texts, first, second: !!state.simulation.result, calls };
""",
        tmp_path,
    )
    assert res["calls"] == 2
    [shown] = res["texts"]
    assert "zu viele Simulationen" in shown and "nicht erreichbar" not in shown
    assert res["first"] == {"result": None, "disabled": False, "kept": "12"}
    assert res["second"] is True


@needs_node
def test_a_body_that_arrived_too_slowly_is_worded_from_the_catalogue(tmp_path: Path) -> None:
    """A 400 with its code, no outage: the person reads what happened and what to do."""

    res = run_app_js(
        r"""
respond(() => ({ status: 400, body: { detail: {
  message: "the request body did not arrive in time", code: "REQ.too-slow", params: {} } } }));
let thrown = null;
try { await api.post("/bpmn-import", { xml: "<x/>" }); } catch (err) { thrown = err; }
return { unreachable: !!thrown.unreachable, title: describeError(thrown).title };
""",
        tmp_path,
    )
    assert res["unreachable"] is False
    assert res["title"].startswith(
        "Die Anfrage ist zu langsam beim Server angekommen – ausgeführt wurde nichts."
    )
    assert "Verbindung" in res["title"] and "noch einmal versuchen" in res["title"]


@needs_node
def test_a_foreign_proxys_413_page_is_not_mistaken_for_a_foreign_server(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const page = "<html><body><h1>413 Request Entity Too Large</h1></body></html>";
globalThis.fetch = async () => ({ ok: false, status: 413, text: async () => page });
let thrown = null;
try { await api.post("/bpmn-import", { xml: "<x/>" }); } catch (err) { thrown = err; }
const big = describeError(thrown).title;
globalThis.fetch = async () => ({ ok: false, status: 404, text: async () => page });
let other = null;
try { await api.get("/schemas"); } catch (err) { other = err; }
return { status: thrown.status, code: thrown.detail.code, unreachable: !!thrown.unreachable,
         big, other: describeError(other).title };
""",
        tmp_path,
    )
    assert res["status"] == 413 and res["code"] == "REQ.too-large"
    assert res["unreachable"] is False  # a refusal, no outage
    assert res["big"].startswith(
        "Die Anfrage ist zu groß für den Server – gespeichert wurde nichts."
    )
    assert "BPMN-Datei" in res["big"]
    assert "Entity" not in res["big"] and "PROCWORKS_MAX_BODY_BYTES" not in res["big"]
    # Any other answer that is no JSON still means: this is no ProcWorks server.
    assert "antwortet kein ProcWorks-Server" in res["other"]


@needs_node
def test_a_sentence_from_a_proxy_is_shown_unchanged(tmp_path: Path) -> None:
    """A proxy that refuses with a sentence of its own (a text ``detail``)
    is taken at its word: the client shows exactly that sentence."""

    res = run_app_js(
        r"""
const sentence = "Die Anfrage ist zu groß: Der Server nimmt höchstens 1MiB je Anfrage an.";
respond(() => ({ status: 413, body: { detail: sentence } }));
let thrown = null;
try { await api.post("/bpmn-import", { xml: "<x/>" }); } catch (err) { thrown = err; }
const shown = describeError(thrown);
return { same: shown.title === sentence, lines: shown.lines, status: thrown.status };
""",
        tmp_path,
    )
    assert res == {"same": True, "lines": [], "status": 413}


@needs_node
def test_a_too_deep_request_is_worded_from_the_catalogue(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
return describeError({ status: 422, detail: {
  message: "the request body nests arrays and objects deeper than DEPTH levels",
  code: "REQ.too-deep", params: { where: "body", max_depth: DEPTH } } }).title;
""".replace("DEPTH", str(MAX_JSON_DEPTH)),
        tmp_path,
    )
    assert res.startswith(
        "Die Anfrage ist zu tief verschachtelt (mehr als 64 Ebenen) – gespeichert wurde nichts."
    )
    assert "flacher senden" in res
    assert "nests" not in res
