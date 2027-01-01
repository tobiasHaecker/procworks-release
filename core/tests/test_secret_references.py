# SPDX-License-Identifier: BUSL-1.1
"""Which environment variables a signing-secret reference may name.

A webhook subscription and a push endpoint name their HMAC secret by
reference; the value stays in the server's environment. The promises guarded
here:

* a reference resolves only a variable meant to be a signing secret -- by its
  name (``..._SECRET`` or one of the two dedicated prefixes) or, when the
  operator lists the permitted names, exactly those; never a variable of the
  server's own configuration, whatever the list says;
* any other reference is refused when a subscription is created or previewed,
  with one answer that does not depend on whether the variable exists;
* the preview never shows a signature computed with the real secret;
* a stored subscription or a configured push endpoint whose reference names
  a setting of the server itself is not delivered unsigned: the attempt
  fails, visibly, without contacting the receiver;
* what worked before keeps working: a stored subscription and the operator's
  own push configuration keep signing under whatever other name their secret
  has -- unless the operator's list says otherwise. That includes a secret
  named under the product's own prefix (``PROCWORKS_WEBHOOK_SECRET``,
  ``PROCWORKS_ERP_PUSH_SECRET``): closed are exactly the settings the server
  reads itself, not the prefix.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from database_url import fresh_database_url
from fastapi.testclient import TestClient

import procworks.api as api_module
import procworks.db as db
from procworks import (
    InMemoryWebhookStore,
    OutboxDispatcher,
    OutboxState,
    WebhookError,
    WebhookStore,
    sign_body,
)
from procworks.api import app
from procworks.model import ExternalTask, ExternalTaskState, WebhookSubscription
from procworks.outbox import (
    SECRET_REF_DELIVERY_ERROR,
    SECRET_REF_REFUSED,
    SIGNATURE_PLACEHOLDER,
    build_push_endpoint_registry,
    preview_delivery,
    secret_ref_allowed,
)

client = TestClient(app)
_URL = "https://hooks.example.com/procworks"
_ALLOWED_NAMES = "PROCWORKS_SECRET_REFS"

#: References that must never resolve: the server's own configuration and
#: ordinary system variables.
_FOREIGN = [
    "PATH",
    "HOME",
    "DATABASE_URL",
    "PROCWORKS_ADMIN_PASSWORD",
    "PROCWORKS_TOKENS_JSON",
    "PROCWORKS_JWT_HS256_SECRET",
    "PROCWORKS_IDEMPOTENCY_SECRET",
    "PROCWORKS_SMTP_PASSWORD",
    "procworks_idempotency_secret",
    "SECRET",
    "_SECRET",
    "wh_secret",
    "WH_SECRET ",
    "WH-SECRET",
    "A" * 122 + "_SECRET",
]


#: Signing secrets as installations name them under the product's prefix.
_IN_USE = ["PROCWORKS_WEBHOOK_SECRET", "PROCWORKS_PUSH_SECRET", "PROCWORKS_ERP_PUSH_SECRET"]

#: Settings the server reads for itself (and the database passwords around
#: it) -- in the spelling of the variable and in another case.
_SERVER_OWN = [
    "BACKUP_PASSPHRASE",
    "DATABASE_URL",
    "PGPASSWORD",
    "POSTGRES_PASSWORD",
    "PROCWORKS_ADMIN_PASSWORD",
    "PROCWORKS_CONNECTIONS",
    "PROCWORKS_DB_PASSWORD",
    "PROCWORKS_IDEMPOTENCY_SECRET",
    "PROCWORKS_JWT_HS256_SECRET",
    "PROCWORKS_JWT_JWKS_URL",
    "PROCWORKS_LICENSE_PUBKEY",
    "PROCWORKS_PUSH_ENDPOINTS",
    "PROCWORKS_SECRET_REFS",
    "PROCWORKS_SMTP_PASSWORD",
    "PROCWORKS_SMTP_USER",
    "PROCWORKS_TOKENS",
    "PROCWORKS_TOKENS_JSON",
    "database_url",
    "Procworks_Tokens_Json",
]


class _Transport:
    """Records every POST and answers 200 (no network)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes, dict[str, str]]] = []

    def post(self, url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
        self.calls.append((url, body, dict(headers)))
        return 200


def _dispatcher(transport: _Transport) -> OutboxDispatcher:
    return OutboxDispatcher(InMemoryWebhookStore(), transport=transport, now=lambda: 1000.0)


@pytest.fixture(autouse=True)
def _no_operator_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_ALLOWED_NAMES, raising=False)
    monkeypatch.setenv("PROCWORKS_WEBHOOK_ALLOWLIST", "hooks.example.com")


# --- the rule ---------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "WH_SECRET",
        "WEBHOOK_SECRET",
        "ERP_PUSH_SECRET",
        "PROCWORKS_WEBHOOK_SECRET_ERP",
        "PROCWORKS_PUSH_SECRET_CRM",
        "A" * 121 + "_SECRET",
    ],
)
def test_names_meant_as_signing_secrets_are_permitted(name: str) -> None:
    assert secret_ref_allowed(name) is True


@pytest.mark.parametrize("name", _FOREIGN)
def test_other_variables_are_never_a_secret_reference(name: str) -> None:
    assert secret_ref_allowed(name) is False


@pytest.mark.parametrize(
    "name", ["PROCWORKS_ADMIN_PASSWORD", "procworks_admin_password", "DATABASE_URL", "PGPASSWORD"]
)
def test_listing_a_variable_of_the_servers_own_operation_does_not_open_it(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(_ALLOWED_NAMES, name)

    assert secret_ref_allowed(name) is False


def test_an_operator_list_names_exactly_the_permitted_references(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # (The start refuses a list that names a server setting; a process that
    # runs anyway reads it on the safe side.)
    monkeypatch.setenv(_ALLOWED_NAMES, " ERP_KEY ,WH_SECRET,, PROCWORKS_ADMIN_PASSWORD")

    assert secret_ref_allowed("ERP_KEY") is True
    assert secret_ref_allowed("WH_SECRET") is True
    assert secret_ref_allowed("OTHER_SECRET") is False  # the list is exhaustive
    assert secret_ref_allowed("PROCWORKS_WEBHOOK_SECRET_ERP") is False
    assert secret_ref_allowed("PROCWORKS_ADMIN_PASSWORD") is False


def test_an_empty_operator_list_counts_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_ALLOWED_NAMES, "")

    assert secret_ref_allowed("WH_SECRET") is True
    assert secret_ref_allowed("HOOK_KEY_ALT", stored=True) is True
    assert secret_ref_allowed("PATH") is False


@pytest.mark.parametrize("value", ["  ", ",", " , ", '"WH_SECRET"', "WH_SECRET;HOOK_KEY_ALT"])
def test_a_list_without_a_usable_name_permits_nothing(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """Set to something, the list is in force -- it never opens by being unreadable."""

    monkeypatch.setenv(_ALLOWED_NAMES, value)

    assert secret_ref_allowed("WH_SECRET") is False
    assert secret_ref_allowed("WH_SECRET", stored=True) is False
    assert secret_ref_allowed("HOOK_KEY_ALT", stored=True) is False


# --- the product's prefix is no lock; the server's own settings are ----------


@pytest.mark.parametrize("name", _IN_USE)
def test_a_signing_secret_under_the_product_prefix_is_permitted(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    assert secret_ref_allowed(name) is True  # new, by its name
    assert secret_ref_allowed(name, stored=True) is True

    # The operator's list can name it like any other.
    monkeypatch.setenv(_ALLOWED_NAMES, f"WH_SECRET, {name}")
    assert secret_ref_allowed(name) is True
    assert secret_ref_allowed(name, stored=True) is True


@pytest.mark.parametrize("name", _IN_USE)
def test_an_existing_subscription_under_such_a_name_keeps_delivering_signed(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "topsecret")
    transport = _Transport()
    store = InMemoryWebhookStore()
    disp = OutboxDispatcher(store, transport=transport, now=lambda: 1000.0)
    sub = store.put_subscription(
        WebhookSubscription(id="wh_alt", url=_URL, events=["task.completed"], secret_ref=name)
    )

    disp.emit("task.completed", {"instance_id": "i1"})
    disp.dispatch_pending()

    [(_url, body, headers)] = transport.calls
    assert headers["X-ProcWorks-Signature"] == sign_body("topsecret", body)
    [delivery] = disp.deliveries(sub.id)
    assert (delivery.ok, delivery.error) == (True, None)


@pytest.mark.parametrize("name", _IN_USE)
def test_an_existing_push_endpoint_under_such_a_name_keeps_delivering_signed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    monkeypatch.setenv(name, "topsecret")
    endpoints = {"erp": {"url": "https://erp.example.com/in", "secret_ref": name}}
    monkeypatch.setenv("PROCWORKS_PUSH_ENDPOINTS", json.dumps(endpoints))
    transport = _Transport()
    disp = _dispatcher(transport)

    with caplog.at_level("WARNING", logger="procworks.outbox"):
        target = build_push_endpoint_registry().resolve("erp")
    delivery = disp.push_once(target.url, target.secret_ref, "task.push", {"task_id": "et1"})

    assert "WH.secret-ref" not in caplog.text  # nothing to report at the start
    assert (delivery.ok, delivery.error) == (True, None)
    [(_url, body, headers)] = transport.calls
    assert headers["X-ProcWorks-Signature"] == sign_body("topsecret", body)


@pytest.mark.parametrize("name", _IN_USE)
def test_a_new_subscription_may_use_such_a_name(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "topsecret")

    res = client.post(
        "/v1/webhooks", json={"url": _URL, "events": ["task.ready"], "secret_ref": name}
    )
    try:
        assert res.status_code == 201, res.text
        assert res.json()["secret_ref"] == name
    finally:
        api_module._outbox._store.clear()


@pytest.mark.parametrize("name", _SERVER_OWN)
def test_a_setting_of_the_server_stays_closed_listed_and_stored(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "Wert-des-Servers")
    for listed in (None, name, f"WH_SECRET,{name}"):
        if listed is None:
            monkeypatch.delenv(_ALLOWED_NAMES, raising=False)
        else:
            monkeypatch.setenv(_ALLOWED_NAMES, listed)
        assert secret_ref_allowed(name) is False
        assert secret_ref_allowed(name, stored=True) is False

    # A stored subscription that names it is neither signed with it nor sent.
    transport = _Transport()
    store = InMemoryWebhookStore()
    disp = OutboxDispatcher(store, transport=transport, now=lambda: 1000.0)
    sub = store.put_subscription(
        WebhookSubscription(id="wh_alt", url=_URL, events=["task.completed"], secret_ref=name)
    )
    disp.emit("task.completed", {"instance_id": "i1"})
    disp.dispatch_pending()

    assert transport.calls == []
    [delivery] = disp.deliveries(sub.id)
    assert (delivery.ok, delivery.error) == (False, SECRET_REF_DELIVERY_ERROR)


# --- creating and previewing ------------------------------------------------


@pytest.mark.parametrize("name", _FOREIGN)
def test_creating_a_subscription_with_a_foreign_reference_is_refused(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv("PROCWORKS_ADMIN_PASSWORD", "Start-Passwort-1")
    before = len(api_module._outbox.list_subscriptions())

    res = client.post(
        "/v1/webhooks", json={"url": _URL, "events": ["task.ready"], "secret_ref": name}
    )

    assert res.status_code == 422
    assert res.json()["detail"] == {
        "message": SECRET_REF_REFUSED,
        "code": "WH.secret-ref",
        "params": {},
    }
    assert len(api_module._outbox.list_subscriptions()) == before


def test_the_refusal_does_not_tell_a_set_variable_from_an_unset_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROCWORKS_ADMIN_PASSWORD", "Start-Passwort-1")
    monkeypatch.delenv("PROCWORKS_SMTP_PASSWORD", raising=False)

    def preview(name: str) -> tuple[int, str]:
        res = client.post("/v1/webhooks/preview", json={"url": _URL, "secret_ref": name})
        return res.status_code, res.text

    present, absent = preview("PROCWORKS_ADMIN_PASSWORD"), preview("PROCWORKS_SMTP_PASSWORD")

    assert present == absent
    assert present[0] == 422 and '"WH.secret-ref"' in present[1]
    assert "secret_known" not in present[1] and "Signature" not in present[1]


def test_the_preview_never_shows_a_real_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WH_SECRET", "topsecret")

    res = client.post("/v1/webhooks/preview", json={"url": _URL, "secret_ref": "WH_SECRET"})

    assert res.status_code == 200, res.text
    preview = res.json()
    assert preview["signed"] is True and preview["secret_known"] is True
    assert preview["headers"]["X-ProcWorks-Signature"] == SIGNATURE_PLACEHOLDER
    real = sign_body("topsecret", preview["body"].encode("utf-8"))
    assert real not in res.text and real.removeprefix("sha256=") not in res.text


def test_the_preview_of_an_unset_or_absent_reference_carries_no_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("WH_SECRET", raising=False)

    unset = preview_delivery(_URL, "task.completed", "WH_SECRET")
    none_asked = preview_delivery(_URL, "task.completed", "")

    assert (unset.signed, unset.secret_known, unset.secret_ref) == (False, False, "WH_SECRET")
    assert (none_asked.signed, none_asked.secret_known) == (False, False)
    assert "X-ProcWorks-Signature" not in unset.headers
    assert "X-ProcWorks-Signature" not in none_asked.headers


def test_the_preview_function_itself_refuses_a_foreign_reference() -> None:
    with pytest.raises(WebhookError) as refused:
        preview_delivery(_URL, "task.completed", "PATH")

    assert (refused.value.status, refused.value.code) == (422, "WH.secret-ref")


# --- delivering -------------------------------------------------------------


def _stored(store: WebhookStore, secret_ref: str) -> WebhookSubscription:
    """A subscription as an earlier version stored it, which accepted any name."""

    return store.put_subscription(
        WebhookSubscription(
            id="wh_alt", url=_URL, events=["task.completed"], secret_ref=secret_ref
        )
    )


def test_a_permitted_reference_signs_the_delivery_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WH_SECRET", "topsecret")
    transport = _Transport()
    disp = _dispatcher(transport)
    disp.subscribe(_URL, ["task.completed"], "WH_SECRET")

    disp.emit("task.completed", {"instance_id": "i1"})
    disp.dispatch_pending()

    [(_url, body, headers)] = transport.calls
    assert headers["X-ProcWorks-Signature"] == sign_body("topsecret", body)


def test_a_stored_subscription_keeps_signing_under_its_old_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The name would not be accepted for a new subscription ...
    monkeypatch.setenv("HOOK_KEY_ALT", "topsecret")
    assert secret_ref_allowed("HOOK_KEY_ALT") is False
    transport = _Transport()
    store = InMemoryWebhookStore()
    disp = OutboxDispatcher(store, transport=transport, now=lambda: 1000.0)
    sub = _stored(store, "HOOK_KEY_ALT")

    disp.emit("task.completed", {"instance_id": "i1"})
    disp.dispatch_pending()

    # ... but the installation that has it keeps its signed deliveries.
    [(_url, body, headers)] = transport.calls
    assert headers["X-ProcWorks-Signature"] == sign_body("topsecret", body)
    [delivery] = disp.deliveries(sub.id)
    assert delivery.ok is True


def test_a_stored_reference_to_a_server_setting_is_not_delivered_unsigned(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("PROCWORKS_ADMIN_PASSWORD", "Start-Passwort-1")
    transport = _Transport()
    store = InMemoryWebhookStore()
    disp = OutboxDispatcher(store, transport=transport, now=lambda: 1000.0)
    sub = _stored(store, "PROCWORKS_ADMIN_PASSWORD")

    [entry] = disp.emit("task.completed", {"instance_id": "i1"})
    with caplog.at_level("WARNING", logger="procworks.outbox"):
        disp.dispatch_pending()

    assert transport.calls == []  # neither signed with it nor sent unsigned
    stored = store.get_entry(entry.id)
    assert stored is not None
    # A failed attempt like any other: kept, and due again after the back-off.
    assert (stored.state, stored.attempts) == (OutboxState.FAILED, 1)
    assert stored.next_attempt_at == 1000.0 + 2.0
    assert stored.last_error == SECRET_REF_DELIVERY_ERROR
    [delivery] = disp.deliveries(sub.id)
    assert (delivery.ok, delivery.error, delivery.status_code) == (
        False, SECRET_REF_DELIVERY_ERROR, None
    )
    assert "wh_alt" in caplog.text and "Start-Passwort-1" not in caplog.text
    # The receiver's host did nothing wrong: its circuit stays closed.
    assert disp._circuit == {}


def _refused_by_the_list(
    monkeypatch: pytest.MonkeyPatch, clock: list[float]
) -> tuple[_Transport, InMemoryWebhookStore, OutboxDispatcher, WebhookSubscription]:
    """A stored subscription whose (set) secret the operator's list leaves out."""

    monkeypatch.setenv("HOOK_KEY_ALT", "topsecret")
    monkeypatch.setenv(_ALLOWED_NAMES, "WH_SECRET")
    transport = _Transport()
    store = InMemoryWebhookStore()
    disp = OutboxDispatcher(store, transport=transport, now=lambda: clock[0])
    return transport, store, disp, _stored(store, "HOOK_KEY_ALT")


def test_an_event_refused_for_its_reference_is_delivered_once_the_list_is_corrected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    transport, store, disp, sub = _refused_by_the_list(monkeypatch, clock)

    [entry] = disp.emit("task.completed", {"instance_id": "i1"})
    disp.dispatch_pending()

    assert transport.calls == []
    waiting = store.get_entry(entry.id)
    assert waiting is not None and waiting.state is OutboxState.FAILED

    # Not before its back-off has passed ...
    clock[0] = 1001.0
    assert disp.dispatch_pending() == 0
    # ... and then, the list corrected meanwhile, the same event goes out signed.
    monkeypatch.setenv(_ALLOWED_NAMES, "WH_SECRET,HOOK_KEY_ALT")
    clock[0] = 1002.0
    assert disp.dispatch_pending() == 1

    [(_url, body, headers)] = transport.calls
    assert headers["X-ProcWorks-Signature"] == sign_body("topsecret", body)
    assert headers["X-ProcWorks-Delivery"] == entry.delivery_id
    done = store.get_entry(entry.id)
    assert done is not None and (done.state, done.attempts) == (OutboxState.DELIVERED, 2)
    assert [(d.attempt, d.ok, d.error) for d in disp.deliveries(sub.id)] == [
        (1, False, SECRET_REF_DELIVERY_ERROR),
        (2, True, None),
    ]


def test_a_refused_event_survives_a_restart_with_the_corrected_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The stored queue, a process with the wrong list, then one with the right."""

    url = fresh_database_url(tmp_path, "refused")
    monkeypatch.setenv("HOOK_KEY_ALT", "topsecret")
    monkeypatch.setenv(_ALLOWED_NAMES, "WH_SECRET")
    before = db.SqlAlchemyWebhookStore(url, create_tables=True)
    sub = _stored(before, "HOOK_KEY_ALT")
    first = _Transport()
    disp = OutboxDispatcher(before, transport=first, now=lambda: 1000.0)
    [entry] = disp.emit("task.completed", {"instance_id": "i1"})
    disp.dispatch_pending()
    assert first.calls == []

    # Restarted with the name listed: the waiting event is delivered, signed.
    monkeypatch.setenv(_ALLOWED_NAMES, "WH_SECRET,HOOK_KEY_ALT")
    after = db.SqlAlchemyWebhookStore(url, create_tables=True)
    second = _Transport()
    restarted = OutboxDispatcher(after, transport=second, now=lambda: 1010.0)
    assert restarted.dispatch_pending() == 1

    [(_url, body, headers)] = second.calls
    assert headers["X-ProcWorks-Signature"] == sign_body("topsecret", body)
    assert headers["X-ProcWorks-Delivery"] == entry.delivery_id
    done = after.get_entry(entry.id)
    assert done is not None and done.state is OutboxState.DELIVERED
    assert [(d.attempt, d.ok) for d in restarted.deliveries(sub.id)] == [(1, False), (2, True)]


def test_a_reference_that_stays_refused_is_given_up_after_the_usual_attempts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = [1000.0]
    transport, store, disp, sub = _refused_by_the_list(monkeypatch, clock)
    [entry] = disp.emit("task.completed", {"instance_id": "i1"})

    states = []
    with caplog.at_level("WARNING", logger="procworks.outbox"):
        for _ in range(8):  # more passes than the budget of five attempts
            disp.dispatch_pending()
            current = store.get_entry(entry.id)
            assert current is not None
            states.append(current.state)
            clock[0] += 600.0  # past any back-off

    assert states == [OutboxState.FAILED] * 4 + [OutboxState.DEAD] * 4
    assert transport.calls == []  # never sent, signed or not
    # The log names the reason at every attempt -- and only for real attempts.
    assert [(d.attempt, d.ok, d.error) for d in disp.deliveries(sub.id)] == [
        (n, False, SECRET_REF_DELIVERY_ERROR) for n in (1, 2, 3, 4, 5)
    ]
    refusals = [r.getMessage() for r in caplog.records if "not sent" in r.getMessage()]
    assert len(refusals) == 5 and all("wh_alt" in line for line in refusals)
    assert "topsecret" not in caplog.text
    # Five refusals are no fault of the receiver: its circuit stays closed.
    assert disp._circuit == {}


def test_a_refused_attempt_waits_as_long_as_any_failed_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    _transport, store, disp, _sub = _refused_by_the_list(monkeypatch, clock)
    [entry] = disp.emit("task.completed", {"instance_id": "i1"})

    waits = []
    for _ in range(4):
        disp.dispatch_pending()
        current = store.get_entry(entry.id)
        assert current is not None
        waits.append(current.next_attempt_at - clock[0])
        clock[0] = current.next_attempt_at

    assert waits == [2.0, 4.0, 8.0, 16.0]  # the back-off of every delivery


def test_the_operator_list_also_decides_over_stored_references(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOOK_KEY_ALT", "topsecret")
    monkeypatch.setenv(_ALLOWED_NAMES, "WH_SECRET")
    transport = _Transport()
    store = InMemoryWebhookStore()
    disp = OutboxDispatcher(store, transport=transport, now=lambda: 1000.0)
    sub = _stored(store, "HOOK_KEY_ALT")

    disp.emit("task.completed", {"instance_id": "i1"})
    disp.dispatch_pending()

    assert transport.calls == []
    [delivery] = disp.deliveries(sub.id)
    assert (delivery.ok, delivery.error) == (False, SECRET_REF_DELIVERY_ERROR)

    # Listed, it delivers again -- signed.
    monkeypatch.setenv(_ALLOWED_NAMES, "WH_SECRET,HOOK_KEY_ALT")
    disp.emit("task.completed", {"instance_id": "i2"})
    disp.dispatch_pending()
    [(_url, body, headers)] = transport.calls
    assert headers["X-ProcWorks-Signature"] == sign_body("topsecret", body)


def test_the_test_ping_of_a_refused_subscription_reports_the_reason() -> None:
    api_module._outbox._store.put_subscription(
        WebhookSubscription(
            id="wh_alt2", url=_URL, events=["task.ready"], secret_ref="PROCWORKS_TOKENS_JSON"
        )
    )
    try:
        res = client.post("/v1/webhooks/wh_alt2/test")
    finally:
        api_module._outbox._store.clear()

    assert res.status_code == 200, res.text
    assert (res.json()["ok"], res.json()["error"]) == (False, SECRET_REF_DELIVERY_ERROR)
    # The code leads, so the web client words the log entry from its catalogue.
    assert SECRET_REF_DELIVERY_ERROR == f"WH.secret-ref: {SECRET_REF_REFUSED}"


def test_the_start_names_stored_subscriptions_that_need_a_look(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("PROCWORKS_ADMIN_PASSWORD", "Start-Passwort-1")
    monkeypatch.setenv("HOOK_KEY_ALT", "gesetzt")
    monkeypatch.setenv("WH_SECRET", "gesetzt")
    store = api_module._outbox._store
    for sid, ref in [
        ("wh_dead", "PROCWORKS_ADMIN_PASSWORD"),
        ("wh_old", "HOOK_KEY_ALT"),
        ("wh_fine", "WH_SECRET"),
        ("wh_plain", ""),
    ]:
        store.put_subscription(
            WebhookSubscription(id=sid, url=_URL, events=["task.ready"], secret_ref=ref)
        )
    try:
        with caplog.at_level("WARNING", logger="procworks.api"):
            api_module._warn_stored_secret_refs()
    finally:
        store.clear()

    by_level = {(r.levelname, r.getMessage().split("'")[1]) for r in caplog.records}
    assert by_level == {("ERROR", "wh_dead"), ("WARNING", "wh_old")}
    assert "Start-Passwort-1" not in caplog.text
    # The error names the way out an operator has while events still wait.
    [error] = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert "PROCWORKS_SECRET_REFS" in error and "WH.secret-ref" in error


def test_a_failing_read_of_the_subscriptions_does_not_stop_the_start(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken() -> list[WebhookSubscription]:
        raise RuntimeError("store down")

    monkeypatch.setattr(api_module._outbox, "list_subscriptions", broken)

    with caplog.at_level("WARNING", logger="procworks.api"):
        api_module._warn_stored_secret_refs()  # must not raise

    assert "could not check the secret references" in caplog.text


# --- push endpoints (the operator's own configuration) ----------------------


def test_a_configured_push_keeps_signing_under_any_name_of_the_operator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ERP_KEY", "topsecret")
    transport = _Transport()
    disp = _dispatcher(transport)

    delivery = disp.push_once(_URL, "ERP_KEY", "task.push", {"task_id": "et1"})

    assert delivery.ok is True
    [(_url, body, headers)] = transport.calls
    assert headers["X-ProcWorks-Signature"] == sign_body("topsecret", body)


def test_a_push_signed_with_a_server_setting_fails_instead_of_going_out_unsigned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROCWORKS_ADMIN_PASSWORD", "Start-Passwort-1")
    transport = _Transport()
    disp = _dispatcher(transport)

    delivery = disp.push_once(_URL, "PROCWORKS_ADMIN_PASSWORD", "task.push", {"task_id": "et1"})

    assert transport.calls == []
    assert (delivery.ok, delivery.error) == (False, SECRET_REF_DELIVERY_ERROR)


def test_push_endpoints_that_can_never_sign_are_reported_at_start(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(
        "PROCWORKS_PUSH_ENDPOINTS",
        '{"erp": {"url": "https://erp.example.com/in", "secret_ref": "PROCWORKS_ADMIN_PASSWORD"},'
        ' "alt": {"url": "https://alt.example.com/in", "secret_ref": "ERP_KEY"},'
        ' "crm": {"url": "https://crm.example.com/in", "secret_ref": "CRM_PUSH_SECRET"}}',
    )

    with caplog.at_level("WARNING", logger="procworks.outbox"):
        registry = build_push_endpoint_registry()

    assert registry.refs() == ["alt", "crm", "erp"]  # all stay registered
    warnings = [r.getMessage() for r in caplog.records]
    assert [w for w in warnings if "'erp'" in w and "WH.secret-ref" in w]
    # The operator's own names are fine, whatever they are called.
    never = [w for w in warnings if "can never be delivered" in w]
    assert not [w for w in never if "'alt'" in w or "'crm'" in w]
    assert "erp.example.com" not in caplog.text


def _push_case(endpoint_ref: str) -> str:
    """Start a released one-step ``HTTP_PUSH`` process; return the instance id."""

    sid = client.post("/schemas", json={"name": f"push-{endpoint_ref}"}).json()["id"]
    client.post(f"/schemas/{sid}/serial-insert", json={"label": "Run", "after_node_id": "start"})
    nodes = client.get(f"/schemas/{sid}").json()["nodes"]
    node_id = next(nid for nid, n in nodes.items() if n["type"] == "ACTIVITY")
    client.post(f"/schemas/{sid}/service",
                json={"node_id": node_id, "name": "Run", "automatic": True})
    automation = client.post(
        f"/schemas/{sid}/automation",
        json={"node_id": node_id, "automation": "HTTP_PUSH", "endpoint_ref": endpoint_ref},
    )
    assert automation.status_code == 200, automation.text
    assert client.post(f"/schemas/{sid}/release").status_code == 200
    started = client.post(f"/v1/schemas/{sid}/instances")
    assert started.status_code == 201, started.text
    return str(started.json()["id"])


def _task_of(instance_id: str) -> ExternalTask:
    [task] = [t for t in api_module._external_tasks.list_tasks() if t.instance_id == instance_id]
    return task


def test_a_step_pushing_to_such_an_endpoint_becomes_an_incident_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _Transport()
    monkeypatch.setattr(api_module._outbox, "_transport", transport)
    monkeypatch.setenv("PROCWORKS_ADMIN_PASSWORD", "Start-Passwort-1")
    api_module._push_endpoints.register(
        "sec-ref-refused", "https://tool.example.com/push", "PROCWORKS_ADMIN_PASSWORD"
    )

    task = _task_of(_push_case("sec-ref-refused"))

    assert task.state is ExternalTaskState.INCIDENT
    [incident] = [
        i for i in client.get("/v1/incidents").json() if i["external_task_id"] == task.id
    ]
    assert "'sec-ref-refused'" in incident["message"]
    assert "WH.secret-ref" in incident["message"]
    assert transport.calls == []


def test_such_a_step_is_pushed_signed_once_the_reference_is_corrected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _Transport()
    monkeypatch.setattr(api_module._outbox, "_transport", transport)
    monkeypatch.setenv("ERP_KEY", "topsecret")
    monkeypatch.setenv(_ALLOWED_NAMES, "WH_SECRET")  # the list leaves the name out
    api_module._outbox._circuit.clear()
    api_module._push_endpoints.register(
        "sec-ref-listed-late", "https://tool.example.com/push", "ERP_KEY"
    )

    instance_id = _push_case("sec-ref-listed-late")
    task = _task_of(instance_id)
    assert task.state is ExternalTaskState.INCIDENT  # visible, nothing is lost
    assert transport.calls == []
    [incident] = [
        i for i in client.get("/v1/incidents").json() if i["external_task_id"] == task.id
    ]

    # The operator lists the name and resolves the incident: the step is
    # pushed again, signed.
    monkeypatch.setenv(_ALLOWED_NAMES, "WH_SECRET,ERP_KEY")
    resolved = client.post(f"/v1/incidents/{incident['id']}/resolve")
    assert resolved.status_code == 200, resolved.text
    api_module._drive_pushes_now()

    assert _task_of(instance_id).state is ExternalTaskState.LOCKED
    [(_url, body, headers)] = transport.calls
    assert headers["X-ProcWorks-Signature"] == sign_body("topsecret", body)


def test_a_step_pushing_to_an_endpoint_with_an_operator_named_secret_is_delivered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _Transport()
    monkeypatch.setattr(api_module._outbox, "_transport", transport)
    monkeypatch.setenv("ERP_KEY", "topsecret")
    api_module._outbox._circuit.clear()
    api_module._push_endpoints.register("sec-ref-kept", "https://tool.example.com/push", "ERP_KEY")

    task = _task_of(_push_case("sec-ref-kept"))

    assert task.state is ExternalTaskState.LOCKED  # pushed, waits for the tool's report
    [(_url, body, headers)] = transport.calls
    assert headers["X-ProcWorks-Signature"] == sign_body("topsecret", body)
