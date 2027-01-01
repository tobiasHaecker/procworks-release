# SPDX-License-Identifier: BUSL-1.1
"""The history of a case says who acted for whom, in plain German.

Supervision acts and acts on somebody's behalf carry their trace in the
``detail`` of the audit event. The history view words that trace -- the name
of the acting login in the actor column, the person concerned in the detail
column -- and leaves events without it exactly as they were.
"""

from __future__ import annotations

from pathlib import Path

from web_vm import needs_node, run_app_js


@needs_node
def test_the_history_names_whose_claim_the_supervision_released(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
state.agentDirectory = { bernd: { name: "Bernd Beispiel" } };
const ev = (event_type, agent_id, detail) =>
  ({ event_type, agent_id, label: "Bearbeiten", detail });
const forced = ev("ACTIVITY_RETURNED", null, { actor: "mod", released_from: "bernd" });
const own = ev("ACTIVITY_RETURNED", "bernd", {});
const restart = ev("ACTIVITY_RESET", null, { actor: "root", released_from: "nicht_mehr_da" });
return {
  forcedActor: auditActorLabel(forced), forcedText: auditDetailText(forced),
  ownActor: auditActorLabel(own), ownText: auditDetailText(own),
  restartActor: auditActorLabel(restart), restartText: auditDetailText(restart),
};
""",
        tmp_path,
    )
    # The acting login instead of "System", and the person concerned by name.
    assert res["forcedActor"] == "mod"
    assert res["forcedText"] == "Bearbeiten – Übernahme von Bernd Beispiel gelöst"
    # The owner's own return reads as before.
    assert res["ownActor"] == "Bernd Beispiel"
    assert res["ownText"] == "Bearbeiten"
    # A person the directory no longer knows is shown by id, never dropped.
    assert res["restartActor"] == "root"
    assert res["restartText"] == "Bearbeiten – Übernahme von nicht_mehr_da gelöst"


@needs_node
def test_the_history_says_for_whom_a_deputy_acted(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
state.agentDirectory = { chef: { name: "Carla Chef" }, mara: { name: "Mara Muster" },
  vera: { name: "Vera Vogel" } };
const ev = (event_type, agent_id, detail) =>
  ({ event_type, agent_id, label: "Leitung zeichnet", detail });
const ready_at = "2027-01-04T08:00:00Z";
const direct = ev("ACTIVITY_COMPLETED", "mara", { deputy_for: "chef", ready_at });
const chained = ev("ACTIVITY_CLAIMED", "vera", { deputy_for: "chef", deputy_chain: "chef,mara" });
const own = ev("ACTIVITY_COMPLETED", "chef", { ready_at });
return {
  directActor: auditActorLabel(direct), direct: auditDetailText(direct),
  chained: auditDetailText(chained), own: auditDetailText(own),
};
""",
        tmp_path,
    )
    assert res["directActor"] == "Mara Muster"
    assert res["direct"] == "Leitung zeichnet – in Vertretung für Carla Chef"
    assert res["chained"] == "Leitung zeichnet – in Vertretung für Carla Chef (über Mara Muster)"
    # Acting in one's own right reads as before.
    assert res["own"] == "Leitung zeichnet"


@needs_node
def test_changes_of_who_may_act_have_german_names(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
return ["ABSENCE_SET", "ABSENCE_DELETED", "ORG_ASSIGNMENT_CHANGED", "USER_CREATED",
  "USER_DELETED", "USER_PASSWORD_RESET"].map(eventLabel);
""",
        tmp_path,
    )
    assert res == [
        "Abwesenheit eingetragen",
        "Abwesenheit entfernt",
        "Organisation geändert",
        "Login angelegt",
        "Login gelöscht",
        "Passwort zurückgesetzt",
    ]
