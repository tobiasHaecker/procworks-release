# SPDX-License-Identifier: BUSL-1.1
"""A request body is bounded in size and in nesting before anything parses it.

The promises guarded here hold for every route and every sender:

* a body larger than the limit (``PROCWORKS_MAX_BODY_BYTES``, default 1 MiB)
  is refused with 413 and the code ``REQ.too-large``: at once when the
  declared length is too large, otherwise as soon as the bytes that actually
  arrive pass the limit -- nothing more is read after that, and the refused
  request runs no route;
* a JSON body nested deeper than 64 levels is refused with 422 and the code
  ``REQ.too-deep``;
* everything a person or a connected system legitimately sends stays far
  below both bounds and is answered as before.
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import anyio
import pytest
from fastapi.testclient import TestClient
from sql_backed_api import use_sql_backend

import procworks.api as api_module
from procworks import create_empty_schema, demo, demo_o2c, export_bpmn, serial_insert
from procworks.api import (
    DEFAULT_MAX_BODY_BYTES,
    MAX_BODY_BYTES_VARIABLE,
    MAX_JSON_DEPTH,
    _store,
    app,
    max_body_bytes,
)
from procworks.audit import InMemoryAuditLog
from procworks.bpmn import BpmnError
from procworks.store import InMemoryInstanceStore, InMemoryOrgStore, InMemorySchemaStore

client = TestClient(app)

_JSON = {"Content-Type": "application/json"}


def _padded_schema_body(size: int) -> bytes:
    """A valid ``POST /schemas`` body of exactly ``size`` bytes (an ignored field pads it)."""

    frame = len(json.dumps({"name": "Groesse", "pad": ""}).encode())
    body = json.dumps({"name": "Groesse", "pad": "a" * (size - frame)}).encode()
    assert len(body) == size
    return body


def _assert_too_large(res: Any, limit: int = DEFAULT_MAX_BODY_BYTES) -> None:
    assert res.status_code == 413, res.text[:300]
    detail = res.json()["detail"]
    assert detail["code"] == "REQ.too-large"
    assert detail["params"] == {"limit_bytes": limit}
    assert str(limit) in detail["message"]


def _assert_too_deep(res: Any) -> None:
    assert res.status_code == 422, res.text[:300]
    detail = res.json()["detail"]
    assert detail["code"] == "REQ.too-deep"
    assert detail["params"] == {"where": "body", "max_depth": MAX_JSON_DEPTH}


# --- size: through the ordinary client --------------------------------------


def test_the_default_limit_is_one_mebibyte(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(MAX_BODY_BYTES_VARIABLE, raising=False)

    assert max_body_bytes() == DEFAULT_MAX_BODY_BYTES == 1024 * 1024


def test_a_body_over_the_limit_is_refused_and_nothing_is_created() -> None:
    count = len(_store.list_ids())

    res = client.post(
        "/schemas", content=_padded_schema_body(DEFAULT_MAX_BODY_BYTES + 1), headers=_JSON
    )

    _assert_too_large(res)
    assert len(_store.list_ids()) == count


def test_a_body_of_exactly_the_limit_is_accepted() -> None:
    res = client.post(
        "/schemas", content=_padded_schema_body(DEFAULT_MAX_BODY_BYTES), headers=_JSON
    )

    assert res.status_code == 201, res.text[:300]
    assert res.json()["name"] == "Groesse"


@pytest.mark.parametrize("path", ["/auth/login", "/bpmn-import", "/no-such-route"])
def test_the_limit_holds_on_every_path(path: str) -> None:
    res = client.post(path, content=b"[" + b"0," * DEFAULT_MAX_BODY_BYTES + b"0]", headers=_JSON)

    _assert_too_large(res)


def test_a_body_that_is_not_json_is_bounded_too() -> None:
    res = client.post(
        "/schemas",
        content=b"x" * (DEFAULT_MAX_BODY_BYTES + 1),
        headers={"Content-Type": "application/octet-stream"},
    )

    _assert_too_large(res)


def test_the_refusal_carries_cors_headers() -> None:
    res = client.post(
        "/schemas",
        content=_padded_schema_body(DEFAULT_MAX_BODY_BYTES + 1),
        headers={**_JSON, "Origin": "http://localhost:5500"},
    )

    _assert_too_large(res)
    assert "access-control-allow-origin" in res.headers


def test_the_next_request_gets_its_normal_answer() -> None:
    _assert_too_large(
        client.post(
            "/schemas", content=_padded_schema_body(DEFAULT_MAX_BODY_BYTES + 1), headers=_JSON
        )
    )

    res = client.post("/schemas", json={"name": "Danach"})

    assert res.status_code == 201
    assert res.json()["name"] == "Danach"


# --- size: the limit is a setting ------------------------------------------


def test_the_limit_can_be_lowered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MAX_BODY_BYTES_VARIABLE, " 65536 ")

    fits = client.post("/schemas", content=_padded_schema_body(65536), headers=_JSON)
    assert fits.status_code == 201, fits.text[:300]
    _assert_too_large(
        client.post("/schemas", content=_padded_schema_body(65537), headers=_JSON), limit=65536
    )


def test_the_limit_can_be_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MAX_BODY_BYTES_VARIABLE, str(4 * 1024 * 1024))

    res = client.post(
        "/schemas", content=_padded_schema_body(DEFAULT_MAX_BODY_BYTES + 1), headers=_JSON
    )

    assert res.status_code == 201, res.text[:300]


@pytest.mark.parametrize("value", ["", "   "])
def test_an_empty_setting_is_the_default(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(MAX_BODY_BYTES_VARIABLE, value)

    assert max_body_bytes() == DEFAULT_MAX_BODY_BYTES


@pytest.mark.parametrize(
    "value",
    ["10MB", "2m", "0", "1024", "65535", "-1", "1e6", "2_000_000", "2.5", "1073741825", "none"],
)
def test_an_unusable_limit_stops_the_start(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(MAX_BODY_BYTES_VARIABLE, value)

    with pytest.raises(ValueError) as refused:
        max_body_bytes()

    message = str(refused.value)
    assert message.startswith(f"Invalid {MAX_BODY_BYTES_VARIABLE}: expected")
    assert repr(value) not in message
    # What is permitted, and what applies without the variable.
    assert "65536" in message and "1073741824" in message and "1048576" in message
    # The API itself does not start either.
    with pytest.raises(ValueError, match=f"Invalid {MAX_BODY_BYTES_VARIABLE}"), TestClient(
        api_module.app
    ):
        pass


@pytest.mark.parametrize("value", ["65536", "1073741824"])
def test_the_bounds_of_the_setting_are_permitted(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(MAX_BODY_BYTES_VARIABLE, value)

    assert max_body_bytes() == int(value)


# --- size: the ASGI conversation itself -------------------------------------


#: How many pieces a client "that never stops" really sends in these tests
#: (64 KiB each: four times the default limit).
_FLOOD_PIECES = 4 * DEFAULT_MAX_BODY_BYTES // 65536


def _converse(
    chunks: list[bytes],
    *,
    declared: int | None = None,
    content_type: bytes | None = b"application/json",
    method: str = "POST",
    path: str = "/schemas",
    endless: bool = False,
    hangs_up: bool = False,
    application: Callable[..., Awaitable[None]] = app,
) -> tuple[int, Any, int]:
    """Drive the app with a hand-made ASGI conversation.

    :param chunks: the body, one ``http.request`` message per entry.
    :param declared: the ``Content-Length`` header; ``None`` sends none (a
        chunked upload).
    :param endless: keep delivering the last chunk for as long as the app asks
        (a client that never stops sending) -- up to :data:`_FLOOD_PIECES`
        pieces, so that a missing limit fails the test instead of filling the
        memory of the machine that runs it.
    :param hangs_up: the client goes away in mid-body: every chunk announces
        more, and after the last one comes the disconnect.
    :param application: the ASGI application to drive (default: the API).
    :returns: status, decoded JSON answer and the number of ``receive`` calls
        that returned a piece of the body. Without any answer (nobody was left
        to answer to) the status is ``0`` and the answer ``None``.
    """

    headers = [(b"host", b"testserver")]
    if content_type is not None:
        headers.append((b"content-type", content_type))
    if declared is not None:
        headers.append((b"content-length", str(declared).encode()))
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
        "query_string": b"", "root_path": "", "headers": headers,
        "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
    }
    pending = list(chunks)
    delivered = 0
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if not pending or delivered >= _FLOOD_PIECES:
            return {"type": "http.disconnect"}
        delivered += 1
        if endless and len(pending) == 1:
            return {"type": "http.request", "body": pending[0], "more_body": True}
        chunk = pending.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": hangs_up or bool(pending)}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def run() -> None:
        await application(scope, receive, send)

    anyio.run(run)
    starts = [m for m in sent if m["type"] == "http.response.start"]
    if not starts:
        return 0, None, delivered
    [start] = starts
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], json.loads(body) if body else None, delivered


def test_a_declared_length_over_the_limit_is_refused_without_reading() -> None:
    status, answer, delivered = _converse(
        [b"x" * 1024] * 8, declared=DEFAULT_MAX_BODY_BYTES + 1
    )

    assert status == 413
    assert answer["detail"]["code"] == "REQ.too-large"
    assert delivered == 0  # not one byte of the body was asked for


def test_a_chunked_upload_is_cut_off_at_the_limit() -> None:
    chunk = b" " * 65536
    allowed = DEFAULT_MAX_BODY_BYTES // len(chunk)

    status, answer, delivered = _converse([chunk], endless=True)

    assert status == 413
    assert answer["detail"]["code"] == "REQ.too-large"
    assert answer["detail"]["params"] == {"limit_bytes": DEFAULT_MAX_BODY_BYTES}
    # Read up to the limit and the one piece that passed it -- then no more,
    # although the client would have gone on sending for ever.
    assert delivered == allowed + 1


def test_a_declared_length_that_understates_the_body_does_not_help() -> None:
    chunk = b" " * 65536

    status, answer, delivered = _converse([chunk], declared=10, endless=True)

    assert status == 413
    assert answer["detail"]["code"] == "REQ.too-large"
    assert delivered == DEFAULT_MAX_BODY_BYTES // len(chunk) + 1


def test_a_chunked_upload_that_is_not_json_is_cut_off_too() -> None:
    chunk = b"x" * 65536

    status, answer, delivered = _converse(
        [chunk], content_type=b"application/octet-stream", endless=True
    )

    assert status == 413
    assert answer["detail"]["code"] == "REQ.too-large"
    assert delivered == DEFAULT_MAX_BODY_BYTES // len(chunk) + 1


def test_a_chunked_upload_within_the_limit_is_accepted() -> None:
    body = json.dumps({"name": "In Stuecken"}).encode()
    pieces = [body[:5], body[5:11], b"", body[11:]]

    status, answer, delivered = _converse(pieces)

    assert status == 201
    assert answer["name"] == "In Stuecken"
    assert delivered == len(pieces)


def test_an_unreadable_declared_length_falls_back_to_counting() -> None:
    body = json.dumps({"name": "Ohne Laenge"}).encode()

    status, answer, _ = _converse([body], declared=None)
    assert (status, answer["name"]) == (201, "Ohne Laenge")

    scope_status, scope_answer, delivered = _converse([b" " * 65536], endless=True, declared=-5)
    assert scope_status == 413 and scope_answer["detail"]["code"] == "REQ.too-large"
    assert delivered == DEFAULT_MAX_BODY_BYTES // 65536 + 1


def test_a_request_without_a_body_is_untouched() -> None:
    status, answer, _ = _converse([b""], method="GET", path="/health", content_type=None)

    assert status == 200
    assert answer["status"] == "ok"


# --- a refused request runs nothing ----------------------------------------
#
# The refusal is the whole answer: "nothing was stored". That must also hold
# for a route that takes no body and therefore never asks for one.


_UPLOADS = {
    "without a length": None,  # a chunked upload
    "with an understated length": 10,
}


def _draft() -> str:
    """A fresh draft model that could be released as it is."""

    schema_id = client.post("/schemas", json={"name": "Vor der Freigabe"}).json()["id"]
    assert client.get(f"/schemas/{schema_id}").json()["lifecycle_state"] == "ENTWURF"
    return str(schema_id)


@pytest.mark.parametrize("declared", list(_UPLOADS.values()), ids=list(_UPLOADS))
def test_a_refused_upload_does_not_run_a_route_that_takes_no_body(declared: int | None) -> None:
    schema_id = _draft()
    events = len(api_module._audit.list_all())

    status, answer, _ = _converse(
        [b" " * 65536], declared=declared, endless=True, path=f"/schemas/{schema_id}/release"
    )

    assert status == 413
    assert answer["detail"]["code"] == "REQ.too-large"
    # The answer said so, and it is true: the model was not released.
    assert client.get(f"/schemas/{schema_id}").json()["lifecycle_state"] == "ENTWURF"
    assert len(api_module._audit.list_all()) == events


def test_the_same_route_runs_for_an_upload_within_the_limit() -> None:
    """Counter-part: the conversation above reaches the route when it may."""

    schema_id = _draft()

    status, answer, _ = _converse([b"{", b"}"], path=f"/schemas/{schema_id}/release")

    assert status == 200
    assert answer["lifecycle_state"] == "RELEASED"


@pytest.mark.parametrize("declared", list(_UPLOADS.values()), ids=list(_UPLOADS))
def test_a_refused_upload_does_not_delete(declared: int | None) -> None:
    created = client.post(
        "/v1/webhooks", json={"url": "https://hooks.example/in", "events": ["instance.completed"]}
    )
    assert created.status_code == 201, created.text
    subscription = created.json()["id"]
    path = f"/v1/webhooks/{subscription}"

    status, answer, _ = _converse(
        [b" " * 65536], declared=declared, endless=True, method="DELETE", path=path
    )

    assert status == 413
    assert answer["detail"]["code"] == "REQ.too-large"
    assert subscription in [entry["id"] for entry in client.get("/v1/webhooks").json()]
    # Within the limit the same request deletes.
    assert _converse([b"{}"], method="DELETE", path=path)[0] == 204
    assert subscription not in [entry["id"] for entry in client.get("/v1/webhooks").json()]


def test_an_upload_nobody_asked_for_has_the_same_limit() -> None:
    """A body that is not JSON, sent to a route that takes none: it has to
    arrive completely like any other before the route runs, so the limit
    applies to it like to any other -- and the refusal is true."""

    schema_id = _draft()
    release = f"/schemas/{schema_id}/release"
    piece = b"x" * 65536
    allowed = DEFAULT_MAX_BODY_BYTES // len(piece)

    status, answer, delivered = _converse(
        [piece], content_type=b"application/octet-stream", endless=True, path=release
    )

    assert status == 413
    assert answer["detail"]["code"] == "REQ.too-large"
    assert delivered == allowed + 1
    assert client.get(f"/schemas/{schema_id}").json()["lifecycle_state"] == "ENTWURF"

    # Up to the limit it is read to its end, and the route runs.
    status, answer, delivered = _converse(
        [piece] * allowed, content_type=b"application/octet-stream", path=release
    )

    assert (status, delivered) == (200, allowed)
    assert answer["lifecycle_state"] == "RELEASED"


def test_work_begun_before_the_refusal_is_rolled_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Whoever reads the body in the middle of its work is stopped there: the
    refusal ends the read with an error, so the unit of work around it is
    rolled back instead of being committed behind a 413."""

    use_sql_backend(monkeypatch, tmp_path)
    reached_the_end = []

    async def reads_while_working(scope: Any, receive: Any, send: Any) -> None:
        def unit() -> None:
            api_module._store.put(create_empty_schema("Halb gespeichert"))
            while anyio.from_thread.run(receive)["type"] == "http.request":
                pass
            reached_the_end.append(True)

        await anyio.to_thread.run_sync(lambda: api_module._run_as_unit(unit))

    limited = api_module._LimitRequestBody(reads_while_working)

    status, answer, _ = _converse(
        [b"x" * 65536], content_type=b"application/octet-stream", endless=True,
        application=limited,
    )

    assert status == 413
    assert answer["detail"]["code"] == "REQ.too-large"
    assert reached_the_end == []
    assert [
        api_module._store.get(schema_id).name for schema_id in api_module._store.list_ids()
    ] == []


def test_a_client_that_hangs_up_in_mid_body_gets_nothing_stored() -> None:
    """What had arrived when the client went away is never taken for the whole
    body -- even when that part alone would be a complete request."""

    names = {api_module._store.get(i).name for i in api_module._store.list_ids()}

    status, _, delivered = _converse([b'{"name": "Abgebrochen"}'], hangs_up=True)

    assert delivered == 1
    assert status == 0  # nobody is left to answer, and no route has run
    now = {api_module._store.get(i).name for i in api_module._store.list_ids()}
    assert now == names and "Abgebrochen" not in now


# --- nesting ----------------------------------------------------------------


def _nested(depth: int, shape: str) -> bytes:
    """Valid JSON whose arrays and objects nest exactly ``depth`` levels.

    ``mixed`` alternates arrays and objects and carries, on the way down,
    siblings and strings full of brackets and escaped quotes -- none of which
    adds a level.
    """

    if shape == "arrays":
        return b"[" * depth + b"]" * depth
    if shape == "objects":
        return b'{"a":' * (depth - 1) + b"{}" + b"}" * (depth - 1)
    opening = b"".join(
        b'["[[[{{\\\"[", ' if level % 2 == 0 else b'{"a}": [1], "b": '
        for level in range(depth - 1)
    )
    closing = b"".join(b"]" if level % 2 == 0 else b"}" for level in reversed(range(depth - 1)))
    return opening + b"[]" + closing


def _true_depth(value: object) -> int:
    """The nesting depth of parsed JSON (a scalar is 0, ``[]`` and ``{}`` are 1)."""

    if isinstance(value, dict):
        return 1 + max((_true_depth(item) for item in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((_true_depth(item) for item in value), default=0)
    return 0


@pytest.mark.parametrize("shape", ["arrays", "objects", "mixed"])
@pytest.mark.parametrize("depth", [1, 2, 7, MAX_JSON_DEPTH, MAX_JSON_DEPTH + 1, 300])
def test_the_test_data_nests_as_deep_as_it_says(shape: str, depth: int) -> None:
    assert _true_depth(json.loads(_nested(depth, shape))) == depth


@pytest.mark.parametrize("shape", ["arrays", "objects", "mixed"])
@pytest.mark.parametrize("depth", [MAX_JSON_DEPTH + 1, 200, 1000, 5000, 50_000])
@pytest.mark.parametrize("path", ["/schemas", "/auth/login"])
def test_a_body_nested_too_deep_is_refused(shape: str, depth: int, path: str) -> None:
    count = len(_store.list_ids())

    res = client.post(path, content=_nested(depth, shape), headers=_JSON)

    _assert_too_deep(res)
    assert len(_store.list_ids()) == count


@pytest.mark.parametrize("shape", ["arrays", "objects", "mixed"])
def test_the_deepest_permitted_nesting_reaches_the_route(shape: str) -> None:
    res = client.post("/schemas", content=_nested(MAX_JSON_DEPTH, shape), headers=_JSON)

    # The route answers: this is no schema request -- but not "too deep".
    assert res.status_code == 422
    assert isinstance(res.json()["detail"], list)


def test_a_deeply_nested_value_in_an_ignored_field_is_refused_as_well() -> None:
    body = b'{"name": "Tief", "meta": ' + _nested(MAX_JSON_DEPTH, "arrays") + b"}"

    _assert_too_deep(client.post("/schemas", content=body, headers=_JSON))


def test_brackets_inside_strings_do_not_count() -> None:
    name = "[{" * 500 + '"\\' + "]}" * 3
    res = client.post("/schemas", json={"name": "Klammern", "pad": name})

    assert res.status_code == 201, res.text[:300]


def test_many_shallow_values_are_not_deep() -> None:
    body = json.dumps({"name": "Breit", "pad": [[{"a": [i]}] for i in range(5000)]}).encode()

    res = client.post("/schemas", content=body, headers=_JSON)

    assert res.status_code == 201, res.text[:300]


def test_an_unterminated_string_is_answered_quickly_and_by_the_parser() -> None:
    """The nesting check reads any text in one pass, valid JSON or not."""

    body = b'{"name": "' + b'\\"' * 400_000

    started = time.perf_counter()
    res = client.post("/schemas", content=body, headers=_JSON)
    elapsed = time.perf_counter() - started

    assert res.status_code == 422
    assert isinstance(res.json()["detail"], list)  # the parser's answer, as before
    assert elapsed < 10  # one pass: generous for a slow machine


# --- what people and connected systems really send --------------------------


def test_a_model_larger_than_any_delivered_one_is_imported() -> None:
    schema = create_empty_schema("Grosses Modell")
    after = "start"
    for index in range(300):
        schema = serial_insert(schema, f"Schritt {index} mit einem längeren Namen", after)
        after = next(
            node.id for node in schema.nodes.values() if node.label.startswith(f"Schritt {index} ")
        )
    xml = export_bpmn(schema)
    body = json.dumps({"xml": xml, "name": "Grosses Modell importiert"}).encode()
    assert len(body) > 150_000  # about twice the largest delivered model

    res = client.post("/bpmn-import", content=body, headers=_JSON)

    assert res.status_code == 201, res.text[:300]
    assert len(res.json()["nodes"]) == len(schema.nodes)


def test_every_delivered_model_stays_far_below_the_limit() -> None:
    """The delivered example models are the largest bodies the product itself
    produces (BPMN import of an exported model). They must keep a wide margin,
    so that the limit never meets a legitimate request."""

    schemas, instances, orgs, log = (
        InMemorySchemaStore(), InMemoryInstanceStore(), InMemoryOrgStore(), InMemoryAuditLog()
    )
    demo.load_demo(schema_store=schemas, instance_store=instances, org_store=orgs, audit_log=log)
    demo_o2c.load_o2c(schema_store=schemas, instance_store=instances, org_store=orgs, audit_log=log)

    largest = 0
    for schema_id in schemas.list_ids():
        schema = schemas.get(schema_id)
        assert schema is not None
        largest = max(largest, len(schema.model_dump_json().encode()))
        try:
            xml = export_bpmn(schema)
        except BpmnError:
            continue  # not every construct has a BPMN form
        largest = max(largest, len(json.dumps({"xml": xml}).encode()))

    assert largest > 10_000  # the measurement saw real models
    assert largest * 8 <= DEFAULT_MAX_BODY_BYTES
