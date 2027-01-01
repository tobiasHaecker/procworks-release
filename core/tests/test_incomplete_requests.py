# SPDX-License-Identifier: BUSL-1.1
"""A request whose body has not arrived completely runs no route.

The promise holds for every route -- also for one that takes no body and
never asks for it --, for every content type, for every way of announcing the
body (a length, pieces without a length) and whoever ends the connection: the
client itself or a proxy in front of the server. Nothing is stored, recorded
or queued for delivery, and the memory counted for the body is given back.

The other half is guarded as well: a request that *has* arrived completely
runs as ever. A request without a body is complete with its head, and a client
that goes away after its last byte does not take the request back.

Driven as bare ASGI conversations with the messages the server hands in; the
same promise on a running server is in
``test_request_body_limit_on_the_server.py``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import pytest
from fastapi.testclient import TestClient
from sql_backed_api import use_sql_backend
from sqlalchemy import MetaData, create_engine, select

import procworks.api as api_module
from procworks.api import DEFAULT_MAX_BODY_BYTES, app

client = TestClient(app)

_CHUNKED = (b"transfer-encoding", b"chunked")
_PIECE = b" " * 65536


def _length(size: int) -> tuple[bytes, bytes]:
    return (b"content-length", str(size).encode())


def _type(media: bytes) -> tuple[bytes, bytes]:
    return (b"content-type", media)


_JSON = _type(b"application/json")
_TEXT = _type(b"text/plain")

_Headers = list[tuple[bytes, bytes]]


class _Conversation:
    """One request as the server hands it to the application.

    :param headers: the headers besides ``Host``.
    :param pieces: the pieces of the body that arrive.
    :param complete: whether the last piece ends the body; if not, it
        announces more. After the pieces the client is gone.
    """

    def __init__(
        self, method: str, path: str, headers: _Headers, pieces: list[bytes], *, complete: bool
    ) -> None:
        self._scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
            "query_string": b"", "root_path": "", "headers": [(b"host", b"testserver"), *headers],
            "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
        }
        self._pieces = list(pieces)
        self._complete = complete
        self.sent: list[dict[str, Any]] = []

    async def _receive(self) -> dict[str, Any]:
        if not self._pieces:
            return {"type": "http.disconnect"}
        piece = self._pieces.pop(0)
        more = bool(self._pieces) or not self._complete
        return {"type": "http.request", "body": piece, "more_body": more}

    async def _send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)

    def run(self, application: Any = app) -> int | None:
        """Hold the conversation.

        :returns: the status of the answer; ``None`` when none was given.
        """

        async def hold() -> None:
            await application(self._scope, self._receive, self._send)

        anyio.run(hold)
        return int(self.sent[0]["status"]) if self.sent else None


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[], dict[str, list[str]]]:
    """The API on a fresh database.

    :returns: a function that reads every row of every table -- models,
        instances, audit log, outbox and all the rest.
    """

    engine = create_engine(use_sql_backend(monkeypatch, tmp_path))

    def rows() -> dict[str, list[str]]:
        tables = MetaData()
        tables.reflect(engine)
        with engine.connect() as connection:
            return {
                name: sorted(repr(row) for row in connection.execute(select(table)))
                for name, table in tables.tables.items()
            }

    yield rows
    engine.dispose()


def _ok(answer: Any) -> Any:
    assert answer.status_code in (200, 201), answer.text
    return answer.json()


def _model(*, released: bool) -> tuple[str, str]:
    """A model with one step for the agent ``a1``; returns its id and the step's."""

    schema = _ok(client.post("/schemas", json={"name": "Modell"}))["id"]
    step = {"label": "Prüfen", "after_node_id": "start"}
    nodes = _ok(client.post(f"/schemas/{schema}/serial-insert", json=step))["nodes"]
    [node] = [node for node in nodes if node not in ("start", "end")]
    _ok(client.post(f"/schemas/{schema}/agents", json={"name": "Ada", "agent_id": "a1"}))
    rule = {"node_id": node, "rule": {"kind": "AGENT", "ref": "a1"}}
    _ok(client.post(f"/schemas/{schema}/staff-rule", json=rule))
    if released:
        _ok(client.post(f"/schemas/{schema}/release"))
    return schema, node


def _webhook() -> str:
    subscription = {"url": "https://hooks.example/in", "events": ["instance.started"]}
    return str(_ok(client.post("/v1/webhooks", json=subscription))["id"])


_Prepared = tuple[str, str, bytes]  # method, path, a valid body


def _release() -> _Prepared:
    return "POST", f"/schemas/{_model(released=False)[0]}/release", b""


def _delete_step() -> _Prepared:
    schema, node = _model(released=False)
    return "DELETE", f"/schemas/{schema}/nodes/{node}", b""


def _start() -> _Prepared:
    _webhook()  # a start queues a delivery as well
    return "POST", f"/schemas/{_model(released=True)[0]}/instances", b""


def _delete_webhook() -> _Prepared:
    return "DELETE", f"/v1/webhooks/{_webhook()}", b""


def _delete_template() -> _Prepared:
    template = {"schema_id": _model(released=True)[0], "name": "Vorlage"}
    return "DELETE", f"/templates/{_ok(client.post('/templates', json=template))['id']}", b""


def _delete_absence() -> _Prepared:
    _model(released=True)
    window = {"start_at": "2027-01-01T00:00:00Z", "end_at": "2027-01-02T00:00:00Z"}
    absence = _ok(client.post("/agents/a1/absences", json=window))["id"]
    return "DELETE", f"/agents/a1/absences/{absence}", b""


def _create() -> _Prepared:
    return "POST", "/schemas", b'{"name": "Neu"}'


def _claim() -> _Prepared:
    schema, node = _model(released=True)
    instance = _ok(client.post(f"/schemas/{schema}/instances"))["id"]
    body = json.dumps({"node_id": node, "agent_id": "a1"}).encode()
    return "POST", f"/instances/{instance}/claim", body


_TAKE_NO_BODY = [
    _release, _delete_step, _start, _delete_webhook, _delete_template, _delete_absence,
]
_TAKE_A_BODY = [_create, _claim]


def _cut_off(body: bytes) -> dict[str, tuple[_Headers, list[bytes]]]:
    """The ways a request can end before its body does.

    :param body: a body the route would accept; it arrives in full where the
        way allows it, only its end is missing.
    :returns: per way the headers and the pieces that still arrive.
    """

    some = body or b"{}"
    to_the_limit = [_PIECE] * (DEFAULT_MAX_BODY_BYTES // len(_PIECE))
    return {
        "json, in pieces": ([_JSON, _CHUNKED], [some]),
        "json, shorter than announced": ([_JSON, _length(len(some) + 1)], [some]),
        "json, nothing of what was announced": ([_JSON, _length(100)], []),
        "json, no piece at all": ([_JSON, _CHUNKED], []),
        "json, an empty first piece": ([_JSON, _CHUNKED], [b""]),
        "json, exactly up to the limit": ([_JSON, _CHUNKED], [some, *to_the_limit[:-1]]),
        "json, both ways of announcing": ([_JSON, _length(len(some)), _CHUNKED], [some]),
        "no type, in pieces": ([_CHUNKED], [some]),
        "text, in pieces": ([_TEXT, _CHUNKED], [some]),
        "text, shorter than announced": ([_TEXT, _length(len(some) + 1)], [some]),
        "text, nothing of what was announced": ([_TEXT, _length(100)], []),
        "text, exactly up to the limit": ([_TEXT, _CHUNKED], to_the_limit),
        "binary, in pieces": ([_type(b"application/octet-stream"), _CHUNKED], [b"\x00\xff"]),
        "neither length nor pieces announced": ([_JSON], [some]),
    }


@pytest.mark.parametrize("prepare", [*_TAKE_NO_BODY, *_TAKE_A_BODY], ids=lambda f: f.__name__)
def test_a_request_cut_off_in_its_body_changes_nothing(
    prepare: Callable[[], _Prepared], stored: Callable[[], dict[str, list[str]]]
) -> None:
    method, path, body = prepare()
    before = stored()

    ran = {}
    for way, (headers, pieces) in _cut_off(body).items():
        status = _Conversation(method, path, headers, pieces, complete=False).run()
        # Nobody is left to answer; above all nobody is told of a success.
        if status is not None or stored() != before:
            ran[way] = status
        assert api_module._body_ledger.held == 0
        assert api_module._small_bodies.used == api_module._large_bodies.used == 0
    assert ran == {}

    # The very same request, complete: the route runs and the change is stored.
    pieces = [body[:3], body[3:]]
    status = _Conversation(method, path, [_JSON, _CHUNKED], pieces, complete=True).run()
    assert status in (200, 201, 204)
    assert stored() != before


@pytest.mark.parametrize("prepare", _TAKE_NO_BODY, ids=lambda f: f.__name__)
@pytest.mark.parametrize(
    ("headers", "pieces"),
    [
        ([], []),
        ([_JSON], []),
        ([_TEXT], []),
        ([_JSON, _length(0)], []),
        ([_JSON, _length(2)], [b"{", b"}"]),
        ([_TEXT, _length(5)], [b"hallo"]),
    ],
    ids=["no body", "json", "text", "length zero", "all of it", "all of it, text"],
)
def test_who_goes_away_after_the_whole_request_has_still_sent_it(
    prepare: Callable[[], _Prepared],
    headers: _Headers,
    pieces: list[bytes],
    stored: Callable[[], dict[str, list[str]]],
) -> None:
    """Everything that was announced has arrived; the client is gone before the
    application asks. (The end of the body is not reported any more then --
    only the disconnect.)"""

    method, path, _ = prepare()
    before = stored()

    status = _Conversation(method, path, headers, pieces, complete=False).run()

    assert status in (200, 201, 204)
    assert stored() != before


def test_a_complete_body_is_used_although_the_client_is_gone(
    stored: Callable[[], dict[str, list[str]]],
) -> None:
    method, path, body = _create()

    status = _Conversation(
        method, path, [_JSON, _length(len(body))], [body], complete=False
    ).run()

    assert status == 201
    assert "Neu" in "".join(stored()["process_schema"])


# --- complete requests are passed on unchanged -------------------------------


def _layers(application: Any) -> Any:
    """``application`` behind the two layers that see every request body."""

    return api_module._LimitRequestBody(api_module._RejectNulCharacters(application))


@pytest.mark.parametrize("method", ["GET", "HEAD", "POST"])
@pytest.mark.parametrize("media", [_JSON, _TEXT, None], ids=["json", "text", "no type"])
@pytest.mark.parametrize("pieces", [[b""], [b'"a', b'b"']], ids=["empty", "a body"])
def test_a_complete_body_reaches_the_application_byte_for_byte(
    method: str, media: tuple[bytes, bytes] | None, pieces: list[bytes]
) -> None:
    seen: list[bytes] = []

    async def application(scope: Any, receive: Any, send: Any) -> None:
        body, more = b"", True
        while more:
            message = await receive()
            assert message["type"] == "http.request"
            body += message["body"]
            more = message["more_body"]
        seen.append(body)
        assert (await receive())["type"] == "http.disconnect"
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    headers = [media] if media else []
    whole = b"".join(pieces)
    status = _Conversation(
        method, "/", [*headers, _length(len(whole))], pieces, complete=True
    ).run(_layers(application))

    assert status == 204
    assert seen == [whole]


@pytest.mark.parametrize(
    ("media", "pieces"),
    [(None, [b""]), (_JSON, [b""]), (_TEXT, [b""]), (_TEXT, [b"hallo"])],
    ids=["no type", "json", "text", "text with a body"],
)
def test_an_answer_in_pieces_goes_out_piece_by_piece(
    media: tuple[bytes, bytes] | None, pieces: list[bytes]
) -> None:
    """An answer that is made step by step is not held back until its end."""

    headers = [media] if media else []
    conversation = _Conversation("GET", "/", headers, pieces, complete=True)
    out_already: list[int] = []

    async def application(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        for _ in range(3):
            await send({"type": "http.response.body", "body": b"x", "more_body": True})
            out_already.append(len(conversation.sent))
        await send({"type": "http.response.body", "body": b""})

    assert conversation.run(_layers(application)) == 200
    assert out_already == [2, 3, 4]
