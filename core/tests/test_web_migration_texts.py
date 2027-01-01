# SPDX-License-Identifier: BUSL-1.1
"""The web client words the refusals of the migration gate in plain German.

Who may move a case onto which revision is decided by the core. Wherever a
person meets that decision -- the message after a refused migration, the
status column of the migration assistant, the reason prompt, the history of
the case -- the text comes from the message catalogue and says what to do
next, never a bare English sentence or an internal id.
"""

from __future__ import annotations

from pathlib import Path

from web_vm import needs_node, run_app_js

from procworks.api import MIGRATION_REASON_REQUIRED


@needs_node
def test_a_target_that_is_not_offered_says_who_can_choose_it(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const refused = describeError({ status: 403, detail: {
  message: "instance 'inst_1' may only be moved onto the revision offered to it",
  code: "M0.not-offered", params: { version: "1", offered: "3" } } });
const finding = findingText({ rule: "M0", code: "M0.not-offered",
  message: "x", params: { version: "1", offered: "" } }, { withHint: true });
return { title: refused.title, lines: refused.lines, finding };
""",
        tmp_path,
    )
    shown = " ".join([res["title"], *res["lines"]])
    assert "Version v1" in shown
    assert "v3" in shown  # the way that is open: the offered revision
    assert "Prozessverantwortung" in shown  # who can do the other move
    assert "Anlass" in shown
    assert "may only be moved" not in shown  # no raw English sentence
    # Without an offered revision the hint still names who can help.
    assert "Version v1" in res["finding"]
    assert "Prozessverantwortung" in res["finding"]
    assert "angeboten" not in res["finding"]


@needs_node
def test_the_reason_duty_of_a_migration_has_its_own_wording(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const t = (what) => findingText({ code: "REQ.reason-required", params: { what } });
const shown = describeError({ status: 422, detail: {
  message: MESSAGE, code: "REQ.reason-required", params: { what: "migration" } } });
return { migration: t("migration"), adhoc: t("adhoc"), other: t("nope"), title: shown.title };
""".replace("MESSAGE", repr(MIGRATION_REASON_REQUIRED)),
        tmp_path,
    )
    assert "Aufsichtseingriff" in res["migration"]
    assert "Anlass" in res["migration"]
    assert "ältere" in res["migration"]
    assert res["migration"] != res["adhoc"]
    assert res["migration"] != res["other"]
    assert res["title"].startswith("Dieser Wechsel der Version")


@needs_node
def test_the_history_names_the_direction_of_a_migration(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const ev = (detail) => auditDetailText({ event_type: "INSTANCE_MIGRATED", detail });
return {
  back: ev({ direction: "back", reason: "Fehlfreigabe" }),
  forward: ev({ direction: "forward" }),
  other: ev({ direction: "other", reason: "Umzug" }),
  old: ev({ source_schema_id: "s1", target_schema_id: "s2" }),
  unknown: ev({ direction: "sideways" }),
  foreign: auditDetailText({ event_type: "ACTIVITY_COMPLETED", label: "Erfassen",
    detail: { direction: "back" } }),
};
""",
        tmp_path,
    )
    assert res["back"] == "zurück auf eine ältere Version – Begründung: Fehlfreigabe"
    assert res["forward"] == "auf eine neuere Version"
    assert res["other"] == "auf eine andere Version – Begründung: Umzug"
    # Events written before the direction existed, or with an unknown one,
    # keep the plain dash; other event types are untouched.
    assert res["old"] == "–"
    assert res["unknown"] == "–"
    assert res["foreign"] == "Erfassen"


# --- start values ------------------------------------------------------------


@needs_node
def test_refused_start_values_say_who_supplies_them(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const refused = describeError({ status: 403, detail: { message: "the start values …",
  code: "M4.start-value-refused", params: { elements: "Bonität in Ordnung, Limit" } } });
const t = (what) => findingText({ code: "REQ.reason-required", params: { what } });
return {
  refused: [refused.title, ...refused.lines].join(" "),
  missing: findingText({ rule: "M4", code: "M4.missing-data", message: "x",
    params: { element: "Limit", step: "Auszahlen" } }, { withHint: true }),
  dataReason: t("migration-data"),
  targetReason: t("migration"),
};
""",
        tmp_path,
    )
    assert "„Bonität in Ordnung, Limit“" in res["refused"]
    assert "Prozessverantwortung" in res["refused"] and "Anlass" in res["refused"]
    assert "start values" not in res["refused"]
    # The gap itself names who can close it -- no dead end for an operator.
    assert "Startwert für „Limit“" in res["missing"]
    assert "Prozessverantwortung" in res["missing"]
    assert "Datenkorrektur" in res["dataReason"] and "Anlass" in res["dataReason"]
    assert res["dataReason"] != res["targetReason"]


@needs_node
def test_the_history_marks_a_start_value_of_a_migration(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const ev = (detail) => auditDetailText({ event_type: "INSTANCE_DATA_SET", label: "Limit", detail });
return {
  start: ev({ element: "limit", old: "null", new: "2500", via: "migration", reason: "Akte 4711" }),
  correction: ev({ element: "limit", old: "2500", new: "3000", reason: "Tippfehler" }),
};
""",
        tmp_path,
    )
    assert res["start"] == "Limit: leer → 2500 (Startwert der Migration) – Begründung: Akte 4711"
    assert res["correction"] == "Limit: 2500 → 3000 – Begründung: Tippfehler"


_ASSISTANT = r"""
document.body.appendChild(byId("content"));
document.body.appendChild(byId("modal-root"));
const sent = [];
const open = async (standing) => {
  respond((path, method, body) => {
    if (path.endsWith("/migration-report")) return { body: { target_schema_id: "s2",
      target_version: 2, candidates: [{ instance_id: "i1", schema_id: "s1", schema_version: 1,
        migratable: false, missing_data: ["limit"], start_values: standing, started_at: null,
        findings: [{ rule: "M4", code: "M4.missing-data", message: "x",
          params: { element: "Limit", step: "Auszahlen" } }] }] } };
    if (path.endsWith("/migrate-instances")) {
      sent.push(body);
      if (body.execute && standing === "reason" && !body.reason) return { status: 422,
        body: { detail: { message: "x", code: "REQ.reason-required",
          params: { what: "migration-data" } } } };
      return { body: { target_schema_id: "s2", executed: !!body.execute,
        results: [{ instance_id: "i1", migrated: false, findings: [] }] } };
    }
    if (path.endsWith("/schemas/s2")) return { body: { id: "s2", name: "Kredit", version: 2,
      data_elements: { limit: { id: "limit", name: "Limit", data_type: "FLOAT" } } } };
    if (path.endsWith("/instance-titles")) return { body: {} };
    return { status: 404, body: { detail: "nope" } };
  });
  await openMigrationAssistant("s2", ["i1"]);
  const root = byId("modal-root");
  const inputs = root.querySelectorAll("input");
  const ofType = (type) => inputs.filter((i) => i.getAttribute("type") === type);
  const button = (text) => root.querySelectorAll("button").find((b) => textOf(b).includes(text));
  return { root, numbers: ofType("number"), texts: ofType("text"), boxes: ofType("checkbox"),
           recheck: button("erneut prüfen"), confirm: button("Ausgewählte migrieren") };
};
"""


@needs_node
def test_the_assistant_offers_no_start_value_inputs_to_who_may_not_set_them(
    tmp_path: Path,
) -> None:
    res = run_app_js(
        _ASSISTANT
        + r"""
const d = await open("refused");
return { numbers: d.numbers.length, texts: d.texts.length, recheck: !!d.recheck,
         text: textOf(d.root) };
""",
        tmp_path,
    )
    assert res["numbers"] == 0 and res["texts"] == 0 and res["recheck"] is False
    assert "Startwerte trägt die Prozessverantwortung" in res["text"]
    assert "Limit" in res["text"]  # the finding still names what is missing


@needs_node
def test_the_assistant_asks_a_supervisor_for_the_reason_and_sends_it(tmp_path: Path) -> None:
    res = run_app_js(
        _ASSISTANT
        + r"""
const d = await open("reason");
const [limit] = d.numbers, [reason] = d.texts;
limit.value = "2500";
d.boxes[0].checked = true;
await d.confirm.click();                      // without a reason: refused by the core
const afterRefusal = { open: byId("modal-root").children.length > 0,
                       focused: document.activeElement === reason };
reason.value = "  Limit laut Kreditakte  ";
await d.recheck.click();
await d.confirm.click();
return { label: textOf(d.root).includes("Anlass (Pflicht, sobald ein Startwert gesetzt wird)"),
         afterRefusal, sent };
""",
        tmp_path,
    )
    assert res["label"] is True
    assert res["afterRefusal"] == {"open": True, "focused": True}
    first, recheck, execute = res["sent"]
    assert "reason" not in first and first["execute"] is True
    assert recheck == {
        "instance_ids": ["i1"], "data_mapping": {"limit": 2500}, "execute": False,
        "reason": "Limit laut Kreditakte",
    }
    assert execute["reason"] == "Limit laut Kreditakte" and execute["execute"] is True


@needs_node
def test_the_assistant_asks_for_no_reason_where_none_is_owed(tmp_path: Path) -> None:
    res = run_app_js(
        _ASSISTANT
        + r"""
const d = await open("free");
d.numbers[0].value = "2500";
await d.recheck.click();
return { numbers: d.numbers.length, texts: d.texts.length, sent,
         note: textOf(d.root).includes("Startwerte trägt die Prozessverantwortung") };
""",
        tmp_path,
    )
    assert res["numbers"] == 1 and res["texts"] == 0 and res["note"] is False
    assert res["sent"] == [
        {"instance_ids": ["i1"], "data_mapping": {"limit": 2500}, "execute": False}
    ]
