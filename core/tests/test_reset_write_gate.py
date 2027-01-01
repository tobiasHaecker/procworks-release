# SPDX-License-Identifier: BUSL-1.1
"""A reset of all data runs while no other request writes.

``POST /admin/reset`` deletes every model, case and event and may seed new
ones. On a database, a case started at the same moment read its model before
the reset deleted it and saved itself afterwards: the case stayed behind
without its model. Now every mutating request passes a write gate of the
database first thing in its unit -- shared; the reset passes it exclusively.
The reset waits for the requests under way (its deletions then remove what
they stored), and requests arriving meanwhile wait until the reset is stored.

The gate is a PostgreSQL advisory lock (released by commit or rollback). On
SQLite it is the write lock of the database file, taken before the unit reads
anything: a unit decides on what it read, so what it read must still hold when
it writes. In memory the units run one after another anyway. Pinned here:
which side of the gate each path takes, the statements themselves, and with two
units at the same time that the second one sees what the first one stored.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from database_url import fresh_database_url, postgres_requested
from fastapi.testclient import TestClient
from sql_backed_api import use_sql_backend
from sqlalchemy import text
from sqlalchemy.dialects import postgresql, sqlite
from staffing import staff_via_api

import procworks.api as api_module
import procworks.api_admin as admin_module
from procworks import (
    EventType,
    MailBinding,
    MailOutboxState,
    StaffRule,
    StaffRuleKind,
    add_agent,
    add_role,
    assign_staff_rule,
    create_empty_schema,
    db,
    release,
    serial_insert,
    set_mail_binding,
    unit_of_work,
)
from procworks.api import app

client = TestClient(app)


@pytest.fixture
def gate_calls(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[list[tuple[str, bool]]]:
    """The API on SQLite; every pass of the gate recorded as (first write after it, exclusive)."""

    use_sql_backend(monkeypatch, tmp_path)
    calls: list[tuple[str, bool]] = []
    original = db.SqlAlchemyInstanceStore.hold_write_gate

    def hold(self: db.SqlAlchemyInstanceStore, *, exclusive: bool) -> None:
        assert unit_of_work.current() is not None, "the gate is passed inside the unit"
        calls.append(("gate", exclusive))
        original(self, exclusive=exclusive)

    monkeypatch.setattr(db.SqlAlchemyInstanceStore, "hold_write_gate", hold)
    yield calls


def _released(name: str) -> str:
    sid = client.post("/schemas", json={"name": name}).json()["id"]
    client.post(f"/schemas/{sid}/serial-insert", json={"label": "A", "after_node_id": "start"})
    staff_via_api(client, sid)
    assert client.post(f"/schemas/{sid}/release").status_code == 200
    return str(sid)


def test_a_start_passes_the_gate_shared_before_it_reads_the_model(
    gate_calls: list[tuple[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _released("Start hinter der Schranke")
    gate_calls.clear()
    original_get = api_module._store.get

    def get(schema_id: str) -> Any:
        gate_calls.append(("model read", False))
        return original_get(schema_id)

    monkeypatch.setattr(api_module._store, "get", get)

    assert client.post(f"/schemas/{sid}/instances").status_code == 201

    assert gate_calls[0] == ("gate", False)  # first, before the model is read
    assert ("gate", True) not in gate_calls


def test_every_mutating_request_passes_the_gate_once(gate_calls: list[tuple[str, bool]]) -> None:
    gate_calls.clear()
    assert client.post("/schemas", json={"name": "Nur ein Entwurf"}).status_code in (200, 201)
    assert gate_calls == [("gate", False)]


def test_the_reset_passes_the_gate_exclusively(gate_calls: list[tuple[str, bool]]) -> None:
    _released("Vor dem Zuruecksetzen")
    gate_calls.clear()

    resp = client.post("/admin/reset", json={"load_demo": False})

    assert resp.status_code == 200, resp.text
    assert gate_calls == [("gate", True)]  # exclusive, and not shared before it
    assert resp.json()["schemas"] == 0 and resp.json()["instances"] == 0


def test_a_start_after_the_reset_finds_its_model_gone(gate_calls: list[tuple[str, bool]]) -> None:
    """The order the gate enforces: a start after the reset gets 404, no case."""

    sid = _released("Vom Zuruecksetzen geloescht")
    assert client.post("/admin/reset", json={"load_demo": False}).status_code == 200

    resp = client.post(f"/schemas/{sid}/instances")

    assert resp.status_code == 404, resp.text
    assert api_module._instances.list_ids() == []


def test_the_escalation_of_a_case_passes_the_gate_shared(
    gate_calls: list[tuple[str, bool]],
) -> None:
    gate_calls.clear()
    unit_of_work.run(
        lambda: api_module._escalate_instance("instance_none", datetime.now(UTC), frozenset())
    )
    assert gate_calls == [("gate", False)]


def test_resets_at_the_same_time_are_all_counted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Each one records the resets before it -- none reads the log of another
    that is still under way."""

    use_sql_backend(monkeypatch, tmp_path)
    both_have_read = threading.Barrier(2)
    original = admin_module._removed_by_reset

    def read_then_wait(principal: Any) -> dict[str, str]:
        removed = original(principal)
        try:  # the other one reads as well, if anything lets it
            both_have_read.wait(timeout=1)
        except threading.BrokenBarrierError:
            pass
        return removed

    monkeypatch.setattr(admin_module, "_removed_by_reset", read_then_wait)
    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(lambda _: client.post("/admin/reset", json={}), range(2)))

    assert [a.status_code for a in answers] == [200, 200], [a.text for a in answers]
    [record] = [e for e in api_module._audit.list_all() if e.event_type is EventType.SYSTEM_RESET]
    assert record.detail["resets"] == "2"


def test_a_start_beside_a_reset_leaves_no_case_without_its_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The start has read its model when the reset arrives: the reset waits."""

    use_sql_backend(monkeypatch, tmp_path)
    sid = _released("Start neben dem Zuruecksetzen")
    model_read, reset_done = threading.Event(), threading.Event()
    original = api_module._store.get

    def get(schema_id: str) -> Any:
        found = original(schema_id)
        if not model_read.is_set():
            model_read.set()
            reset_done.wait(timeout=1)  # runs out: the reset has to wait
        return found

    monkeypatch.setattr(api_module._store, "get", get)
    with ThreadPoolExecutor(1) as pool:
        start = pool.submit(client.post, f"/schemas/{sid}/instances")
        assert model_read.wait(timeout=5)
        reset = client.post("/admin/reset", json={})
        reset_done.set()

    assert (start.result().status_code, reset.status_code) == (201, 200)
    assert api_module._instances.list_ids() == []


@pytest.mark.skipif(postgres_requested(), reason="PostgreSQL lets shared passes run side by side")
def test_on_sqlite_a_unit_reads_what_the_one_before_it_stored(tmp_path: Path) -> None:
    store = db.SqlAlchemyInstanceStore(fresh_database_url(tmp_path), create_tables=True)
    with store._engine.begin() as connection:
        connection.execute(text("CREATE TABLE counter (n INTEGER)"))
        connection.execute(text("INSERT INTO counter VALUES (0)"))
    both_have_read = threading.Barrier(2)

    def count() -> None:
        store.hold_write_gate(exclusive=False)
        with store._session() as session:
            seen = session.execute(text("SELECT n FROM counter")).scalar_one()
            try:
                both_have_read.wait(timeout=1)
            except threading.BrokenBarrierError:
                pass
            session.execute(text("UPDATE counter SET n = :n"), {"n": seen + 1})

    with ThreadPoolExecutor(2) as pool:
        for done in [pool.submit(unit_of_work.run, count) for _ in range(2)]:
            done.result()

    with store._engine.begin() as connection:
        assert connection.execute(text("SELECT n FROM counter")).scalar_one() == 2


def test_postgresql_statements_are_transaction_scoped_advisory_locks() -> None:
    shared = db._write_gate_statement("postgresql", exclusive=False)
    exclusive = db._write_gate_statement("postgresql", exclusive=True)
    assert shared is not None and exclusive is not None
    dialect = postgresql.dialect()
    shared_sql = str(shared.compile(dialect=dialect))  # type: ignore[attr-defined]  # a Select
    exclusive_sql = str(exclusive.compile(dialect=dialect))  # type: ignore[attr-defined]  # a Select
    assert "pg_advisory_xact_lock_shared" in shared_sql
    assert "pg_advisory_xact_lock(" in exclusive_sql


@pytest.mark.parametrize("exclusive", [True, False])
def test_the_sqlite_statement_writes_nothing(exclusive: bool) -> None:
    """It only takes the write lock; every pass needs it, not just the reset."""

    statement = db._write_gate_statement("sqlite", exclusive=exclusive)
    assert statement is not None
    sql = str(statement.compile(dialect=sqlite.dialect()))  # type: ignore[attr-defined]  # an Update
    assert sql.startswith("UPDATE process_instance") and sql.endswith("WHERE 1 = 0")
    assert db._write_gate_statement("mysql", exclusive=exclusive) is None


def test_outside_a_unit_the_gate_is_not_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lock would end with the method's own session at once -- pointless."""

    store = db.SqlAlchemyInstanceStore(fresh_database_url(tmp_path, "x"), create_tables=True)
    asked: list[bool] = []

    def statement(dialect: str, *, exclusive: bool) -> None:
        asked.append(exclusive)
        return None

    monkeypatch.setattr(db, "_write_gate_statement", statement)
    store.hold_write_gate(exclusive=True)
    assert asked == []  # not even looked up
    unit_of_work.run(lambda: store.hold_write_gate(exclusive=True))
    assert asked == [True]


def _mail_case() -> tuple[str, str]:
    """A started case whose first step queued a notification that is due now.

    The send at the start fails (transient), so the entry waits in the
    outbox; its retry is then made due at once. Returns ``(case id, entry id)``.
    """

    schema = create_empty_schema("Benachrichtigung neben dem Zuruecksetzen")
    schema = serial_insert(schema, "Pruefen", after_node_id="start")
    step = next(n.id for n in schema.nodes.values() if n.label == "Pruefen")
    schema = add_role(schema, "SB", role_id="sb")
    schema = add_agent(schema, "Erika", role_ids=["sb"], agent_id="a1", email="erika@firma.de")
    schema = assign_staff_rule(schema, step, StaffRule(kind=StaffRuleKind.ROLE, ref="sb"))
    schema = set_mail_binding(schema, step, MailBinding(subject="Neue Aufgabe"))
    api_module._store.put(release(schema))
    started = client.post(f"/schemas/{schema.id}/instances")
    assert started.status_code == 201, started.text
    [entry] = api_module._mail_outbox_store.list_entries()
    assert entry.state is MailOutboxState.FAILED  # the first send failed
    entry.next_attempt_at = 0.0
    api_module._mail_outbox_store.put_entry(entry)
    return str(started.json()["id"]), entry.id


class _FailingSender:
    """The first send at the start fails, so the entry waits for its retry."""

    def send(self, message: Any) -> None:
        raise RuntimeError("smtp down")


class _ResetWhileSending:
    """Sends -- and while the mail is on its way, an admin resets all data."""

    def __init__(self) -> None:
        self.sent = 0

    def send(self, message: Any) -> None:
        self.sent += 1
        assert client.post("/admin/reset", json={"load_demo": False}).status_code == 200


def test_a_mail_sent_beside_a_reset_records_no_event_for_the_wiped_case(
    gate_calls: list[tuple[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The outcome of a send is audited behind the gate, for a case that still exists.

    The dispatch reads its entry before the send and records ``mail.sent``
    after it, outside any unit. A reset between the two wiped the case and
    the log -- and the event was then appended to the new log, for a case
    that no longer existed.
    """

    monkeypatch.setattr(api_module, "_mail_sender", _FailingSender())
    iid, _entry = _mail_case()
    sender = _ResetWhileSending()
    monkeypatch.setattr(api_module, "_mail_sender", sender)
    gate_calls.clear()

    api_module._dispatch_mail_outbox()

    assert sender.sent == 1
    assert api_module._instances.get(iid) is None  # wiped by the reset
    # The new log holds the reset's own record and no event of the wiped case.
    assert [e.event_type for e in api_module._audit.list_all()] == [EventType.SYSTEM_RESET]
    assert api_module._audit.for_instance(iid) == []
    assert ("gate", True) in gate_calls  # the reset ran ...
    assert gate_calls[-1] == ("gate", False)  # ... and the outcome passed the gate after it


def test_a_mail_outcome_of_an_existing_case_is_still_audited(
    gate_calls: list[tuple[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api_module, "_mail_sender", _FailingSender())
    iid, _entry = _mail_case()
    sent: list[Any] = []

    class _Sender:
        def send(self, message: Any) -> None:
            sent.append(message)

    monkeypatch.setattr(api_module, "_mail_sender", _Sender())
    gate_calls.clear()

    api_module._dispatch_mail_outbox()

    assert len(sent) == 1
    events = [e for e in api_module._audit.for_instance(iid) if e.event_type is EventType.MAIL_SENT]
    assert len(events) == 1
    assert gate_calls == [("gate", False)]  # the audit unit passed the gate shared
