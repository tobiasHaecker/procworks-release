# SPDX-License-Identifier: BUSL-1.1
"""On a SQLite file writers wait for each other, and reading goes on meanwhile.

SQLite lets one unit of work write at a time. A unit that talks to a connected
system may hold the others up for seconds; they wait for it instead of
reporting that the database is out of reach. The wait has an end. A reader
always finds a connection, and a thread as long as fewer requests are waiting
than the server has threads -- beyond that it waits like they do.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from database_url import postgres_requested
from fastapi.testclient import TestClient
from sql_backed_api import use_sql_backend
from sqlalchemy.pool import QueuePool

from procworks import api as api_module
from procworks import db

_on_a_file = pytest.mark.skipif(
    postgres_requested(), reason="about the write lock of a SQLite file"
)


@pytest.fixture
def file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    """The API works on this SQLite file."""

    return use_sql_backend(monkeypatch, tmp_path).removeprefix("sqlite:///")


@contextmanager
def _somebody_writing(file: str) -> Iterator[None]:
    """Hold the write lock of the file, as another unit of work does."""

    writer = sqlite3.connect(file, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        yield
    finally:
        writer.execute("ROLLBACK")
        writer.close()


class _Writers:
    """Requests that each create a model, all at the same time."""

    def __init__(self, client: TestClient, count: int) -> None:
        self.answers: list[Any] = []
        self._threads = [
            threading.Thread(target=self._create, args=(client, f"Modell {i}"))
            for i in range(count)
        ]
        for thread in self._threads:
            thread.start()

    def _create(self, client: TestClient, name: str) -> None:
        self.answers.append(client.post("/schemas", json={"name": name}))

    def finish(self) -> list[int]:
        for thread in self._threads:
            thread.join(60)
        assert not any(thread.is_alive() for thread in self._threads)
        return sorted(answer.status_code for answer in self.answers)


@_on_a_file
def test_writers_wait_for_a_long_unit_and_readers_do_not(file: str) -> None:
    with TestClient(api_module.app) as client:
        with _somebody_writing(file):
            began = time.monotonic()
            writers = _Writers(client, 20)
            slowest = 0.0
            while time.monotonic() - began < 6.0:
                asked = time.monotonic()
                assert client.get("/schemas").status_code == 200
                slowest = max(slowest, time.monotonic() - asked)
                time.sleep(0.2)
            assert writers.answers == []  # nobody gave up, nobody got past
        assert writers.finish() == [201] * 20
        assert len(client.get("/schemas").json()) == 20
    assert slowest < 3.0


@_on_a_file
def test_the_wait_ends_with_the_answer_of_an_outage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(db, "SQLITE_LOCK_WAIT_SECONDS", 0.3)
    file = use_sql_backend(monkeypatch, tmp_path).removeprefix("sqlite:///")
    with TestClient(api_module.app) as client:
        with _somebody_writing(file):
            refused = client.post("/schemas", json={"name": "Modell"})
        assert refused.status_code == 503
        assert refused.json()["detail"]["code"] == "DB.unavailable"
        assert refused.headers["Retry-After"]
        assert client.get("/schemas").json() == []
        assert client.post("/schemas", json={"name": "Modell"}).status_code == 201


@_on_a_file
def test_who_finds_no_place_in_the_queue_is_told_so(
    file: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Who finds no place in the queue waits briefly for one, then is told so."""

    monkeypatch.setattr(db, "_sqlite_queue", threading.BoundedSemaphore(2))
    monkeypatch.setattr(db, "SQLITE_PLACE_WAIT_SECONDS", 0.3)
    with TestClient(api_module.app) as client:
        with _somebody_writing(file):
            writers = _Writers(client, 5)
            until = time.monotonic() + 10
            while len(writers.answers) < 3 and time.monotonic() < until:
                time.sleep(0.05)
            time.sleep(0.5)
            codes = [answer.json()["detail"]["code"] for answer in writers.answers]
            assert codes == ["DB.unavailable"] * 3
        assert writers.finish() == [201, 201, 503, 503, 503]
        # Every place was given back: the next writers get through.
        assert _Writers(client, 4).finish() == [201] * 4


def test_the_queue_is_shorter_than_the_threads_of_the_server() -> None:
    """The server answers with 40 threads: a full queue alone leaves some."""

    assert db.SQLITE_QUEUE_PLACES <= 30


def test_only_sqlite_gets_these_limits(tmp_path: Path) -> None:
    options = db.engine_options(f"sqlite:///{tmp_path / 'a.db'}")
    assert options["connect_args"] == {"timeout": db.SQLITE_LOCK_WAIT_SECONDS}
    assert db.SQLITE_LOCK_WAIT_SECONDS == 30.0
    # A connection per thread: waiting writers never take the readers' ones.
    assert options["max_overflow"] == -1
    server = db.engine_options("postgresql+psycopg://u:p@localhost/x")
    assert "timeout" not in server["connect_args"]
    assert server["max_overflow"] == db.DEFAULT_MAX_OVERFLOW


@pytest.mark.parametrize("url", ["sqlite://", "sqlite:///:memory:"])
def test_a_database_in_memory_still_opens(url: str) -> None:
    engine = db.build_engine(url)
    assert not isinstance(engine.pool, QueuePool)
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT 1").scalar() == 1


def test_a_limit_in_the_url_is_the_operators(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'a.db'}?timeout=2"
    assert "connect_args" not in db.engine_options(url)
    with db.build_engine(url).connect() as connection:
        assert connection.exec_driver_sql("PRAGMA busy_timeout").scalar() == 2000
