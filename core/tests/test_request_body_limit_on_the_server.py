# SPDX-License-Identifier: BUSL-1.1
"""The size limit on a real server: what the answer says is what happened.

The tests of the ASGI conversation (``test_request_body_limits.py``) drive the
application by hand. Here the API runs under uvicorn, once with each of its
two HTTP parsers and once with the switches of the delivered image, and a
client speaks plain HTTP over a socket:

* an upload without a declared length that passes the limit is answered 413,
  and the route it was sent to has not run -- shown on a route that takes no
  body and changes state (releasing a model);
* the same upload within the limit reaches the route;
* an upload that ends before its body does -- the client or a proxy in
  between closes the connection -- reaches no route either, whatever its type
  and however it was announced, while a client that goes away after the last
  byte of its request has still sent it;
* an upload that takes too long gets one answer that says so, and the
  connection is closed;
* a declared length is the server's word: it hands the application no byte
  beyond it, so an understated length cannot carry a larger body past the
  limit -- and never yields a refusal for something that happened anyway;
* the bound the image sets for the *head* of a request does not touch the
  body: a body within its own limit arrives, however it is sent.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from server_start import HEAD_LIMIT, api_image_start

from procworks.api import DEFAULT_MAX_BODY_BYTES

_SOURCES = Path(__file__).resolve().parents[1] / "src"

#: Settings of the machine running the tests that would change the server
#: under test (a database, a login, another limit).
_UNWANTED = ("DATABASE_URL", "PROCWORKS_AUTH", "PROCWORKS_MAX_BODY_BYTES")

_PIECE = b" " * 65536

#: How the server is started: with either HTTP parser of uvicorn at its own
#: defaults, and with exactly the switches of the API image.
_DEFAULTS = ["--host", "127.0.0.1", "--http"]
_WAYS_TO_START = ["h11", "httptools", "image"]


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _ask(port: int, method: str, path: str, body: Any = None) -> tuple[int, Any]:
    """One ordinary request to the server under test.

    :returns: status and decoded JSON answer (``None`` for an empty one).
    """

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        payload = None if body is None else json.dumps(body).encode()
        headers = {} if payload is None else {"Content-Type": "application/json"}
        connection.request(method, path, body=payload, headers=headers)
        answer = connection.getresponse()
        text = answer.read()
        return answer.status, json.loads(text) if text else None
    finally:
        connection.close()


#: Runs uvicorn with a shorter time for a larger body to arrive: the first
#: argument, in seconds; the others are uvicorn's own.
_WITH_SHORTER_ARRIVAL = """
import sys
from procworks import request_load
request_load.ARRIVAL_SECONDS = float(sys.argv.pop(1))
import uvicorn
uvicorn.main()
"""


@contextmanager
def _server(way: str, *, arrival: float | None = None) -> Iterator[int]:
    """The API under uvicorn, started in the given way, in memory, no login.

    :param way: ``h11`` or ``httptools`` (uvicorn's ``--http``), or ``image``
        for the start command of the API image (application and switches as
        given there; only host and port are those of the test).
    :param arrival: seconds a larger body may take to arrive; ``None`` leaves
        the time of the product.
    :returns: the port it listens on, once ``/health`` answers.
    """

    port = _free_port()
    start = api_image_start()
    arguments = (
        start.command(start.application, port)
        if way == "image"
        else ["procworks.api:app", *_DEFAULTS, way, "--port", str(port)]
    )
    env = {key: value for key, value in os.environ.items() if key not in _UNWANTED}
    env["PYTHONPATH"] = str(_SOURCES)
    env["PROCWORKS_ESCALATION_SWEEP_SECONDS"] = "0"
    uvicorn = (
        ["-m", "uvicorn"] if arrival is None else ["-c", _WITH_SHORTER_ARRIVAL, str(arrival)]
    )
    server = subprocess.Popen(
        [sys.executable, *uvicorn, *arguments, "--log-level", "warning"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                if _ask(port, "GET", "/health")[0] == 200:
                    break
            except OSError:
                pass
            assert server.poll() is None, "the server under test did not start"
            assert time.monotonic() < deadline, "the server under test did not answer in time"
            time.sleep(0.1)
        yield port
    finally:
        server.terminate()
        server.wait(10)


def _upload(port: int, path: str, pieces: list[bytes], *, declared: int | None) -> tuple[int, Any]:
    """Send a JSON upload piece by piece and read the first answer.

    :param pieces: the body as the client writes it.
    :param declared: ``Content-Length``; ``None`` sends the pieces chunked,
        without announcing a length.
    :returns: status of the first answer on the connection and its decoded
        JSON (``None`` when it is empty or no JSON, e.g. the server's own
        answer to a malformed request).

    The client keeps writing whatever the server has answered meanwhile, as a
    client does that only reads once its upload is out; a connection the
    server has closed by then ends the writing early.
    """

    head = f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
    head += (
        "Transfer-Encoding: chunked\r\n\r\n"
        if declared is None
        else f"Content-Length: {declared}\r\n\r\n"
    )
    with socket.create_connection(("127.0.0.1", port), timeout=20) as connection:
        connection.sendall(head.encode())
        try:
            for piece in pieces:
                if declared is None:
                    piece = f"{len(piece):x}\r\n".encode() + piece + b"\r\n"
                connection.sendall(piece)
            if declared is None:
                connection.sendall(b"0\r\n\r\n")
        except OSError:
            pass
        answer = http.client.HTTPResponse(connection)
        answer.begin()
        text = answer.read()
        try:
            return answer.status, json.loads(text) if text else None
        except ValueError:
            return answer.status, None


def _send_and_go(port: int, path: str, headers: str, body: bytes) -> None:
    """Send a POST, exactly these bytes, and close without reading an answer.

    :param headers: the header lines besides ``Host``, each with its line end.
    :param body: what follows the head on the connection.
    """

    head = f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n{headers}\r\n"
    with socket.create_connection(("127.0.0.1", port), timeout=20) as connection:
        connection.sendall(head.encode() + body)


def _draft(port: int) -> str:
    status, created = _ask(port, "POST", "/schemas", {"name": "Vor der Freigabe"})
    assert status == 201
    return str(created["id"])


def _state(port: int, schema_id: str) -> str:
    return str(_ask(port, "GET", f"/schemas/{schema_id}")[1]["lifecycle_state"])


@pytest.mark.parametrize("way", _WAYS_TO_START)
def test_a_refused_upload_changes_nothing_on_a_real_server(way: str) -> None:
    too_many = 2 * DEFAULT_MAX_BODY_BYTES // len(_PIECE)

    with _server(way) as port:
        schema_id = _draft(port)
        release = f"/schemas/{schema_id}/release"

        # Over the limit, no length announced: refused, and not released.
        status, answer = _upload(port, release, [_PIECE] * too_many, declared=None)
        assert status == 413
        assert answer["detail"]["code"] == "REQ.too-large"
        assert answer["detail"]["params"] == {"limit_bytes": DEFAULT_MAX_BODY_BYTES}
        assert _state(port, schema_id) == "ENTWURF"

        # The server goes on answering, and the same upload within the limit
        # reaches the route.
        status, answer = _upload(port, release, [b"{", b"}"], declared=None)
        assert status == 200
        assert answer["lifecycle_state"] == "RELEASED"
        assert _state(port, schema_id) == "RELEASED"


@pytest.mark.parametrize("way", _WAYS_TO_START)
def test_an_upload_that_ends_too_early_changes_nothing_on_a_real_server(way: str) -> None:
    json_type, text_type = "Content-Type: application/json\r\n", "Content-Type: text/plain\r\n"
    chunked = "Transfer-Encoding: chunked\r\n"
    whole_limit = (b"%x\r\n" % len(_PIECE) + _PIECE + b"\r\n") * (
        DEFAULT_MAX_BODY_BYTES // len(_PIECE)
    )
    cut_off = {
        "json, last piece missing": (json_type + chunked, b"2\r\n{}\r\n"),
        "json, last piece missing at the limit": (json_type + chunked, whole_limit),
        "json, shorter than announced": (json_type + "Content-Length: 9\r\n", b"{}"),
        "json, only the head": (json_type + "Content-Length: 9\r\n", b""),
        "text, last piece missing": (text_type + chunked, b"2\r\n{}\r\n"),
        "text, last piece missing at the limit": (text_type + chunked, whole_limit),
        "text, shorter than announced": (text_type + "Content-Length: 9\r\n", b"{}"),
        "text, only the head": (text_type + "Content-Length: 9\r\n", b""),
        "text, waiting to be asked": (
            text_type + "Content-Length: 9\r\nExpect: 100-continue\r\n", b""
        ),
        "no type, last piece missing": (chunked, b"2\r\n{}\r\n"),
    }
    complete = {
        "no body": ("", b""),
        "json": (json_type + "Content-Length: 2\r\n", b"{}"),
        "json in pieces": (json_type + chunked, b"2\r\n{}\r\n0\r\n\r\n"),
        "text": (text_type + "Content-Length: 2\r\n", b"{}"),
        "text in pieces": (text_type + chunked, b"2\r\n{}\r\n0\r\n\r\n"),
    }

    with _server(way) as port:
        drafts = {name: _draft(port) for name in (*cut_off, *complete)}
        for name, (headers, body) in {**cut_off, **complete}.items():
            _send_and_go(port, f"/schemas/{drafts[name]}/release", headers, body)

        # The complete ones were sent last; once they are through, so are the
        # others -- with a moment more, to be sure.
        deadline = time.monotonic() + 20
        while any(_state(port, drafts[name]) != "RELEASED" for name in complete):
            assert time.monotonic() < deadline, {n: _state(port, drafts[n]) for n in complete}
            time.sleep(0.05)
        time.sleep(0.5)
        ran = [name for name in cut_off if _state(port, drafts[name]) != "ENTWURF"]
        assert ran == []


@pytest.mark.parametrize("way", _WAYS_TO_START)
def test_an_upload_that_is_too_slow_gets_one_answer_and_the_connection_is_closed(
    way: str,
) -> None:
    """The refusal has a status no browser answers by sending the request
    again on its own (as it does for a 408): the person gets to read it."""

    with _server(way, arrival=1.0) as port:
        schema_id = _draft(port)
        head = (
            f"POST /schemas/{schema_id}/release HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            f"Content-Type: application/json\r\nContent-Length: {2 * len(_PIECE)}\r\n\r\n"
        )
        received = b""
        with socket.create_connection(("127.0.0.1", port), timeout=20) as connection:
            connection.sendall(head.encode() + _PIECE)  # and the rest never comes
            while part := connection.recv(65536):  # until the server closes
                received += part

        assert received.count(b"HTTP/1.1 ") == 1
        answer_head, _, answer = received.partition(b"\r\n\r\n")
        assert answer_head.startswith(b"HTTP/1.1 400 ")
        assert b"\r\nconnection: close" in answer_head.lower()
        assert json.loads(answer)["detail"]["code"] == "REQ.too-slow"
        assert _state(port, schema_id) == "ENTWURF"


@pytest.mark.parametrize("way", _WAYS_TO_START)
def test_an_understated_length_carries_nothing_past_the_limit(way: str) -> None:
    """The server ends the body at the declared length: the application gets
    those ten bytes -- a complete, small request -- and no more. What follows
    on the connection is a second, malformed request to the server.

    Which answer the client reads first is the parser's business (the route's
    own, or the server's 400 for the bytes that follow). What must hold with
    both: no refusal for size, because nothing over the limit reached the
    application, and an answer of the route that agrees with the state.
    """

    too_many = 2 * DEFAULT_MAX_BODY_BYTES // len(_PIECE)

    with _server(way) as port:
        schema_id = _draft(port)

        status, answer = _upload(
            port, f"/schemas/{schema_id}/release", [_PIECE] * too_many, declared=10
        )

        assert status in (200, 400)
        if status == 200:
            assert answer["lifecycle_state"] == "RELEASED"
            assert _state(port, schema_id) == "RELEASED"
        # Still there for the next caller.
        assert _ask(port, "GET", "/health")[0] == 200


@pytest.mark.parametrize("sent_as", ["declared", "one chunk", "many chunks"])
def test_a_large_allowed_body_arrives_at_the_delivered_server(sent_as: str) -> None:
    """The bound for the head does not lower the bound for the body.

    A body of 900 KiB -- many times the head's bound, within the body's own --
    reaches the route whether its length is announced, it comes as one chunk
    or in many. One byte over the body's limit is refused with that limit.
    """

    content = json.dumps({"name": "Großer Rumpf"}).encode()
    body = content + b" " * (900 * 1024 - len(content))
    assert HEAD_LIMIT < len(body) < DEFAULT_MAX_BODY_BYTES
    in_parts = [body[at : at + 65536] for at in range(0, len(body), 65536)]

    with _server("image") as port:
        status, answer = _upload(
            port,
            "/schemas",
            in_parts if sent_as == "many chunks" else [body],
            declared=len(body) if sent_as == "declared" else None,
        )
        assert status == 201
        assert answer["name"] == "Großer Rumpf"

        over = content + b" " * (DEFAULT_MAX_BODY_BYTES + 1 - len(content))
        status, answer = _upload(
            port, "/schemas", [over], declared=len(over) if sent_as == "declared" else None
        )
        assert status == 413
        assert answer["detail"]["code"] == "REQ.too-large"
        assert answer["detail"]["params"] == {"limit_bytes": DEFAULT_MAX_BODY_BYTES}
