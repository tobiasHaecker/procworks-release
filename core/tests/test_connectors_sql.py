# SPDX-License-Identifier: BUSL-1.1
"""Real SQL data-connector tests (P3).

Covers three layers:

* the :class:`procworks.dal.SqlAlchemyConnector` against a file-backed SQLite
  database -- parameterized read/write/query plus the identifier whitelist that
  closes the injection surface;
* the :class:`procworks.connections.ConnectionRegistry` / secret store --
  ``${ENV}`` resolution, lazy build, read-only ``test`` ping and ``sample_read``,
  and ``build_connection_registry`` from JSON; and
* the bidirectional Pre-Fetch / Post-Flush wiring of the external-task runtime
  against a SQLite-backed connector, plus the ``/v1/connectors`` API.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from staffing import staffed

import procworks.api as api_module
from procworks import (
    AccessMode,
    ConnectionConfig,
    ConnectionRegistry,
    ConnectorKind,
    DataAccessError,
    DataAccessLayer,
    DataType,
    ExternalTaskState,
    ProcessInstance,
    ProcessSchema,
    SqlAlchemyConnector,
    add_data_element,
    assign_service,
    bind_external_data,
    build_connection_registry,
    complete_activity,
    connect_data,
    create_empty_schema,
    instantiate,
    register_connector,
    release,
    serial_insert,
    set_automation,
)
from procworks.api import _connections, app
from procworks.auth_token import TokenAuthBackend
from procworks.dal import ConnectorFailure
from procworks.execution import ExecutionContext
from procworks.integration_runtime import ExternalTaskError, ExternalTaskRuntime
from procworks.model import AutomationKind, FollowUpLink, FollowUpTrigger, InstanceState
from procworks.store import (
    InMemoryExternalTaskStore,
    InMemoryInstanceStore,
    InMemorySchemaStore,
    make_resolver,
)


def _sqlite_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'erp.db'}"


def _seed_customer_db(url: str) -> None:
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE Kunde (id TEXT PRIMARY KEY, name TEXT, ort TEXT)"))
        conn.execute(text("CREATE TABLE Ergebnis (id TEXT PRIMARY KEY, status TEXT)"))
        conn.execute(
            text("INSERT INTO Kunde (id, name, ort) VALUES (:i, :n, :o)"),
            {"i": "K1", "n": "Acme", "o": "Bonn"},
        )
    engine.dispose()


# --- SqlAlchemyConnector --------------------------------------------------


def test_sqlalchemy_connector_read(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path)
    _seed_customer_db(url)
    connector = SqlAlchemyConnector(create_engine(url))
    assert connector.read("Kunde", "K1") == {"id": "K1", "name": "Acme", "ort": "Bonn"}


def test_sqlalchemy_connector_read_missing_raises(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path)
    _seed_customer_db(url)
    connector = SqlAlchemyConnector(create_engine(url))
    with pytest.raises(DataAccessError):
        connector.read("Kunde", "nope")


def test_sqlalchemy_connector_write_inserts_then_updates(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path)
    _seed_customer_db(url)
    connector = SqlAlchemyConnector(create_engine(url))
    connector.write("Ergebnis", "K1", {"status": "ok"})
    assert connector.read("Ergebnis", "K1") == {"id": "K1", "status": "ok"}
    connector.write("Ergebnis", "K1", {"status": "done"})
    assert connector.read("Ergebnis", "K1") == {"id": "K1", "status": "done"}


def test_sqlalchemy_connector_query_filters(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path)
    _seed_customer_db(url)
    connector = SqlAlchemyConnector(create_engine(url))
    connector.write("Kunde", "K2", {"name": "Beta", "ort": "Bonn"})
    rows = connector.query("Kunde", {"ort": "Bonn"})
    assert {r["id"] for r in rows} == {"K1", "K2"}


def test_sqlalchemy_connector_custom_key_column(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path)
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE Artikel (nr TEXT PRIMARY KEY, bez TEXT)"))
        conn.execute(text("INSERT INTO Artikel (nr, bez) VALUES ('A1', 'Bolt')"))
    connector = SqlAlchemyConnector(engine, key_column="nr")
    assert connector.read("Artikel", "A1") == {"nr": "A1", "bez": "Bolt"}


def test_sqlalchemy_connector_rejects_unsafe_entity(tmp_path: Path) -> None:
    connector = SqlAlchemyConnector(create_engine(_sqlite_url(tmp_path)))
    with pytest.raises(DataAccessError):
        connector.read("Kunde; DROP TABLE Kunde", "K1")


def test_sqlalchemy_connector_rejects_unsafe_column(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path)
    _seed_customer_db(url)
    connector = SqlAlchemyConnector(create_engine(url))
    with pytest.raises(DataAccessError):
        connector.query("Kunde", {"ort = 'Bonn' OR 1=1 --": "x"})


# --- ConnectionRegistry / secret store ------------------------------------


def test_registry_resolves_secret_from_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = _sqlite_url(tmp_path)
    _seed_customer_db(url)
    monkeypatch.setenv("ERP_URL", url)
    registry = ConnectionRegistry()
    registry.register(
        ConnectionConfig(connector_id="erp", kind=ConnectorKind.MS_SQL, url="${ERP_URL}")
    )
    assert registry.connector("erp").read("Kunde", "K1")["name"] == "Acme"


def test_registry_missing_secret_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ABSENT_SECRET", raising=False)
    registry = ConnectionRegistry()
    registry.register(ConnectionConfig(connector_id="x", url="${ABSENT_SECRET}"))
    with pytest.raises(DataAccessError):
        registry.connector("x")


def test_registry_test_and_sample_read(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path)
    _seed_customer_db(url)
    registry = ConnectionRegistry()
    registry.register(ConnectionConfig(connector_id="erp", url=url))
    registry.test("erp")  # read-only ping, no exception
    sample = registry.sample_read("erp", "Kunde", limit=1)
    assert len(sample) == 1 and sample[0]["id"] == "K1"


def test_registry_unknown_connector_raises() -> None:
    registry = ConnectionRegistry()
    with pytest.raises(DataAccessError):
        registry.connector("ghost")


def test_build_connection_registry_from_inline_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = _sqlite_url(tmp_path)
    _seed_customer_db(url)
    payload = json.dumps([{"connector_id": "erp", "kind": "MS_SQL", "url": url}])
    monkeypatch.setenv("PROCWORKS_CONNECTIONS", payload)
    registry = build_connection_registry()
    assert registry.has("erp")
    assert registry.connector("erp").read("Kunde", "K1")["name"] == "Acme"


def test_build_connection_registry_empty_without_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PROCWORKS_CONNECTIONS", raising=False)
    assert build_connection_registry().configs() == []


# --- bidirectional Pre-Fetch / Post-Flush via the runtime -----------------


def _external_schema(connector_id: str = "erp") -> tuple[ProcessSchema, str]:
    schema = create_empty_schema("Conn", schema_id="c1")
    # The lookup key must be written by an *earlier* step: the DAL pre-fetches
    # the external element when the task is created, i.e. before this node runs,
    # so a write on the reading node itself would come too late (C2 coupling).
    schema = serial_insert(schema, "Schluessel setzen", after_node_id="start")
    key_node_id = next(
        nid for nid, node in schema.nodes.items() if node.label == "Schluessel setzen"
    )
    schema = serial_insert(schema, "Bearbeiten", after_node_id=key_node_id)
    node_id = next(
        nid for nid, node in schema.nodes.items() if node.label == "Bearbeiten"
    )
    schema = register_connector(
        schema, "ERP", ConnectorKind.MS_SQL, connector_id=connector_id
    )
    schema = add_data_element(schema, "Kundennr", DataType.STRING, element_id="kunden_nr")
    schema = connect_data(schema, key_node_id, "kunden_nr", AccessMode.WRITE)
    schema = add_data_element(schema, "Kunde", DataType.STRING, element_id="kunde")
    schema = add_data_element(schema, "Ergebnis", DataType.STRING, element_id="ergebnis")
    schema = bind_external_data(
        schema, "kunde", connector_id=connector_id, entity="Kunde", key_element_id="kunden_nr"
    )
    schema = bind_external_data(
        schema, "ergebnis", connector_id=connector_id, entity="Ergebnis",
        key_element_id="kunden_nr",
    )
    schema = assign_service(schema, node_id, "Bearbeiten", automatic=True)
    schema = set_automation(schema, node_id, AutomationKind.EXTERNAL_TASK, topic="erp")
    schema = connect_data(schema, node_id, "kunde", AccessMode.READ, mandatory=False)
    schema = connect_data(schema, node_id, "ergebnis", AccessMode.WRITE, mandatory=False)
    schema = release(staffed(schema))
    return schema, node_id


def _runtime_with_dal(
    url: str, *, set_key: bool = True
) -> tuple[ExternalTaskRuntime, str, InMemoryInstanceStore]:
    schemas = InMemorySchemaStore()
    instances = InMemoryInstanceStore()
    schema, _node_id = _external_schema()
    schemas.put(schema)
    context = ExecutionContext(make_resolver(schemas), instances)
    instance = instantiate(schema, context=context)
    # Drive past the key-setting step so the external task materialises. Its
    # data carries the lookup key -- or deliberately does not, which is how the
    # missing-key case is produced at *runtime* (the model itself is valid: C2
    # only guarantees a step writes the key, not that a value ever arrives).
    key_node_id = next(
        nid for nid, node in schema.nodes.items() if node.label == "Schluessel setzen"
    )
    instance = complete_activity(
        instance, schema, key_node_id, {"kunden_nr": "K1"} if set_key else {}
    )
    instances.put(instance)

    dal = DataAccessLayer()
    dal.register("erp", SqlAlchemyConnector(create_engine(url)))

    def schema_for(inst: ProcessInstance) -> ProcessSchema:
        resolved = schemas.get(inst.schema_id)
        assert resolved is not None
        return resolved

    runtime = ExternalTaskRuntime(
        InMemoryExternalTaskStore(), instances, schema_for, context, dal=dal
    )
    return runtime, instance.id, instances


def test_prefetch_reads_external_into_input(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path)
    _seed_customer_db(url)
    runtime, _iid, _instances = _runtime_with_dal(url)
    task = runtime.fetch_and_lock("w1", ["erp"], lock_ms=10_000)[0]
    assert task.input_variables["kunde"] == {"id": "K1", "name": "Acme", "ort": "Bonn"}


def test_postflush_writes_external_on_complete(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path)
    _seed_customer_db(url)
    runtime, _iid, _instances = _runtime_with_dal(url)
    task = runtime.fetch_and_lock("w1", ["erp"], lock_ms=10_000)[0]
    completed = runtime.complete(task.id, "w1", {"ergebnis": {"status": "ok"}})
    assert completed.state is ExternalTaskState.COMPLETED
    connector = SqlAlchemyConnector(create_engine(url))
    assert connector.read("Ergebnis", "K1") == {"id": "K1", "status": "ok"}


def _with_a_follow_up(
    runtime: ExternalTaskRuntime, condition: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Give the running model a conditional follow-up (into itself)."""

    schema_for = runtime._schema_for

    def linked(instance: ProcessInstance) -> ProcessSchema:
        schema = schema_for(instance)
        link = FollowUpLink(
            id="f1", target_schema_id=schema.id, target_version=schema.version,
            trigger=FollowUpTrigger.CONDITIONAL, condition=condition,
        )
        return schema.model_copy(update={"follow_up_links": [link]})

    monkeypatch.setattr(runtime, "_schema_for", linked)


def _stored_cases(instances: InMemoryInstanceStore) -> dict[str, str]:
    return {case.id: case.model_dump_json() for case in instances.list_instances()}


def test_a_refused_completion_has_written_nothing_to_the_connected_system(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine decides first: what it refuses never reaches the connector."""

    url = _sqlite_url(tmp_path)
    _seed_customer_db(url)
    runtime, _iid, instances = _runtime_with_dal(url)
    task = runtime.fetch_and_lock("w1", ["erp"], lock_ms=10_000)[0]
    connector = SqlAlchemyConnector(create_engine(url))
    before = _stored_cases(instances)
    report = {"ergebnis": {"status": "ok"}}

    with monkeypatch.context() as patch:
        _with_a_follow_up(runtime, "1/0 > 1", patch)
        with pytest.raises(ExternalTaskError) as err:
            runtime.complete(task.id, "w1", report)

        assert (err.value.status, err.value.code) == (409, "EX.follow-up-condition")
        with pytest.raises(DataAccessError, match="K1"):
            connector.read("Ergebnis", "K1")
        assert _stored_cases(instances) == before
        stored = runtime.get(task.id)
        assert stored is not None and stored.state is ExternalTaskState.LOCKED

    # The same report is accepted once the reason is gone.
    assert runtime.complete(task.id, "w1", report).state is ExternalTaskState.COMPLETED
    assert connector.read("Ergebnis", "K1") == {"id": "K1", "status": "ok"}


@pytest.mark.parametrize("reachable", [True, False])
def test_the_connected_system_is_written_between_the_decision_and_the_saving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reachable: bool
) -> None:
    """At the write nothing is stored yet; when it fails, nothing ever is --
    neither the step nor the follow-up the completion would have started."""

    url = _sqlite_url(tmp_path)
    _seed_customer_db(url)
    runtime, iid, instances = _runtime_with_dal(url)
    task = runtime.fetch_and_lock("w1", ["erp"], lock_ms=10_000)[0]
    _with_a_follow_up(runtime, "1 == 1", monkeypatch)
    before = _stored_cases(instances)
    seen: list[dict[str, str]] = []

    def write(*_args: object) -> None:
        seen.append(_stored_cases(instances))
        if not reachable:
            raise ConnectorFailure("no connection", code="DAL.system-failed")

    assert runtime._dal is not None
    monkeypatch.setattr(runtime._dal, "write", write)

    if reachable:
        runtime.complete(task.id, "w1", {"ergebnis": {"status": "ok"}})
        assert len(instances.list_ids()) == 2  # the case and its follow-up
        case = instances.get(iid)
        assert case is not None and case.state is InstanceState.COMPLETED
    else:
        with pytest.raises(ExternalTaskError) as err:
            runtime.complete(task.id, "w1", {"ergebnis": {"status": "ok"}})
        assert err.value.status == 502
        assert _stored_cases(instances) == before
        stored = runtime.get(task.id)
        assert stored is not None and stored.state is ExternalTaskState.LOCKED
    assert seen == [before]


def test_external_write_must_be_a_record(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path)
    _seed_customer_db(url)
    runtime, _iid, _instances = _runtime_with_dal(url)
    task = runtime.fetch_and_lock("w1", ["erp"], lock_ms=10_000)[0]
    with pytest.raises(ExternalTaskError) as err:
        runtime.complete(task.id, "w1", {"ergebnis": "not-a-record"})
    assert err.value.status == 422


def test_prefetch_missing_key_is_bad_gateway(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path)
    _seed_customer_db(url)
    runtime, _iid, _instances = _runtime_with_dal(url, set_key=False)
    with pytest.raises(ExternalTaskError) as err:
        runtime.fetch_and_lock("w1", ["erp"], lock_ms=10_000)
    assert err.value.status == 502


# --- /v1/connectors API ---------------------------------------------------


client = TestClient(app)


@pytest.fixture
def registered_connector(tmp_path: Path):  # type: ignore[no-untyped-def]
    url = _sqlite_url(tmp_path)
    _seed_customer_db(url)
    _connections.register(ConnectionConfig(connector_id="api-erp", url=url))
    yield "api-erp"
    _connections._configs.pop("api-erp", None)
    _connections._cache.pop("api-erp", None)


def test_api_list_connectors(registered_connector: str) -> None:
    body = client.get("/v1/connectors").json()
    assert any(c["connector_id"] == registered_connector for c in body)


def test_api_test_connector(registered_connector: str) -> None:
    res = client.post(f"/v1/connectors/{registered_connector}/test")
    assert res.status_code == 200
    assert res.json() == {"connector_id": registered_connector, "ok": True}


def test_api_test_unknown_connector_is_404() -> None:
    assert client.post("/v1/connectors/ghost/test").status_code == 404


def test_api_sample_read(registered_connector: str) -> None:
    res = client.post(
        f"/v1/connectors/{registered_connector}/sample-read",
        json={"entity": "Kunde", "limit": 5},
    )
    assert res.status_code == 200
    assert res.json()[0]["id"] == "K1"


def test_api_lists_entities_so_nobody_has_to_guess_a_table(
    registered_connector: str,
) -> None:
    """Niemand muss den Tabellennamen raten.

    Die Katalogabfrage liefert die lesbaren Entitaeten, damit Testlesen und
    Select-Assistent eine Auswahl anbieten koennen statt eines Freitextfelds.
    """

    res = client.get(f"/v1/connectors/{registered_connector}/entities")

    assert res.status_code == 200
    assert res.json() == ["Ergebnis", "Kunde"]  # sorted, views included


def test_api_entities_of_an_unknown_connector_is_404() -> None:
    assert client.get("/v1/connectors/ghost/entities").status_code == 404


def test_entities_include_views(tmp_path: Path) -> None:
    """Kundenintegrationen liegen regelmaessig als View vor, nicht als Tabelle."""

    url = _sqlite_url(tmp_path)
    _seed_customer_db(url)
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE VIEW KundeBonn AS SELECT * FROM Kunde WHERE ort = 'Bonn'"))
    engine.dispose()

    assert SqlAlchemyConnector(create_engine(url)).entities() == [
        "Ergebnis",
        "Kunde",
        "KundeBonn",
    ]


# --- sample read only for modelling, only offered entities -----------------


def test_sample_read_refuses_system_tables(registered_connector: str) -> None:
    """A system catalogue such as ``sqlite_master`` is never read."""

    res = client.post(
        f"/v1/connectors/{registered_connector}/sample-read",
        json={"entity": "sqlite_master", "limit": 5},
    )

    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "DAL.system-entity"


def test_sample_read_refuses_an_entity_the_catalogue_does_not_offer(
    registered_connector: str,
) -> None:
    res = client.post(
        f"/v1/connectors/{registered_connector}/sample-read",
        json={"entity": "Lieferant", "limit": 1},
    )

    assert res.status_code == 422
    assert "bietet dieser Connector nicht an" in res.json()["detail"]["message"]


def test_sample_read_reports_an_unsafe_name_as_input_error(registered_connector: str) -> None:
    # Schema-qualified, so the catalogue check lets it through to the identifier
    # whitelist -- which is the caller's error (422), not a bad gateway (502).
    res = client.post(
        f"/v1/connectors/{registered_connector}/sample-read",
        json={"entity": "main.Kunde;DROP", "limit": 1},
    )

    assert res.status_code == 422
    assert "unsafe" in res.json()["detail"]["message"]


def test_sample_read_is_a_modelling_aid_not_an_operator_right(
    registered_connector: str,
) -> None:
    original = api_module._auth_backend
    api_module._auth_backend = TokenAuthBackend({
        "op": {"subject": "erika", "roles": ["operator"], "agent_id": "a1"},
        "mod": {"subject": "mara", "roles": ["modeler"]},
    })
    try:
        url = f"/v1/connectors/{registered_connector}/sample-read"
        body = {"entity": "Kunde", "limit": 1}
        as_operator = client.post(url, json=body, headers={"Authorization": "Bearer op"})
        as_modeler = client.post(url, json=body, headers={"Authorization": "Bearer mod"})
    finally:
        api_module._auth_backend = original

    assert as_operator.status_code == 403
    assert as_modeler.status_code == 200


def test_connection_test_is_for_modelling_and_integration_not_operators(
    registered_connector: str,
) -> None:
    """A connection test opens an outbound connection: modeler, admin, data:read tokens.

    The operator is refused before the connector is looked up, so a known and
    an unknown connector look the same to it (no existence hint). Reading the
    catalogue (``entities``) stays open to the operator.
    """

    original = api_module._auth_backend
    api_module._auth_backend = TokenAuthBackend({
        "op": {"subject": "erika", "roles": ["operator"], "agent_id": "a1"},
        "view": {"subject": "lena", "roles": ["viewer"]},
        "mod": {"subject": "mara", "roles": ["modeler"]},
        "adm": {"subject": "ada", "roles": ["admin"]},
        "svc": {"subject": "bridge", "roles": ["integration"], "scopes": ["data:read"]},
        "svc-other": {"subject": "worker", "roles": ["integration"],
                      "scopes": ["tasks:fetch"]},
    })

    def call(token: str | None, connector: str = registered_connector) -> int:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return client.post(f"/v1/connectors/{connector}/test", headers=headers).status_code

    try:
        as_operator = client.post(
            f"/v1/connectors/{registered_connector}/test",
            headers={"Authorization": "Bearer op"},
        )
        statuses = {
            "op-unknown": call("op", "ghost"),
            "view": call("view"),
            "anonymous": call(None),
            "mod": call("mod"),
            "adm": call("adm"),
            "mod-unknown": call("mod", "ghost"),
            "svc": call("svc"),
            "svc-other": call("svc-other"),
        }
        operator_catalogue = client.get(
            f"/v1/connectors/{registered_connector}/entities",
            headers={"Authorization": "Bearer op"},
        ).status_code
    finally:
        api_module._auth_backend = original

    # Refused by the role gate (plain ``forbidden``), not by the connector lookup.
    assert as_operator.status_code == 403
    assert as_operator.json() == {"detail": "forbidden"}
    assert statuses == {
        "op-unknown": 403,
        "view": 403,
        "anonymous": 401,
        "mod": 200,
        "adm": 200,
        "mod-unknown": 404,
        "svc": 200,
        "svc-other": 403,
    }
    assert operator_catalogue == 200
