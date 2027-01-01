# SPDX-License-Identifier: BUSL-1.1
"""What the OData connector sends, where it sends it, and what it says on failure.

The address of an OData system comes from the server configuration; the
entity and the key of a request come from the model and from case data.
Promises:

* **The request, and the bearer token with it, reaches the configured origin
  only.** A redirect to another origin (scheme, host or port) is never
  followed. A redirect within the same origin is followed for reads only; a
  write is never redirected.
* **A key cannot change the path.** It travels percent-encoded inside its
  OData literal: ``/``, ``?``, ``#``, blanks and non-ASCII characters stay
  part of the key.
* **Every request passes the central outbound check** of the server
  (operator-configured target: internal addresses allowed, the outbound
  lockdown honoured), whatever transport is used.
* **A failure names no address and no foreign text.** The answer carries the
  method, the status and a reason code; the configured address (which may
  hold resolved secrets) and the external system's own text go to the server
  log only, the token nowhere.
* **Every failure is a** :class:`DataAccessError` -- also an answer that is no
  JSON, an address that cannot be sent, an answer beyond the size limit.
"""

from __future__ import annotations

import http.server
import json
import logging
import socketserver
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from web_vm import needs_node, run_app_js

import procworks.api as api_module
import procworks.odata as odata_module
import procworks.outbox as outbox_module
from procworks import (
    ConnectionConfig,
    ConnectorKind,
    DataAccessError,
    DataType,
    FilterOperator,
    ODataConnector,
    QueryFilter,
    SqlSelectBinding,
    SqlWriteBinding,
)
from procworks.dal import ConnectorFailure

_BASE = "https://erp.intern.example/odata"
_SECRET_PATH = "sv-geheim-456"
_TOKEN = "tok-geheim-123"

Answer = tuple[int, dict[str, str], bytes]


class _FakeTransport:
    """Records requests and answers from a queue (default: an empty list)."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self._responses: list[tuple[int, str]] = []

    def push(self, text: str, status: int = 200) -> None:
        self._responses.append((status, text))

    def request(self, method, url, *, headers, body, timeout):  # type: ignore[no-untyped-def]
        self.calls.append({"method": method, "url": url, "headers": dict(headers), "body": body})
        if self._responses:
            return self._responses.pop(0)
        return (200, json.dumps({"value": []}))


class _LocalServer(http.server.HTTPServer):
    def server_bind(self) -> None:
        # HTTPServer would look up the name of its address (a reverse lookup
        # at the resolver of the machine); not needed here.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.socket.getsockname()[1]


@contextmanager
def _server(answer: Callable[[str, str], Answer]) -> Iterator[tuple[int, list[dict[str, str]]]]:
    """A local HTTP server; yields its port and the list of requests it saw.

    :param answer: ``(method, path) -> (status, headers, body)``.
    """

    seen: list[dict[str, str]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            seen.append({
                "method": self.command,
                "path": self.path,
                "authorization": self.headers.get("Authorization", ""),
            })
            status, headers, body = answer(self.command, self.path)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_PATCH = _handle  # noqa: N815

        def log_message(self, *args: object) -> None:
            pass

    server = _LocalServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_port, seen
    finally:
        server.shutdown()
        server.server_close()


def _json(payload: object) -> Answer:
    return 200, {"Content-Type": "application/json"}, json.dumps(payload).encode()


def _write_binding() -> SqlWriteBinding:
    return SqlWriteBinding(
        connector_id="erp",
        entity="Kunden",
        column="status",
        column_type=DataType.STRING,
        filters=[
            QueryFilter(column="nr", column_type=DataType.STRING,
                        operator=FilterOperator.EQ, key_element_id="kunde")
        ],
        unique_column="nr",
    )


# --- redirects ----------------------------------------------------------------


def test_a_redirect_to_another_origin_is_not_followed() -> None:
    with _server(lambda method, path: _json({"nr": "K1"})) as (other_port, other_seen):
        def redirecting(method: str, path: str) -> Answer:
            return 302, {"Location": f"http://127.0.0.1:{other_port}/fremd"}, b""

        with _server(redirecting) as (port, seen):
            connector = ODataConnector(f"http://127.0.0.1:{port}/odata", token=_TOKEN)
            with pytest.raises(ConnectorFailure) as exc:
                connector.read("Kunden", "K1")

    assert exc.value.code == "DAL.redirect"
    assert exc.value.params == {"status": "302"}
    assert other_seen == []  # nothing was sent to the other origin
    assert [call["path"] for call in seen] == ["/odata/Kunden('K1')"]
    assert str(other_port) not in str(exc.value) and "fremd" not in str(exc.value)


def test_a_redirect_within_the_same_origin_is_followed_for_a_read() -> None:
    def answer(method: str, path: str) -> Answer:
        if path.startswith("/odata/v2/"):
            return _json({"nr": "K1", "name": "Acme"})
        return 301, {"Location": "/odata/v2/Kunden('K1')"}, b""

    with _server(answer) as (port, seen):
        record = ODataConnector(f"http://127.0.0.1:{port}/odata", token=_TOKEN).read(
            "Kunden", "K1"
        )

    assert record == {"nr": "K1", "name": "Acme"}
    assert [call["path"] for call in seen] == ["/odata/Kunden('K1')", "/odata/v2/Kunden('K1')"]
    assert {call["authorization"] for call in seen} == {f"Bearer {_TOKEN}"}


def test_a_write_is_never_redirected() -> None:
    def answer(method: str, path: str) -> Answer:
        return 307, {"Location": "/odata/v2/Kunden('K1')"}, b""

    with _server(answer) as (port, seen):
        connector = ODataConnector(f"http://127.0.0.1:{port}/odata", token=_TOKEN)
        with pytest.raises(ConnectorFailure) as exc:
            connector.update_scalar(_write_binding(), "zu", {"kunde": "K1"})

    assert exc.value.code == "DAL.redirect"
    assert [(call["method"], call["path"]) for call in seen] == [("PATCH", "/odata/Kunden('K1')")]


def test_a_redirect_from_a_fake_transport_status_is_a_failure_too() -> None:
    """Whatever transport is used: a 3xx is never taken for an answer."""

    transport = _FakeTransport()
    transport.push("<html>moved</html>", status=302)

    with pytest.raises(ConnectorFailure) as exc:
        ODataConnector(_BASE, transport=transport).read("Kunden", "K1")

    assert exc.value.code == "DAL.redirect"


# --- the key stays a key --------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("A-1", "Kunden('A-1')"),
        ("K_1.x~y", "Kunden('K_1.x~y')"),
        (42, "Kunden(42)"),
        (-7, "Kunden(-7)"),
        (4.5, "Kunden(4.5)"),
        (True, "Kunden(true)"),
        ("O'Brien", "Kunden('O''Brien')"),
    ],
)
def test_an_ordinary_key_is_addressed_as_before(key: object, expected: str) -> None:
    transport = _FakeTransport()
    transport.push(json.dumps({"nr": "x"}))

    ODataConnector(_BASE, transport=transport).read("Kunden", key)

    assert transport.calls[0]["url"] == f"{_BASE}/{expected}"


@pytest.mark.parametrize(
    "key",
    [
        "a/../b?x#y",
        "a')/../../b/c?d=1&e=('",
        "a b",
        "a#b",
        "50%",
        "Müller & Söhne",
        "zeile\r\nX-Zweite: 1",
        "../../$metadata",
    ],
)
def test_a_key_from_case_data_cannot_change_the_path(key: str) -> None:
    transport = _FakeTransport()
    transport.push(json.dumps({"nr": "x"}))
    transport.push("", status=204)
    connector = ODataConnector(_BASE, transport=transport)

    connector.read("Kunden", key)
    connector.update_scalar(_write_binding(), "zu", {"kunde": key})

    literal = "'" + key.replace("'", "''") + "'"
    for call in transport.calls:
        url = str(call["url"])
        tail = url[len(_BASE) + 1:]
        assert url.startswith(_BASE + "/Kunden(") and tail.endswith(")")
        # Nothing in the key part can end the path, start a query or a fragment.
        assert not set(tail) & set("/?#& \r\n"), tail
        assert tail.isascii()
        assert unquote(tail) == f"Kunden({literal})"


def test_a_key_with_blanks_and_umlauts_reaches_the_system() -> None:
    """Such a key is sent like any other, percent-encoded as UTF-8."""

    with _server(lambda method, path: _json({"nr": "x"})) as (port, seen):
        connector = ODataConnector(f"http://127.0.0.1:{port}/odata")
        connector.read("Kunden", "a b")
        connector.read("Kunden", "Müller/../x?y")

    assert [call["path"] for call in seen] == [
        "/odata/Kunden('a%20b')",
        "/odata/Kunden('M%C3%BCller%2F..%2Fx%3Fy')",
    ]


# --- what a failure says ------------------------------------------------------


def _failing_connector(status: int, text: str) -> tuple[ODataConnector, _FakeTransport]:
    transport = _FakeTransport()
    transport.push(text, status=status)
    base = f"https://erp.intern.example/odata/{_SECRET_PATH}"
    return ODataConnector(base, transport=transport, token=_TOKEN), transport


def test_an_error_status_names_method_and_status_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    foreign = '{"error":"interner Fehlertext: db=prod-sql-07 user=svc_erp token=' + _TOKEN + '"}'
    connector, _ = _failing_connector(500, foreign)

    with caplog.at_level(logging.WARNING, logger="procworks.odata"):
        with pytest.raises(ConnectorFailure) as exc:
            connector.columns("Kaputt")

    message = str(exc.value)
    assert exc.value.code == "DAL.http-status"
    assert exc.value.params == {"status": "500"}
    assert "GET" in message and "500" in message
    for secret in (_SECRET_PATH, "erp.intern.example", "prod-sql-07", "svc_erp", _TOKEN):
        assert secret not in message, secret
    # The server log has what an operator needs -- the resource and the
    # external system's text -- but neither the configured address nor the token.
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "Kaputt" in logged and "500" in logged and "prod-sql-07" in logged
    assert _SECRET_PATH not in logged and "erp.intern.example" not in logged
    assert _TOKEN not in logged


def test_foreign_text_stays_within_its_log_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    connector, _ = _failing_connector(500, "kaputt\r\n2026-01-01 ERROR gefaelscht\x1b[31m")

    with caplog.at_level(logging.WARNING, logger="procworks.odata"):
        with pytest.raises(DataAccessError):
            connector.read("Kunden", "K1")

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "\r" not in logged and "\n" not in logged.strip("\n") and "\x1b" not in logged


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("get", "/v1/connectors/erp_od/columns?entity=Kaputt", None),
        ("post", "/v1/connectors/erp_od/sample-read", {"entity": "Kaputt"}),
        ("get", "/v1/connectors/erp_od/entities", None),
        ("post", "/v1/connectors/erp_od/test", None),
    ],
    ids=["columns", "sample-read", "entities", "test"],
)
def test_the_api_answers_502_with_a_reason_and_without_address_or_foreign_text(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str, body: object
) -> None:
    foreign = b'{"error":"interner Fehlertext des Fremdsystems: db=prod-sql-07 user=svc_erp"}'
    monkeypatch.setenv("ERP_TOKEN", _TOKEN)

    with _server(lambda m, p: (500, {}, foreign)) as (port, _seen):
        api_module._connections.register(
            ConnectionConfig(
                connector_id="erp_od",
                kind=ConnectorKind.SAP,
                url=f"http://127.0.0.1:{port}/odata/{_SECRET_PATH}",
                token_env="ERP_TOKEN",
            )
        )
        try:
            client = TestClient(api_module.app)
            response = client.get(path) if method == "get" else client.post(path, json=body)
        finally:
            api_module._connections._configs.pop("erp_od", None)
            api_module._connections._cache.pop("erp_od", None)

    assert response.status_code == 502, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "DAL.http-status"
    assert detail["params"] == {"status": "500"}
    for secret in (_SECRET_PATH, "127.0.0.1", str(port), "prod-sql-07", "svc_erp", _TOKEN):
        assert secret not in response.text, secret


# --- every failure is a connector failure -------------------------------------


def test_an_answer_that_is_no_json_is_a_connector_failure() -> None:
    for call in (
        lambda c: c.read("Kunden", "K1"),
        lambda c: c.query("Kunden", {}),
        lambda c: c.columns("Kunden"),
        lambda c: c.entities(),
    ):
        transport = _FakeTransport()
        transport.push("<html>Anmeldung erforderlich</html>")
        with pytest.raises(DataAccessError, match="unexpected OData response") as exc:
            call(ODataConnector(_BASE, transport=transport))
        assert "Anmeldung" not in str(exc.value)


def test_a_count_that_is_no_number_is_a_connector_failure() -> None:
    from procworks import AggregateKind, Cardinality

    transport = _FakeTransport()
    transport.push("viele")
    binding = SqlSelectBinding(
        connector_id="erp", entity="Kunden", column="nr", column_type=DataType.INTEGER,
        filters=[], aggregate=AggregateKind.COUNT, cardinality=Cardinality.AGGREGATE,
    )

    with pytest.raises(DataAccessError, match="unexpected OData response"):
        ODataConnector(_BASE, transport=transport).select_scalar(binding, {})


@pytest.mark.parametrize(
    ("base", "reason"),
    [
        ("ftp://erp.intern.example/odata", "WH.scheme"),
        ("file:///etc/passwd", "WH.scheme"),
        ("https://user:geheim@erp.intern.example/odata", "WH.credentials"),
        ("https:///odata", "WH.no-host"),
    ],
)
def test_an_address_that_is_no_plain_http_address_is_refused_before_sending(
    base: str, reason: str
) -> None:
    transport = _FakeTransport()

    with pytest.raises(DataAccessError) as exc:
        ODataConnector(base, transport=transport).read("Kunden", "K1")

    assert reason in str(exc.value)
    assert "geheim" not in str(exc.value) and "erp.intern" not in str(exc.value)
    assert transport.calls == []


def test_an_address_the_http_client_cannot_send_is_a_connector_failure() -> None:
    # The connector encodes blanks before; the transport alone still answers for them.
    with pytest.raises(ConnectorFailure) as exc:
        odata_module.UrllibHttpTransport().request(
            "GET", "http://127.0.0.1:9/od ata/" + _SECRET_PATH, headers={}, body=None, timeout=5
        )

    assert "external system failed (InvalidURL)" in str(exc.value)
    assert _SECRET_PATH not in str(exc.value)


def test_an_answer_beyond_the_size_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(odata_module, "MAX_RESPONSE_BYTES", 1000)
    rows = {"value": [{"nr": str(n), "name": "x" * 50} for n in range(40)]}

    with _server(lambda method, path: _json(rows)) as (port, _seen):
        connector = ODataConnector(f"http://127.0.0.1:{port}/odata")
        with pytest.raises(ConnectorFailure) as exc:
            connector.query("Kunden", {})

    assert exc.value.code == "DAL.response-too-large"
    assert exc.value.params == {"limit": "1000"}


def test_an_answer_at_the_size_limit_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    body = json.dumps({"value": [{"nr": "1"}]}).encode()
    monkeypatch.setattr(odata_module, "MAX_RESPONSE_BYTES", len(body))

    with _server(lambda method, path: (200, {}, body)) as (port, _seen):
        rows = ODataConnector(f"http://127.0.0.1:{port}/odata").query("Kunden", {})

    assert rows == [{"nr": "1"}]


# --- the central outbound check -----------------------------------------------


def test_the_outbound_lockdown_stops_every_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROCWORKS_EGRESS_DENY", "1")
    transport = _FakeTransport()
    connector = ODataConnector(_BASE, transport=transport, token=_TOKEN)

    for call in (
        lambda: connector.read("Kunden", "K1"),
        lambda: connector.query("Kunden", {}),
        lambda: connector.columns("Kunden"),
        lambda: connector.entities(),
        lambda: connector.ping(),
        lambda: connector.update_scalar(_write_binding(), "zu", {"kunde": "K1"}),
        lambda: connector.write("Kunden", "K1", {"status": "zu"}),
    ):
        with pytest.raises(ConnectorFailure) as exc:
            call()
        assert exc.value.code == "DAL.egress-locked"
    assert transport.calls == []


def test_an_internal_system_is_reached_without_a_name_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The address is the operator's: internal targets are the normal case, and
    the check costs no name resolution."""

    def no_lookup(host: str) -> list[str]:
        raise AssertionError(f"name lookup for {host}")

    monkeypatch.setattr(outbox_module, "_lookup", no_lookup)
    monkeypatch.setenv("PROCWORKS_WEBHOOK_ALLOWLIST", "hooks.example.com")
    for base in ("http://10.0.0.5/odata", "https://sap.intern/sap/opu/odata", _BASE):
        transport = _FakeTransport()
        transport.push(json.dumps({"nr": "K1"}))

        assert ODataConnector(base, transport=transport).read("Kunden", "K1") == {"nr": "K1"}
        assert len(transport.calls) == 1


# --- the wording in the web client ----------------------------------------------


@needs_node
def test_the_failures_are_worded_in_plain_german(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const say = (code, params) => describeError({ status: 502, detail: {
  message: "OData GET failed", code, params } }).title;
return {
  redirect: say("DAL.redirect", { status: "302" }),
  status: say("DAL.http-status", { status: "500" }),
  locked: say("DAL.egress-locked", {}),
  large: say("DAL.response-too-large", { limit: "8388608" }),
};
""",
        tmp_path,
    )

    assert "Weiterleitung" in res["redirect"] and "302" in res["redirect"]
    assert "endgültige Adresse" in res["redirect"]  # what to do
    assert "HTTP 500" in res["status"] and "Server-Protokoll" in res["status"]
    assert "gesperrt" in res["locked"]
    assert "8 MiB" in res["large"] and "Filter" in res["large"]
    for text in res.values():
        assert "OData GET failed" not in text
