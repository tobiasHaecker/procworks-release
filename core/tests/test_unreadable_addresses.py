# SPDX-License-Identifier: BUSL-1.1
"""An address that cannot be read is a refused input, wherever it comes from.

``read_address`` takes every address apart. What it cannot read is answered
with a reason code (webhook, dry run, connector endpoints) or ends the start
with a message naming the setting and the reason (push endpoints, OData
services, the identity provider's keys) -- before any name is looked up and
without a connection.
"""

from __future__ import annotations

import json
import re
import socket
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from web_source import app_js_source

import procworks.api as api_module
from procworks import outbox
from procworks.connections import ConnectionConfig, ConnectionRegistry, build_connection_registry
from procworks.dal import DataAccessError
from procworks.model import ConnectorKind
from procworks.odata import _origin
from procworks.outbox import PushEndpointError, WebhookError, build_push_endpoint_registry
from procworks.web_address import UnreadableAddress, check_web_address, read_address

_UNREADABLE = "WH.unreadable-address"

#: Address -> the reason it is refused with. No name is looked up for any of them.
_REFUSED = {
    # brackets
    "http://[::1": _UNREADABLE,
    "http://::1]/": _UNREADABLE,
    "http://[2a00::1]]/": _UNREADABLE,
    "http://[[2a00::1]/": _UNREADABLE,
    "http://[127.0.0.1]/": _UNREADABLE,
    "http://[name.example]/": _UNREADABLE,
    "http://[v1.x]/": _UNREADABLE,
    "http://[]/": _UNREADABLE,
    "http://[::1]x/": _UNREADABLE,
    "http://x[::1]/": _UNREADABLE,
    # parts of the name
    "http://a..b.invalid/": _UNREADABLE,
    "http://.invalid/": _UNREADABLE,
    "http://a.invalid../": _UNREADABLE,
    "http://" + "a" * 64 + ".invalid/": _UNREADABLE,
    "http://" + "ü" * 70 + ".invalid/": _UNREADABLE,
    "http://" + "abc." * 70 + "invalid/": _UNREADABLE,
    # characters no name has
    "http://a b.invalid/": _UNREADABLE,
    "http://a%20b.invalid/": _UNREADABLE,
    "http://a%00b.invalid/": _UNREADABLE,
    "http://a\x01b.invalid/": _UNREADABLE,
    "http://a\x7fb.invalid/": _UNREADABLE,
    "http://a\u00a0b.invalid/": _UNREADABLE,
    "http://a\u200eb.invalid/": _UNREADABLE,
    "http://a\\b.invalid/": _UNREADABLE,
    'http://a"b.invalid/': _UNREADABLE,
    "http://<a>.invalid/": _UNREADABLE,
    "http://a℀b.invalid/": _UNREADABLE,
    "http://\u2100/": _UNREADABLE,
    "http://\u00ad/": _UNREADABLE,
    # readable, and refused by the policy as before
    "http:///x": "WH.no-host",
    "http://": "WH.no-host",
    "http://:80/": "WH.no-host",
    "http:": "WH.no-host",
    "http:name.example": "WH.no-host",
    "": "WH.scheme",
    "name.example/x": "WH.scheme",
    "//name.example/": "WH.scheme",
    "ftp://name.example/": "WH.scheme",
    "http://name.example:0/": "WH.port",
    "http://name.example:65536/": "WH.port",
    "http://name.example:-1/": "WH.port",
    "http://name.example:٣/": "WH.port",
    "http://name.example:80:80/": "WH.port",
    "http://name.example:x/": "WH.port",
    "http://user@name.example/": "WH.credentials",
    "http://user:geheim@name.example/": "WH.credentials",
    "http://:geheim@name.example/": "WH.credentials",
    "http://name.example\\@10.0.0.5/": "WH.credentials",
}
_REFUSED_PAIRS = [pytest.param(u, c, id=ascii(u)[1:40]) for u, c in _REFUSED.items()]
_UNREADABLE_ONES = [p for p in _REFUSED_PAIRS if p.values[1] == _UNREADABLE]


@pytest.fixture(autouse=True)
def asked(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Neither a name is looked up nor a connection opened."""

    for name in ("WEBHOOK_ALLOWLIST", "EGRESS_DENY", "EGRESS_REQUIRE_HTTPS"):
        monkeypatch.delenv(f"PROCWORKS_{name}", raising=False)
    names: list[str] = []

    def lookup(host: str) -> list[str]:
        names.append(host)
        return ["93.184.216.34"]

    def connect(*args: object, **kwargs: object) -> socket.socket:
        raise AssertionError("no connection is opened")

    monkeypatch.setattr(outbox, "_lookup", lookup)
    monkeypatch.setattr(socket, "create_connection", connect)
    yield names


@pytest.fixture
def client() -> TestClient:
    return TestClient(api_module.app, raise_server_exceptions=False)


# --- webhooks and the dry run ------------------------------------------------


@pytest.mark.parametrize(("url", "code"), _REFUSED_PAIRS)
def test_a_webhook_with_such_an_address_is_refused(
    client: TestClient, asked: list[str], url: str, code: str
) -> None:
    answer = client.post("/v1/webhooks", json={"url": url, "events": ["instance.started"]})
    assert (answer.status_code, answer.json()["detail"]["code"]) == (422, code)
    assert "geheim" not in answer.text
    assert asked == []


@pytest.mark.parametrize("locked", ["", "1"])
@pytest.mark.parametrize(("url", "code"), _REFUSED_PAIRS)
def test_the_dry_run_says_the_same_also_under_the_lockdown(
    client: TestClient,
    asked: list[str],
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    code: str,
    locked: str,
) -> None:
    monkeypatch.setenv("PROCWORKS_EGRESS_DENY", locked)
    answer = client.post("/v1/webhooks/preview", json={"url": url, "event": "instance.started"})
    assert answer.status_code == 200
    preview = answer.json()
    assert (preview["allowed"], preview["reason_code"]) == (False, code)
    assert preview["would_send"] is False
    assert asked == []


def test_the_lockdown_answers_before_the_address_is_read(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PROCWORKS_EGRESS_DENY", "1")
    answer = client.post(
        "/v1/webhooks", json={"url": "http://[::1", "events": ["instance.started"]}
    )
    assert (answer.status_code, answer.json()["detail"]["code"]) == (403, "WH.egress-locked")


@pytest.mark.parametrize(
    ("url", "host", "port", "path"),
    [
        ("https://hooks.example.com/pw", "hooks.example.com", 443, "/pw"),
        ("HTTP://Hooks.Example.COM", "hooks.example.com", 80, "/"),
        ("https://hooks.example.com./x?a=1&b=2", "hooks.example.com.", 443, "/x?a=1&b=2"),
        ("https://hooks.example.com/x;v=1?a", "hooks.example.com", 443, "/x;v=1?a"),
        ("https://my_host-1.example:8443/", "my_host-1.example", 8443, "/"),
        ("https://name.example:/", "name.example", 443, "/"),
        ("https://müller.example/", "müller.example", 443, "/"),
        ("https://" + "a" * 63 + ".example/", "a" * 63 + ".example", 443, "/"),
        ("https://例え.テスト/", "例え.テスト", 443, "/"),
        ("https://93.184.216.34:81/", "93.184.216.34", 81, "/"),
        ("https://[2606:4700::1111]:444/x", "2606:4700::1111", 444, "/x"),
    ],
)
def test_ordinary_addresses_are_read_as_written(
    asked: list[str], url: str, host: str, port: int, path: str
) -> None:
    target = outbox.resolve_target(url)
    assert (target.host, target.port, target.path) == (host, port, path)
    assert asked == [host]


def test_the_reason_never_repeats_the_address() -> None:
    for param in _UNREADABLE_ONES:
        with pytest.raises(UnreadableAddress) as refused:
            read_address(str(param.values[0]))
        assert "invalid" not in str(refused.value)
        assert "://" not in str(refused.value)


# --- connector endpoints -----------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "test", None),
        ("GET", "entities", None),
        ("GET", "columns?entity=Kunden", None),
        ("POST", "sample-read", {"entity": "Kunden"}),
    ],
)
@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("http://[127.0.0.1]/geheim", _UNREADABLE),
        ("https://a..b.invalid/geheim", _UNREADABLE),
        ("ftp://name.example/geheim", "WH.scheme"),
    ],
)
def test_a_connector_with_such_an_address_answers_with_the_reason(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    asked: list[str],
    method: str,
    path: str,
    body: dict[str, Any] | None,
    url: str,
    reason: str,
) -> None:
    registry = ConnectionRegistry()
    registry.register(ConnectionConfig(connector_id="erp", kind=ConnectorKind.SAP, url=url))
    monkeypatch.setattr(api_module, "_connections", registry)
    answer = client.request(method, f"/v1/connectors/erp/{path}", json=body)
    detail = answer.json()["detail"]
    assert (answer.status_code, detail["code"]) == (422, "DAL.unusable-address")
    assert detail["params"] == {"reason": reason}
    assert "geheim" not in answer.text and asked == []


def test_an_unreadable_redirect_has_no_origin() -> None:
    assert _origin("https://[::1") is None
    assert _origin("https://ERP.example/x") == ("https", "erp.example", 443)
    assert _origin("https://erp.example:x/") == ("https", "erp.example", None)


# --- configuration: the start ends with a message ----------------------------


@pytest.mark.parametrize(("url", "code"), _UNREADABLE_ONES)
def test_a_push_endpoint_with_such_an_address_ends_the_start(
    monkeypatch: pytest.MonkeyPatch, url: str, code: str
) -> None:
    monkeypatch.setenv("PROCWORKS_PUSH_ENDPOINTS", json.dumps({"werkzeug": {"url": url}}))
    with pytest.raises(PushEndpointError) as refused:
        build_push_endpoint_registry()
    message = str(refused.value)
    assert "PROCWORKS_PUSH_ENDPOINTS" in message and "'werkzeug'" in message
    assert "cannot be read: " in message and url not in message
    # Nothing is chained: the error of the library quotes the address.
    assert refused.value.__cause__ is None
    with pytest.raises(WebhookError) as same:
        outbox.resolve_target(url, allow_internal=True, pin=False)
    assert same.value.code == code


@pytest.mark.parametrize("kind", ["SAP", "DYNAMICS_365"])
@pytest.mark.parametrize("url", ["http://[::1/o", "${ERP_URL}", "https://a..b.invalid/o"])
def test_an_odata_service_with_such_an_address_ends_the_start(
    monkeypatch: pytest.MonkeyPatch, kind: str, url: str
) -> None:
    monkeypatch.setenv("ERP_URL", "https://[geheim]/o")
    entry = {"connector_id": "erp", "kind": kind, "url": url}
    monkeypatch.setenv("PROCWORKS_CONNECTIONS", json.dumps([entry]))
    with pytest.raises(DataAccessError) as refused:
        build_connection_registry()
    message = str(refused.value)
    assert "PROCWORKS_CONNECTIONS" in message and "'erp'" in message
    assert "cannot be read: " in message and "geheim" not in message


def test_other_connections_start_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ERP_FEHLT", raising=False)
    entries = [
        {"connector_id": "spaeter", "kind": "SAP", "url": "https://${ERP_FEHLT}/o"},
        {"connector_id": "gut", "kind": "SAP", "url": "https://erp.example/o"},
        {"connector_id": "db", "kind": "MS_SQL", "url": "mssql+pyodbc://u:p@[x/db"},
    ]
    monkeypatch.setenv("PROCWORKS_CONNECTIONS", json.dumps(entries))
    assert [c.connector_id for c in build_connection_registry().configs()] == [
        "spaeter", "gut", "db",
    ]  # fmt: skip


@pytest.mark.parametrize("url", ["https://a..b.invalid/k", "https://[::1/k", "https://a b/k"])
def test_the_key_address_of_the_login_is_read_the_same_way(url: str) -> None:
    with pytest.raises(ValueError, match="PROCWORKS_JWT_JWKS_URL"):
        check_web_address("PROCWORKS_JWT_JWKS_URL", url, content="the keys")


# --- the client words the new reasons ----------------------------------------


@pytest.mark.parametrize("code", [_UNREADABLE, "DAL.unusable-address"])
def test_the_client_has_a_text_for_the_reason(code: str) -> None:
    assert re.search(rf'^  "{re.escape(code)}": ', app_js_source(), re.M)
