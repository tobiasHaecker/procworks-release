# SPDX-License-Identifier: BUSL-1.1
"""Nur eine Antwort der laufenden Sitzung kann diese Sitzung beenden.

Eine Anfrage kann noch unterwegs sein, wenn sich jemand abmeldet und sich eine
andere Person anmeldet. Lehnt der Kern sie dann ab (401), betrifft das die alte
Sitzung: Die neue Person bleibt angemeldet und bekommt keine Meldung darueber.
Eine 401 auf eine Anfrage der laufenden Sitzung fuehrt weiter zur Anmeldung.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_web_session_expired import _SESSION
from web_vm import needs_node, run_app_js

# Eine Anfrage von Erika haengt; danach meldet sich Mara an. ``late()`` laesst
# die alte Anfrage mit 401 enden und liefert, was ihr Aufrufer bekam.
_CHANGE_OF_PERSON = (
    _SESSION
    + r"""
const inner = globalThis.fetch;
let free; const gate = new Promise((r) => { free = r; });
globalThis.fetch = async (url, o) => {
  if (String(url).endsWith("/slow")) await gate;
  return inner(url, o);
};
const pending = api.get("/slow").then(() => null, (e) => e);
const changePerson = () => {
  state.token = "tok-neu"; localStorage.setItem("authToken", "tok-neu");
  localStorage.setItem("sessionOwner", "mara.modell");
  state.principal = { subject: "mara.modell", roles: ["modeler"] };
};
const late = async () => { free(); caught = await pending; await settle(); };
const stand = () => ({ token: state.token, stored: localStorage.getItem("authToken"),
  who: state.principal && state.principal.subject,
  mask: byId("auth-overlay").style.display === "grid",
  dialog: byId("modal-root").children.length > 0, toasts: textOf(byId("toast-root")) });
"""
)

_MARA_STAYS = {
    "token": "tok-neu",
    "stored": "tok-neu",
    "who": "mara.modell",
    "mask": False,
    "dialog": True,
    "toasts": "",
}

_MODES = {
    "password": "",
    "company-login": 'state.passwordLogin = false; state.authMode = "jwt"; state.oidc = {};',
    "demo": 'state.demo = true; state.demoPassword = "x"; state.demoAutologin = "erika.sander";',
}


def _run(scenario: str, tmp_path: Path) -> Any:
    """Fuehrt ``scenario`` aus, waehrend eine Anfrage der alten Sitzung haengt."""
    return run_app_js(_CHANGE_OF_PERSON + scenario, tmp_path)


@needs_node
@pytest.mark.parametrize("mode", sorted(_MODES))
def test_a_late_refusal_of_the_old_session_leaves_the_new_person_signed_in(
    tmp_path: Path, mode: str
) -> None:
    res = _run(
        _MODES[mode]
        + r"""
changePerson(); const before = calls.length;
await late(); toastError(caught);
return { stand: stand(), status: caught.status, more: calls.slice(before)
  .filter((c) => c !== "GET /slow") };
""",
        tmp_path,
    )
    assert res["stand"] == _MARA_STAYS
    assert res["status"] == 401  # der Aufrufer erfaehrt, dass nichts kam
    assert res["more"] == []  # auch keine stille Wiederanmeldung der Demo


@needs_node
@pytest.mark.parametrize("mode", ["password", "company-login"])
def test_a_refusal_of_the_running_session_still_leads_to_the_login(
    tmp_path: Path, mode: str
) -> None:
    """Negativ: Endet danach Maras eigene Sitzung, erscheint die Anmeldung."""
    res = _run(
        _MODES[mode]
        + r"""
changePerson(); await late();
try { await api.get("/me/tasks"); } catch (e) { caught = e; }
await settle();
return { stand: stand(), mask: textOf(byId("auth-overlay")) };
""",
        tmp_path,
    )
    assert res["stand"]["token"] == "" and res["stand"]["who"] is None
    assert res["stand"]["mask"] is True and res["stand"]["dialog"] is False
    assert "Sitzung ist abgelaufen" in res["mask"]


@needs_node
def test_a_replaced_token_is_not_reported_as_the_refused_one(tmp_path: Path) -> None:
    """Token von Hand eingetragen: Die spaete Absage zum vorigen Token nimmt
    der gueltigen Anmeldung weder Person noch Daten."""
    res = _run(
        r"""
state.passwordLogin = false; state.authMode = "token";
globalThis.fetch = async (url, o) => {
  if (o.headers.Authorization === "Bearer tok-alt") await gate;
  return inner(url, o);
};
const checking = loadPrincipal();
changePerson(); state.instanceId = "instance_9";
free(); await checking; await settle();
return { stand: stand(), instance: state.instanceId };
""",
        tmp_path,
    )
    assert res == {"stand": _MARA_STAYS, "instance": "instance_9"}
