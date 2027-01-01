# SPDX-License-Identifier: BUSL-1.1
"""Every answer of a connected system is a usable result or a named failure.

What an external system sends is not ours to choose: a connection can end in
the middle of an answer, a table can hold binary columns, a service can send a
document nothing can process. Promises, for the OData and the SQL connector
and on every way into them (catalogue, sample read, bound data at run time,
write-back):

* a failure is a :class:`ConnectorFailure` with a catalogued ``DAL.*`` code --
  502 at the API, never an unhandled server error, never with foreign text;
* what does arrive can be shown, stored and sent on: binary values travel as
  text a receiver can turn back into the very same bytes, numbers without a
  finite value and database-specific types as text.
"""

from __future__ import annotations

import base64
import contextlib
import json
import math
import socket
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from test_connectors_sql import _runtime_with_dal, _seed_customer_db, _sqlite_url
from web_vm import needs_node, run_app_js

import procworks.api as api_module
from procworks import (
    ConnectionConfig,
    ConnectorKind,
    DataType,
    FilterOperator,
    ODataConnector,
    QueryFilter,
    SqlAlchemyConnector,
    SqlSelectBinding,
    SqlWriteBinding,
)
from procworks.connections import ConnectionRegistry
from procworks.dal import ConnectorFailure
from procworks.integration_runtime import ExternalTaskError
from procworks.model import AggregateKind, Cardinality

_FILTER = QueryFilter(
    column="id", operator=FilterOperator.EQ, key_element_id="k", column_type=DataType.STRING
)
_SELECT = SqlSelectBinding(
    connector_id="erp", entity="Kunden", column="name", column_type=DataType.STRING,
    cardinality=Cardinality.KEY_UNIQUE, unique_column="id", filters=[_FILTER],
)  # fmt: skip
_WRITE = SqlWriteBinding(
    connector_id="erp", entity="Kunden", column="name", column_type=DataType.STRING,
    unique_column="id", filters=[_FILTER],
)  # fmt: skip

#: Every method of a connector that waits for an answer.
_CALLS: dict[str, Callable[[Any], object]] = {
    "read": lambda c: c.read("Kunden", "1"),
    "query": lambda c: c.query("Kunden", {"id": "1"}),
    "sample": lambda c: c.sample("Kunden", 3),
    "entities": lambda c: c.entities(),
    "columns": lambda c: c.columns("Kunden"),
    "select_scalar": lambda c: c.select_scalar(_SELECT, {"k": "1"}),
    "count": lambda c: c.select_scalar(
        _SELECT.model_copy(update={"aggregate": AggregateKind.COUNT}), {"k": "1"}
    ),
    "write": lambda c: c.write("Kunden", "1", {"name": "x"}),
    "update_scalar": lambda c: c.update_scalar(_WRITE, "x", {"k": "1"}),
    "ping": lambda c: c.ping(),
}
#: Those that interpret the body of a successful OData answer.
_JSON_CALLS = [n for n in _CALLS if n not in {"write", "update_scalar", "ping", "count"}]


@contextmanager
def _raw_server(answer: bytes, *, stall: bool = False) -> Iterator[int]:
    """A server that sends ``answer`` byte for byte and then ends the connection.

    :param answer: status line, headers and body as they go over the wire.
    :param stall: keep the connection open and silent instead of ending it.
    """

    listener = socket.create_server(("127.0.0.1", 0))
    release = threading.Event()

    def serve() -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn, contextlib.suppress(OSError):
                conn.recv(65536)
                conn.sendall(answer)
                if stall:
                    release.wait(5)

    threading.Thread(target=serve, daemon=True).start()
    try:
        yield listener.getsockname()[1]
    finally:
        release.set()
        listener.close()


def _odata(port: int) -> ODataConnector:
    return ODataConnector(f"http://127.0.0.1:{port}/odata", token="tok-geheim", timeout_s=0.3)


class _Says:
    """A transport that answers every request with the same body."""

    def __init__(self, body: str) -> None:
        self.body = body

    def request(self, method, url, *, headers, body, timeout):  # type: ignore[no-untyped-def]
        return 200, self.body


# --- OData: the way of the answer ------------------------------------------------

#: Bodies that never arrive completely: ``(headers and body, stall)``.
_BROKEN_BODIES = {
    "connection ended": (b"Content-Length: 500\r\n\r\nfremder Text", False),
    "silent": (b"Content-Length: 500\r\n\r\nfremder Text", True),
    "bad chunk": (b"Transfer-Encoding: chunked\r\n\r\nzz\r\nfremder Text\r\n", False),
    "chunk cut": (b"Transfer-Encoding: chunked\r\n\r\nff\r\nfremder Text", False),
}


@pytest.mark.parametrize("call", _CALLS)
@pytest.mark.parametrize("body", _BROKEN_BODIES)
def test_an_error_answer_with_an_unreadable_body_keeps_its_status(body: str, call: str) -> None:
    raw, stall = _BROKEN_BODIES[body]
    with _raw_server(b"HTTP/1.1 503 Busy\r\n" + raw, stall=stall) as port:
        with pytest.raises(ConnectorFailure) as exc:
            _CALLS[call](_odata(port))
    assert (exc.value.code, exc.value.params) == ("DAL.http-status", {"status": "503"})
    assert "fremder Text" not in str(exc.value)


@pytest.mark.parametrize("body", ["connection ended", "silent", "bad chunk"])
def test_a_good_answer_that_ends_early_is_a_named_failure(body: str) -> None:
    raw, stall = _BROKEN_BODIES[body]
    with _raw_server(b"HTTP/1.1 200 OK\r\n" + raw, stall=stall) as port:
        with pytest.raises(ConnectorFailure) as exc:
            _odata(port).sample("Kunden", 1)
    assert exc.value.code == "DAL.system-failed"
    assert set(exc.value.params) == {"error"}
    assert "127.0.0.1" not in str(exc.value) and "fremder Text" not in str(exc.value)


def test_a_number_that_was_cut_off_is_no_number() -> None:
    """``123`` of an announced ``12345`` must not pass as the count."""

    with _raw_server(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n123") as port:
        with pytest.raises(ConnectorFailure) as exc:
            _CALLS["count"](_odata(port))
    assert exc.value.code == "DAL.system-failed"


# --- OData: the content of the answer ----------------------------------------------


def _document(name: str) -> str:
    """One record as an answer every reading method accepts (list and record)."""

    return f'{{"value": [{{"name": {name}, "kind": "EntitySet"}}], "name": {name}}}'


_UNREADABLE = {
    "no json": "<html>Anmeldung</html>",
    "very deep": "[" * 200_000,
    "deep and complete": _document("[" * 200_000 + "]" * 200_000),
    "deeper than anything processed": _document("[" * 300 + "]" * 300),
    "half a character": _document('"\\ud800"'),
    "half a character inside": _document('[{"a": "x\\udfff"}]'),
    "no number": _document("NaN"),
}


@pytest.mark.parametrize("call", _JSON_CALLS)
@pytest.mark.parametrize("answer", _UNREADABLE)
def test_an_answer_nothing_can_process_is_a_named_failure(answer: str, call: str) -> None:
    connector = ODataConnector("https://erp.example/odata", transport=_Says(_UNREADABLE[answer]))
    with pytest.raises(ConnectorFailure) as exc:
        _CALLS[call](connector)
    assert exc.value.code == "DAL.unreadable-answer"
    assert "Anmeldung" not in str(exc.value)


def test_half_a_character_in_a_field_name_is_refused_too() -> None:
    connector = ODataConnector("https://e.example", transport=_Says('{"value":[{"\\ud800":1}]}'))
    with pytest.raises(ConnectorFailure) as exc:
        connector.sample("Kunden", 1)
    assert exc.value.code == "DAL.unreadable-answer"


def test_an_ordinary_answer_arrives_unchanged() -> None:
    row = {
        "name": "Größe 😀 \u2028", "n": 5, "x": 1.5, "ok": True, "leer": None,
        "adresse": {"ort": "Ulm", "tags": ["a", ["b", {"c": 1}]]},
    }  # fmt: skip
    connector = ODataConnector(
        "https://e.example", transport=_Says(json.dumps({"value": [row]}))
    )
    assert connector.sample("Kunden", 1) == [row]


# --- SQL: values of every kind -------------------------------------------------------

_BLOBS = [b"\xff\xfe", b"", b"Text", "Größe\n".encode(), b"\x00\x01", b"base64:AAAA", b"\x80" * 65]


def _blob_db(tmp_path: Path) -> str:
    url = f"sqlite:///{(tmp_path / 'erp.db').as_posix()}"
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE Kunden (id INTEGER PRIMARY KEY, name BLOB)"))
        for i, blob in enumerate(_BLOBS):
            conn.execute(text("INSERT INTO Kunden VALUES (:i, :b)"), {"i": i, "b": blob})
    engine.dispose()
    return url


def _bytes_of(value: object) -> bytes:
    """What a receiver does with the text of a binary value (the documented rule)."""

    assert isinstance(value, str)
    if value.startswith("base64:"):
        return base64.b64decode(value.removeprefix("base64:"), validate=True)
    return value.encode("utf-8")


def test_binary_values_travel_as_text_that_yields_the_same_bytes(tmp_path: Path) -> None:
    connector = SqlAlchemyConnector(create_engine(_blob_db(tmp_path)))
    for i, blob in enumerate(_BLOBS):
        value = connector.read("Kunden", i)["name"]
        assert _bytes_of(value) == blob
        assert connector.query("Kunden", {"id": i}) == [{"id": i, "name": value}]
        json.dumps(value).encode("utf-8")
    # Readable text in a binary column stays readable.
    assert connector.read("Kunden", 2)["name"] == "Text"
    assert connector.read("Kunden", 0)["name"] == "base64://4="


def test_the_sample_read_shows_long_binary_values_by_their_size(tmp_path: Path) -> None:
    rows = SqlAlchemyConnector(create_engine(_blob_db(tmp_path))).sample("Kunden", 100)
    assert [row["name"] for row in rows] == [
        "base64://4=", "", "Text", "Größe\n", "base64:AAE=", "base64:YmFzZTY0OkFBQUE=",
        "Binärdaten (65 Bytes)",
    ]  # fmt: skip


class _DriverType:
    """A value of a type only the driver knows (a range, a geometry ...)."""

    def __str__(self) -> str:
        return "[1,5)"


def _answering(value: object) -> SqlAlchemyConnector:
    """A SQL connector whose driver returns ``value`` in the column ``name``."""

    engine = create_engine("sqlite://")

    class _Cursor:
        description = (("name", None, None, None, None, None, None),)
        rowcount = 1

        def __init__(self) -> None:
            self.rows = [(value,)]

        def fetchall(self) -> list[tuple[object]]:
            rows, self.rows = self.rows, []
            return rows

        def fetchmany(self, size: int | None = None) -> list[tuple[object]]:
            return self.fetchall()

        def fetchone(self) -> tuple[object] | None:
            return self.rows.pop() if self.rows else None

        def close(self) -> None:
            pass

    @event.listens_for(engine, "do_execute")
    def _skip(cursor: object, statement: object, params: object, context: Any) -> bool:
        context.cursor = _Cursor()
        return True

    return SqlAlchemyConnector(engine)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (memoryview(b"\xff"), "base64:/w=="),
        (bytearray(b"ab"), "ab"),
        ([b"\xff", {"x": b"a"}], ["base64:/w==", {"x": "a"}]),
        (math.nan, "NaN"),
        (math.inf, "Infinity"),
        (-math.inf, "-Infinity"),
        (_DriverType(), "[1,5)"),
        ({1: "a"}, {"1": "a"}),
    ],
)
def test_values_of_every_type_can_be_sent_on(value: object, expected: object) -> None:
    for call in ("read", "query", "sample"):
        result = _CALLS[call](_answering(value))
        row = result if call == "read" else result[0]  # type: ignore[index]
        assert row == {"name": expected}, call
        json.dumps(row, allow_nan=False).encode("utf-8")


@pytest.mark.parametrize("value", ["\ud800", ["\ud800"], {"\ud800": 1}])
def test_a_text_that_cannot_be_written_is_a_named_failure(value: object) -> None:
    calls = ["read", "query", "sample"] + (["select_scalar"] if value == "\ud800" else [])
    for call in calls:
        with pytest.raises(ConnectorFailure) as exc:
            _CALLS[call](_answering(value))
        assert exc.value.code == "DAL.unreadable-answer", call


# --- SQL: failures of every kind ------------------------------------------------------


@pytest.mark.parametrize("call", _CALLS)
@pytest.mark.parametrize(
    "error",
    [
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "geheim"),
        RecursionError("geheim"),
        OverflowError("geheim"),
        OSError("geheim"),
        TypeError("geheim"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_whatever_the_driver_raises_is_a_named_failure(
    error: Exception, call: str, tmp_path: Path
) -> None:
    engine = create_engine(_blob_db(tmp_path))

    @event.listens_for(engine, "before_cursor_execute")
    def _fail(*_: object) -> None:
        raise error

    with pytest.raises(ConnectorFailure) as exc:
        _CALLS[call](SqlAlchemyConnector(engine))
    assert (exc.value.code, exc.value.params) == (
        "DAL.system-failed", {"error": type(error).__name__},
    )  # fmt: skip
    assert "geheim" not in str(exc.value)


def test_a_key_the_database_cannot_hold_is_a_named_failure(tmp_path: Path) -> None:
    connector = SqlAlchemyConnector(create_engine(_blob_db(tmp_path)))
    with pytest.raises(ConnectorFailure) as exc:
        connector.read("Kunden", 10**30)
    assert exc.value.code == "DAL.system-failed"


def test_a_missing_driver_is_a_named_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pymysql", None)  # type: ignore[arg-type]
    registry = ConnectionRegistry()
    registry.register(ConnectionConfig(connector_id="erp", url="mysql+pymysql://u:geheim@h/x"))
    with pytest.raises(ConnectorFailure) as exc:
        registry.test("erp")
    assert exc.value.code == "DAL.system-failed"
    assert "geheim" not in str(exc.value)


# --- the API ------------------------------------------------------------------------------


@pytest.fixture
def register() -> Iterator[Callable[[ConnectionConfig], TestClient]]:
    """Registers a connector ``pruefling`` at the API and removes it afterwards."""

    def _register(config: ConnectionConfig) -> TestClient:
        api_module._connections.register(config)
        return TestClient(api_module.app, raise_server_exceptions=False)

    yield _register
    api_module._connections._configs.pop("pruefling", None)
    api_module._connections._cache.pop("pruefling", None)


def _requests(client: TestClient) -> dict[str, Any]:
    base = "/v1/connectors/pruefling"
    return {
        "test": client.post(f"{base}/test"),
        "entities": client.get(f"{base}/entities"),
        "columns": client.get(f"{base}/columns", params={"entity": "Kunden"}),
        "sample-read": client.post(f"{base}/sample-read", json={"entity": "Kunden", "limit": 9}),
    }


def test_the_api_answers_502_with_a_code(
    register: Callable[[ConnectionConfig], TestClient],
) -> None:
    raw, _ = _BROKEN_BODIES["bad chunk"]
    with _raw_server(b"HTTP/1.1 503 Busy\r\n" + raw) as port:
        client = register(
            ConnectionConfig(
                connector_id="pruefling", kind=ConnectorKind.SAP, url=f"http://127.0.0.1:{port}"
            )
        )
        answers = _requests(client)
    for name, resp in answers.items():
        assert resp.status_code == 502, name
        assert resp.json()["detail"]["code"] == "DAL.http-status", name
        assert "fremder Text" not in resp.text


def test_the_api_shows_a_table_with_binary_values(
    register: Callable[[ConnectionConfig], TestClient], tmp_path: Path
) -> None:
    answers = _requests(
        register(ConnectionConfig(connector_id="pruefling", url=_blob_db(tmp_path)))
    )
    assert {name: r.status_code for name, r in answers.items()} == dict.fromkeys(answers, 200)
    assert answers["sample-read"].json()[0] == {"id": 0, "name": "base64://4="}
    assert answers["columns"].json()[1]["data_type"] is None  # not offered for a binding


@needs_node
def test_the_new_failures_are_worded_in_plain_german(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const say = (code, params) => describeError({ status: 502, detail: {
  message: "external system failed", code, params } }).title;
return {
  failed: say("DAL.system-failed", { error: "TimeoutError" }),
  unreadable: say("DAL.unreadable-answer", {}),
};
""",
        tmp_path,
    )
    assert "angebundene System" in res["failed"] and "TimeoutError" in res["failed"]
    assert "nicht verarbeiten" in res["unreadable"]
    assert "external system failed" not in "".join(res.values())


# --- run time: bound data of an automatic step ------------------------------------------


def _customers(tmp_path: Path, name: object) -> str:
    """A customer database as the external step reads it, with one given name."""

    url = _sqlite_url(tmp_path)
    _seed_customer_db(url)
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("UPDATE Kunde SET name = :n"), {"n": name})
    engine.dispose()
    return url


def test_a_worker_gets_a_binary_value_in_full(tmp_path: Path) -> None:
    blob = b"\xff\x00" * 5_000
    runtime, _iid, _instances = _runtime_with_dal(_customers(tmp_path, blob))
    [task] = runtime.fetch_and_lock("w1", ["erp"], lock_ms=10_000)
    record = task.input_variables["kunde"]
    assert isinstance(record, dict)
    assert _bytes_of(record["name"]) == blob
    json.loads(task.model_dump_json())  # can be answered, stored and pushed


def test_a_worker_learns_the_reason_of_a_failed_pre_fetch(tmp_path: Path) -> None:
    url = _customers(tmp_path, "x")
    engine = create_engine(url)
    with engine.begin() as conn:
        # A text column whose bytes are no text: the driver itself refuses it.
        conn.execute(text("UPDATE Kunde SET name = CAST(x'ff' AS TEXT)"))
    engine.dispose()
    runtime, _iid, _instances = _runtime_with_dal(url)
    with pytest.raises(ExternalTaskError) as exc:
        runtime.fetch_and_lock("w1", ["erp"], lock_ms=10_000)
    assert (exc.value.status, exc.value.code) == (502, "DAL.system-failed")
    assert exc.value.params is not None and set(exc.value.params) == {"error"}
