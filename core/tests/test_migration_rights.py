# SPDX-License-Identifier: BUSL-1.1
"""Who may move a running case onto which revision.

Moving a case decides which rules apply to it from then on -- a staff rule, an
additional approval step, new mandatory data. The boundary therefore gates
every migration at one place (``api._authorize_migration``, enforced by
``api._migrate_and_record``, which the single and the bulk endpoint share):

* anybody without the role ``modeler``/``admin`` moves a case **only forward,
  onto the revision the server offers** (``GET …/migration-target``);
* every other target -- an older revision, a sibling, another process -- is a
  supervision act: modeller/administrator only, with a mandatory reason, and
  the history records actor, reason and direction;
* the direction is computed once in the core (``migration.direction``), so the
  dry run, the report and the migration itself say the same.

Every negative test pins the reason of the refusal (code and params); the
positive tests keep the regular paths open.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from invisible_text import INVISIBLE_REASONS, assert_reason_required

import procworks.api as api_module
from procworks import migration
from procworks.api import MIGRATION_DATA_REASON_REQUIRED, MIGRATION_REASON_REQUIRED, app
from procworks.audit import AuditEvent, EventType
from procworks.auth_password import InMemoryCredentialStore, PasswordAuthBackend, hash_password
from procworks.auth_token import TokenAuthBackend
from procworks.model import LifecycleState, ProcessSchema

client = TestClient(app)

ROLE_SB = {"kind": "ROLE", "ref": "sb"}
ROLE_LEITUNG = {"kind": "ROLE", "ref": "leitung"}


def _post(path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """POST in open mode and return the JSON body (asserting success)."""

    resp = client.post(path, json=body or {})
    assert resp.status_code in (200, 201), resp.text
    return resp.json()  # type: ignore[no-any-return]


def _step(sid: str, label: str, after: str) -> str:
    schema = _post(f"/schemas/{sid}/serial-insert", {"label": label, "after_node_id": after})
    return next(n["id"] for n in schema["nodes"].values() if n["label"] == label)


def _four_eyes_family(name: str) -> tuple[str, str, str, str]:
    """A process whose second revision introduces the four-eyes rule.

    v1 (released): "Erfassen" (role sb) -> "Freigeben" (role sb).
    v2 (released revision): "Freigeben" = role sb **except** whoever did
    "Erfassen". Agents ``anna``, ``bernd`` (sb) and ``chef`` (leitung).

    :returns: ``(v1, v2, erfassen, freigeben)``.
    """

    v1 = _post("/schemas", {"name": name})["id"]
    for role in ("sb", "leitung"):
        _post(f"/schemas/{v1}/roles", {"name": role, "role_id": role})
    for agent, role in (("anna", "sb"), ("bernd", "sb"), ("chef", "leitung")):
        _post(f"/schemas/{v1}/agents", {"name": agent, "agent_id": agent, "role_ids": [role]})
    erfassen = _step(v1, "Erfassen", "start")
    freigeben = _step(v1, "Freigeben", erfassen)
    for node in (erfassen, freigeben):
        _post(f"/schemas/{v1}/staff-rule", {"node_id": node, "rule": ROLE_SB})
    _post(f"/schemas/{v1}/release")
    v2 = _post(f"/schemas/{v1}/revision")["id"]
    four_eyes = {
        "kind": "EXCEPT",
        "operands": [ROLE_SB, {"kind": "NODE_PERFORMING_AGENT", "ref": erfassen}],
    }
    _post(f"/schemas/{v2}/staff-rule", {"node_id": freigeben, "rule": four_eyes})
    _post(f"/schemas/{v2}/release")
    return v1, v2, erfassen, freigeben


def _next_revision(sid: str) -> str:
    """Release an unchanged revision of ``sid`` and return its id."""

    rev = _post(f"/schemas/{sid}/revision")["id"]
    _post(f"/schemas/{rev}/release")
    return str(rev)


@pytest.fixture
def login() -> Iterator[Any]:
    """``login(name, roles, agent_id)`` -> headers; password mode from the first call."""

    backend = PasswordAuthBackend(InMemoryCredentialStore())
    original = api_module._auth_backend

    def _login(name: str, roles: list[str], agent_id: str | None = None) -> dict[str, str]:
        api_module._auth_backend = backend
        backend.create_user(subject=name, login=name, roles=roles, agent_id=agent_id)
        user = backend.store.get_user(name)
        assert user is not None
        backend.store.put_user(
            user.model_copy(
                update={"password_hash": hash_password("secret-pw1"), "must_change": False}
            )
        )
        return {"Authorization": f"Bearer {backend.login(name, 'secret-pw1').token}"}

    try:
        yield _login
    finally:
        api_module._auth_backend = original


def _migrated(iid: str) -> list[AuditEvent]:
    return [
        e for e in api_module._audit.for_instance(iid)
        if e.event_type is EventType.INSTANCE_MIGRATED
    ]


def _stored(iid: str) -> Any:
    return api_module._get_instance_or_404(iid)


def _assert_not_offered(resp: Any) -> None:
    """The single migration's refusal of a target the caller may not choose."""

    assert resp.status_code == 403, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "M0.not-offered", detail


# --- the direction, decided in one place ------------------------------------


def _schema(sid: str, version: int, revision_of: str | None, name: str = "P") -> ProcessSchema:
    return ProcessSchema(
        id=sid, name=name, version=version, revision_of=revision_of,
        lifecycle_state=LifecycleState.RELEASED,
    )


def test_direction_follows_the_lineage() -> None:
    v1, v2, v3 = _schema("s1", 1, None), _schema("s2", 2, "s1"), _schema("s3", 3, "s2")
    sibling = _schema("s2b", 2, "s1")
    foreign = _schema("x1", 1, None, name="Anderer Prozess")
    pool = [v1, v2, v3, sibling, foreign]

    assert migration.direction(v1, v2, pool) == "forward"
    assert migration.direction(v1, v3, pool) == "forward"  # over a version in between
    assert migration.direction(v3, v1, pool) == "back"
    assert migration.direction(v2, v1, pool) == "back"
    assert migration.direction(v2, v2, pool) == "same"
    assert migration.direction(v2, sibling, pool) == "other"  # side branch
    assert migration.direction(v1, foreign, pool) == "other"  # another process


def test_direction_of_an_ambiguous_lineage_is_never_forward() -> None:
    """A cyclic ``revision_of`` (only through a hand-edited store) makes each
    schema the other's predecessor -- that must not count as a way forward."""

    a, b = _schema("a", 1, "b"), _schema("b", 2, "a")

    assert migration.direction(a, b, [a, b]) == "other"
    assert migration.direction(b, a, [a, b]) == "other"


# --- operators: forward onto the offered revision only ----------------------


def test_operator_cannot_migrate_back_onto_an_older_revision(login: Any) -> None:
    """A rule the current revision introduced keeps applying to the case."""

    v1, v2, erfassen, freigeben = _four_eyes_family("Rechte – Rückweg Bearbeiter")
    anna = login("anna", ["operator"], "anna")
    iid = client.post(f"/schemas/{v2}/instances", headers=anna).json()["id"]
    done = client.post(
        f"/instances/{iid}/complete", json={"node_id": erfassen}, headers=anna
    )
    assert done.status_code == 200, done.text
    blocked = client.post(
        f"/instances/{iid}/complete", json={"node_id": freigeben}, headers=anna
    )
    assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "EX.not-eligible"

    refused = client.post(
        f"/instances/{iid}/migrate",
        json={"target_schema_id": v1, "reason": "geht schneller"},
        headers=anna,
    )

    _assert_not_offered(refused)
    assert (_stored(iid).schema_id, _stored(iid).schema_version) == (v2, 2)
    assert _migrated(iid) == []
    # ... and the rule still holds for her afterwards.
    still = client.post(
        f"/instances/{iid}/complete", json={"node_id": freigeben}, headers=anna
    )
    assert still.status_code == 409
    assert still.json()["detail"]["params"]["reason"] == "four-eyes"


def test_operator_who_is_merely_eligible_cannot_move_a_colleagues_case_back(
    login: Any,
) -> None:
    v1, v2, _erfassen, _freigeben = _four_eyes_family("Rechte – Rückweg Kollegin")
    bernd = login("bernd", ["operator"], "bernd")
    anna = login("anna", ["operator"], "anna")
    iid = client.post(f"/schemas/{v2}/instances", headers=bernd).json()["id"]

    refused = client.post(
        f"/instances/{iid}/migrate", json={"target_schema_id": v1}, headers=anna
    )

    _assert_not_offered(refused)
    assert _stored(iid).schema_id == v2


def test_the_dry_run_names_the_same_refusal_for_an_operator(login: Any) -> None:
    v1, v2, _erfassen, _freigeben = _four_eyes_family("Rechte – Trockenlauf Bearbeiter")
    anna = login("anna", ["operator"], "anna")
    iid = client.post(f"/schemas/{v2}/instances", headers=anna).json()["id"]

    report = client.post(
        f"/instances/{iid}/migration-check", json={"target_schema_id": v1}, headers=anna
    )

    assert report.status_code == 200, report.text
    body = report.json()
    assert body["migratable"] is False
    assert [f["code"] for f in body["findings"]] == ["M0.not-offered"]
    assert body["direction"] == "back"


def test_operator_migrates_forward_onto_the_offered_revision_without_a_reason(
    login: Any,
) -> None:
    """The regular path of the instance view stays exactly as it was."""

    v1, v2, _erfassen, _freigeben = _four_eyes_family("Rechte – Vorwärts Bearbeiter")
    anna = login("anna", ["operator"], "anna")
    iid = client.post(f"/schemas/{v1}/instances", headers=anna).json()["id"]
    offered = client.get(f"/instances/{iid}/migration-target", headers=anna).json()
    assert offered["schema_id"] == v2

    check = client.post(
        f"/instances/{iid}/migration-check", json={"target_schema_id": v2}, headers=anna
    ).json()
    moved = client.post(
        f"/instances/{iid}/migrate", json={"target_schema_id": v2}, headers=anna
    )

    assert check["migratable"] is True and check["findings"] == []
    assert check["direction"] == "forward" and check["reason_required"] is False
    assert moved.status_code == 200, moved.text
    assert moved.json()["schema_id"] == v2
    [event] = _migrated(iid)
    assert event.agent_id == "anna"
    assert event.detail["direction"] == "forward"
    assert "reason" not in event.detail and "actor" not in event.detail


def test_operator_cannot_pick_an_outdated_successor(login: Any) -> None:
    """Forward for an operator means the revision the server offers -- the
    newest one --, not any revision in between."""

    v1, v2, _erfassen, _freigeben = _four_eyes_family("Rechte – Zwischenversion")
    v3 = _next_revision(v2)
    anna = login("anna", ["operator"], "anna")
    mara = login("mara", ["modeler"])
    own = client.post(f"/schemas/{v1}/instances", headers=anna).json()["id"]
    other = client.post(f"/schemas/{v1}/instances", headers=anna).json()["id"]
    assert client.get(f"/instances/{own}/migration-target", headers=anna).json()[
        "schema_id"
    ] == v3

    single = client.post(
        f"/instances/{own}/migrate", json={"target_schema_id": v2}, headers=anna
    )
    bulk = client.post(
        f"/schemas/{v2}/migrate-instances",
        json={"instance_ids": [own], "execute": True},
        headers=anna,
    )

    _assert_not_offered(single)
    assert bulk.status_code == 200, bulk.text
    [result] = bulk.json()["results"]
    assert result["migrated"] is False
    assert [f["code"] for f in result["findings"]] == ["M0.not-offered"]
    assert _stored(own).schema_id == v1 and _migrated(own) == []
    # The report of that target says so beforehand ...
    report = client.get(f"/schemas/{v2}/migration-report", headers=anna).json()
    by_id = {c["instance_id"]: c for c in report["candidates"]}
    assert by_id[own]["migratable"] is False
    assert [f["code"] for f in by_id[own]["findings"]] == ["M0.not-offered"]
    # ... and the offered revision works, as does the in-between one for a modeller
    # (forward, so without a reason).
    assert client.post(
        f"/instances/{own}/migrate", json={"target_schema_id": v3}, headers=anna
    ).status_code == 200
    by_modeller = client.post(
        f"/instances/{other}/migrate", json={"target_schema_id": v2}, headers=mara
    )
    assert by_modeller.status_code == 200, by_modeller.text
    assert _migrated(other)[0].detail["direction"] == "forward"


def test_bulk_run_of_an_operator_moves_its_own_case_forward(login: Any) -> None:
    """The assistant opened from the instance view: one id, the offered target."""

    v1, v2, _erfassen, _freigeben = _four_eyes_family("Rechte – Assistent Bearbeiter")
    anna = login("anna", ["operator"], "anna")
    iid = client.post(f"/schemas/{v1}/instances", headers=anna).json()["id"]

    bulk = client.post(
        f"/schemas/{v2}/migrate-instances",
        json={"instance_ids": [iid], "execute": True},
        headers=anna,
    )

    assert bulk.status_code == 200, bulk.text
    assert bulk.json()["results"] == [{"instance_id": iid, "migrated": True, "findings": []}]
    assert _migrated(iid)[0].detail["direction"] == "forward"


def test_a_machine_token_with_only_the_operator_role_is_held_to_the_offer() -> None:
    """The rule follows the role: choosing another target is a supervision act."""

    v1, v2, _erfassen, _freigeben = _four_eyes_family("Rechte – Token")
    iid = client.post(f"/schemas/{v2}/instances").json()["id"]
    original = api_module._auth_backend
    api_module._auth_backend = TokenAuthBackend(
        {"worker": {"subject": "erp", "roles": ["operator"]}}
    )
    try:
        refused = client.post(
            f"/instances/{iid}/migrate",
            json={"target_schema_id": v1, "reason": "Batch"},
            headers={"Authorization": "Bearer worker"},
        )
    finally:
        api_module._auth_backend = original

    _assert_not_offered(refused)
    assert _stored(iid).schema_id == v2


# --- modeller/admin: any other target only with a reason --------------------


@pytest.mark.parametrize("role", ["modeler", "admin"])
def test_supervisor_migrates_back_only_with_a_reason_and_is_named(
    login: Any, role: str
) -> None:
    v1, v2, erfassen, _freigeben = _four_eyes_family(f"Rechte – Rückweg {role}")
    anna = login("anna", ["operator"], "anna")
    boss = login("mara", [role])
    iid = client.post(f"/schemas/{v2}/instances", headers=anna).json()["id"]
    assert client.post(
        f"/instances/{iid}/complete", json={"node_id": erfassen}, headers=anna
    ).status_code == 200

    missing = client.post(
        f"/instances/{iid}/migrate", json={"target_schema_id": v1}, headers=boss
    )
    blank = client.post(
        f"/instances/{iid}/migrate", json={"target_schema_id": v1, "reason": "  "}, headers=boss
    )
    check = client.post(
        f"/instances/{iid}/migration-check", json={"target_schema_id": v1}, headers=boss
    ).json()

    for refused in (missing, blank):
        assert_reason_required(refused, "migration", MIGRATION_REASON_REQUIRED)
    assert _stored(iid).schema_id == v2 and _migrated(iid) == []
    # The dry run needs no reason, but says that the migration will.
    assert check["migratable"] is True
    assert check["direction"] == "back" and check["reason_required"] is True

    moved = client.post(
        f"/instances/{iid}/migrate",
        json={"target_schema_id": v1, "reason": "  v2 versehentlich freigegeben  "},
        headers=boss,
    )

    assert moved.status_code == 200, moved.text
    assert (_stored(iid).schema_id, _stored(iid).schema_version) == (v1, 1)
    [event] = _migrated(iid)
    assert event.agent_id is None
    assert event.detail["actor"] == "mara"
    assert event.detail["reason"] == "v2 versehentlich freigegeben"
    assert event.detail["direction"] == "back"
    assert event.detail["source_schema_id"] == v2
    assert event.detail["target_schema_id"] == v1


@pytest.mark.parametrize(
    "invisible", [text for _, text in INVISIBLE_REASONS], ids=[i for i, _ in INVISIBLE_REASONS]
)
def test_an_invisible_reason_is_no_reason_for_a_migration(login: Any, invisible: str) -> None:
    v1, v2, _erfassen, _freigeben = _four_eyes_family("Rechte – unsichtbarer Anlass")
    mara = login("mara", ["modeler"])
    iid = client.post(f"/schemas/{v2}/instances", headers=mara).json()["id"]

    refused = client.post(
        f"/instances/{iid}/migrate",
        json={"target_schema_id": v1, "reason": invisible},
        headers=mara,
    )

    assert_reason_required(refused, "migration", MIGRATION_REASON_REQUIRED)
    assert _stored(iid).schema_id == v2


def test_supervisor_migrates_forward_without_a_reason_as_before(login: Any) -> None:
    v1, v2, _erfassen, _freigeben = _four_eyes_family("Rechte – Vorwärts Modellierer")
    mara = login("mara", ["modeler"])
    single = client.post(f"/schemas/{v1}/instances", headers=mara).json()["id"]
    bulk = client.post(f"/schemas/{v1}/instances", headers=mara).json()["id"]
    noted = client.post(f"/schemas/{v1}/instances", headers=mara).json()["id"]

    assert client.post(
        f"/instances/{single}/migrate", json={"target_schema_id": v2}, headers=mara
    ).status_code == 200
    report = client.post(
        f"/schemas/{v2}/migrate-instances",
        json={"instance_ids": [bulk], "execute": True},
        headers=mara,
    ).json()
    # A reason given voluntarily is kept as well.
    assert client.post(
        f"/instances/{noted}/migrate",
        json={"target_schema_id": v2, "reason": "Umstellung zum Quartal"},
        headers=mara,
    ).status_code == 200

    assert report["results"] == [{"instance_id": bulk, "migrated": True, "findings": []}]
    for iid in (single, bulk):
        [event] = _migrated(iid)
        assert event.detail["direction"] == "forward"
        assert event.detail["actor"] == "mara"
        assert "reason" not in event.detail
    assert _migrated(noted)[0].detail["reason"] == "Umstellung zum Quartal"


def test_a_target_of_another_process_is_a_supervision_act(login: Any) -> None:
    """Not older, not newer: a schema outside the lineage needs the same right
    and reason -- whatever M1-M5 say about it afterwards."""

    v1, v2, _erfassen, _freigeben = _four_eyes_family("Rechte – fremde Familie")
    foreign, _, _, _ = _four_eyes_family("Rechte – fremde Familie (anderer Prozess)")
    anna = login("anna", ["operator"], "anna")
    mara = login("mara", ["modeler"])
    iid = client.post(f"/schemas/{v2}/instances", headers=anna).json()["id"]

    by_operator = client.post(
        f"/instances/{iid}/migrate", json={"target_schema_id": foreign}, headers=anna
    )
    without_reason = client.post(
        f"/instances/{iid}/migrate", json={"target_schema_id": foreign}, headers=mara
    )
    check = client.post(
        f"/instances/{iid}/migration-check", json={"target_schema_id": foreign}, headers=mara
    ).json()

    _assert_not_offered(by_operator)
    assert_reason_required(without_reason, "migration", MIGRATION_REASON_REQUIRED)
    assert check["direction"] == "other" and check["reason_required"] is True
    assert _stored(iid).schema_id == v2


def test_the_open_mode_needs_a_reason_for_the_way_back_too() -> None:
    """Like an ad-hoc change: the occasion is asked for even without logins."""

    v1, v2, _erfassen, _freigeben = _four_eyes_family("Rechte – offener Modus")
    iid = client.post(f"/schemas/{v2}/instances").json()["id"]

    missing = client.post(f"/instances/{iid}/migrate", json={"target_schema_id": v1})
    moved = client.post(
        f"/instances/{iid}/migrate", json={"target_schema_id": v1, "reason": "Rückbau"}
    )

    assert_reason_required(missing, "migration", MIGRATION_REASON_REQUIRED)
    assert moved.status_code == 200, moved.text
    [event] = _migrated(iid)
    assert event.detail["direction"] == "back" and event.detail["reason"] == "Rückbau"


def test_migrating_onto_the_own_revision_stays_the_core_refusal(login: Any) -> None:
    """"Already on this version" is answered by M0 for everybody -- the gate
    does not replace that reason with a rights refusal or a reason duty."""

    _v1, v2, _erfassen, _freigeben = _four_eyes_family("Rechte – schon am Ziel")
    anna = login("anna", ["operator"], "anna")
    mara = login("mara", ["modeler"])
    iid = client.post(f"/schemas/{v2}/instances", headers=anna).json()["id"]

    for headers in (anna, mara):
        resp = client.post(
            f"/instances/{iid}/migrate", json={"target_schema_id": v2}, headers=headers
        )
        assert resp.status_code == 422, resp.text
        assert [f["code"] for f in resp.json()["detail"]["findings"]] == [
            "M0.already-on-target"
        ]


# --- start values are data writes -------------------------------------------
#
# A migration may bring start values for mandatory data the target can no
# longer produce. Those are values of a step the case has already passed --
# usually somebody else's -- so they go through the same door as a direct data
# write: the input checks of the mask, the right to set the element, a reason
# for a correction outside one's own work, and one audit event per value.


def _limit_family(name: str) -> tuple[str, str, str, str]:
    """A process whose second revision adds mandatory data to the first step.

    v1 (released): "Bonität prüfen" (role leitung) -> "Auszahlen" (role sb).
    v2 (released revision): "Bonität prüfen" writes ``bonitaet_ok`` and
    ``limit`` (at most 10000 by its mask), "Auszahlen" reads both. A case that
    has passed the first step on v1 lacks both values on v2 (M4). Agents
    ``anna`` (sb) and ``chef`` (leitung).

    :returns: ``(v1, v2, pruefen, auszahlen)``.
    """

    v1 = _post("/schemas", {"name": name})["id"]
    for role in ("sb", "leitung"):
        _post(f"/schemas/{v1}/roles", {"name": role, "role_id": role})
    for agent, role in (("anna", "sb"), ("chef", "leitung")):
        _post(f"/schemas/{v1}/agents", {"name": agent, "agent_id": agent, "role_ids": [role]})
    pruefen = _step(v1, "Bonität prüfen", "start")
    auszahlen = _step(v1, "Auszahlen", pruefen)
    _post(f"/schemas/{v1}/staff-rule", {"node_id": pruefen, "rule": ROLE_LEITUNG})
    _post(f"/schemas/{v1}/staff-rule", {"node_id": auszahlen, "rule": ROLE_SB})
    _post(f"/schemas/{v1}/release")
    v2 = _post(f"/schemas/{v1}/revision")["id"]
    for element, name_, dtype in (
        ("bonitaet_ok", "Bonität in Ordnung", "BOOLEAN"),
        ("limit", "Limit", "FLOAT"),
    ):
        _post(
            f"/schemas/{v2}/data-elements",
            {"name": name_, "data_type": dtype, "element_id": element},
        )
    _post(
        f"/schemas/{v2}/nodes/{pruefen}/form",
        {"fields": [
            {"element_id": "bonitaet_ok", "widget": "CHECKBOX"},
            {"element_id": "limit", "widget": "NUMBER", "max_value": 10000},
        ]},
    )
    for element in ("bonitaet_ok", "limit"):
        _post(
            f"/schemas/{v2}/data-access",
            {"node_id": auszahlen, "element_id": element, "mode": "READ"},
        )
    _post(f"/schemas/{v2}/release")
    return v1, v2, pruefen, auszahlen


def _case_past_the_check(v1: str, pruefen: str) -> str:
    """A case on v1 whose first step the head has completed (open mode)."""

    iid = _post(f"/schemas/{v1}/instances")["id"]
    _post(f"/instances/{iid}/complete", {"node_id": pruefen, "agent_id": "chef"})
    return str(iid)


def _migrate(path: str, iid: str, target: str, headers: dict[str, str] | None, **body: Any) -> Any:
    """Migrate one case through the single or the bulk endpoint."""

    if path == "single":
        return client.post(
            f"/instances/{iid}/migrate", json={"target_schema_id": target, **body},
            headers=headers,
        )
    return client.post(
        f"/schemas/{target}/migrate-instances",
        json={"instance_ids": [iid], "execute": True, **body},
        headers=headers,
    )


def _finding_codes(path: str, resp: Any) -> list[str]:
    """The finding codes of a migration that did not move the case."""

    if path == "single":
        assert resp.status_code == 422, resp.text
        return [f["code"] for f in resp.json()["detail"]["findings"]]
    assert resp.status_code == 200, resp.text
    [result] = resp.json()["results"]
    assert result["migrated"] is False
    return [f["code"] for f in result["findings"]]


def _data_set(iid: str) -> list[AuditEvent]:
    return [
        e for e in api_module._audit.for_instance(iid)
        if e.event_type is EventType.INSTANCE_DATA_SET
    ]


def _assert_untouched(iid: str, v1: str) -> None:
    stored = _stored(iid)
    assert stored.schema_id == v1
    assert "limit" not in stored.data_values and "bonitaet_ok" not in stored.data_values
    assert _migrated(iid) == [] and _data_set(iid) == []


START_VALUES = {"bonitaet_ok": True, "limit": 2500}


@pytest.mark.parametrize("path", ["single", "bulk"])
def test_migration_start_values_follow_the_data_write_rules(login: Any, path: str) -> None:
    """The values of a finished step are set by whoever may correct its data."""

    v1, v2, pruefen, _auszahlen = _limit_family(f"Startwerte – Bearbeiterin ({path})")
    iid = _case_past_the_check(v1, pruefen)
    anna = login("anna", ["operator"], "anna")

    refused = _migrate(path, iid, v2, anna, data_mapping=START_VALUES)

    if path == "single":
        assert refused.status_code == 403, refused.text
        detail = refused.json()["detail"]
        assert detail["code"] == "M4.start-value-refused", detail
        assert detail["params"]["elements"] == "Bonität in Ordnung, Limit"
    else:
        assert _finding_codes(path, refused) == ["M4.start-value-refused"]
    _assert_untouched(iid, v1)
    # Without start values the answer is the one it always was: the gap is
    # named, and the case stays on its revision.
    assert set(_finding_codes(path, _migrate(path, iid, v2, anna))) == {"M4.missing-data"}
    _assert_untouched(iid, v1)


@pytest.mark.parametrize("path", ["single", "bulk"])
@pytest.mark.parametrize("role", ["modeler", "admin"])
def test_start_values_of_a_supervisor_need_a_reason_and_are_recorded(
    login: Any, path: str, role: str
) -> None:
    v1, v2, pruefen, _auszahlen = _limit_family(f"Startwerte – Aufsicht ({path}, {role})")
    iid = _case_past_the_check(v1, pruefen)
    mara = login("mara", [role])

    missing = _migrate(path, iid, v2, mara, data_mapping=START_VALUES)
    blank = _migrate(path, iid, v2, mara, data_mapping=START_VALUES, reason="\u200b ")

    for resp in (missing, blank):
        assert_reason_required(resp, "migration-data", MIGRATION_DATA_REASON_REQUIRED)
    _assert_untouched(iid, v1)

    moved = _migrate(
        path, iid, v2, mara, data_mapping=START_VALUES, reason="Limit laut Kreditakte 4711"
    )

    assert moved.status_code == 200, moved.text
    stored = _stored(iid)
    assert stored.schema_id == v2
    assert stored.data_values["bonitaet_ok"] is True and stored.data_values["limit"] == 2500
    [migrated] = _migrated(iid)
    assert migrated.detail["reason"] == "Limit laut Kreditakte 4711"
    events = {e.detail["element"]: e for e in _data_set(iid)}
    assert set(events) == {"bonitaet_ok", "limit"}
    assert events["limit"].label == "Limit"
    assert events["limit"].detail["old"] == "null" and events["limit"].detail["new"] == "2500"
    assert events["bonitaet_ok"].detail["new"] == "true"
    for event in events.values():
        assert event.agent_id is None
        assert event.detail["actor"] == "mara"
        assert event.detail["reason"] == "Limit laut Kreditakte 4711"
        assert event.detail["via"] == "migration"
        assert event.schema_id == v2
        assert event.seq > migrated.seq  # written with, and after, the migration


@pytest.mark.parametrize("path", ["single", "bulk"])
def test_a_start_value_outside_the_mask_is_refused(login: Any, path: str) -> None:
    """Supervision overrides who may act, never what a value must look like."""

    v1, v2, pruefen, _auszahlen = _limit_family(f"Startwerte – Maske ({path})")
    iid = _case_past_the_check(v1, pruefen)
    mara = login("mara", ["modeler"])
    too_much = {"bonitaet_ok": True, "limit": 250000}

    refused = _migrate(path, iid, v2, mara, data_mapping=too_much, reason="Sonderfall")
    if path == "single":
        dry = client.post(
            f"/instances/{iid}/migration-check",
            json={"target_schema_id": v2, "data_mapping": too_much}, headers=mara,
        )
    else:
        dry = client.post(
            f"/schemas/{v2}/migrate-instances",
            json={"instance_ids": [iid], "data_mapping": too_much}, headers=mara,
        )

    for resp in (refused, dry):
        assert resp.status_code == 422, resp.text
        assert [f["code"] for f in resp.json()["detail"]["findings"]] == ["U4.above-max"]
    _assert_untouched(iid, v1)
    # The bound itself is a valid value.
    at_bound = _migrate(
        path, iid, v2, mara, data_mapping={"bonitaet_ok": True, "limit": 10000},
        reason="Sonderfall",
    )
    assert at_bound.status_code == 200, at_bound.text
    assert _stored(iid).data_values["limit"] == 10000


def test_the_dry_runs_say_what_the_migration_will_ask_for(login: Any) -> None:
    v1, v2, pruefen, _auszahlen = _limit_family("Startwerte – Probelauf")
    iid = _case_past_the_check(v1, pruefen)
    anna = login("anna", ["operator"], "anna")
    mara = login("mara", ["modeler"])
    body = {"target_schema_id": v2, "data_mapping": START_VALUES}

    by_operator = client.post(f"/instances/{iid}/migration-check", json=body, headers=anna)
    by_modeller = client.post(f"/instances/{iid}/migration-check", json=body, headers=mara)
    bulk_operator = client.post(
        f"/schemas/{v2}/migrate-instances",
        json={"instance_ids": [iid], "data_mapping": START_VALUES}, headers=anna,
    )
    bulk_modeller = client.post(
        f"/schemas/{v2}/migrate-instances",
        json={"instance_ids": [iid], "data_mapping": START_VALUES}, headers=mara,
    )

    assert by_operator.status_code == 200, by_operator.text
    assert by_operator.json()["migratable"] is False
    assert [f["code"] for f in by_operator.json()["findings"]] == ["M4.start-value-refused"]
    # The dry run of a supervisor asks for no reason, but announces it.
    assert by_modeller.json()["migratable"] is True
    assert by_modeller.json()["reason_required"] is True
    assert [f["code"] for f in bulk_operator.json()["results"][0]["findings"]] == [
        "M4.start-value-refused"
    ]
    assert bulk_modeller.json()["results"] == [
        {"instance_id": iid, "migrated": False, "findings": []}
    ]
    _assert_untouched(iid, v1)


def test_the_report_tells_the_assistant_who_may_supply_start_values(login: Any) -> None:
    v1, v2, pruefen, _auszahlen = _limit_family("Startwerte – Bericht")
    needy = _case_past_the_check(v1, pruefen)
    fresh = _post(f"/schemas/{v1}/instances")["id"]  # nothing behind it: nothing missing
    in_open_mode = {
        c["instance_id"]: c
        for c in client.get(f"/schemas/{v2}/migration-report").json()["candidates"]
    }
    anna = login("anna", ["operator"], "anna")
    mara = login("mara", ["modeler"])

    def standing(headers: dict[str, str]) -> dict[str, Any]:
        report = client.get(f"/schemas/{v2}/migration-report", headers=headers).json()
        return {c["instance_id"]: c["start_values"] for c in report["candidates"]}

    assert in_open_mode[needy]["start_values"] == "free"
    assert in_open_mode[needy]["missing_data"] == ["bonitaet_ok", "limit"]
    assert in_open_mode[fresh]["start_values"] is None
    assert standing(mara) == {needy: "reason", fresh: None}
    # anna is involved in the case that waits at her step; she may not supply
    # the head's values.
    assert standing(anna)[needy] == "refused"


def test_start_values_without_logins_stay_free_and_are_recorded() -> None:
    """The open mode has nobody to name -- but the values are in the history."""

    v1, v2, pruefen, _auszahlen = _limit_family("Startwerte – offener Modus")
    iid = _case_past_the_check(v1, pruefen)

    moved = _migrate("single", iid, v2, None, data_mapping=START_VALUES)

    assert moved.status_code == 200, moved.text
    events = _data_set(iid)
    assert {e.detail["element"] for e in events} == {"bonitaet_ok", "limit"}
    for event in events:
        assert event.detail["via"] == "migration"
        assert "actor" not in event.detail and "reason" not in event.detail


def test_a_connected_system_supplies_start_values_and_is_named() -> None:
    """A machine identity keeps the documented integration path for data."""

    v1, v2, pruefen, _auszahlen = _limit_family("Startwerte – angebundenes System")
    iid = _case_past_the_check(v1, pruefen)
    original = api_module._auth_backend
    api_module._auth_backend = TokenAuthBackend(
        {"worker": {"subject": "erp", "roles": ["operator"]}}
    )
    try:
        moved = _migrate(
            "single", iid, v2, {"Authorization": "Bearer worker"}, data_mapping=START_VALUES
        )
    finally:
        api_module._auth_backend = original

    assert moved.status_code == 200, moved.text
    assert {e.detail["actor"] for e in _data_set(iid)} == {"erp"}


def test_a_value_the_case_already_has_is_neither_changed_nor_recorded(login: Any) -> None:
    """Start values fill gaps only; what is not applied leaves no event."""

    v1, v2, pruefen, _auszahlen = _limit_family("Startwerte – nur Lücken")
    iid = _case_past_the_check(v1, pruefen)
    v3 = _next_revision(v2)
    mara = login("mara", ["modeler"])
    first = _migrate("single", iid, v2, mara, data_mapping=START_VALUES, reason="Akte 1")
    assert first.status_code == 200, first.text

    again = _migrate(
        "single", iid, v3, mara, data_mapping={"bonitaet_ok": False, "limit": 1}
    )

    # Nothing is missing on v3, so the values are not applied -- and a
    # migration that sets no value is no data correction and needs no reason.
    assert again.status_code == 200, again.text
    assert _stored(iid).data_values["limit"] == 2500
    assert len(_data_set(iid)) == 2


def _own_step_family(name: str) -> tuple[str, str, str, str]:
    """A process whose second revision has both steps write ``vermerk``.

    "Prüfen" (role leitung, ``chef``) -> "Auszahlen" (role sb, ``anna``; her
    deputy is ``vera``, who holds no role of the process). On v2 "Prüfen"
    writes the new element ``vermerk`` and "Auszahlen" reads and writes it.

    :returns: ``(v1, v2, pruefen, auszahlen)``.
    """

    v1 = _post("/schemas", {"name": name})["id"]
    for role in ("sb", "leitung"):
        _post(f"/schemas/{v1}/roles", {"name": role, "role_id": role})
    for agent, roles in (("anna", ["sb"]), ("chef", ["leitung"]), ("vera", [])):
        _post(f"/schemas/{v1}/agents", {"name": agent, "agent_id": agent, "role_ids": roles})
    _post(f"/schemas/{v1}/agents/anna/deputy", {"deputy_id": "vera"})
    pruefen = _step(v1, "Prüfen", "start")
    auszahlen = _step(v1, "Auszahlen", pruefen)
    _post(f"/schemas/{v1}/staff-rule", {"node_id": pruefen, "rule": ROLE_LEITUNG})
    _post(f"/schemas/{v1}/staff-rule", {"node_id": auszahlen, "rule": ROLE_SB})
    _post(f"/schemas/{v1}/release")
    v2 = _post(f"/schemas/{v1}/revision")["id"]
    _post(
        f"/schemas/{v2}/data-elements",
        {"name": "Vermerk", "data_type": "STRING", "element_id": "vermerk"},
    )
    _post(
        f"/schemas/{v2}/data-access",
        {"node_id": pruefen, "element_id": "vermerk", "mode": "WRITE"},
    )
    _post(
        f"/schemas/{v2}/data-access",
        {"node_id": auszahlen, "element_id": "vermerk", "mode": "READ_WRITE"},
    )
    _post(f"/schemas/{v2}/release")
    return v1, v2, pruefen, auszahlen


def test_an_operator_supplies_a_start_value_its_own_open_step_writes(login: Any) -> None:
    """The same door as a direct data write: one's own work at hand is free."""

    v1, v2, pruefen, auszahlen = _own_step_family("Startwerte – eigener Schritt")
    iid = _case_past_the_check(v1, pruefen)
    anna = login("anna", ["operator"], "anna")
    for act in ("claim", "start"):
        assert client.post(
            f"/instances/{iid}/{act}", json={"node_id": auszahlen}, headers=anna
        ).status_code == 200

    moved = _migrate("single", iid, v2, anna, data_mapping={"vermerk": "geprüft"})

    assert moved.status_code == 200, moved.text
    [event] = _data_set(iid)
    assert event.agent_id == "anna"
    assert event.detail["element"] == "vermerk" and event.detail["via"] == "migration"
    assert "reason" not in event.detail and "actor" not in event.detail
    assert "deputy_for" not in event.detail


@pytest.mark.parametrize("path", ["single", "bulk"])
def test_a_start_value_set_as_a_deputy_names_the_represented_agent(
    login: Any, path: str
) -> None:
    """Free for the deputy like a direct data write, and marked like one."""

    v1, v2, pruefen, _auszahlen = _own_step_family(f"Startwerte – Vertretung {path}")
    iid = _case_past_the_check(v1, pruefen)
    now = datetime.now(UTC)
    absence = _post(
        "/agents/anna/absences",
        {"start_at": (now - timedelta(hours=1)).isoformat(),
         "end_at": (now + timedelta(hours=1)).isoformat()},
    )["id"]
    try:
        vera = login("vera", ["operator"], "vera")
        moved = _migrate(path, iid, v2, vera, data_mapping={"vermerk": "geprüft"})
    finally:
        api_module._absence_store.delete_entry(absence)

    assert moved.status_code == 200, moved.text
    [event] = _data_set(iid)
    assert (event.agent_id, event.detail["deputy_for"]) == ("vera", "anna")
    assert event.detail["via"] == "migration" and "reason" not in event.detail
