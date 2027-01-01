# SPDX-License-Identifier: BUSL-1.1
"""An address that is accepted can be sent to, whatever characters it has.

People write ``https://ziel.example/über uns``; a request line carries ASCII
without blanks. ``read_address`` gives the path as it is sent, so webhook,
push and OData targets with such an address are delivered -- also the ones
stored before. An address that needs nothing of this is sent as it is written.
"""

from __future__ import annotations

import http.server
import json
import socketserver
import string
import threading
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

import procworks.api as api_module
from procworks import outbox
from procworks.model import OutboxEntry, OutboxState, WebhookSubscription
from procworks.odata import ODataConnector
from procworks.outbox import WebhookError, build_push_endpoint_registry, resolve_target
from procworks.web_address import (
    UnreadableAddress,
    open_web_address,
    read_address,
    sendable_address,
)

client = TestClient(api_module.app, raise_server_exceptions=False)

_PATHS = {
    "/über uns": "/%C3%BCber%20uns",
    "/a b?frage=ja nein": "/a%20b?frage=ja%20nein",
    "?t=ä": "/?t=%C3%A4",
    "/例え/\U0001f600": "/%E4%BE%8B%E3%81%88/%F0%9F%98%80",
    "/x\u00a0y\x7f": "/x%C2%A0y%7F",
    # As written: nothing here needs encoding, and nothing is encoded twice.
    "/a%20b/%C3%BC?x=1%2B1&y=(a,b);z": "/a%20b/%C3%BC?x=1%2B1&y=(a,b);z",
    "/" + string.punctuation.replace("#", "").replace("?", ""): (
        "/" + string.punctuation.replace("#", "").replace("?", "")
    ),
    "/100%": "/100%",
    "/schluss  ": "/schluss",
}


class _Server(http.server.ThreadingHTTPServer):
    def server_bind(self) -> None:
        # HTTPServer would look up the name of its address; not needed here.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.socket.getsockname()[1]


@pytest.fixture
def receiver(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[int, list[tuple[str, str]]]]:
    """A local receiver: its port, and the path and ``Host`` of each request."""

    seen: list[tuple[str, str]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _answer(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.path, self.headers["Host"]))
            body = b'{"value": []}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _answer  # noqa: N815

        def log_message(self, *args: object) -> None:
            pass

    server = _Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(outbox, "_lookup", lambda host: ["127.0.0.1"])
    monkeypatch.setenv("PROCWORKS_WEBHOOK_ALLOWLIST", "ziel.example,例え.example,müller.example")
    try:
        yield server.server_port, seen
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(("written", "sent"), _PATHS.items(), ids=range(len(_PATHS)))
def test_a_webhook_is_delivered_as_accepted(
    written: str, sent: str, receiver: tuple[int, list[tuple[str, str]]]
) -> None:
    port, seen = receiver
    body = {"url": f"http://ziel.example:{port}{written}", "events": ["task.completed"]}
    looked = client.post("/v1/webhooks/preview", json={"url": body["url"]})
    assert (looked.status_code, looked.json()["allowed"]) == (200, True)
    created = client.post("/v1/webhooks", json=body)
    assert created.status_code == 201, created.text
    assert created.json()["url"] == body["url"]  # kept under the name it was given
    tried = client.post(f"/v1/webhooks/{created.json()['id']}/test")
    assert (tried.json()["ok"], tried.json()["error"]) == (True, None)
    assert seen == [(sent, f"ziel.example:{port}")]


@pytest.mark.parametrize(
    ("host", "named"),
    [("müller.example", "xn--mller-kva.example"), ("例え.example", "xn--r8jz45g.example")],
)
def test_a_server_name_in_any_script_is_announced_in_ascii(
    host: str, named: str, receiver: tuple[int, list[tuple[str, str]]]
) -> None:
    port, seen = receiver
    created = client.post(
        "/v1/webhooks", json={"url": f"http://{host}:{port}/x", "events": ["task.completed"]}
    )
    tried = client.post(f"/v1/webhooks/{created.json()['id']}/test").json()
    assert (tried["ok"], seen) == (True, [("/x", f"{named}:{port}")])


def test_a_stored_subscription_and_its_waiting_delivery_go_out(
    receiver: tuple[int, list[tuple[str, str]]]
) -> None:
    port, seen = receiver
    dispatcher = api_module._outbox
    url = f"http://ziel.example:{port}/über uns"
    dispatcher._store.put_subscription(
        WebhookSubscription(id="alt", url=url, events=["task.completed"], secret_ref="")
    )
    dispatcher._store.put_entry(
        OutboxEntry(
            id="ob_alt", subscription_id="alt", url=url, event_type="task.completed", attempts=2,
            delivery_id="evt_alt", state=OutboxState.FAILED,
        )
    )
    dispatcher.dispatch_pending()
    entry = dispatcher._store.get_entry("ob_alt")
    assert entry is not None and (entry.state, entry.url) == (OutboxState.DELIVERED, url)
    assert ("/%C3%BCber%20uns", f"ziel.example:{port}") in seen


def test_push_and_odata_from_the_configuration_are_sent_the_same_way(
    receiver: tuple[int, list[tuple[str, str]]], monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    port, seen = receiver
    url = f"http://127.0.0.1:{port}/ablage süd"
    monkeypatch.setenv("PROCWORKS_PUSH_ENDPOINTS", json.dumps({"erp": {"url": url}}))
    target = build_push_endpoint_registry().resolve("erp")
    assert not caplog.records
    pinned = resolve_target(target.url, allow_internal=True)
    assert outbox.UrllibTransport().post_pinned(pinned, b"{}", {}, 5) == 200

    ODataConnector(url + "/ ").sample("Kunden", 1)
    with open_web_address(url, timeout=5) as answer:
        assert answer.status == 200
    assert [path for path, _ in seen] == [
        "/ablage%20s%C3%BCd",
        "/ablage%20s%C3%BCd/Kunden?$top=1",
        "/ablage%20s%C3%BCd",
    ]


def test_an_address_for_the_wire() -> None:
    assert (
        sendable_address("HTTPS://例え.example:8443/a b?q=ü#teil")
        == "https://xn--r8jz45g.example:8443/a%20b?q=%C3%BC"
    )
    assert sendable_address("http://[2a00::1]:81/ä") == "http://[2a00::1]:81/%C3%A4"
    for kept in ("https://ziel.example/a%20b?x=1", "http://[::1", "ftp://x/", "", "https://a@b/c"):
        assert sendable_address(kept) == kept


def test_blanks_around_an_address_are_no_part_of_it() -> None:
    read = read_address(" https://ziel.example \n")
    assert (read.scheme, read.host, read.path) == ("https", "ziel.example", "")


@pytest.mark.parametrize("url", ["http://ziel.example/\ud800", "http://ziel.example/?q=\udfff"])
def test_half_a_character_is_unreadable(url: str) -> None:
    with pytest.raises(UnreadableAddress):
        read_address(url)
    with pytest.raises(WebhookError) as refused:
        resolve_target(url)
    assert (refused.value.status, refused.value.code) == (422, "WH.unreadable-address")
