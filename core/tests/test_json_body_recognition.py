# SPDX-License-Identifier: BUSL-1.1
"""Every body that some layer reads as JSON has passed the boundary's checks.

One function decides whether a request body is JSON
(``api._is_json_body``), and it never decides more narrowly than the web
framework behind it: whatever spelling of ``Content-Type`` makes the framework
parse a body, the same body has been checked for nesting, encoding and
characters that cannot be stored before. The refusal is the one the plain
spelling gets, and nothing is stored -- with either store.

Guarded twice: with the spellings themselves, end to end, and by asking the
installed framework about every byte value in every position of the header, so
that a new framework version with another reading is noticed here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

import anyio
import pytest
from fastapi import Body, FastAPI
from sql_backed_api import use_sql_backend

import procworks.api as api_module

_Headers = list[tuple[bytes, bytes]]


def _types(*values: bytes) -> _Headers:
    """One ``Content-Type`` header per value, in this order."""

    return [(b"content-type", value) for value in values]


#: Spellings of a JSON type that the framework reads as JSON (or, for the last
#: ones, that another version or another layer may read as JSON).
_SPELLINGS: dict[str, _Headers] = {
    "plain": _types(b"application/json"),
    "upper case": _types(b"APPLICATION/JSON"),
    "with a parameter": _types(b"application/json; charset=utf-8"),
    "blank before the parameter": _types(b"application/json \t;charset=utf-8"),
    "no-break space at the end": _types(b"application/json\xa0"),
    "no-break space at the start": _types(b"\xa0application/json"),
    "no-break space before the parameter": _types(b"application/json\xa0; charset=utf-8"),
    "next line at the end": _types(b"application/json\x85"),
    "separator control at the end": _types(b"application/json\x1f"),
    "structured suffix": _types(b"application/problem+json"),
    "structured suffix and no-break space": _types(b"application/problem+JSON\xa0"),
    "empty parameter": _types(b"application/json;"),
    "given twice": _types(b"application/json", b"text/plain"),
    "given twice, foreign first": _types(b"text/plain", b"application/json"),
    "missing": [],
    "empty": _types(b""),
    "blank": _types(b" \xa0"),
}

_DEEP = b'{"name": "Tief", "meta": ' + b"[" * 5000 + b"]" * 5000 + b"}"

#: Bodies the boundary refuses, with the code of the refusal.
_REFUSED: dict[str, bytes] = {
    "REQ.too-deep": _DEEP,
    "REQ.nul-character": b'{"name": "A\\u0000B"}',
    "REQ.lone-surrogate": b'{"name": "A\\ud800B"}',
    "REQ.invalid-encoding": b'{"name": "A\xed\xa0\x80B"}',
}


def _ask(application: Any, path: str, headers: _Headers, body: bytes) -> tuple[int, Any]:
    """Send one POST as a bare ASGI conversation (the headers byte for byte).

    :returns: the status and the decoded JSON answer.
    """

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(),
        "query_string": b"", "root_path": "",
        "headers": [(b"host", b"testserver"), *headers],
        "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
    }
    pending = [{"type": "http.request", "body": body, "more_body": False}]
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return pending.pop(0) if pending else {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def run() -> None:
        await application(scope, receive, send)

    anyio.run(run)
    answer = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return sent[0]["status"], json.loads(answer)


@pytest.fixture(params=["memory", "sql"])
def _either_store(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The in-memory stores of the suite, or a fresh database."""

    if request.param == "sql":
        use_sql_backend(monkeypatch, tmp_path)


@pytest.mark.usefixtures("_either_store")
@pytest.mark.parametrize("spelling", list(_SPELLINGS))
def test_the_checks_run_for_every_spelling_of_the_json_type(spelling: str) -> None:
    before = api_module._store.list_ids()
    orgs = api_module._org_store.list_ids()

    for code, body in _REFUSED.items():
        for path in ("/schemas", "/org-models"):
            status, answer = _ask(api_module.app, path, _SPELLINGS[spelling], body)

            assert status == 422, (code, path, answer)
            assert isinstance(answer["detail"], dict), (code, path, answer)
            assert answer["detail"]["code"] == code
            assert answer["detail"]["params"]["where"] == "body"

    assert api_module._store.list_ids() == before
    assert api_module._org_store.list_ids() == orgs


@pytest.mark.parametrize(
    "spelling", ["plain", "no-break space at the end", "structured suffix", "given twice"]
)
def test_an_ordinary_request_is_answered_as_before(spelling: str) -> None:
    status, answer = _ask(
        api_module.app, "/schemas", _SPELLINGS[spelling], '{"name": "Prüfung 😀"}'.encode()
    )

    assert (status, answer["name"]) == (201, "Prüfung 😀")


@pytest.mark.parametrize(
    "media", [b"application/octet-stream", b"text/plain; charset=utf-8", b"application/xml"]
)
def test_a_body_of_another_type_stays_unread(media: bytes) -> None:
    assert not api_module._is_json_body({"type": "http", "headers": _types(media)})


# --- the framework's own reading ---------------------------------------------


def _framework(strict: bool) -> FastAPI:
    """An application whose one route tells what the framework made of the body."""

    application = FastAPI(strict_content_type=strict)

    def kind(value: Annotated[Any, Body()]) -> str:
        return type(value).__name__

    application.add_api_route("/kind", kind, methods=["POST"])
    return application


def _header_corpus() -> list[_Headers]:
    """Every byte value in every position of the header where it could matter,
    for both forms of a JSON type, plus the spellings above."""

    corpus = list(_SPELLINGS.values())
    for number in range(256):
        byte = bytes([number])
        for media in (b"application/json", b"application/a+json"):
            corpus.append(_types(byte + media))
            corpus.append(_types(media + byte))
            corpus.append(_types(media + byte + b";a=b"))
            corpus.append(_types(media.replace(b"/", b"/" + byte)))
            corpus.append(_types(media.replace(b"/", byte + b"/")))
            corpus.append(_types(media.replace(b"json", b"js" + byte + b"on")))
    return corpus


@pytest.mark.parametrize("strict", [True, False])
def test_the_framework_never_parses_a_body_the_boundary_takes_for_something_else(
    strict: bool,
) -> None:
    application = _framework(strict)
    parsed = 0
    missed = []

    for headers in _header_corpus():
        _, kind = _ask(application, "/kind", headers, b"[1]")
        if kind != "list":
            continue
        parsed += 1
        if not api_module._is_json_body({"type": "http", "headers": headers}):
            missed.append(headers)

    assert parsed > len(_SPELLINGS)  # the comparison saw bodies being parsed
    assert missed == []
