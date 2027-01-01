# SPDX-License-Identifier: BUSL-1.1
"""What a client chose never shapes a log line.

A log line is always the server's own: a value a client chose (a login
name, a request path) takes up one bounded piece of one line, visibly
quoted. ``log_safe`` writes such a value quoted, cut to a fixed length and
with every unprintable character spelled out; the log lines that carry a
login name or a request path use it.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError, OperationalError

import procworks.api as api_module
from procworks.auth import LOG_VALUE_LIMIT, log_safe

client = TestClient(api_module.app, raise_server_exceptions=False)


# --- the helper -------------------------------------------------------------------


def test_ordinary_text_stays_readable() -> None:
    assert log_safe("erika.sander") == "'erika.sander'"
    assert log_safe("Jürgen Müßig") == "'Jürgen Müßig'"
    assert log_safe("/schemas/schema_7") == "'/schemas/schema_7'"
    assert log_safe("") == "''"


def test_no_value_is_written_as_a_dash() -> None:
    assert log_safe(None) == "-"


@pytest.mark.parametrize(
    "raw",
    [
        "x\nzweite zeile",
        "x\r\ndritte zeile",
        "x\x1b[2J",  # terminal escape sequence
        "x\u2028y",  # line separator
        "x\x85y",  # next line
        "x\x7fy\x00z\ty",
    ],
)
def test_unprintable_characters_are_spelled_out(raw: str) -> None:
    shown = log_safe(raw)
    assert shown.isprintable(), shown
    assert shown.startswith("'x")
    # Nothing is dropped silently: the value differs from the one without them.
    assert shown != log_safe("".join(ch for ch in raw if ch.isprintable()))


def test_a_long_value_is_cut_and_says_so() -> None:
    shown = log_safe("a" * 5_000)
    assert shown == "'" + "a" * LOG_VALUE_LIMIT + "'... (5000 characters)"
    assert LOG_VALUE_LIMIT == 80
    # Boundary: exactly the limit is shown whole.
    assert log_safe("b" * LOG_VALUE_LIMIT) == "'" + "b" * LOG_VALUE_LIMIT + "'"
    assert log_safe("c" * 9, limit=4) == "'cccc'... (9 characters)"


def test_the_cut_is_bounded_even_when_every_character_is_escaped() -> None:
    assert len(log_safe("\u2028" * 100_000)) < 1_000


def test_quotes_in_the_value_stay_inside_the_quoted_value() -> None:
    """The quoting holds for a value that contains quotes itself."""

    shown = log_safe("x' locked for 0:00:30 \"y")
    assert shown.isprintable()
    assert shown.startswith('"') or "\\'" in shown


# --- the request path in the log lines of the error handlers ------------------------

#: Escape sequence, line separator, next line, delete -- the characters a URL
#: parser leaves in a path.
_PATH = "/schemas/a%1B%5B2Jb%E2%80%A8c%C2%85d%7Fe"


def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "procworks.api"]


def test_an_outage_line_spells_out_the_path(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def down(*_args: object, **_kwargs: object) -> Any:
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    monkeypatch.setattr(api_module._store, "get", down)
    with caplog.at_level(logging.INFO, logger="procworks.api"):
        resp = client.get(_PATH)

    assert resp.status_code == 503 and resp.json()["detail"]["code"] == "DB.unavailable"
    lines = _messages(caplog)
    assert len(lines) == 1, lines
    assert lines[0].isprintable(), lines[0]
    assert lines[0].startswith("database not reachable during GET '/schemas/a\\x1b[2Jb")


def test_an_unexpected_database_error_line_spells_out_the_path(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*_args: object, **_kwargs: object) -> Any:
        raise IntegrityError("INSERT", {}, Exception("constraint"))

    monkeypatch.setattr(api_module._store, "get", broken)
    with caplog.at_level(logging.INFO, logger="procworks.api"):
        resp = client.get(_PATH)

    assert resp.status_code == 500 and resp.json()["detail"]["code"] == "DB.unexpected"
    lines = _messages(caplog)
    assert len(lines) == 1, lines
    assert lines[0].isprintable(), lines[0]
    assert lines[0].startswith("unexpected database error during GET '/schemas/a\\x1b[2Jb")


def test_an_ordinary_path_reads_as_before_apart_from_the_quotes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def down(*_args: object, **_kwargs: object) -> Any:
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    monkeypatch.setattr(api_module._store, "list_ids", down)
    with caplog.at_level(logging.INFO, logger="procworks.api"):
        client.get("/schemas")

    assert _messages(caplog) == ["database not reachable during GET '/schemas' (Exception)"]


def test_no_log_line_of_the_api_writes_the_path_as_received() -> None:
    """Guard: every use of the request path in a log call goes through ``log_safe``."""

    from pathlib import Path

    source = Path(api_module.__file__).read_text(encoding="utf-8")
    uses = [line.strip() for line in source.splitlines() if "request.url.path" in line]
    assert uses, "no log line names the request path any more -- adjust this guard"
    assert all(line == "log_safe(request.url.path)," for line in uses), uses
