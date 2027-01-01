# SPDX-License-Identifier: BUSL-1.1
"""A delivery without the signature it was meant to have is never silent.

A subscription or a push endpoint may name a permitted signing secret whose
variable is not set on the server. Its deliveries keep going out -- unsigned --
and the log says so: once per reference and process, at the start for the
references read there anyway, otherwise at the first delivery. The line names
the variable of a subscription -- a name checked when it was stored -- or the
push endpoint, and the way out, never a value.
"""

from __future__ import annotations

import json
import threading

import pytest
from fastapi.testclient import TestClient

import procworks.api as api_module
import procworks.outbox as outbox_module
from procworks import InMemoryWebhookStore, OutboxDispatcher
from procworks.model import WebhookSubscription
from procworks.outbox import (
    SECRET_REF_DELIVERY_ERROR,
    build_push_endpoint_registry,
    note_missing_secret,
    preview_delivery,
)

_URL = "https://hooks.example.com/procworks"
_REF = "KUNDE_A_SECRET"


class _Receiver:
    """A transport that accepts everything and keeps the headers."""

    def __init__(self) -> None:
        self.headers: list[dict[str, str]] = []

    def post(self, url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
        self.headers.append(headers)
        return 200


@pytest.fixture(autouse=True)
def fresh_process(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Nothing reported yet, and none of the variables set."""

    monkeypatch.setattr(outbox_module, "_missing_noted", set())
    for name in (_REF, "KUNDE_B_SECRET", "PROCWORKS_SECRET_REFS", "PROCWORKS_EGRESS_DENY"):
        monkeypatch.delenv(name, raising=False)
    caplog.set_level("WARNING")


def _notes(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "WITHOUT a signature" in r.getMessage()]


def _dispatcher(ref: str) -> tuple[OutboxDispatcher, _Receiver, str]:
    """A dispatcher with one stored subscription that names ``ref``."""

    store, receiver = InMemoryWebhookStore(), _Receiver()
    store.put_subscription(
        WebhookSubscription(id="wh_1", url=_URL, events=["task.completed"], secret_ref=ref)
    )
    return OutboxDispatcher(store, transport=receiver), receiver, "wh_1"


def _deliver(outbox: OutboxDispatcher, times: int = 1) -> None:
    for i in range(times):
        outbox.emit("task.completed", {"instance_id": f"i{i}"})
        outbox.dispatch_pending()


@pytest.mark.parametrize("value", [None, ""])
def test_an_unsigned_delivery_is_reported_once_and_still_goes_out(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, value: str | None
) -> None:
    if value is not None:
        monkeypatch.setenv(_REF, value)
    outbox, receiver, _ = _dispatcher(_REF)

    _deliver(outbox, times=3)
    outbox.push_once(_URL, _REF, "task.push", {})  # the same name, another way out

    assert len(receiver.headers) == 4
    assert all("X-ProcWorks-Signature" not in h for h in receiver.headers)
    [note] = _notes(caplog)
    assert f"'{_REF}'" in note
    assert "Make the variable available to the API server" in note


def test_each_reference_is_reported_for_itself(caplog: pytest.LogCaptureFixture) -> None:
    for ref in (_REF, "KUNDE_B_SECRET", _REF):
        _deliver(_dispatcher(ref)[0])

    first, second = _notes(caplog)
    assert _REF in first and "KUNDE_B_SECRET" in second


def test_a_signed_delivery_and_one_without_a_reference_are_not_reported(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(_REF, "ein-langer-wert")
    signed, receiver, _ = _dispatcher(_REF)
    _deliver(signed)
    _deliver(_dispatcher("")[0])

    assert "X-ProcWorks-Signature" in receiver.headers[0]
    assert _notes(caplog) == [] and "ein-langer-wert" not in caplog.text


def test_a_refused_reference_stays_a_failed_attempt(caplog: pytest.LogCaptureFixture) -> None:
    outbox, receiver, sub_id = _dispatcher("PROCWORKS_TOKENS_JSON")

    _deliver(outbox)

    assert receiver.headers == []
    [delivery] = outbox.deliveries(sub_id)
    assert (delivery.ok, delivery.error) == (False, SECRET_REF_DELIVERY_ERROR)
    assert _notes(caplog) == []


def test_nothing_is_reported_for_a_delivery_that_does_not_go_out(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("PROCWORKS_EGRESS_DENY", "1")
    outbox, receiver, _ = _dispatcher(_REF)

    _deliver(outbox)

    assert receiver.headers == [] and _notes(caplog) == []


def test_the_start_reports_each_stored_reference_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("KUNDE_B_SECRET", "gesetzt")
    store = api_module._outbox._store
    for sid, ref in (("wh_a", _REF), ("wh_b", _REF), ("wh_c", "KUNDE_B_SECRET"), ("wh_d", "")):
        store.put_subscription(
            WebhookSubscription(id=sid, url=_URL, events=["task.completed"], secret_ref=ref)
        )
    try:
        with TestClient(api_module.app):
            pass
    finally:
        store.clear()

    [note] = _notes(caplog)
    assert f"'{_REF}'" in note
    # A delivery later in the same process does not repeat it.
    _deliver(_dispatcher(_REF)[0])
    assert len(_notes(caplog)) == 1


def test_a_push_endpoint_is_reported_when_its_configuration_is_read(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("KUNDE_B_SECRET", "gesetzt")
    monkeypatch.setenv(
        "PROCWORKS_PUSH_ENDPOINTS",
        json.dumps({
            "a": {"url": _URL, "secret_ref": _REF},
            "b": {"url": _URL, "secret_ref": "KUNDE_B_SECRET"},
            "c": {"url": _URL},
            "d": {"url": _URL, "secret_ref": _REF},
        }),
    )

    build_push_endpoint_registry()

    first, second = _notes(caplog)  # one line for each endpoint to put right
    assert "push endpoint 'a'" in first and "push endpoint 'd'" in second
    assert "the variable its 'secret_ref' names is not set" in first


def test_a_secret_entered_as_the_name_of_its_variable_stays_out_of_the_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """At the start, with a push that goes out, and with both in either order."""

    entered = "Kq7wTz9RbN"
    configured = json.dumps({"dms": {"url": _URL, "secret_ref": entered}})
    monkeypatch.setenv("PROCWORKS_PUSH_ENDPOINTS", configured)
    receiver = _Receiver()
    outbox = OutboxDispatcher(InMemoryWebhookStore(), transport=receiver)

    outbox.push_once(_URL, entered, "task.push", {})
    outbox.push_once(_URL, entered, "task.push", {})
    [note] = _notes(caplog)
    assert note.startswith("push endpoint of a step")
    build_push_endpoint_registry()
    outbox.push_once(_URL, entered, "task.push", {})

    assert len(receiver.headers) == 3  # it still goes out, as before
    assert "push endpoint 'dms'" in _notes(caplog)[1] and len(_notes(caplog)) == 2
    pieces = {entered[i : i + 4] for i in range(len(entered) - 3)}
    assert not [piece for piece in pieces if piece in caplog.text]


def test_a_subscription_with_the_name_a_push_endpoint_uses_is_still_reported(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    configured = json.dumps({"dms": {"url": _URL, "secret_ref": _REF}})
    monkeypatch.setenv("PROCWORKS_PUSH_ENDPOINTS", configured)
    build_push_endpoint_registry()
    _deliver(_dispatcher(_REF)[0], times=2)

    pushed, delivered = _notes(caplog)
    assert "'dms'" in pushed and _REF not in pushed
    assert f"'{_REF}'" in delivered


def test_a_stored_name_takes_up_one_bounded_piece_of_the_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A name stored by an earlier version may be any text."""

    note_missing_secret("ALT\nzweite Zeile" + "x" * 500)

    [note] = _notes(caplog)
    assert "\n" not in note and "'ALT\\nzweite Zeile" in note and "x" * 100 not in note


def test_simultaneous_deliveries_report_once(caplog: pytest.LogCaptureFixture) -> None:
    gate = threading.Barrier(8)

    def run() -> None:
        gate.wait()
        note_missing_secret(_REF)

    threads = [threading.Thread(target=run) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(_notes(caplog)) == 1


def test_the_dry_run_does_not_call_an_empty_variable_a_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_REF, "")
    empty = preview_delivery(_URL, "task.completed", _REF)
    monkeypatch.setenv(_REF, "wert")
    known = preview_delivery(_URL, "task.completed", _REF)

    assert (empty.signed, empty.secret_known) == (False, False)
    assert (known.signed, known.secret_known) == (True, True)
