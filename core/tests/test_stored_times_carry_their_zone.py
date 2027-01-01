# SPDX-License-Identifier: BUSL-1.1
"""A time stored in the database comes back with its zone, on every backend.

The history, the figures and the comparison with the model subtract stored
times from each other and from stamps that carry a zone. A backend that
returns a bare time would make these reports fail as soon as a step is done.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from database_url import fresh_database_url
from fastapi.testclient import TestClient
from sql_backed_api import use_sql_backend
from sqlalchemy import DateTime
from staffing import TEST_AGENT_ID, staff_via_api

import procworks.api as api_module
from procworks import db
from procworks.api import app
from procworks.audit import CHAIN_PSEUDO_ID, EventType, check_chain
from procworks.auth_password import _SessionInfo

client = TestClient(app)


def _post(path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """POST and return the JSON body (asserting success)."""

    resp = client.post(path, json=body or {})
    assert resp.status_code in (200, 201), resp.text
    return resp.json()  # type: ignore[no-any-return]


def _finished_case() -> tuple[str, str]:
    """A case whose one step was started and completed.

    :returns: ``(schema id, instance id)``.
    """

    sid = _post("/schemas", {"name": "Zeiten"})["id"]
    schema = _post(f"/schemas/{sid}/serial-insert", {"label": "Prüfen", "after_node_id": "start"})
    node = next(n["id"] for n in schema["nodes"].values() if n["label"] == "Prüfen")
    staff_via_api(client, sid)
    _post(f"/schemas/{sid}/release")
    iid = _post(f"/schemas/{sid}/instances")["id"]
    for act in ("start", "complete"):
        _post(f"/instances/{iid}/{act}", {"node_id": node, "agent_id": TEST_AGENT_ID})
    return sid, iid


def test_the_reports_answer_once_a_step_is_done(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    use_sql_backend(monkeypatch, tmp_path)
    sid, iid = _finished_case()

    kpis = client.get("/monitoring/kpis", params={"schema_id": sid})
    conformance = client.get(f"/schemas/{sid}/conformance")
    history = client.get(f"/instances/{iid}/audit")

    assert kpis.status_code == 200, kpis.text
    assert kpis.json()["completed"] == 1
    [activity] = kpis.json()["activity_stats"]
    # Ready -> done and started -> done, both measured across stored times.
    assert activity["avg_total_seconds"] >= activity["avg_duration_seconds"] >= 0
    assert conformance.status_code == 200, conformance.text
    assert conformance.json()["deviations"] == []
    assert history.status_code == 200, history.text
    for event in history.json():
        assert datetime.fromisoformat(event["timestamp"]).utcoffset() is not None
    assert check_chain(api_module._audit).status == "intact"


def test_every_reading_way_of_the_audit_log_returns_the_zone(tmp_path: Path) -> None:
    log = db.SqlAlchemyAuditLog(fresh_database_url(tmp_path), create_tables=True)
    at = datetime(2026, 3, 1, 8, 30, tzinfo=UTC)
    assert log.max_event_time() == 0.0  # an empty log has no newest time

    log.append(EventType.CHAIN_ANCHOR, CHAIN_PSEUDO_ID, CHAIN_PSEUDO_ID, at=at)

    for events in (log.list_all(), log.for_instance(CHAIN_PSEUDO_ID)):
        [event] = events
        assert event.timestamp.utcoffset() is not None
        assert event.timestamp == at
    assert log.max_event_time() == at.timestamp()


def test_a_login_session_keeps_its_end(tmp_path: Path) -> None:
    store = db.SqlAlchemySessionStore(fresh_database_url(tmp_path), create_tables=True)
    end = datetime(2026, 3, 1, 8, 30, tzinfo=UTC) + timedelta(hours=8)

    store.put("digest", _SessionInfo(login="ada", expires_at=end))

    found = store.get("digest")
    assert found is not None
    assert found.expires_at.utcoffset() is not None
    assert found.expires_at == end


def test_every_time_column_uses_the_type_that_keeps_the_zone() -> None:
    """So a new column cannot bring the bare time back unnoticed."""

    bare = [
        f"{table.name}.{column.name}"
        for table in db.Base.metadata.tables.values()
        for column in table.columns
        if isinstance(column.type, DateTime)
    ]
    kept = {
        f"{table.name}.{column.name}"
        for table in db.Base.metadata.tables.values()
        for column in table.columns
        if isinstance(column.type, db.UtcDateTime)
    }

    assert bare == []
    assert {"audit_event.timestamp", "auth_session.expires_at"} <= kept
