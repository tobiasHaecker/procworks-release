# SPDX-License-Identifier: BUSL-1.1
"""The head of a request (request line and header fields) is bounded.

The assurance: however a delivered image is started, the server takes at most
64 KiB for the head of a request. What is larger is refused before the
application is asked, and the server's memory stays where it was.

The body has its own bound inside the application
(``test_request_body_limits.py``); the head is read before the application
runs, so its bound is part of the start command (see ``server_start.py``).
Checked in two ways: on the text of every delivered file that can start the
server, and on a running server that got exactly the switches of each file.
"""

from __future__ import annotations

import re
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from server_start import (
    HEAD_LIMIT,
    REPO_ROOT,
    ServerStart,
    api_image_start,
    delivered_starts,
    head_limit_problems,
    start_files,
)

_BOUNDED = f"--http h11 --h11-max-incomplete-event-size {HEAD_LIMIT}"
_BOUNDED_JSON = ", ".join(f'"{word}"' for word in _BOUNDED.split())

_STARTS = [start for start in delivered_starts() if start.application]
_each_start = pytest.mark.parametrize("start", _STARTS, ids=[start.place for start in _STARTS])


# --- the files ---------------------------------------------------------------


def test_every_delivered_start_bounds_the_request_head() -> None:
    problems = [
        problem
        for path in start_files()
        for problem in head_limit_problems(
            path.relative_to(REPO_ROOT).as_posix(), path.read_text(encoding="utf-8")
        )
    ]

    assert problems == []


def test_the_known_starts_are_among_the_files_looked_at() -> None:
    """The check above is not green because it found nothing.

    Every image recipe that names the server is found, and the files that
    could replace its start command (Compose, Helm) are looked at as well.
    """

    places = {start.place.rpartition(":")[0] for start in delivered_starts()}
    recipes = {
        path.relative_to(REPO_ROOT).as_posix()
        for area in ("core", "web", "deploy")
        for path in (REPO_ROOT / area).rglob("Dockerfile")
        if '"uvicorn"' in path.read_text(encoding="utf-8")
    }
    assert "core/Dockerfile" in recipes
    assert places == recipes

    looked_at = {path.relative_to(REPO_ROOT).as_posix() for path in start_files()}
    assert {
        "core/docker-entrypoint.sh",
        "deploy/docker-compose.full.yml",
        "deploy/helm/values.yaml",
        "deploy/helm/templates/api-deployment.yaml",
    } <= looked_at


def test_no_program_starts_the_server_from_code() -> None:
    """A start from Python would not carry the switches and not be found above."""

    pattern = re.compile(r"\buvicorn\.(?:run|Config|Server)\(|from uvicorn(?:\.\w+)* import")
    sources = [
        path
        for area in ("core/src", "deploy")
        for path in (REPO_ROOT / area).rglob("*.py")
        if not path.name.startswith("test_")
    ]
    assert sources
    assert [str(path) for path in sources if pattern.search(path.read_text(encoding="utf-8"))] == []


@pytest.mark.parametrize(
    "text",
    [
        f'CMD ["uvicorn", "app:app", "--port", "80", {_BOUNDED_JSON}]',
        f"exec uvicorn {_BOUNDED} pkg.app:app --no-proxy-headers",
        f"exec /opt/venv/bin/python -m uvicorn pkg.app:app {_BOUNDED}",
        "command:\n  - uvicorn\n  - app:app\n  - --http=h11\n"
        f"  - --h11-max-incomplete-event-size={HEAD_LIMIT}\n",
        '# CMD ["uvicorn", "app:app"]\nRUN pip install "uvicorn[standard]"\n',
    ],
    ids=["image", "shell", "module", "yaml list", "comment and package"],
)
def test_a_bounded_start_is_recognised_in_every_notation(text: str) -> None:
    assert head_limit_problems("x", text) == []


_NO_PARSER = "the bounding HTTP parser is not set (--http h11)"
_NO_LIMIT = f"the head is not bounded (--h11-max-incomplete-event-size {HEAD_LIMIT})"
_UNREADABLE = "this start of uvicorn cannot be read"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # the usual command without any of it
        ('CMD ["uvicorn", "app:app", "--port", "80"]', [_NO_PARSER, _NO_LIMIT]),
        # the parser alone: its own bound is another, undocumented one
        ("exec uvicorn app:app --http h11", [_NO_LIMIT]),
        # the bound alone: without the parser it has no effect
        (f"uvicorn app:app --h11-max-incomplete-event-size {HEAD_LIMIT}", [_NO_PARSER]),
        # another number than the documented one
        ("uvicorn app:app --http h11 --h11-max-incomplete-event-size 65537", [_NO_LIMIT]),
        # the last value counts
        (f"uvicorn app:app {_BOUNDED} --http auto", [_NO_PARSER]),
        # a Compose or Helm file that replaces the image's command
        ("services:\n  api:\n    command:\n      - uvicorn\n      - app:app\n",
         [_NO_PARSER, _NO_LIMIT]),
        ('args: ["uvicorn", "app:app", "--workers", "4"]', [_NO_PARSER, _NO_LIMIT]),
        # not readable is not "nothing to see"
        (f'exec uvicorn "$APPLICATION" {_BOUNDED}', [_UNREADABLE]),
        ("gunicorn app:app -k uvicorn.workers.UvicornWorker", [_UNREADABLE]),
    ],
)  # fmt: skip
def test_a_start_without_the_bound_is_named_with_its_reason(text: str, expected: list[str]) -> None:
    found = [problem.partition(": ")[2] for problem in head_limit_problems("x", text)]

    assert found == expected


# --- the running server ------------------------------------------------------

#: Answers every request with the size of the header fields it was given.
_APPLICATION = '''
async def app(scope, receive, send):
    if scope["type"] != "http":
        return
    size = sum(len(name) + len(value) for name, value in scope["headers"])
    body = str(size).encode()
    await send({"type": "http.response.start", "status": 200,
                "headers": [(b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})
'''

_FIRST_LINES = b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Fill: "
_END = b"\r\n\r\n"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextmanager
def _running(start: ServerStart, directory: Path) -> Iterator[tuple[int, int]]:
    """Run a small application with the switches of a delivered start.

    :param start: where the switches come from; only application, host and
        port are replaced.
    :param directory: empty directory for the application.
    :returns: port and process id, once the server accepts connections. The
        process is ended on leaving, by force if it does not end by itself.
    """

    (directory / "small_app.py").write_text(_APPLICATION, encoding="utf-8")
    port = _free_port()
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "--app-dir", str(directory), "--log-level", "critical",
         *start.command("small_app:app", port)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                assert server.poll() is None, "the server under test did not start"
                assert time.monotonic() < deadline, "the server under test did not answer in time"
                time.sleep(0.05)
        yield port, server.pid
    finally:
        server.terminate()
        try:
            server.wait(10)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(10)


def _answer(connection: socket.socket) -> bytes:
    """Read until the answer is complete enough to judge, or the server closed."""

    received = b""
    while _END not in received:
        piece = connection.recv(65536)
        if not piece:
            break
        received += piece
    return received


@_each_start
def test_a_head_of_exactly_the_limit_is_answered(start: ServerStart, tmp_path: Path) -> None:
    fill = HEAD_LIMIT - len(_FIRST_LINES) - len(_END)

    with (
        _running(start, tmp_path) as (port, _),
        socket.create_connection(("127.0.0.1", port), timeout=20) as connection,
    ):
        connection.sendall(_FIRST_LINES + b"a" * fill + _END)
        answer = _answer(connection)

    assert answer.startswith(b"HTTP/1.1 200 ")


@_each_start
def test_a_head_past_the_limit_is_refused(start: ServerStart, tmp_path: Path) -> None:
    """One byte past the limit with no end in sight: 400, connection closed.

    The byte is the last one sent, so nothing unread is left on the connection
    that could cut the answer off. The next request is served as usual.
    """

    fill = HEAD_LIMIT + 1 - len(_FIRST_LINES)

    with _running(start, tmp_path) as (port, _):
        with socket.create_connection(("127.0.0.1", port), timeout=20) as connection:
            connection.sendall(_FIRST_LINES + b"a" * fill)
            answer = _answer(connection)
            while piece := connection.recv(65536):  # returns b"" only once closed
                answer += piece
        assert answer.startswith(b"HTTP/1.1 400 ")
        assert answer.endswith(b"Invalid HTTP request received.")

        with socket.create_connection(("127.0.0.1", port), timeout=20) as connection:
            connection.sendall(_FIRST_LINES + b"a" + _END)
            assert _answer(connection).startswith(b"HTTP/1.1 200 ")


def _resident_bytes(pid: int) -> int:
    """Resident memory of a process in bytes, from the system's own ``ps``."""

    shown = subprocess.run(
        ["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, check=True
    )
    return int(shown.stdout) * 1024


@pytest.mark.skipif(shutil.which("ps") is None, reason="needs ps to read the server's memory")
@_each_start
def test_a_head_far_past_the_limit_takes_no_memory(start: ServerStart, tmp_path: Path) -> None:
    """Offered 32 MiB, the server ends the connection and keeps none of it.

    Both numbers have a wide margin: what the client gets rid of before it
    notices sits in the system's socket buffers, and the server may grow a
    little for other reasons.
    """

    piece = b"a" * 65536
    offered = 32 * 1024 * 1024
    margin = 16 * 1024 * 1024

    with _running(start, tmp_path) as (port, pid):
        with socket.create_connection(("127.0.0.1", port), timeout=20) as connection:
            connection.sendall(_FIRST_LINES + b"a" + _END)
            assert _answer(connection).startswith(b"HTTP/1.1 200 ")
        before = _resident_bytes(pid)

        sent = 0
        with socket.create_connection(("127.0.0.1", port), timeout=20) as connection:
            connection.sendall(_FIRST_LINES)
            try:
                while sent < offered:
                    connection.sendall(piece)
                    sent += len(piece)
            except OSError:
                pass  # the server has closed the connection

        assert sent < margin
        assert _resident_bytes(pid) - before < margin


def test_the_api_image_is_started_with_the_bound() -> None:
    """The start command of the API image, as uvicorn itself reads it."""

    import uvicorn

    context = uvicorn.main.make_context("uvicorn", api_image_start().command("a:b", 8000))

    assert context.params["http"] == "h11"
    assert context.params["h11_max_incomplete_event_size"] == HEAD_LIMIT
