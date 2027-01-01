# SPDX-License-Identifier: BUSL-1.1
"""Many request bodies at once take a bounded amount of memory.

The promises guarded here, counted in bytes and places -- no clock, no
measurement of memory:

* the larger bodies **in process** are together never larger than one body of
  the permitted size; the others wait for their turn and are answered;
* a place goes to a complete body only and is given back as soon as the work
  is committed, before the deliveries to the outside and before the answer is
  sent: neither a slow sender nor a slow recipient nor a slow reader holds one;
* all larger bodies the server **holds** stay within a fixed number of bytes;
  what no longer fits is refused with 503 ``REQ.busy``, nothing is executed;
* a larger body has a fixed time to arrive (400 ``REQ.too-slow``), and while
  the server is full, bodies still on their way give way to later ones;
* small bodies -- ordinary use -- are neither refused nor kept waiting.
"""

from __future__ import annotations

import asyncio
import json
import weakref
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import anyio.to_thread
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sql_backed_api import use_sql_backend

import procworks.api as api_module
import procworks.request_load as load_module
from procworks import unit_of_work
from procworks.request_load import (
    ARRIVAL_SECONDS,
    GIVE_WAY_SECONDS,
    PIECE_OVERHEAD_BYTES,
    RECEIVED_BYTES,
    SMALL_BODY_BYTES,
    SMALL_LANE_BYTES,
    ArrivingBody,
    BodyLedger,
    ProcessingLane,
    arrival_seconds,
    received_limit,
)

_Messages = list[dict[str, Any]]
_LARGE = SMALL_BODY_BYTES * 4


@pytest.fixture(autouse=True)
def _nothing_left_behind() -> Any:
    """After every request of a test all places and bytes are given back."""

    yield
    assert api_module._body_ledger.held == 0
    assert api_module._large_bodies.used == api_module._small_bodies.used == 0
    assert api_module._large_bodies.waiting == api_module._small_bodies.waiting == 0


async def _settle() -> None:
    """Let every task run until all of them wait for something."""

    for _ in range(50):
        await asyncio.sleep(0)


# --- the lane and the ledger -------------------------------------------------


def test_the_bodies_inside_never_exceed_the_capacity_and_nobody_overtakes() -> None:
    lane = ProcessingLane(lambda: 100)
    entered: list[int] = []
    peak = 0

    async def body(number: int, size: int) -> None:
        nonlocal peak
        async with lane.place(size):
            entered.append(number)
            peak = max(peak, lane.used)
            await _settle()

    async def run() -> None:
        sizes = [60, 60, 10, 100, 10, 30]
        await asyncio.gather(*(body(number, size) for number, size in enumerate(sizes)))

    asyncio.run(run())

    assert entered == [0, 1, 2, 3, 4, 5]  # 2 would have fitted beside 0, but 1 was first
    assert peak == 100
    assert lane.used == lane.waiting == 0


def test_a_body_larger_than_the_capacity_gets_the_lane_for_itself() -> None:
    lane = ProcessingLane(lambda: 100)
    together: list[int] = []

    async def body(size: int) -> None:
        async with lane.place(size):
            together.append(lane.used)
            await _settle()

    async def run() -> None:
        await asyncio.gather(body(10), body(500), body(10))

    asyncio.run(run())

    assert together == [10, 500, 10]


def test_a_request_that_gives_up_leaves_the_queue() -> None:
    lane = ProcessingLane(lambda: 100)

    async def body(size: int, stay: asyncio.Event) -> str:
        async with lane.place(size):
            await stay.wait()
            return "done"

    async def run() -> None:
        stay = asyncio.Event()
        first = asyncio.create_task(body(80, stay))
        await _settle()
        gives_up = asyncio.create_task(body(100, stay))
        behind = asyncio.create_task(body(20, stay))
        await _settle()
        assert (lane.used, lane.waiting) == (80, 2)

        gives_up.cancel()
        await _settle()
        assert (lane.used, lane.waiting) == (100, 0)  # the one behind moved up

        # Cancelled in the very moment its place is given to it.
        late = asyncio.create_task(body(50, stay))
        await _settle()
        stay.set()
        await first
        late.cancel()
        assert await behind == "done"
        await asyncio.gather(late, gives_up, return_exceptions=True)

    asyncio.run(run())

    assert lane.used == lane.waiting == 0


def test_a_request_on_another_event_loop_is_woken() -> None:
    """The place can be given back on another thread than the one waiting."""

    lane = ProcessingLane(lambda: 100)

    async def waits() -> int:
        async with lane.place(100):
            return lane.used

    async def run() -> int:
        async with lane.place(100):
            other = asyncio.create_task(asyncio.to_thread(asyncio.run, waits()))
            while not lane.waiting:
                await asyncio.sleep(0.001)
        return await other

    assert asyncio.run(run()) == 100
    assert lane.used == lane.waiting == 0


def test_the_ledger_counts_to_its_limit_and_not_beyond() -> None:
    ledger = BodyLedger()

    assert ledger.take(60, 100) and ledger.take(40, 100)
    assert ledger.take(1, 100) is False
    assert ledger.held == 100  # the refused byte is not counted
    ledger.give_back(60)
    assert ledger.take(60, 100)


def _on_its_way(ledger: BodyLedger, since: float, size: int, asked: list[str], name: str) -> Any:
    """A body that holds ``size`` bytes and notes when it is asked to give way."""

    body = ArrivingBody(since=since, give_way=lambda: asked.append(name))
    assert ledger.take_for(body, size, limit=100, now=since)
    return body


def test_bodies_on_their_way_for_long_give_way_the_oldest_first() -> None:
    ledger = BodyLedger()
    asked: list[str] = []
    oldest = _on_its_way(ledger, 0.0, 40, asked, "oldest")
    older = _on_its_way(ledger, 1.0, 40, asked, "older")
    late = 1.0 + GIVE_WAY_SECONDS
    newcomer = ArrivingBody(since=late, give_way=lambda: asked.append("newcomer"))

    assert ledger.take_for(newcomer, 50, limit=100, now=late)

    assert asked == ["oldest"]  # no more of them than the room needs
    assert oldest.gave_way and not older.gave_way
    assert (oldest.held, older.held, newcomer.held, ledger.held) == (0, 40, 50, 90)
    # Whoever gave way gets no room any more and has nothing left to return.
    assert ledger.take_for(oldest, 1, limit=100, now=late) is False
    ledger.leave(oldest)
    assert ledger.held == 90
    ledger.leave(older)
    ledger.leave(newcomer)
    assert ledger.held == 0


def test_a_body_gives_way_only_after_its_time_only_to_a_later_one_and_only_if_it_helps() -> None:
    ledger = BodyLedger()
    asked: list[str] = []
    first = _on_its_way(ledger, 0.0, 50, asked, "first")
    second = _on_its_way(ledger, 1.0, 50, asked, "second")
    just_before = GIVE_WAY_SECONDS - 0.01
    newcomer = ArrivingBody(since=just_before, give_way=lambda: asked.append("newcomer"))

    assert ledger.take_for(newcomer, 10, limit=100, now=just_before) is False  # too early
    assert ledger.take_for(first, 10, limit=100, now=60.0) is False  # the older one asks
    assert ledger.take_for(newcomer, 101, limit=100, now=60.0) is False  # would not help
    assert asked == [] and ledger.held == 100

    # A body that has arrived completely keeps its bytes, however long it took.
    ledger.leave(first)
    whole = ArrivingBody(since=0.0, give_way=lambda: asked.append("whole"))
    assert ledger.take_for(whole, 50, limit=100, now=1.0, complete=True)
    ledger.leave(second)
    assert ledger.take_for(second, 50, limit=100, now=1.0, complete=True)
    assert ledger.take_for(newcomer, 10, limit=100, now=60.0) is False
    assert asked == [] and ledger.held == 100


def test_the_time_to_arrive_grows_with_the_permitted_size() -> None:
    assert arrival_seconds(64 * 1024) == arrival_seconds(1024 * 1024) == ARRIVAL_SECONDS
    assert arrival_seconds(4 * 1024 * 1024) == 4 * ARRIVAL_SECONDS
    assert GIVE_WAY_SECONDS < ARRIVAL_SECONDS


def test_a_raised_size_limit_leaves_room_for_two_such_bodies() -> None:
    assert received_limit(1024 * 1024) == RECEIVED_BYTES
    assert received_limit(RECEIVED_BYTES) == 2 * RECEIVED_BYTES


# --- the layers in front of the application ----------------------------------


class _Request:
    """One POST as a bare ASGI conversation with the two boundary layers."""

    def __init__(self, pieces: list[bytes], *, media: bytes = b"application/json") -> None:
        self.pieces = pieces
        self.media = media
        self.sent: _Messages = []
        self.more = asyncio.Event()  # the last piece may be sent
        self.more.set()
        self.reads = asyncio.Event()  # the client takes the answer
        self.reads.set()

    async def run(self, application: Callable[..., Awaitable[None]]) -> _Request:
        pending = list(self.pieces)

        async def receive() -> dict[str, Any]:
            if not pending:
                return {"type": "http.disconnect"}
            if len(pending) == 1:
                await self.more.wait()
            piece = pending.pop(0)
            return {"type": "http.request", "body": piece, "more_body": bool(pending)}

        async def send(message: dict[str, Any]) -> None:
            await self.reads.wait()
            self.sent.append(message)

        scope = {"type": "http", "method": "POST", "path": "/", "query_string": b"",
                 "headers": [(b"content-type", self.media)]}
        await api_module._LimitRequestBody(api_module._RejectNulCharacters(application))(
            scope, receive, send
        )
        return self

    @property
    def status(self) -> int:
        return int(self.sent[0]["status"])


class _Application:
    """Stands in for the API: notes how many bytes are in process at once."""

    def __init__(self) -> None:
        self.inside = 0
        self.peak = 0
        self.calls = 0

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        self.calls += 1
        body = b""
        more = True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        self.inside += len(body)
        self.peak = max(self.peak, self.inside)
        await _settle()
        self.inside -= len(body)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})


def _json(size: int) -> bytes:
    return b'"' + b"a" * (size - 2) + b'"'


@pytest.mark.parametrize("count", [2, 8, 16])
def test_the_large_bodies_in_process_are_never_larger_than_one(count: int) -> None:
    largest = api_module.max_body_bytes()
    application = _Application()
    size = largest * 3 // 4

    async def run() -> list[_Request]:
        # All complete at once: each is answered, one after the other.
        return await asyncio.gather(
            *(_Request([_json(size)]).run(application) for _ in range(count))
        )

    answers = asyncio.run(run())

    assert [answer.status for answer in answers] == [200] * count
    assert application.peak == size  # two of them would exceed the largest body


def test_moderate_bodies_are_processed_side_by_side() -> None:
    application = _Application()

    async def run() -> None:
        await asyncio.gather(*(_Request([_json(80_000)]).run(application) for _ in range(12)))

    asyncio.run(run())

    assert application.peak == 12 * 80_000  # none of them had to wait


def test_a_slow_sender_holds_no_place() -> None:
    application = _Application()
    largest = api_module.max_body_bytes()

    async def run() -> None:
        slow = _Request([_json(largest)[:-1], b'"'])
        slow.more.clear()
        sending = asyncio.create_task(slow.run(application))
        await _settle()
        assert api_module._large_bodies.used == 0
        assert (await _Request([_json(largest)]).run(application)).status == 200
        slow.more.set()
        assert (await sending).status == 200

    asyncio.run(run())


def test_a_slow_reader_holds_no_place() -> None:
    application = _Application()
    largest = api_module.max_body_bytes()

    async def run() -> None:
        slow = _Request([_json(largest)])
        slow.reads.clear()
        reading = asyncio.create_task(slow.run(application))
        await _settle()
        await _settle()
        assert application.calls == 1 and slow.sent == []
        assert api_module._large_bodies.used == 0
        assert (await _Request([_json(largest)]).run(application)).status == 200
        slow.reads.set()
        assert (await reading).status == 200

    asyncio.run(run())


class _Commits:
    """An application whose unit of work has two deliveries to make."""

    def __init__(self, ends_with: Exception | None = None, *, stores: bool = True) -> None:
        self.ends_with = ends_with
        self.stores = stores
        self.log: list[tuple[str, int]] = []

    def _deliver(self, name: str) -> None:
        self.log.append((name, api_module._large_bodies.used))
        if name == "first":
            raise RuntimeError("der Empfaenger antwortet nicht")  # is logged, no more

    def _change(self) -> None:
        unit_of_work.after_commit("first", lambda: self._deliver("first"))
        unit_of_work.after_commit("second", lambda: self._deliver("second"))
        self.log.append(("work", api_module._large_bodies.used))
        if not self.stores:
            raise RuntimeError("zurueckgerollt")

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await receive()
        await anyio.to_thread.run_sync(unit_of_work.run, self._change)
        self.log.append(("answer", api_module._large_bodies.used))
        if self.ends_with is not None:
            raise self.ends_with
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})


def test_deliveries_hold_no_place_and_come_before_the_answer() -> None:
    application = _Commits()
    request = _Request([_json(_LARGE)])
    request.reads.clear()  # nobody has read a byte of the answer yet

    async def run() -> None:
        sending = asyncio.create_task(request.run(application))
        while len(application.log) < 4:
            await asyncio.sleep(0.001)
        assert request.sent == []
        request.reads.set()
        assert (await sending).status == 200

    asyncio.run(run())

    assert application.log == [("work", _LARGE), ("answer", _LARGE), ("first", 0), ("second", 0)]


def test_a_committed_change_is_delivered_also_when_its_answer_fails() -> None:
    application = _Commits(ends_with=RuntimeError("Antwort nicht darstellbar"))

    with pytest.raises(RuntimeError, match="Antwort nicht darstellbar"):
        asyncio.run(_Request([_json(_LARGE)]).run(application))

    assert application.log[-2:] == [("first", 0), ("second", 0)]


def test_a_change_that_was_rolled_back_delivers_nothing() -> None:
    application = _Commits(stores=False)

    with pytest.raises(RuntimeError, match="zurueckgerollt"):
        asyncio.run(_Request([_json(_LARGE)]).run(application))

    assert application.log == [("work", _LARGE)]


class _Payload(BaseModel):
    """The parsed form of a request body."""

    text: str


@pytest.mark.parametrize("status", [200, 409])
def test_the_parsed_body_is_gone_before_the_deliveries(status: int) -> None:
    """What takes the memory is given back with the place, not later -- also
    when the endpoint ends with a deliberate answer."""

    parsed: list[weakref.ref[_Payload]] = []
    alive: list[bool] = []
    application = FastAPI()

    @application.post("/")
    def endpoint(payload: _Payload) -> dict[str, str]:
        parsed.append(weakref.ref(payload))

        def change() -> None:
            unit_of_work.after_commit("probe", lambda: alive.append(parsed[0]() is not None))
            if status != 200:
                raise HTTPException(status_code=status, detail="abgelehnt")

        unit_of_work.run(change, commit_on=(HTTPException,))
        return {}

    request = _Request([json.dumps({"text": "a" * _LARGE}).encode()])
    assert asyncio.run(request.run(application)).status == status
    assert alive == [False]


def _assert_busy(sent: _Messages) -> None:
    start, body = sent
    assert start["status"] == 503
    assert dict(start["headers"])[b"retry-after"] == b"5"
    detail = json.loads(body["body"])["detail"]
    assert detail["code"] == "REQ.busy"
    assert detail["params"] == {"busy_with": "large_requests"}


@pytest.mark.parametrize("media", [b"application/json", b"application/octet-stream"])
def test_a_body_without_room_is_refused_and_small_ones_go_on(
    monkeypatch: pytest.MonkeyPatch, media: bytes
) -> None:
    monkeypatch.setattr(api_module, "received_limit", lambda _largest: 3 * _LARGE)
    application = _Application()

    async def run() -> None:
        # Two bodies are on their way and hold what has arrived of them.
        arriving = [_Request([_json(_LARGE)[:-1], b'"'], media=media) for _ in range(2)]
        for request in arriving:
            request.more.clear()
        tasks = [asyncio.create_task(request.run(application)) for request in arriving]
        await _settle()
        assert 2 * _LARGE <= api_module._body_ledger.held <= 3 * _LARGE
        calls = application.calls

        refused = await _Request([_json(_LARGE)], media=media).run(application)
        _assert_busy(refused.sent)
        assert application.calls == calls

        for request in arriving:
            request.more.set()
        assert [request.status for request in await asyncio.gather(*tasks)] == [200, 200]
        # There is room again: the same request succeeds.
        assert (await _Request([_json(_LARGE)], media=media).run(application)).status == 200

    asyncio.run(run())


@pytest.mark.parametrize("pieces", [1, 64, 256])
def test_a_small_body_is_never_refused_however_it_arrives(pieces: int) -> None:
    """Up to the full size of a small body, also in the pieces a slow line makes."""

    body = _json(SMALL_BODY_BYTES)
    step = SMALL_BODY_BYTES // pieces
    taken = received_limit(api_module.max_body_bytes())
    assert api_module._body_ledger.take(taken, taken)  # nothing else fits
    try:
        request = _Request([body[start : start + step] for start in range(0, len(body), step)])
        assert asyncio.run(request.run(_Application())).status == 200
        _assert_busy(asyncio.run(_Request([body[:-1], b'aa"']).run(_Application())).sent)
    finally:
        api_module._body_ledger.give_back(taken)


def test_a_body_in_many_pieces_is_weighed_by_what_it_takes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_module, "received_limit", lambda _largest: _LARGE)
    body = _json(2_000)
    held = _Application()

    async def run() -> _Request:
        return await _Request([bytes([byte]) for byte in body]).run(held)

    # Far below the limit in bytes, above it with the overhead of its pieces.
    assert len(body) < SMALL_BODY_BYTES and len(body) * PIECE_OVERHEAD_BYTES > _LARGE
    _assert_busy(asyncio.run(run()).sent)
    assert held.calls == 0


def _assert_too_slow(sent: _Messages) -> None:
    start, body = sent
    assert start["status"] == 400  # a browser repeats a 408 by itself and shows nothing
    assert dict(start["headers"])[b"connection"] == b"close"
    detail = json.loads(body["body"])["detail"]
    assert detail["code"] == "REQ.too-slow"
    assert detail["params"] == {}


@pytest.mark.parametrize("media", [b"application/json", b"application/octet-stream"])
def test_a_body_that_does_not_arrive_in_time_ends_its_request(
    monkeypatch: pytest.MonkeyPatch, media: bytes
) -> None:
    """Refused, everything given back at once, and nobody gets a shortened body."""

    monkeypatch.setattr(api_module, "arrival_seconds", lambda _largest: 0.0)
    whole_bodies = 0

    async def application(scope: Any, receive: Any, send: Any) -> None:
        nonlocal whole_bodies
        while (await receive()).get("more_body", False):
            pass
        whole_bodies += 1

    async def run() -> None:
        hanging = _Request([_json(_LARGE)[:-1], b'"'], media=media)
        hanging.more.clear()  # the last byte never comes
        await asyncio.wait_for(hanging.run(application), 10)
        _assert_too_slow(hanging.sent)
        assert api_module._body_ledger.held == 0

    asyncio.run(run())
    assert whole_bodies == 0


def test_the_time_covers_the_arrival_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Waiting for a place and the work itself do not count."""

    monkeypatch.setattr(api_module, "arrival_seconds", lambda _largest: 0.0)
    largest = api_module.max_body_bytes()

    async def run() -> None:
        async with api_module._large_bodies.place(largest):
            waiting = asyncio.create_task(_Request([_json(largest)]).run(_Application()))
            await _settle()
            assert api_module._large_bodies.waiting == 1
        assert (await waiting).status == 200

    asyncio.run(run())


def test_a_small_body_may_take_its_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_module, "arrival_seconds", lambda _largest: 0.0)

    async def run() -> None:
        slow = _Request([_json(SMALL_BODY_BYTES)[:-1], b'"'])
        slow.more.clear()
        sending = asyncio.create_task(slow.run(_Application()))
        await _settle()
        slow.more.set()
        assert (await sending).status == 200

    asyncio.run(run())


@pytest.mark.parametrize("media", [b"application/json", b"application/octet-stream"])
def test_hanging_bodies_make_room_for_a_later_request(
    monkeypatch: pytest.MonkeyPatch, media: bytes
) -> None:
    """The server is full of bodies on their way: a later one is still taken."""

    monkeypatch.setattr(api_module, "received_limit", lambda _largest: 3 * _LARGE)
    monkeypatch.setattr(load_module, "GIVE_WAY_SECONDS", 0.0)

    async def run() -> None:
        hanging = [_Request([_json(_LARGE)[:-1], b'"'], media=media) for _ in range(2)]
        for request in hanging:
            request.more.clear()
        tasks = [asyncio.create_task(request.run(_Application())) for request in hanging]
        await _settle()
        assert 2 * _LARGE <= api_module._body_ledger.held <= 3 * _LARGE

        assert (await _Request([_json(_LARGE)]).run(_Application())).status == 200

        await _settle()
        assert [task.done() for task in tasks] == [True, False]  # only as many as needed
        _assert_too_slow(hanging[0].sent)
        hanging[1].more.set()
        assert (await tasks[1]).status == 200

    asyncio.run(run())


def test_an_error_of_the_application_gives_everything_back() -> None:
    async def fails(scope: Any, receive: Any, send: Any) -> None:
        await receive()
        raise RuntimeError("Fehler der Anwendung")

    with pytest.raises(RuntimeError, match="Fehler der Anwendung"):
        asyncio.run(_Request([_json(_LARGE)]).run(fails))


def test_small_bodies_have_room_for_every_worker_thread() -> None:
    """A small request never waits for a place while a thread is free for it."""

    async def threads() -> float:
        return anyio.to_thread.current_default_thread_limiter().total_tokens

    assert anyio.run(threads) * SMALL_BODY_BYTES <= SMALL_LANE_BYTES


# --- the API -----------------------------------------------------------------


@pytest.mark.parametrize("backend", ["memory", "sql"])
def test_a_request_refused_as_busy_has_stored_nothing(
    backend: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    if backend == "sql":
        use_sql_backend(monkeypatch, tmp_path)
    client = TestClient(api_module.app)
    body = json.dumps({"name": "Gross", "pad": "a" * _LARGE}).encode()
    headers = {"Content-Type": "application/json"}
    before = api_module._store.list_ids()
    taken = received_limit(api_module.max_body_bytes())
    assert api_module._body_ledger.take(taken, taken)
    try:
        res = client.post("/schemas", content=body, headers=headers)
        assert res.status_code == 503, res.text
        assert res.json()["detail"]["code"] == "REQ.busy"
        assert res.headers["Retry-After"] == "5"
        assert api_module._store.list_ids() == before
        assert client.post("/schemas", json={"name": "Klein"}).status_code == 201
        assert client.get("/schemas").status_code == 200
    finally:
        api_module._body_ledger.give_back(taken)

    assert client.post("/schemas", content=body, headers=headers).status_code == 201
