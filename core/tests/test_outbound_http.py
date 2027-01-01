# SPDX-License-Identifier: BUSL-1.1
"""Outbound connections by ``http``: permitted, made visible, and refusable.

* **Signing keys of the identity provider** come from a web address only. The
  start refuses anything else, a redirect never leads to another scheme or
  from ``https`` to ``http``, and ``http`` to another machine is noted once.
* **Licence claims** follow the same rule while licensing is in force; without
  it the setting is never read and never keeps a server from starting.
* **``PROCWORKS_EGRESS_REQUIRE_HTTPS``** makes the one target check refuse
  ``http`` targets: webhooks, pushes and OData addresses. Off by default;
  nothing changes for an installation that does not set it.
"""

from __future__ import annotations

import ast
import json
import re
import threading
from collections.abc import Iterator
from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

import pytest
from fastapi.testclient import TestClient
from web_vm import needs_node, run_app_js

import procworks.api as api_module
import procworks.auth_jwt as auth_jwt_module
import procworks.outbox as outbox_module
import procworks.web_address as web_address_module
from procworks.auth_jwt import JwtAuthBackend
from procworks.dal import ConnectorFailure
from procworks.integration_runtime import UndeliverablePush
from procworks.licensing import InMemoryLicenseStore, LicenseManager
from procworks.model import ServiceBinding
from procworks.odata import ODataConnector
from procworks.outbox import (
    OutboxDispatcher,
    OutboxState,
    PinnedTarget,
    PushEndpointRegistry,
    WebhookError,
    build_push_endpoint_registry,
    check_egress_switch,
    preview_delivery,
    resolve_target,
)
from procworks.store import InMemoryWebhookStore

_JWKS = "PROCWORKS_JWT_JWKS_URL"
_SWITCH = "PROCWORKS_EGRESS_REQUIRE_HTTPS"
client = TestClient(api_module.app)


def _backend(url: str) -> JwtAuthBackend:
    return JwtAuthBackend(issuer="iss", audience="aud", jwks_url=url)


# --- the key address at the start ------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    ["file:///etc/keys.json", "ftp://idp.example/keys", "data:application/json,{}",
     "idp.example/keys", "/etc/keys.json", "https://", "https:///keys", "http://[::1/keys"],
)
def test_the_start_refuses_a_key_address_that_is_no_web_address(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("PROCWORKS_JWT_ISSUER", "iss")
    monkeypatch.setenv("PROCWORKS_JWT_AUDIENCE", "aud")
    monkeypatch.delenv("PROCWORKS_JWT_HS256_SECRET", raising=False)
    monkeypatch.setenv(_JWKS, url)

    with pytest.raises(ValueError) as refused:
        JwtAuthBackend.from_env()

    message = str(refused.value)
    assert message.startswith(f"Invalid {_JWKS}")
    assert re.search(r"does not begin with|names no server|cannot be read", message)
    assert "keys" not in message  # of the address: scheme and server at most
    assert "https://<host>/" in message and "http://<host>/" in message


@pytest.mark.parametrize("start", ["ftp://", ""])
def test_the_message_never_shows_credentials_of_the_address(start: str) -> None:
    with pytest.raises(ValueError) as refused:
        _backend(f"{start}konto:geheim@idp.example/keys")

    assert "does not begin with https://" in str(refused.value)
    assert "geheim" not in str(refused.value) and "konto" not in str(refused.value)


@pytest.mark.parametrize("url", ["http://idp.intern/keys", "http://10.0.0.5:8080/keys",
                                 "HTTP://localhost.example/keys"])
def test_http_to_another_machine_is_permitted_and_noted_once(
    caplog: pytest.LogCaptureFixture, url: str
) -> None:
    pytest.importorskip("cryptography")
    with caplog.at_level("WARNING", logger="procworks.web_address"):
        _backend(url)

    [warning] = [r for r in caplog.records if _JWKS in r.getMessage()]
    assert "without transport protection" in warning.getMessage()


@pytest.mark.parametrize("url", ["https://idp.example/keys", "http://localhost:8080/keys",
                                 "http://127.0.0.1/keys", "http://[::1]:8080/keys"])
def test_https_and_the_own_machine_are_not_worth_a_note(
    caplog: pytest.LogCaptureFixture, url: str
) -> None:
    pytest.importorskip("cryptography")
    with caplog.at_level("WARNING", logger="procworks.web_address"):
        _backend(url)

    assert _JWKS not in caplog.text


# --- redirects of the key address ------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "target", "followed"),
    [
        ("https://idp/keys", "https://login/keys", True),
        ("http://idp/keys", "https://idp/keys", True),
        ("http://idp/keys", "http://idp/v2/keys", True),
        ("https://idp/keys", "http://idp/keys", False),
        ("https://idp/keys", "ftp://idp/keys", False),
        ("http://idp/keys", "ftp://idp/keys", False),
        ("http://idp/keys", "file:///etc/keys", False),
    ],
)
def test_a_redirect_keeps_the_protection_of_the_address(
    source: str, target: str, followed: bool
) -> None:
    follow_up = web_address_module._WebRedirectsOnly().redirect_request(
        Request(source), BytesIO(), 302, "Found", Message(), target  # type: ignore[arg-type]
    )

    assert (follow_up is not None) is followed
    if follow_up is not None:
        assert follow_up.full_url == target


class _Quiet(HTTPServer):
    """A local server that never asks for the name of the machine."""

    def server_bind(self) -> None:
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name, self.server_port = "localhost", self.server_address[1]


@pytest.fixture
def provider() -> Iterator[str]:
    """An identity provider on this machine: ``/keys`` answers, ``/moved``
    redirects to it, ``/away`` redirects to another scheme."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            goal = {
                "/moved": "/keys",
                "/claim-moved": "/claim",
                "/away": "ftp://127.0.0.1/keys",
            }.get(self.path)
            body = {"/claim": b'{"status": "issued", "token": "T"}'}.get(
                self.path, b"" if goal else b'{"keys": []}'
            )
            self.send_response(302 if goal else 200)
            if goal:
                self.send_header("Location", goal)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            """Keep the test output quiet."""

    server = _Quiet(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()
    thread.join()


def test_the_keys_are_loaded_and_a_redirect_to_another_scheme_is_not_followed(
    monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    monkeypatch.setenv("no_proxy", "*")

    assert auth_jwt_module._default_fetcher(f"{provider}/keys") == {"keys": []}
    assert auth_jwt_module._default_fetcher(f"{provider}/moved") == {"keys": []}
    with pytest.raises(HTTPError) as refused:
        auth_jwt_module._default_fetcher(f"{provider}/away")
    assert refused.value.code == 302


# --- the address of the licence claims -------------------------------------------------

_CLAIMS = "PROCWORKS_LICENSE_CLAIM_URL"


def _licensing(monkeypatch: pytest.MonkeyPatch, *, enforced: bool) -> LicenseManager:
    """Put a licence layer in place that is in force, or dormant."""

    manager = LicenseManager(InMemoryLicenseStore(), pubkey_pem="key" if enforced else None)
    monkeypatch.setattr(api_module, "_license", manager)
    return manager


@pytest.mark.parametrize("url", ["file:///srv/claims", "ftp://buy.example/c", "buy.example/c"])
def test_the_start_refuses_a_claim_address_that_is_no_web_address(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    _licensing(monkeypatch, enforced=True)
    monkeypatch.setenv(_CLAIMS, url)

    with pytest.raises(ValueError) as stopped, TestClient(api_module.app):
        pass

    message = str(stopped.value)
    assert message.startswith(f"Invalid {_CLAIMS}") and "does not begin with" in message
    assert url not in message


@pytest.mark.parametrize("url", ["https://buy.example/claim", "", "  ", None])
def test_a_usable_or_missing_claim_address_starts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, url: str | None
) -> None:
    _licensing(monkeypatch, enforced=True)
    if url is None:
        monkeypatch.delenv(_CLAIMS, raising=False)
    else:
        monkeypatch.setenv(_CLAIMS, url)

    with TestClient(api_module.app) as running:
        assert running.get("/health").status_code == 200
    assert _CLAIMS not in caplog.text


def test_a_claim_address_by_http_is_noted_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _licensing(monkeypatch, enforced=True)
    monkeypatch.setenv(_CLAIMS, "http://buy.intern/claim")

    with TestClient(api_module.app):
        pass

    [warning] = [r.getMessage() for r in caplog.records if _CLAIMS in r.getMessage()]
    assert "issued licences are loaded from 'buy.intern' without transport" in warning


def test_a_dormant_licence_layer_never_reads_the_claim_address(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Neither the start nor a checkout nor a poll looks at it."""

    manager = _licensing(monkeypatch, enforced=False)
    monkeypatch.setenv(_CLAIMS, "file:///srv/claims")
    monkeypatch.setenv("PROCWORKS_LICENSE_CHECKOUT_URL", "https://buy.example/checkout")

    with TestClient(api_module.app) as running:
        bought = running.post("/license/checkout", json={"slots": 5, "months": 12})
        polled = running.post("/license/claims/poll", json={})
    assert (bought.status_code, polled.status_code) == (200, 200)
    assert bought.json()["poll_url"] is None and manager.pending_claims() == []
    assert _CLAIMS not in caplog.text


def test_a_claim_is_fetched_from_web_addresses_only(
    monkeypatch: pytest.MonkeyPatch, provider: str, tmp_path: Path
) -> None:
    """The issued pack arrives, also over a redirect; an address stored under
    an earlier configuration is not opened."""

    monkeypatch.setenv("no_proxy", "*")
    issued = tmp_path / "claim.json"
    issued.write_text('{"status": "issued", "token": "T"}', encoding="utf-8")

    assert api_module._claim_fetcher(f"{provider}/claim") == "T"
    assert api_module._claim_fetcher(f"{provider}/claim-moved") == "T"
    assert api_module._claim_fetcher(f"{provider}/away") is None
    assert api_module._claim_fetcher(issued.as_uri()) is None
    with pytest.raises(ValueError, match="only http and https"):
        web_address_module.open_web_address(issued.as_uri(), timeout=1)


def test_the_package_loads_addresses_only_through_the_checked_ways() -> None:
    """``urlopen`` appears nowhere, and an opener is built in two places: the
    one for configured addresses and the OData connector's (own origin only)."""

    package = Path(web_address_module.__file__).parent
    built = set()
    for path in package.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                assert name not in {"urlopen", "urlretrieve"}, path.name
                if name == "build_opener":
                    built.add(path.name)
    assert built == {"web_address.py", "odata.py"}


# --- the switch ------------------------------------------------------------------------


@pytest.fixture
def https_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_SWITCH, "1")


@pytest.mark.parametrize("value", [None, "", " ", "0", "false", "No", " off "])
def test_without_the_switch_http_targets_stay_permitted(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(_SWITCH, raising=False)
    else:
        monkeypatch.setenv(_SWITCH, value)

    check_egress_switch()
    assert resolve_target("http://hooks.example.net/in").scheme == "http"
    assert resolve_target("http://10.0.0.5/in", allow_internal=True).port == 80


@pytest.mark.parametrize("value", ["1", "true", "YES", " on "])
def test_with_the_switch_only_https_targets_pass(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(_SWITCH, value)
    monkeypatch.setenv("PROCWORKS_WEBHOOK_ALLOWLIST", "hooks.example.net")

    check_egress_switch()
    assert resolve_target("https://hooks.example.net/in").scheme == "https"
    for url, internal in (("http://hooks.example.net/in", False), ("HTTP://10.0.0.5/in", True)):
        with pytest.raises(WebhookError) as refused:
            resolve_target(url, allow_internal=internal)
        assert (refused.value.status, refused.value.code) == (422, "WH.https-required")


@pytest.mark.parametrize("value", ["ja", "https", "2", "tru"])
def test_an_unreadable_value_requires_https_and_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(_SWITCH, value)

    with pytest.raises(WebhookError) as refused:
        resolve_target("http://hooks.example.net/in")
    assert refused.value.code == "WH.https-required"
    with pytest.raises(ValueError) as stopped, TestClient(api_module.app):
        pass
    message = str(stopped.value)
    assert message.startswith(f"Invalid {_SWITCH}: expected")
    assert repr(value) not in message
    assert "1, true, yes, on" in message and "0, false, no, off" in message


def test_a_new_subscription_by_http_is_refused_with_the_reason(https_only: None) -> None:
    before = client.get("/v1/webhooks").json()
    body = {"url": "http://hooks.example.net/in", "events": ["task.completed"]}

    refused = client.post("/v1/webhooks", json=body)

    assert refused.status_code == 422
    assert refused.json()["detail"]["code"] == "WH.https-required"
    assert client.get("/v1/webhooks").json() == before
    accepted = client.post("/v1/webhooks", json={**body, "url": "https://hooks.example.net/in"})
    assert accepted.status_code == 201, accepted.text


def test_the_dry_run_names_the_reason(https_only: None) -> None:
    seen = preview_delivery("http://hooks.example.net/in", "task.completed", "")

    assert (seen.allowed, seen.reason_code) == (False, "WH.https-required")


class _Recorder:
    """A transport that notes what would be sent."""

    def __init__(self) -> None:
        self.sent: list[PinnedTarget] = []

    def post_pinned(
        self, target: PinnedTarget, body: bytes, headers: dict[str, str], timeout: float
    ) -> int:
        self.sent.append(target)
        return 200

    def post(self, url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
        raise AssertionError("only pinned deliveries")


def test_a_stored_http_target_fails_like_any_refused_one_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switched on later: an ordinary failed attempt with retry, nothing is
    sent; switched off again, the same entry goes out."""

    monkeypatch.delenv(_SWITCH, raising=False)
    clock, transport, store = [1000.0], _Recorder(), InMemoryWebhookStore()
    outbox = OutboxDispatcher(store, transport=transport, now=lambda: clock[0])
    outbox.subscribe("http://hooks.example.net/in", ["task.completed"], "")
    outbox.emit("task.completed", {"a": 1})

    monkeypatch.setenv(_SWITCH, "1")
    outbox.dispatch_pending()
    [entry] = store.list_entries()
    assert (entry.state, entry.attempts) == (OutboxState.FAILED, 1)
    assert "https" in (entry.last_error or "")
    assert transport.sent == []

    monkeypatch.delenv(_SWITCH)
    clock[0] += 3600
    outbox.dispatch_pending()
    [entry] = store.list_entries()
    assert entry.state is OutboxState.DELIVERED
    assert [t.scheme for t in transport.sent] == ["http"]


def test_a_push_endpoint_by_http_is_reported_at_the_start_and_never_used(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, https_only: None
) -> None:
    monkeypatch.setenv(
        "PROCWORKS_PUSH_ENDPOINTS",
        json.dumps({"alt": {"url": "http://erp.intern/x"}, "neu": {"url": "https://erp.intern/x"}}),
    )
    with caplog.at_level("WARNING", logger="procworks.outbox"):
        registry = build_push_endpoint_registry()
    [warning] = [r.getMessage() for r in caplog.records if "never be delivered" in r.getMessage()]
    assert "'alt'" in warning and "WH.https-required" in warning and "erp.intern" not in warning

    assert isinstance(registry, PushEndpointRegistry)
    monkeypatch.setattr(api_module, "_push_endpoints", registry)
    with pytest.raises(UndeliverablePush) as refused:
        api_module._push_external(ServiceBinding(node_id="a", name="A", endpoint_ref="alt"), {})
    assert "WH.https-required" in str(refused.value)


def test_the_switch_covers_the_address_of_an_odata_system(https_only: None) -> None:
    calls: list[str] = []

    class Transport:
        def request(self, method: str, url: str, **_: object) -> tuple[int, str]:
            calls.append(url)
            return 200, '{"value": []}'

    with pytest.raises(ConnectorFailure) as refused:
        ODataConnector("http://erp.intern/odata", transport=Transport()).entities()
    assert refused.value.code == "DAL.https-required"
    assert "erp.intern" not in str(refused.value) and calls == []
    ODataConnector("https://erp.intern/odata", transport=Transport()).entities()
    assert len(calls) == 1


def test_the_switch_is_a_setting_of_the_server() -> None:
    assert _SWITCH in outbox_module._SERVER_SETTINGS


@needs_node
def test_the_reasons_are_shown_in_german(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const say = (code) => findingText({ code, message: "raw", params: {} }, { withHint: true });
return { hook: say("WH.https-required"), data: say("DAL.https-required") };
""",
        tmp_path,
    )
    assert "sendet nur verschlüsselt" in res["hook"] and "„https“ angeben" in res["hook"]
    assert "nur verschlüsselt (https)" in res["data"] and "Administration" in res["data"]
