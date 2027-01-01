# SPDX-License-Identifier: BUSL-1.1
"""ProcWorks' own tables are never visible or readable through a connector.

A connector may be configured on the very database ProcWorks stores its own
data in (one shared database for both). The tables of ProcWorks itself are no
business tables, and no connector offers or accesses them:

* the catalogue (``/entities``) leaves them out,
* the column reflection, the sample read and every run-time access of a bound
  data element (read, query, scalar select, write, scalar write) refuse them
  with ``DAL.own-table`` -- in every spelling and with any schema
  qualification,
* and the list of names is derived from the store's own table definitions
  (plus the migration bookkeeping table), so a new table is covered without
  anyone maintaining a list.

A connector on **another** database is not affected at all: a customer may
well have a table called ``license`` or ``auth_user`` there.
"""

from __future__ import annotations

import inspect as py_inspect
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from database_url import fresh_database_url
from fastapi.testclient import TestClient
from sql_backed_api import use_sql_backend
from sqlalchemy import create_engine, text
from sqlalchemy import inspect as sa_inspect
from web_vm import needs_node, run_app_js

import procworks.api as api_module
from procworks import (
    AccessMode,
    AggregateKind,
    Cardinality,
    ConnectionConfig,
    ConnectionRegistry,
    ConnectorKind,
    DataType,
    FilterOperator,
    ProcessSchema,
    QueryFilter,
    SqlAlchemyConnector,
    SqlSelectBinding,
    SqlWriteBinding,
    add_data_element,
    bind_external_data,
    connect_data,
    create_empty_schema,
    db,
    register_connector,
    serial_insert,
)
from procworks.api import _connections, app
from procworks.auth_password import User
from procworks.auth_token import TokenAuthBackend
from procworks.dal import UnsafeIdentifierError

_CORE = Path(__file__).resolve().parents[1]

client = TestClient(app)

#: Spellings of one of ProcWorks' own tables: plain, in other letter cases,
#: and qualified with the schema names of the supported databases (or any
#: other). All of them name -- or could name -- the same table.
OWN_TABLE_SPELLINGS = [
    "auth_user",
    "AUTH_USER",
    "Auth_User",
    "main.auth_user",
    "MAIN.AUTH_USER",
    "public.auth_user",
    "Public.Auth_User",
    "irgendein_schema.auth_user",
]


def _seed_business_table(url: str, *, with_own_named_table: bool = False) -> None:
    """Create a small business table (and optionally a customer's own table
    that merely *shares its name* with one of ProcWorks' tables)."""

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE kunde (id VARCHAR(20) PRIMARY KEY, name VARCHAR(80))"))
        conn.execute(text("INSERT INTO kunde (id, name) VALUES ('K1', 'Acme')"))
        if with_own_named_table:
            conn.execute(
                text("CREATE TABLE auth_user (id VARCHAR(20) PRIMARY KEY, name VARCHAR(80))")
            )
            conn.execute(text("INSERT INTO auth_user (id, name) VALUES ('U1', 'Kundenkonto')"))
    engine.dispose()


def _own_store(tmp_path: Path) -> tuple[str, list[object]]:
    """A database ProcWorks itself stores in, with one login in ``auth_user``.

    :returns: the URL and the stores (the caller keeps them alive: a database
        counts as ProcWorks' own for as long as a store of this process uses it).
    """

    url = fresh_database_url(tmp_path, "eigene")
    users = db.SqlAlchemyCredentialStore(url, create_tables=True)
    schemas = db.SqlAlchemySchemaStore(url, create_tables=True)
    users.add_user(User(login="mara", password_hash="hash-nicht-zeigen", subject="mara"))
    return url, [users, schemas]


def _own_table_code(action) -> str:  # type: ignore[no-untyped-def]
    """Run ``action`` and return the code of the refusal it must raise."""

    with pytest.raises(UnsafeIdentifierError) as exc:
        action()
    return exc.value.code


# --- which tables are ProcWorks' own ---------------------------------------


def test_the_own_tables_come_from_the_stores_table_definitions() -> None:
    names = db.own_table_names()

    assert {table.name for table in db.Base.metadata.tables.values()} <= names
    # Among them the login and session tables and the migration bookkeeping table.
    assert {"auth_user", "auth_session", "server_secret", "alembic_version"} <= names
    assert all(name == name.lower() for name in names)


def test_a_migrated_database_offers_no_table_of_its_own(tmp_path: Path) -> None:
    """Whatever ``alembic upgrade head`` creates is covered -- nobody keeps a list."""

    pytest.importorskip("alembic")
    url = fresh_database_url(tmp_path, "migriert")
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=_CORE,
        env={**os.environ, "DATABASE_URL": url, "PYTHONPATH": str(_CORE / "src")},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    engine = create_engine(url)
    try:
        created = set(sa_inspect(engine).get_table_names())
    finally:
        engine.dispose()
    assert len(created) > 15 and "alembic_version" in created  # the test saw the real tables

    store = db.SqlAlchemySchemaStore(url)  # ProcWorks stores in this database
    connector = SqlAlchemyConnector(create_engine(url))

    assert connector.entities() == []
    for name in sorted(created):
        assert _own_table_code(lambda name=name: connector.query(name, {})) == "DAL.own-table", name
    del store


# --- recognising the own database, whatever the spelling of the URL ----------


@pytest.mark.parametrize(
    ("own", "connector"),
    [
        # another driver, another account, upper case host, default port left out
        ("postgresql+psycopg://process:geheim@db:5432/procworks",
         "postgresql://leser:anders@DB/procworks"),
        ("postgresql+psycopg://process@db/procworks",
         "postgresql+psycopg2://process@db.:5432/procworks"),
        # every spelling of "this machine"
        ("postgresql+psycopg://process@localhost/procworks",
         "postgresql+psycopg://process@127.0.0.1:5432/procworks"),
        ("postgresql+psycopg://process@localhost/procworks",
         "postgresql+psycopg://process@[::1]/procworks"),
        ("postgresql+psycopg://process@127.0.0.1/procworks",
         "postgresql+psycopg://process@/procworks"),
        ("postgresql+psycopg://process@localhost/procworks",
         "postgresql+psycopg://process@/procworks?host=/var/run/postgresql"),
        # host, port and database name given as connection parameters
        ("postgresql+psycopg://process@db.intern:5433/procworks",
         "postgresql+psycopg://process@/procworks?host=db.intern&port=5433"),
        ("postgresql+psycopg://process@db.intern:5433/procworks",
         "postgresql+psycopg://process@/?host=db.intern:5433&dbname=procworks"),
        ("postgresql+psycopg://process@db.intern/procworks",
         "postgresql+psycopg://process@/procworks?host=ersatz.intern&host=db.intern"),
        # an IP address in another notation
        ("postgresql+psycopg://process@10.0.0.5/procworks",
         "postgresql+psycopg://process@[::ffff:10.0.0.5]:5432/procworks"),
    ],
)
def test_the_same_server_database_is_recognised_in_every_spelling(
    own: str, connector: str
) -> None:
    assert db.database_targets(own) & db.database_targets(connector)


@pytest.mark.parametrize(
    ("own", "connector"),
    [
        # another database on the same server
        ("postgresql+psycopg://process@db/procworks", "postgresql+psycopg://process@db/erp"),
        # another server, another port
        ("postgresql+psycopg://process@db/procworks", "postgresql+psycopg://process@erp/procworks"),
        ("postgresql+psycopg://process@db/procworks",
         "postgresql+psycopg://process@db:5433/procworks"),
        # another kind of database with the same coordinates
        ("postgresql+psycopg://process@db/procworks", "mysql+pymysql://process@db/procworks"),
        # database names are case-sensitive
        ("postgresql+psycopg://process@db/procworks", "postgresql+psycopg://process@db/ProcWorks"),
    ],
)
def test_another_server_database_is_not_mistaken_for_the_own_one(
    own: str, connector: str
) -> None:
    assert not db.database_targets(own) & db.database_targets(connector)


def test_the_same_sqlite_file_is_recognised_in_every_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = tmp_path / "daten" / "eigene.db"
    file.parent.mkdir()
    file.write_bytes(b"")
    (tmp_path / "verweis.db").symlink_to(file)
    monkeypatch.chdir(tmp_path)
    own = db.database_targets(f"sqlite:///{file}")

    assert own
    for spelling in [
        "sqlite:///daten/eigene.db",  # relative to the working directory
        f"sqlite:///{tmp_path}/daten/../daten/eigene.db",
        f"sqlite+pysqlite:///{file}",
        f"sqlite:///{tmp_path / 'verweis.db'}",  # a symbolic link to the file
        f"sqlite:///file:{file}?mode=ro&uri=true",
    ]:
        assert own & db.database_targets(spelling), spelling
    assert not own & db.database_targets(f"sqlite:///{tmp_path / 'daten' / 'andere.db'}")


@pytest.mark.parametrize("url", ["sqlite://", "sqlite:///:memory:", "kein-url", ""])
def test_a_database_without_a_place_of_its_own_matches_nothing(url: str) -> None:
    """An in-memory database belongs to its engine alone; an unreadable URL names none."""

    assert db.database_targets(url) == frozenset()


def test_only_databases_this_process_stores_in_count_as_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    other = f"sqlite:///{tmp_path / 'fremd.db'}"
    assert db.stores_in(other) is False

    url, stores = _own_store(tmp_path)
    assert db.stores_in(url) is True
    assert db.stores_in(other) is False
    # The configured database counts as well, before any store was built on it.
    monkeypatch.setenv("DATABASE_URL", other)
    assert db.stores_in(other) is True
    del stores


# --- the connector itself: the one place every access passes -----------------


def test_the_catalogue_of_the_own_database_shows_business_tables_only(tmp_path: Path) -> None:
    url, stores = _own_store(tmp_path)
    _seed_business_table(url)
    connector = SqlAlchemyConnector(create_engine(url))

    assert connector.entities() == ["kunde"]
    assert connector.query("kunde", {}) == [{"id": "K1", "name": "Acme"}]
    assert [column["column"] for column in connector.columns("kunde")] == ["id", "name"]
    del stores


@pytest.mark.parametrize("name", OWN_TABLE_SPELLINGS)
def test_every_access_to_an_own_table_is_refused_in_every_spelling(
    tmp_path: Path, name: str
) -> None:
    url, stores = _own_store(tmp_path)
    connector = SqlAlchemyConnector(create_engine(url), key_column="login")
    key = QueryFilter(
        column="login",
        column_type=DataType.STRING,
        operator=FilterOperator.EQ,
        key_element_id="schluessel",
    )
    select = SqlSelectBinding(
        connector_id="eigene",
        entity=name,
        column="password_hash",
        column_type=DataType.STRING,
        filters=[key],
        aggregate=AggregateKind.NONE,
        cardinality=Cardinality.KEY_UNIQUE,
    )
    write = SqlWriteBinding(
        connector_id="eigene",
        entity=name,
        column="password_hash",
        column_type=DataType.STRING,
        filters=[key],
    )

    accesses = {
        "read": lambda: connector.read(name, "mara"),
        "query": lambda: connector.query(name, {}),
        "columns": lambda: connector.columns(name),
        "select_scalar": lambda: connector.select_scalar(select, {"schluessel": "mara"}),
        "write": lambda: connector.write(name, "mara", {"password_hash": "x"}),
        "update_scalar": lambda: connector.update_scalar(write, "x", {"schluessel": "mara"}),
    }
    for label, access in accesses.items():
        assert _own_table_code(access) == "DAL.own-table", label

    # Nothing was written on the way.
    engine = create_engine(url)
    with engine.connect() as conn:
        stored = conn.execute(text("SELECT password_hash FROM auth_user")).scalar_one()
    engine.dispose()
    assert stored == "hash-nicht-zeigen"
    del stores


@pytest.mark.parametrize("name", ['"auth_user"', "'auth_user'", "[auth_user]", "`auth_user`"])
def test_a_quoted_spelling_is_refused_as_well(tmp_path: Path, name: str) -> None:
    url, stores = _own_store(tmp_path)
    connector = SqlAlchemyConnector(create_engine(url))

    assert _own_table_code(lambda: connector.query(name, {})) == "DAL.unsafe-name"
    assert _own_table_code(lambda: connector.columns(name)) == "DAL.unsafe-name"
    del stores


def test_the_refusal_names_no_row_and_no_connection_detail(tmp_path: Path) -> None:
    url, stores = _own_store(tmp_path)
    connector = SqlAlchemyConnector(create_engine(url))

    with pytest.raises(UnsafeIdentifierError) as exc:
        connector.query("auth_user", {})

    message = str(exc.value)
    assert "auth_user" in message and "ProcWorks" in message
    assert "hash-nicht-zeigen" not in message and str(tmp_path) not in message
    del stores


def test_every_sql_statement_of_the_connector_passes_the_one_check() -> None:
    """A new access method cannot forget the check: the connector names its
    table in one function only, and that function refuses the own tables."""

    source = py_inspect.getsource(SqlAlchemyConnector)
    quote_entity = py_inspect.getsource(SqlAlchemyConnector._quote_entity)
    columns = py_inspect.getsource(SqlAlchemyConnector.columns)

    assert "self._checked_entity(entity)" in quote_entity
    assert "self._checked_entity(entity)" in columns
    # The bare name check is used nowhere else in the class.
    assert source.count("_safe_entity(") == 1
    assert "_safe_entity(" in py_inspect.getsource(SqlAlchemyConnector._checked_entity)


# --- another database stays exactly as it was ------------------------------


def test_a_connector_on_another_database_keeps_a_table_of_the_same_name(tmp_path: Path) -> None:
    _url, stores = _own_store(tmp_path)
    foreign = f"sqlite:///{tmp_path / 'kunde.db'}"
    _seed_business_table(foreign, with_own_named_table=True)
    connector = SqlAlchemyConnector(create_engine(foreign))

    assert connector.entities() == ["auth_user", "kunde"]
    assert connector.query("auth_user", {}) == [{"id": "U1", "name": "Kundenkonto"}]
    assert connector.read("auth_user", "U1") == {"id": "U1", "name": "Kundenkonto"}
    assert [column["column"] for column in connector.columns("main.auth_user")] == ["id", "name"]
    connector.write("auth_user", "U2", {"name": "Neu"})
    assert connector.read("auth_user", "U2") == {"id": "U2", "name": "Neu"}
    del stores


def test_without_a_database_of_its_own_nothing_is_reserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default installation stores in memory: every table is a business table."""

    monkeypatch.delenv("DATABASE_URL", raising=False)
    foreign = f"sqlite:///{tmp_path / 'kunde.db'}"
    _seed_business_table(foreign, with_own_named_table=True)
    connector = SqlAlchemyConnector(create_engine(foreign))

    assert connector.entities() == ["auth_user", "kunde"]
    assert connector.query("auth_user", {}) == [{"id": "U1", "name": "Kundenkonto"}]


# --- bound data elements at run time (Data Access Layer) ---------------------


def _schema_bound_to(entity: str) -> ProcessSchema:
    """A model whose element ``wert`` is bound to ``entity`` of connector ``eigene``."""

    schema = create_empty_schema("Bindung", schema_id="bindung-eigene-tabelle")
    schema = serial_insert(schema, "Schluessel setzen", after_node_id="start")
    key_node = next(n.id for n in schema.nodes.values() if n.label == "Schluessel setzen")
    schema = register_connector(schema, "Eigene", ConnectorKind.CUSTOM, connector_id="eigene")
    schema = add_data_element(schema, "Schluessel", DataType.STRING, element_id="schluessel")
    schema = connect_data(schema, key_node, "schluessel", AccessMode.WRITE)
    schema = add_data_element(schema, "Wert", DataType.STRING, element_id="wert")
    return bind_external_data(
        schema, "wert", connector_id="eigene", entity=entity, key_element_id="schluessel"
    )


def test_a_bound_element_cannot_read_or_write_an_own_table_at_run_time(tmp_path: Path) -> None:
    url, stores = _own_store(tmp_path)
    registry = ConnectionRegistry()
    registry.register(ConnectionConfig(connector_id="eigene", url=url, key_column="login"))
    dal = registry.data_access_layer()
    schema = _schema_bound_to("auth_user")
    values = {"schluessel": "mara"}

    assert _own_table_code(lambda: dal.read(schema, values, "wert")) == "DAL.own-table"
    assert _own_table_code(lambda: dal.query(schema, "wert", {})) == "DAL.own-table"
    assert (
        _own_table_code(lambda: dal.write(schema, values, "wert", {"password_hash": "x"}))
        == "DAL.own-table"
    )
    del stores


# --- the API ------------------------------------------------------------------


@pytest.fixture
def own_and_foreign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[str, str]]:
    """The API on a SQL store, one connector on that very database (under
    another spelling of its URL where the database is a file) and one on a
    customer database with a table of the same name."""

    url = use_sql_backend(monkeypatch, tmp_path)
    users = db.SqlAlchemyCredentialStore(url, create_tables=True)
    users.add_user(User(login="mara", password_hash="hash-nicht-zeigen", subject="mara"))
    _seed_business_table(url)
    own_url = url
    if url.startswith("sqlite:///"):
        monkeypatch.chdir(tmp_path)
        own_url = "sqlite+pysqlite:///" + os.path.relpath(url[len("sqlite:///"):], tmp_path)
    foreign = f"sqlite:///{tmp_path / 'kunde.db'}"
    _seed_business_table(foreign, with_own_named_table=True)
    _connections.register(ConnectionConfig(connector_id="eigene", url=own_url))
    _connections.register(ConnectionConfig(connector_id="fremd", url=foreign))
    yield "eigene", "fremd"
    for connector_id in ("eigene", "fremd"):
        _connections._configs.pop(connector_id, None)
        _connections._cache.pop(connector_id, None)
    del users


def test_the_api_offers_no_own_table(own_and_foreign: tuple[str, str]) -> None:
    own, foreign = own_and_foreign

    assert client.get(f"/v1/connectors/{own}/entities").json() == ["kunde"]
    assert client.get(f"/v1/connectors/{foreign}/entities").json() == ["auth_user", "kunde"]


@pytest.mark.parametrize("name", OWN_TABLE_SPELLINGS)
def test_the_api_reflects_no_column_of_an_own_table(
    own_and_foreign: tuple[str, str], name: str
) -> None:
    own, _foreign = own_and_foreign

    res = client.get(f"/v1/connectors/{own}/columns", params={"entity": name})

    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "DAL.own-table"
    assert res.json()["detail"]["params"] == {"name": name}
    assert "password_hash" not in res.text


@pytest.mark.parametrize("name", OWN_TABLE_SPELLINGS)
def test_the_sample_read_returns_no_row_of_an_own_table(
    own_and_foreign: tuple[str, str], name: str
) -> None:
    """Two refusals, both the caller's error and both worded for a person: a
    plain name is not among the tables the connector offers (the catalogue
    leaves the own tables out), a schema-qualified one is refused by name."""

    own, _foreign = own_and_foreign

    res = client.post(f"/v1/connectors/{own}/sample-read", json={"entity": name, "limit": 5})

    assert res.status_code == 422
    detail = res.json()["detail"]
    if "." in name:
        assert detail["code"] == "DAL.own-table"
        assert detail["params"] == {"name": name}
    else:
        assert "code" not in detail
        assert f"Die Tabelle „{name}“ bietet dieser Connector nicht an" in detail["message"]
    assert "hash-nicht-zeigen" not in res.text and "password_hash" not in res.text


@pytest.mark.parametrize("name", OWN_TABLE_SPELLINGS)
def test_the_sample_read_itself_refuses_an_own_table(tmp_path: Path, name: str) -> None:
    """Without the boundary's catalogue check the rows stay just as unreadable."""

    url, stores = _own_store(tmp_path)
    registry = ConnectionRegistry()
    registry.register(ConnectionConfig(connector_id="eigene", url=url))

    assert (
        _own_table_code(lambda: registry.sample_read("eigene", name, limit=5)) == "DAL.own-table"
    )
    assert _own_table_code(lambda: registry.columns("eigene", name)) == "DAL.own-table"
    assert registry.entities("eigene") == []
    del stores


def test_the_api_keeps_serving_business_tables_of_the_own_database(
    own_and_foreign: tuple[str, str],
) -> None:
    own, _foreign = own_and_foreign

    rows = client.post(f"/v1/connectors/{own}/sample-read", json={"entity": "kunde", "limit": 5})
    columns = client.get(f"/v1/connectors/{own}/columns", params={"entity": "kunde"})

    assert rows.status_code == 200 and rows.json() == [{"id": "K1", "name": "Acme"}]
    assert [column["column"] for column in columns.json()] == ["id", "name"]
    assert client.post(f"/v1/connectors/{own}/test").json() == {"connector_id": own, "ok": True}


def test_the_api_leaves_a_connector_on_another_database_unchanged(
    own_and_foreign: tuple[str, str],
) -> None:
    _own, foreign = own_and_foreign

    rows = client.post(
        f"/v1/connectors/{foreign}/sample-read", json={"entity": "auth_user", "limit": 5}
    )
    columns = client.get(f"/v1/connectors/{foreign}/columns", params={"entity": "auth_user"})

    assert rows.status_code == 200 and rows.json() == [{"id": "U1", "name": "Kundenkonto"}]
    assert [column["column"] for column in columns.json()] == ["id", "name"]


def test_no_role_gets_further_than_the_modeller(
    own_and_foreign: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    own, _foreign = own_and_foreign
    monkeypatch.setattr(
        api_module,
        "_auth_backend",
        TokenAuthBackend({
            "adm": {"subject": "ada", "roles": ["admin"]},
            "view": {"subject": "lena", "roles": ["viewer"]},
            "svc": {"subject": "bridge", "roles": ["integration"], "scopes": ["data:read"]},
        }),
    )

    for token in ("adm", "svc"):
        headers = {"Authorization": f"Bearer {token}"}
        read = client.post(
            f"/v1/connectors/{own}/sample-read",
            json={"entity": "main.server_secret"},
            headers=headers,
        )
        assert (read.status_code, read.json()["detail"]["code"]) == (422, "DAL.own-table"), token
    viewer = {"Authorization": "Bearer view"}
    assert client.get(f"/v1/connectors/{own}/entities", headers=viewer).json() == ["kunde"]
    columns = client.get(
        f"/v1/connectors/{own}/columns", params={"entity": "auth_session"}, headers=viewer
    )
    assert (columns.status_code, columns.json()["detail"]["code"]) == (422, "DAL.own-table")


# --- the wording in the web client ---------------------------------------------


@needs_node
def test_the_refusal_is_worded_in_plain_german(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const shown = describeError({ status: 422, detail: {
  message: "table 'auth_user' belongs to ProcWorks' own data",
  code: "DAL.own-table", params: { name: "auth_user" } } });
return { title: shown.title, lines: shown.lines };
""",
        tmp_path,
    )

    assert res["title"].startswith("„auth_user“ ist eine Tabelle von ProcWorks selbst")
    assert "fachliche Tabelle" in res["title"]  # what to do instead
    assert "belongs to" not in res["title"]  # no raw English sentence
    assert res["lines"] == []
