# SPDX-License-Identifier: BUSL-1.1
"""Only a few simulations read their model and calculate at the same time.

A simulation holds its model and the walk over it for as long as it
calculates. The promises guarded here, counted in places -- no measurement of
memory:

* at most ``SIMULATIONS_AT_ONCE`` of them read and calculate at once; every
  further one waits **before** it reads the model, first come first served;
* a place is given back however the simulation ends -- a lost one would keep
  every later simulation out until the restart;
* whoever waits too long gets 503 ``REQ.busy``, whoever hangs up leaves the
  queue, and whoever may not simulate is refused without waiting;
* neither a calculating nor a waiting simulation holds up anybody who saves.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from pathlib import Path
from typing import Any

import anyio.to_thread
import pytest
from fastapi.testclient import TestClient
from sql_backed_api import use_sql_backend

import procworks.api as api_module
from procworks import simulation
from procworks.auth_token import TokenAuthBackend
from procworks.request_load import (
    SIMULATIONS_AT_ONCE,
    SMALL_BODY_BYTES,
    SMALL_LANE_BYTES,
    WAITING_SIMULATION_BYTES,
    NoPlace,
    ProcessingLane,
)

client = TestClient(api_module.app)


@pytest.fixture(autouse=True)
def _every_place_is_given_back() -> Iterator[None]:
    """After every test the lane of the simulations is empty."""

    yield
    lane = api_module._simulations
    assert (lane.used, lane.waiting) == (0, 0)
    assert api_module._waiting_simulations.held == 0
    assert api_module._small_bodies.used == api_module._large_bodies.used == 0


class _Reads:
    """Holds the simulations where they read their model, and counts them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.go_on = threading.Event()
        self.started: list[str] = []
        self.inside = 0
        self.peak = 0
        self._lock = threading.Lock()
        self._read = api_module._get_or_404
        self._walk = simulation.simulate
        monkeypatch.setattr(api_module, "_get_or_404", self._held_read)
        monkeypatch.setattr(simulation, "simulate", self._counted_walk)

    def _held_read(self, schema_id: str) -> Any:
        with self._lock:
            self.started.append(schema_id)
            self.inside += 1
            self.peak = max(self.peak, self.inside)
        assert self.go_on.wait(20), "the test never let the simulation go on"
        return self._read(schema_id)

    def _counted_walk(self, *args: Any, **kwargs: Any) -> simulation.SimulationResult:
        try:
            return self._walk(*args, **kwargs)
        finally:
            with self._lock:
                self.inside -= 1


class _Request:
    """One POST as a bare ASGI conversation; many of them share one event loop,
    and with it the worker threads, as in the server."""

    def __init__(self, path: str, body: bytes = b"{}", *, token: str | None = None) -> None:
        self.path = path
        self.body = body
        self.token = token
        self.sent: list[dict[str, Any]] = []
        self.hangs_up = asyncio.Event()

    async def run(self) -> _Request:
        whole = [{"type": "http.request", "body": self.body, "more_body": False}]

        async def receive() -> dict[str, Any]:
            if whole:
                return whole.pop()
            await self.hangs_up.wait()
            return {"type": "http.disconnect"}

        async def send(message: Any) -> None:
            self.sent.append(message)

        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(self.body)).encode()),
        ]
        if self.token is not None:
            headers.append((b"authorization", f"Bearer {self.token}".encode()))
        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": self.path,
            "raw_path": self.path.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 1),
            "server": ("127.0.0.1", 80),
        }
        await api_module.app(scope, receive, send)
        return self

    @property
    def status(self) -> int:
        return int(self.sent[0]["status"])

    @property
    def detail(self) -> Any:
        return json.loads(self.sent[1]["body"])["detail"]


def _run(scenario: Coroutine[Any, Any, None]) -> None:
    """Run a scenario; one that waits for a lost place fails instead of hanging."""

    asyncio.run(asyncio.wait_for(scenario, 60))


async def _until(reached: Callable[[], bool], what: str) -> None:
    """Let the event loop run until ``reached`` holds (at most 20 s)."""

    try:
        async with asyncio.timeout(20):
            while not reached():
                await asyncio.sleep(0.002)
    except TimeoutError:
        pytest.fail(f"never happened: {what}")


def _model() -> str:
    schema_id = str(client.post("/schemas", json={"name": "Probe"}).json()["id"])
    step = {"label": "Prüfen", "after_node_id": "start"}
    assert client.post(f"/schemas/{schema_id}/serial-insert", json=step).status_code == 200
    return schema_id


def _simulate(schema_id: str, **kwargs: Any) -> _Request:
    return _Request(f"/schemas/{schema_id}/simulate", **kwargs)


def _assert_busy(request: _Request) -> None:
    assert request.status == 503
    assert dict(request.sent[0]["headers"])[b"retry-after"] == b"5"
    assert request.detail["code"] == "REQ.busy"
    assert request.detail["params"] == {"busy_with": "simulations"}


async def _with_all_places_taken(
    schema_id: str, reads: _Reads, then: Callable[[], Awaitable[None]]
) -> None:
    """Run ``then`` while every place is held by a simulation reading its model."""

    holding = [_simulate(schema_id) for _ in range(SIMULATIONS_AT_ONCE)]
    tasks = [asyncio.create_task(request.run()) for request in holding]
    try:
        await _until(lambda: len(reads.started) == SIMULATIONS_AT_ONCE, "all places taken")
        await then()
    finally:
        reads.go_on.set()
        await asyncio.gather(*tasks)
    assert [request.status for request in holding] == [200] * SIMULATIONS_AT_ONCE


# --- how many at once ----------------------------------------------------------


def test_further_simulations_wait_before_they_read_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    models = [_model() for _ in range(SIMULATIONS_AT_ONCE + 4)]
    reads = _Reads(monkeypatch)
    waiting = [_simulate(model) for model in models[SIMULATIONS_AT_ONCE:]]

    async def run() -> None:
        first = [_simulate(model) for model in models[:SIMULATIONS_AT_ONCE]]
        tasks = [asyncio.create_task(request.run()) for request in first]
        await _until(lambda: len(reads.started) == SIMULATIONS_AT_ONCE, "the first ones read")
        for number, request in enumerate(waiting, 1):
            tasks.append(asyncio.create_task(request.run()))
            await _until(lambda n=number: api_module._simulations.waiting == n, "it waits")
        await asyncio.sleep(0.05)
        assert len(reads.started) == SIMULATIONS_AT_ONCE  # nobody else has read anything
        assert not any(request.sent for request in waiting)
        reads.go_on.set()
        await asyncio.gather(*tasks)
        assert [request.status for request in first] == [200] * SIMULATIONS_AT_ONCE

    _run(run())

    for request in waiting:
        assert request.status == 200
        assert json.loads(request.sent[1]["body"])["completed"] is True
    assert reads.peak == SIMULATIONS_AT_ONCE
    assert set(reads.started) == set(models)


def test_whoever_waits_gets_its_place_in_the_order_of_arrival(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    models = [_model() for _ in range(5)]
    read = api_module._get_or_404
    monkeypatch.setattr(
        api_module, "_get_or_404", lambda one: (order.append(one), read(one))[1]
    )

    async def run() -> None:
        tasks = []
        async with api_module._simulations.place(SIMULATIONS_AT_ONCE):  # all of them
            for number, model in enumerate(models, 1):
                tasks.append(asyncio.create_task(_simulate(model).run()))
                await _until(lambda n=number: api_module._simulations.waiting == n, "it waits")
            # One place after the other, so the order can be seen.
            monkeypatch.setattr(api_module._simulations, "_capacity", lambda: 1)
        await asyncio.gather(*tasks)

    _run(run())
    assert order == models


# --- the place is given back however the simulation ends -------------------------


def _breaks(*_args: object, **_kwargs: object) -> Any:
    raise RuntimeError("Fehler in der Rechnung")


@pytest.mark.parametrize(
    ("body", "schema", "patched", "status"),
    [
        (b"{}", None, None, 200),
        (b"{}", "gibt-es-nicht", None, 404),
        (b'{"data": {"fremd": 1}}', None, None, 422),
        (b'{"data": 7}', None, None, 422),
        (b"{", None, None, 422),
        (b"{}", None, "walk", 500),
        (b"{}", None, "read", 500),
        (b"{}", None, "answer", 500),
    ],
    ids=["done", "no-model", "bad-value", "bad-body", "no-json", "walk", "read", "answer"],
)
def test_the_place_is_given_back_however_the_simulation_ends(
    body: bytes,
    schema: str | None,
    patched: str | None,
    status: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema_id = _model()
    with monkeypatch.context() as patch:
        if patched == "walk":
            patch.setattr(simulation, "simulate", _breaks)
        elif patched == "read":
            patch.setattr(api_module, "_get_or_404", _breaks)
        elif patched == "answer":  # the result cannot be written
            patch.setattr(simulation, "simulate", lambda *_args: object())
        quiet = TestClient(api_module.app, raise_server_exceptions=False)
        # More often than there are places: a lost one would keep the last out.
        for _ in range(SIMULATIONS_AT_ONCE + 1):
            answer = quiet.post(
                f"/schemas/{schema or schema_id}/simulate",
                content=body,
                headers={"Content-Type": "application/json"},
            )
            assert answer.status_code == status, answer.text
            assert api_module._simulations.used == 0
    assert client.post(f"/schemas/{schema_id}/simulate", json={}).status_code == 200


@pytest.mark.parametrize("while_waiting", [True, False], ids=["waiting", "calculating"])
def test_a_request_that_is_cancelled_gives_its_place_back(
    while_waiting: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    schema_id = _model()
    reads = _Reads(monkeypatch)

    async def run() -> None:
        requests = [_simulate(schema_id) for _ in range(SIMULATIONS_AT_ONCE + 1)]
        tasks = [asyncio.create_task(request.run()) for request in requests]
        await _until(lambda: api_module._simulations.waiting == 1, "one waits")
        await _until(lambda: len(reads.started) == SIMULATIONS_AT_ONCE, "the others read")
        tasks[-1 if while_waiting else 0].cancel()
        await _until(lambda: api_module._simulations.waiting == 0, "nobody waits any more")
        reads.go_on.set()
        ended = await asyncio.gather(*tasks, return_exceptions=True)
        assert sum(isinstance(one, asyncio.CancelledError) for one in ended) == 1

    _run(run())
    assert api_module._simulations.used == 0
    assert client.post(f"/schemas/{schema_id}/simulate", json={}).status_code == 200


# --- the wait ends ---------------------------------------------------------------


def test_whoever_waits_too_long_is_refused_as_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    schema_id = _model()
    reads = _Reads(monkeypatch)
    monkeypatch.setattr(api_module, "SIMULATION_WAIT_SECONDS", 0.05)

    async def run() -> None:
        async def refused() -> None:
            for _ in range(3):
                _assert_busy(await _simulate(schema_id).run())
                assert api_module._simulations.waiting == 0
            assert len(reads.started) == SIMULATIONS_AT_ONCE  # none of them read the model

        await _with_all_places_taken(schema_id, reads, refused)
        assert (await _simulate(schema_id).run()).status == 200

    _run(run())


def test_whoever_hangs_up_leaves_the_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    schema_id, wanted = _model(), _model()
    reads = _Reads(monkeypatch)

    async def run() -> None:
        async def hang_up() -> None:
            gone = [_simulate(schema_id) for _ in range(3)]
            tasks = [asyncio.create_task(request.run()) for request in gone]
            await _until(lambda: api_module._simulations.waiting == 3, "three wait")
            stays = asyncio.create_task(_simulate(wanted).run())
            await _until(lambda: api_module._simulations.waiting == 4, "a fourth waits")
            for request in gone:
                request.hangs_up.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 20)
            assert api_module._simulations.waiting == 1
            assert len(reads.started) == SIMULATIONS_AT_ONCE
            reads.go_on.set()
            assert (await stays).status == 200

        await _with_all_places_taken(schema_id, reads, hang_up)

    _run(run())
    assert sorted(reads.started) == sorted([schema_id] * SIMULATIONS_AT_ONCE + [wanted])


def test_a_place_given_in_the_moment_of_giving_up_is_not_lost() -> None:
    """The lane hands the place over; before the one waiting wakes, it gives up."""

    lane = ProcessingLane(lambda: 1)
    entered: list[str] = []

    async def take(name: str, give_up: asyncio.Event) -> None:
        async with lane.place(1, give_up.wait):
            entered.append(name)

    async def run() -> None:
        never, now = asyncio.Event(), asyncio.Event()
        async with lane.place(1):
            tasks = [asyncio.create_task(take("a", now)), asyncio.create_task(take("b", never))]
            await _until(lambda: lane.waiting == 2, "both wait")
            now.set()
            for _ in range(2):  # the wait for giving up is over, its task not yet woken
                await asyncio.sleep(0)
        await asyncio.gather(*tasks, return_exceptions=True)

    _run(run())
    assert entered[-1] == "b"
    assert (lane.used, lane.waiting) == (0, 0)


def test_giving_up_is_told_apart_and_an_error_while_waiting_is_passed_on() -> None:
    lane = ProcessingLane(lambda: 1)

    async def at_once() -> None:
        return None

    async def breaks() -> None:
        raise RuntimeError("Verbindung weg")

    async def run() -> None:
        async with lane.place(1, at_once):  # a free place needs no patience
            with pytest.raises(NoPlace):
                async with lane.place(1, at_once):
                    pytest.fail("there was no place")
            with pytest.raises(RuntimeError, match="Verbindung weg"):
                async with lane.place(1, breaks):
                    pytest.fail("there was no place")
            assert (lane.used, lane.waiting) == (1, 0)

    _run(run())
    assert lane.used == 0


# --- nobody else is held up --------------------------------------------------------


@pytest.mark.parametrize("backend", ["memory", "sql"])
def test_waiting_simulations_hold_up_nobody_who_saves(
    backend: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """More of them than the server has worker threads."""

    if backend == "sql":
        use_sql_backend(monkeypatch, tmp_path)
    schema_id = _model()
    reads = _Reads(monkeypatch)

    async def run() -> None:
        threads = int(anyio.to_thread.current_default_thread_limiter().total_tokens)

        async def save_beside() -> None:
            waiting = [_simulate(schema_id) for _ in range(threads + 10)]
            tasks = [asyncio.create_task(request.run()) for request in waiting]
            await _until(
                lambda: api_module._simulations.waiting == len(waiting), "all of them wait"
            )
            saved = _Request("/schemas", b'{"name": "Daneben"}')
            await asyncio.wait_for(saved.run(), 10)
            assert saved.status == 201
            reads.go_on.set()
            await asyncio.gather(*tasks)
            assert {request.status for request in waiting} == {200}

        await _with_all_places_taken(schema_id, reads, save_beside)

    _run(run())


def _values(size: int) -> bytes:
    """A request of ``size`` bytes with one start value the model does not know."""

    frame = b'{"data": {"fremd": ""}}'
    return frame[:-3] + b"a" * (size - len(frame)) + frame[-3:]


def test_a_waiting_simulation_keeps_no_large_request_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a large body it would: that body keeps its place among the large
    ones meanwhile. So it is refused at once instead of waiting."""

    schema_id = _model()
    reads = _Reads(monkeypatch)
    largest = api_module.max_body_bytes()

    async def run() -> None:
        async def large_beside() -> None:
            slightly = _simulate(schema_id, body=_values(SMALL_BODY_BYTES + 1))
            _assert_busy(await asyncio.wait_for(slightly.run(), 10))
            saved = _Request("/schemas", _name_of(largest))
            await asyncio.wait_for(saved.run(), 10)
            assert saved.status == 201

        await _with_all_places_taken(schema_id, reads, large_beside)
        # With a free place its size does not matter: it is read and judged.
        alone = await _simulate(schema_id, body=_values(largest)).run()
        assert alone.status == 422

    _run(run())


def _name_of(size: int) -> bytes:
    """A request of ``size`` bytes that creates a model (the padding is ignored)."""

    frame = b'{"name": "Gross", "pad": ""}'
    return frame[:-2] + b"a" * (size - len(frame)) + frame[-2:]


def test_waiting_simulations_leave_the_small_bodies_their_room(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """They hold no thread while they wait, so the lane has to count them extra."""

    schema_id = _model()
    reads = _Reads(monkeypatch)
    fitting = WAITING_SIMULATION_BYTES // SMALL_BODY_BYTES

    async def run() -> None:
        async def fill() -> None:
            waiting = [
                _simulate(schema_id, body=_values(SMALL_BODY_BYTES))
                for _ in range(fitting + 5)
            ]
            tasks = [asyncio.create_task(request.run()) for request in waiting]
            await _until(
                lambda: sum(task.done() for task in tasks) == 5
                and api_module._simulations.waiting == fitting,
                "those that fit wait and the others are refused",
            )
            for request, task in zip(waiting, tasks, strict=True):
                if task.done():
                    _assert_busy(request)
            reads.go_on.set()
            await asyncio.gather(*tasks)

        await _with_all_places_taken(schema_id, reads, fill)

    _run(run())


def test_the_small_lane_has_room_for_every_thread_beside_the_waiting() -> None:
    async def threads() -> float:
        return anyio.to_thread.current_default_thread_limiter().total_tokens

    assert WAITING_SIMULATION_BYTES >= 10 * SMALL_BODY_BYTES
    assert (
        anyio.run(threads) * SMALL_BODY_BYTES + WAITING_SIMULATION_BYTES <= SMALL_LANE_BYTES
    )


# --- who may simulate ----------------------------------------------------------------


def test_whoever_may_not_simulate_is_refused_without_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema_id = _model()
    reads = _Reads(monkeypatch)
    backend = TokenAuthBackend(
        {
            "leser": {"subject": "leser", "roles": ["viewer"]},
            "worker": {"subject": "worker", "roles": ["integration"]},
        }
    )

    async def run() -> None:
        async def refused() -> None:
            monkeypatch.setattr(api_module, "_auth_backend", backend)
            for token, status in ((None, 401), ("falsch", 401), ("worker", 403)):
                answer = await asyncio.wait_for(_simulate(schema_id, token=token).run(), 10)
                assert answer.status == status
            assert api_module._simulations.waiting == 0
            reader = asyncio.create_task(_simulate(schema_id, token="leser").run())
            await _until(lambda: api_module._simulations.waiting == 1, "the reader waits")
            reads.go_on.set()
            assert (await reader).status == 200

        await _with_all_places_taken(schema_id, reads, refused)

    _run(run())
