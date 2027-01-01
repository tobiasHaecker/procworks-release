# SPDX-License-Identifier: BUSL-1.1
"""With outbound connections locked, no target name is resolved.

``PROCWORKS_EGRESS_DENY`` means that nothing leaves the instance -- a question
to a resolver included. That holds for every path that checks a target:
creating a subscription, a delivery, and the dry run of a delivery.

The dry run (``POST /v1/webhooks/preview``) still shows the request a receiver
would get and still judges every target it can judge without asking anyone:

* an address written as a literal is judged like always,
* ``localhost`` (and a name below it) is the machine itself,
* the allow-list and everything the URL itself decides (scheme, credentials,
  port) work as before,
* a name is reported as *not judged* (``WH.lookup-locked``) -- the same answer
  for every name.

Without the lock nothing changes: a name is resolved once and judged by its
addresses.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from web_vm import needs_node, run_app_js

import procworks.api as api_module
import procworks.outbox as outbox_module
from procworks import (
    InMemoryWebhookStore,
    OutboxDispatcher,
    WebhookError,
    assert_url_allowed,
)
from procworks.api import app
from procworks.outbox import SIGNATURE_PLACEHOLDER, preview_delivery, resolve_target

_ALLOWLIST = "PROCWORKS_WEBHOOK_ALLOWLIST"
_LOCK = "PROCWORKS_EGRESS_DENY"
PUBLIC = "93.184.216.34"

_ANSWERS = {"public.example": [PUBLIC], "intern.example": ["10.1.2.3"]}


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every host the resolver seam is asked for; answers come from a table."""

    seen: list[str] = []

    def lookup(host: str) -> list[str]:
        seen.append(host)
        try:
            return [str(ipaddress.ip_address(host))]
        except ValueError:
            pass
        if host in _ANSWERS:
            return _ANSWERS[host]
        raise OSError("unknown host " + host)

    monkeypatch.setattr(outbox_module, "_lookup", lookup)
    monkeypatch.delenv(_ALLOWLIST, raising=False)
    monkeypatch.delenv(_LOCK, raising=False)
    return seen


@pytest.fixture
def locked(asked: list[str], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The lock is set; returns the list of resolver questions (must stay empty)."""

    monkeypatch.setenv(_LOCK, "1")
    return asked


# --- the dry run under the lock ------------------------------------------------


@pytest.mark.parametrize(
    "host",
    [
        "public.example",
        "intern.example",
        "gibt-es-nicht.invalid",
        "2130706433",  # a number is no address literal
        "127.1",
        "localhost.example",
        "notlocalhost",
    ],
)
def test_a_name_is_not_resolved_and_reported_as_not_judged(locked: list[str], host: str) -> None:
    p = preview_delivery(f"https://{host}/in", "task.ready", "")

    assert locked == []
    assert (p.allowed, p.would_send, p.egress_locked) == (False, False, True)
    assert p.reason_code == "WH.lookup-locked"
    assert p.reason_params == {"host": host}
    assert (p.resolved_address, p.resolved_port) == ("", 0)


def test_every_name_gets_the_same_answer(locked: list[str]) -> None:
    answers = {
        (p.allowed, p.reason_code, p.resolved_address, p.resolved_port)
        for p in (
            preview_delivery(f"https://{host}/in", "task.ready", "")
            for host in ("public.example", "intern.example", "gibt-es-nicht.invalid")
        )
    }

    assert len(answers) == 1


@pytest.mark.parametrize(
    "url",
    [
        "http://10.0.0.5/",
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8080/admin",
        "http://[::1]/",
        "http://[::ffff:10.0.0.5]/",
        "http://[64:ff9b::a00:5]/",
        "http://[fe80::1%25lo0]/",
        "http://0.0.0.0/",
    ],
)
def test_an_internal_address_is_still_refused_as_one(locked: list[str], url: str) -> None:
    p = preview_delivery(url, "task.ready", "")

    assert locked == []
    assert (p.allowed, p.would_send, p.egress_locked) == (False, False, True)
    assert p.reason_code == "WH.internal-address"
    assert "internal address" in p.reason


@pytest.mark.parametrize(
    ("url", "address", "port"),
    [
        (f"https://{PUBLIC}/in", PUBLIC, 443),
        (f"http://{PUBLIC}:8080/in", PUBLIC, 8080),
        ("https://[2606:4700:4700::1111]/in", "2606:4700:4700::1111", 443),
    ],
)
def test_a_public_address_is_still_allowed(
    locked: list[str], url: str, address: str, port: int
) -> None:
    p = preview_delivery(url, "task.ready", "")

    assert locked == []
    assert (p.allowed, p.reason_code) == (True, "")
    assert (p.resolved_address, p.resolved_port) == (address, port)
    assert (p.egress_locked, p.would_send) == (True, False)  # ... and still nothing is sent


@pytest.mark.parametrize("host", ["localhost", "LOCALHOST", "localhost.", "app.localhost"])
def test_localhost_is_the_machine_itself_without_asking(locked: list[str], host: str) -> None:
    p = preview_delivery(f"http://{host}:8000/", "task.ready", "")

    assert locked == []
    assert (p.allowed, p.reason_code) == (False, "WH.internal-address")


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("ftp://public.example/", "WH.scheme"),
        ("http:///x", "WH.no-host"),
        ("http://u:p@public.example/", "WH.credentials"),
        ("http://public.example:0/", "WH.port"),
    ],
)
def test_what_the_url_itself_decides_is_unchanged(locked: list[str], url: str, code: str) -> None:
    p = preview_delivery(url, "task.ready", "")

    assert locked == []
    assert (p.allowed, p.reason_code) == (False, code)


def test_the_allow_list_decides_without_asking(
    locked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_ALLOWLIST, "hooks.example.com")

    listed = preview_delivery("https://hooks.example.com/pw", "task.ready", "")
    other = preview_delivery("https://public.example/pw", "task.ready", "")

    assert locked == []
    # The operator vouched for the host; which address it has does not matter.
    assert (listed.allowed, listed.resolved_address, listed.resolved_port) == (True, "", 443)
    assert listed.would_send is False
    assert (other.allowed, other.reason_code) == (False, "WH.not-allow-listed")


def test_the_request_is_shown_all_the_same(
    locked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WH_SECRET", "topsecret")

    p = preview_delivery("https://public.example/in", "task.completed", "WH_SECRET", now=1.0)

    assert locked == []
    assert p.signed is True
    assert p.headers["X-ProcWorks-Signature"] == SIGNATURE_PLACEHOLDER
    assert '"event": "task.completed"' in p.body


# --- without the lock: as before -------------------------------------------------


def test_without_the_lock_a_name_is_resolved_once_and_judged(asked: list[str]) -> None:
    public = preview_delivery("https://public.example/in", "task.ready", "")
    intern = preview_delivery("https://intern.example/in", "task.ready", "")
    unknown = preview_delivery("https://gibt-es-nicht.invalid/in", "task.ready", "")
    local = preview_delivery("http://localhost/", "task.ready", "")

    assert asked == ["public.example", "intern.example", "gibt-es-nicht.invalid", "localhost"]
    assert (public.allowed, public.resolved_address, public.resolved_port) == (True, PUBLIC, 443)
    assert (public.egress_locked, public.would_send) == (False, True)
    assert intern.reason_code == "WH.internal-address"
    assert unknown.reason_code == "WH.no-resolve"
    # The name is judged by what the resolver says, like every other name.
    assert local.reason_code == "WH.no-resolve"


# --- no other path asks under the lock ---------------------------------------------


@pytest.mark.parametrize("allow_internal", [False, True])
def test_a_real_check_is_refused_by_the_lock_before_any_question(
    locked: list[str], allow_internal: bool
) -> None:
    for url in ("https://public.example/in", f"https://{PUBLIC}/in", "http://10.0.0.5/"):
        with pytest.raises(WebhookError) as exc:
            resolve_target(url, allow_internal=allow_internal)
        assert (exc.value.status, exc.value.code) == (403, "WH.egress-locked")
        with pytest.raises(WebhookError) as exc:
            assert_url_allowed(url, allow_internal=allow_internal)
        assert exc.value.code == "WH.egress-locked"

    assert locked == []


def test_an_operator_target_is_shown_without_asking(locked: list[str]) -> None:
    """The dry check of a server-configured push target: the operator vouched
    for it, so there is nothing to look up."""

    target = resolve_target(
        "https://intern.example:8443/hook", allow_internal=True, honour_lockdown=False
    )

    assert locked == []
    assert (target.host, target.port, target.ip) == ("intern.example", 8443, "")


class _Recorder:
    """Transport that records what it is asked to send."""

    def __init__(self) -> None:
        self.targets: list[object] = []

    def post_pinned(
        self, target: object, body: bytes, headers: dict[str, str], timeout: float
    ) -> int:
        self.targets.append(target)
        return 200

    def post(self, url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
        self.targets.append(url)
        return 200


def test_a_queued_delivery_asks_nobody_once_the_lock_is_set(
    asked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = _Recorder()
    disp = OutboxDispatcher(InMemoryWebhookStore(), transport=transport)  # type: ignore[arg-type]
    disp.subscribe("https://public.example/in", ["task.completed"], "")
    disp.emit("task.completed", {"task_id": "et1"})
    asked.clear()
    monkeypatch.setenv(_LOCK, "1")

    disp.dispatch_pending()

    assert asked == []
    assert transport.targets == []


# --- the API ------------------------------------------------------------------------


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client
    api_module._outbox._store.clear()


def test_the_api_dry_run_reports_a_name_as_not_judged(
    locked: list[str], client: TestClient
) -> None:
    res = client.post(
        "/v1/webhooks/preview", json={"url": "https://public.example/in", "event": "task.ready"}
    )

    assert res.status_code == 200, res.text
    body = res.json()
    assert locked == []
    assert (body["allowed"], body["would_send"], body["egress_locked"]) == (False, False, True)
    assert body["reason_code"] == "WH.lookup-locked"
    assert body["reason_params"] == {"host": "public.example"}
    assert body["body"]  # the request is still shown


def test_the_api_dry_run_still_refuses_an_internal_address(
    locked: list[str], client: TestClient
) -> None:
    res = client.post(
        "/v1/webhooks/preview", json={"url": "http://10.0.0.5/", "event": "task.ready"}
    )

    assert res.status_code == 200, res.text
    assert res.json()["reason_code"] == "WH.internal-address"
    assert locked == []


def test_creating_a_subscription_under_the_lock_asks_nobody(
    locked: list[str], client: TestClient
) -> None:
    res = client.post(
        "/v1/webhooks", json={"url": "https://public.example/in", "events": ["task.ready"]}
    )

    assert res.status_code == 403
    assert res.json()["detail"]["code"] == "WH.egress-locked"
    assert locked == []


# --- the wording in the web client ---------------------------------------------------


@needs_node
def test_a_target_that_was_not_judged_is_not_called_refused(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const show = (p) => {
  const box = el("div");
  renderWebhookPreview(box, Object.assign({ allowed: false, resolved_address: "",
    resolved_port: 0, egress_locked: true, would_send: false, signed: false, secret_ref: "",
    headers: {}, body: "{}" }, p));
  return textOf(box);
};
return {
  name: show({ reason_code: "WH.lookup-locked", reason_params: { host: "hooks.example.net" },
    reason: "x" }),
  address: show({ reason_code: "WH.internal-address", reason_params: { host: "10.0.0.5" },
    reason: "x" }),
  allowed: show({ allowed: true, resolved_address: "93.184.216.34", resolved_port: 443 }),
};
""",
        tmp_path,
    )

    name = res["name"]
    assert "Ziel nicht beurteilt" in name and "Ziel abgelehnt" not in name
    assert "hooks.example.net" in name
    assert "gesperrt" in name and name.count("gesperrt") == 1  # said once, not twice
    assert "IP-Adresse" in name  # ... and what to do instead
    # The other verdicts read as before.
    assert "Ziel abgelehnt" in res["address"] and "interne Adresse" in res["address"]
    assert "gesendet würde trotzdem nichts" in res["address"]
    assert "Ziel zulässig" in res["allowed"]
    assert "gesendet würde trotzdem nichts" in res["allowed"]
