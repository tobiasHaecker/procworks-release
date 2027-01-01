# SPDX-License-Identifier: BUSL-1.1
"""A read with a limit asks for no more than the limit.

The sample read of a connector takes the first few records of a table: the
limit is part of what the external system is asked, whatever the size of the
table. A worker gets as many tasks as it asks for, up to a fixed number per
call. A limit outside its range is refused, and the web client says which
values are possible.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.dialects import mssql, mysql, oracle, postgresql
from sqlalchemy.engine import Engine
from web_vm import needs_node, run_app_js

from procworks import api as api_module
from procworks.api import app
from procworks.audit import EventType, InMemoryAuditLog
from procworks.connections import ConnectionConfig, ConnectionRegistry
from procworks.dal import InMemoryConnector, SqlAlchemyConnector, UnsafeIdentifierError
from procworks.odata import ODataConnector

ROWS = 250


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    """A database with one table of :data:`ROWS` customers."""

    engine = create_engine(f"sqlite:///{tmp_path / 'fremd.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE Kunde (id INTEGER PRIMARY KEY, name TEXT)"))
        conn.execute(
            text("INSERT INTO Kunde (id, name) VALUES (:i, :n)"),
            [{"i": i, "n": f"Kunde {i}"} for i in range(1, ROWS + 1)],
        )
    yield engine
    engine.dispose()


def _registry(connector: object) -> ConnectionRegistry:
    registry = ConnectionRegistry()
    registry.register(ConnectionConfig(connector_id="erp", url="sqlite://"))
    registry._cache["erp"] = connector  # type: ignore[assignment]
    return registry


# --- SQL ---------------------------------------------------------------------


@pytest.mark.parametrize("limit", [1, 5, 100])
def test_the_limit_is_part_of_the_statement(engine: Engine, limit: int) -> None:
    sent: list[tuple[str, object]] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _note(_c: object, _cur: object, sql: str, params: object, *_rest: object) -> None:
        sent.append((sql, params))

    rows = _registry(SqlAlchemyConnector(engine)).sample_read("erp", "Kunde", limit=limit)

    assert rows == [{"id": i, "name": f"Kunde {i}"} for i in range(1, limit + 1)]
    assert len(sent) == 1
    sql, params = sent[0]
    assert "LIMIT" in sql and limit in tuple(params)  # type: ignore[arg-type]


def test_a_table_smaller_than_the_limit_is_returned_whole(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM Kunde WHERE id > 3"))
    rows = _registry(SqlAlchemyConnector(engine)).sample_read("erp", "main.Kunde", limit=5)
    assert [row["id"] for row in rows] == [1, 2, 3]


@pytest.mark.parametrize(
    ("dialect", "wording"),
    [
        (postgresql.dialect(), "LIMIT"),
        (mysql.dialect(), "LIMIT"),
        (mssql.dialect(), "TOP"),
        (oracle.dialect(), "FETCH FIRST"),
    ],
    ids=["postgresql", "mysql", "mssql", "oracle"],
)
def test_every_dialect_words_the_limit_itself(dialect: object, wording: str) -> None:
    statement = SqlAlchemyConnector._sample_statement('"Kunde"', 5)
    sql = str(statement.compile(dialect=dialect))  # type: ignore[arg-type]
    assert wording in sql and "*" in sql and '"Kunde"' in sql


def test_an_older_oracle_still_reads_the_table() -> None:
    """Before version 12 the dialect limits with an enclosing statement."""

    dialect = oracle.dialect()  # type: ignore[no-untyped-call]
    dialect.server_version_info = (11, 2)
    dialect._supports_offset_fetch = False
    sql = str(SqlAlchemyConnector._sample_statement('"Kunde"', 5).compile(dialect=dialect))
    assert "ROWNUM" in sql and '"Kunde"' in sql and "DUAL" not in sql


def test_the_name_is_checked_before_anything_is_sent(engine: Engine) -> None:
    with pytest.raises(UnsafeIdentifierError) as refused:
        SqlAlchemyConnector(engine).sample("Kunde; DROP TABLE Kunde", 1)
    assert refused.value.code == "DAL.unsafe-name"


# --- OData and connectors without a sample -----------------------------------


class _Service:
    """An OData service with :data:`ROWS` records; notes the addresses asked."""

    def __init__(self, *, honours_top: bool) -> None:
        self.urls: list[str] = []
        self._honours_top = honours_top

    def request(self, method, url, *, headers, body, timeout):  # type: ignore[no-untyped-def]
        self.urls.append(url)
        count = int(url.rpartition("$top=")[2]) if self._honours_top else ROWS
        return 200, json.dumps({"value": [{"id": i} for i in range(1, count + 1)]})


@pytest.mark.parametrize("honours_top", [True, False])
def test_an_odata_service_is_asked_for_the_limit_only(honours_top: bool) -> None:
    service = _Service(honours_top=honours_top)
    connector = ODataConnector("http://127.0.0.1/odata", transport=service)
    rows = _registry(connector).sample_read("erp", "Kunden", limit=5)
    assert service.urls == ["http://127.0.0.1/odata/Kunden?$top=5"]
    assert [row["id"] for row in rows] == [1, 2, 3, 4, 5]


def test_a_connector_without_a_sample_keeps_working() -> None:
    connector = InMemoryConnector()
    for i in range(10):
        connector.write("Kunde", i, {"id": i})
    registry = _registry(connector)
    assert len(registry.sample_read("erp", "Kunde", limit=3)) == 3
    assert registry.sample_read("erp", "Kunde", limit=0) == []


# --- the boundary ------------------------------------------------------------


@pytest.fixture
def connector_id(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(api_module, "_connections", _registry(SqlAlchemyConnector(engine)))
    return "erp"


@pytest.mark.parametrize("limit", [1, 100])
def test_the_range_of_the_sample_read_is_unchanged(connector_id: str, limit: int) -> None:
    answer = TestClient(app).post(
        f"/v1/connectors/{connector_id}/sample-read", json={"entity": "Kunde", "limit": limit}
    )
    assert answer.status_code == 200
    assert len(answer.json()) == limit


@pytest.mark.parametrize(
    ("limit", "kind"),
    [(101, "less_than_equal"), (0, "greater_than_equal"), (-1, "greater_than_equal")],
)
def test_a_limit_out_of_range_is_refused(connector_id: str, limit: int, kind: str) -> None:
    answer = TestClient(app).post(
        f"/v1/connectors/{connector_id}/sample-read", json={"entity": "Kunde", "limit": limit}
    )
    assert answer.status_code == 422
    assert [(e["type"], e["loc"]) for e in answer.json()["detail"]] == [(kind, ["body", "limit"])]


def test_the_audit_of_one_case_reads_only_that_case(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same answer as filtering the whole history, without reading it."""

    log = InMemoryAuditLog()
    for case, schema in (("i1", "s1"), ("i2", "s1"), ("i1", "s1"), ("i1", "s2")):
        log.append(EventType.INSTANCE_CREATED, instance_id=case, schema_id=schema)
    monkeypatch.setattr(api_module, "_audit", log)
    client = TestClient(app)
    whole = client.get("/audit").json()
    assert len(whole) == 4

    def _refuse() -> list[object]:
        raise AssertionError("the whole history was read for one case")

    monkeypatch.setattr(log, "list_all", _refuse)
    of_case = client.get("/audit", params={"instance_id": "i1"}).json()
    assert of_case == [e for e in whole if e["instance_id"] == "i1"]
    both = client.get("/audit", params={"instance_id": "i1", "schema_id": "s2"}).json()
    assert both == [whole[3]]
    assert client.get("/audit", params={"instance_id": "unknown"}).json() == []


@needs_node
def test_a_limit_out_of_range_is_worded_in_plain_german(tmp_path: Path) -> None:
    client = TestClient(app)
    details = [
        client.post("/v1/connectors/x/sample-read", json={"entity": "K", "limit": n}).json()[
            "detail"
        ]
        for n in (500, 0)
    ]
    shown = run_app_js(
        "return " + json.dumps(details)
        + ".map((detail) => describeError({ status: 422, detail }).title);",
        tmp_path,
    )
    assert shown[0].startswith("Der Wert 500 ist zu groß – möglich ist höchstens 100.")
    assert shown[1].startswith("Der Wert 0 ist zu klein – möglich ist mindestens 1.")
    assert "Input should" not in shown[0] + shown[1]
