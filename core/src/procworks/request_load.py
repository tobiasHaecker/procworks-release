# SPDX-License-Identifier: BUSL-1.1
"""How much memory request bodies, simulations and password checks may take at once.

A single body is bounded in size and nesting at the API boundary. This module
bounds what **many bodies at once** may take, whoever sends them, so that the
process stays within the memory the delivered deployments give it:

* **Received bytes** (:class:`BodyLedger`). Every body larger than
  :data:`SMALL_BODY_BYTES` is counted from its first piece until its request
  is over. Together they hold at most :func:`received_limit` bytes; a body
  that no longer fits is refused with 503 ``REQ.busy``, nothing is executed.
* **Time to arrive.** What a body holds while it arrives, it holds for a
  limited time only (:func:`arrival_seconds`); then its request ends with 400
  ``REQ.too-slow``. And when there is no room left, bodies that have been on
  their way for longer than :data:`GIVE_WAY_SECONDS` give way to later ones,
  the oldest first. So a sender that does not finish keeps no other request
  waiting and has none refused beyond that short time.
* **Bodies being processed** (:class:`ProcessingLane`). A parsed body takes a
  multiple of its size in memory, until its work is done and committed. A request
  therefore takes a place, weighed by its body, **after** the body has arrived
  completely and before anything parses it. The bodies in process are never
  larger together than one body of the permitted size -- the size limit is
  chosen so that one such body fits the memory, and so do any number of them.
  Whoever finds no place waits for its turn; nobody is refused here.

Ordinary use notices nothing of either. Requests of the web client are small,
and small bodies have a lane of their own that is wider than the number of
requests the server can work on at once. The BPMN import of the largest
delivered model takes less than a tenth of the other lane.

Small bodies are never counted and may take their time. None of the limits
above refuses one; the limits of simulations and passwords below do not ask
for the size.

A **simulation** takes its memory in another way: it holds the model and the
walk over it for as long as it calculates, whatever the size of its request.
At most :data:`SIMULATIONS_AT_ONCE` of them hold a place -- the same kind of
place, counted instead of weighed -- before they read their model; the others
wait for their turn, for a limited time only, and are then refused with 503
``REQ.busy`` as well (``params.busy_with`` names which of them it is).

**Checking or setting a password** takes 16 MiB while it calculates, and
anybody may ask for it: a login needs no session. How many calculate at once
is decided where they do
(:data:`~procworks.auth_password.KEY_DERIVATIONS_AT_ONCE`); a request takes a
place of the same kind before it takes a worker thread, so a crowd of logins
keeps no thread from anybody else. Who waits, how long and how many is set
here.

Places go to complete bodies only. They are given back once the work is
committed and the parsed body is gone -- before the deliveries to the outside
and before the answer is sent. So neither a slow sender nor a slow recipient of
a delivery nor a slow reader holds one.
"""

from __future__ import annotations

import asyncio
import threading
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

#: A body up to this size is *small*: it is not counted while it arrives (the
#: server's own buffer of a connection is larger) and has its own lane.
SMALL_BODY_BYTES = 16 * 1024

#: How many requests may wait for a password check at the same time, per
#: process. Every one of them holds an open connection, and a process usually
#: may have 1024 files open; the others who work, the database and the log need
#: theirs as well, so those who wait get half of them and never more. Not fewer
#: either: with half a processor and 400 clients that keep asking, 256 places
#: were always taken and almost nobody else got in at the first attempt; with
#: 512 almost everybody did. Fixed on purpose: it depends neither on a setting
#: nor on the machine.
WAITING_PASSWORD_CHECKS = 512

#: A body up to this size needs nothing but one of those places to wait. A
#: login or a password change as people send it is smaller.
ORDINARY_PASSWORD_BODY = 512

#: The largest body that may wait for a password check. Two passwords of the
#: longest permitted length fit; a login padded beyond it is refused when no
#: place is free.
LARGEST_WAITING_PASSWORD_BODY = 4 * 1024

#: Bytes the waiting bodies beyond :data:`ORDINARY_PASSWORD_BODY` may have
#: together, 64 of the largest. They need their bytes here **as well as** a
#: place; without room here one is refused while the ordinary ones still find
#: theirs. So padding a login takes no room from the others.
LARGE_WAITING_PASSWORD_BYTES = 256 * 1024

#: Bytes the bodies of all requests waiting for a password check may have
#: together, following from the three above. A waiting request keeps its place
#: among the small bodies, so this is part of :data:`SMALL_LANE_BYTES` -- which
#: is open to every small body: a wider lane means more memory for dense ones.
WAITING_PASSWORD_BYTES = (
    WAITING_PASSWORD_CHECKS * ORDINARY_PASSWORD_BODY + LARGE_WAITING_PASSWORD_BYTES
)

#: How long a request waits for its password check before it is refused with
#: ``REQ.busy``; as long as a simulation (:data:`SIMULATION_WAIT_SECONDS`).
PASSWORD_WAIT_SECONDS = 30.0

#: Bytes of small bodies in process at the same time. More than the 40 worker
#: threads of the server times :data:`SMALL_BODY_BYTES`, beside all who wait
#: for a simulation or a password check: a small request never waits here
#: while a thread is free for it.
SMALL_LANE_BYTES = 1024 * 1024 + WAITING_PASSWORD_BYTES

#: Bytes of larger bodies held at the same time -- arriving, waiting for a
#: place or in process.
RECEIVED_BYTES = 16 * 1024 * 1024

#: What one received piece takes besides its bytes. Counted with every piece,
#: so a body that arrives in very many pieces is weighed by what it takes.
PIECE_OVERHEAD_BYTES = 64

#: How long a larger body may take to arrive, from its first piece to its last,
#: per permitted :data:`ARRIVAL_BYTES`. A line that carries 280 kbit/s upwards
#: delivers a body of the full size in this time.
ARRIVAL_SECONDS = 30.0

#: The permitted size :data:`ARRIVAL_SECONDS` stands for (1 MiB, the default).
ARRIVAL_BYTES = 1024 * 1024

#: From this age on, a body still on its way gives its room to a later one
#: when there is none left. A body of 1 MiB arrives within it at 1.7 Mbit/s;
#: a slower one is disturbed only while the server is full.
GIVE_WAY_SECONDS = 5.0

#: What a client refused with ``REQ.busy`` is asked to wait, in seconds.
BUSY_RETRY_AFTER_SECONDS = 5

#: How many simulations read their model and calculate at the same time. They
#: share one processor, so more of them would finish nothing earlier; two let
#: an ordinary one pass beside a very long one. The memory limit of the
#: delivered deployments has room for several times as many.
SIMULATIONS_AT_ONCE = 2

#: How long a simulation waits for its place before it is refused with
#: ``REQ.busy``: long enough for a queue of ordinary ones, shorter than the
#: time after which reverse proxies usually end a request by themselves.
SIMULATION_WAIT_SECONDS = 30.0

#: Bytes the bodies of all waiting simulations may have together. A waiting
#: simulation keeps its place among the small bodies but works on no thread.
#: What this and :data:`WAITING_PASSWORD_BYTES` leave of
#: :data:`SMALL_LANE_BYTES` is a full-sized small body for each of the 40 worker
#: threads, so a small request still never waits while a thread is free for it.
WAITING_SIMULATION_BYTES = (
    SMALL_LANE_BYTES - WAITING_PASSWORD_BYTES - 40 * SMALL_BODY_BYTES
)


def received_limit(largest_body: int) -> int:
    """How many bytes of larger bodies may be held at the same time.

    :param largest_body: the permitted size of one body.
    :returns: :data:`RECEIVED_BYTES`, but always room for two bodies of the
        permitted size -- an operator who raises the size limit (and the
        memory with it) can also use it.
    """

    return max(RECEIVED_BYTES, 2 * largest_body)


def arrival_seconds(largest_body: int) -> float:
    """How long a larger body may take from its first piece to its last.

    :param largest_body: the permitted size of one body.
    :returns: :data:`ARRIVAL_SECONDS`, and in proportion more when the
        operator permits larger bodies: the slowest line that can deliver a
        body of the full size stays the same.
    """

    return ARRIVAL_SECONDS * max(1.0, largest_body / ARRIVAL_BYTES)


@dataclass(eq=False)
class ArrivingBody:
    """One larger body on its way, as the :class:`BodyLedger` knows it.

    :ivar since: when its first piece arrived (monotonic seconds).
    :ivar give_way: called when it has to give way; must return at once and
        may be called from another thread (it wakes the request, which then
        ends).
    :ivar held: the bytes counted for it.
    :ivar gave_way: whether it had to make room for a later body. Its bytes
        are given back by then, and it gets no more.
    """

    since: float
    give_way: Callable[[], None]
    held: int = field(default=0, init=False)
    gave_way: bool = field(default=False, init=False)


class BodyLedger:
    """Counts the bytes of all larger bodies the process currently holds.

    Safe to use from several threads and event loops.
    """

    def __init__(self) -> None:
        """Start with nothing held."""

        self._lock = threading.Lock()
        self._arriving: list[ArrivingBody] = []
        self.held = 0

    def take(self, size: int, limit: int) -> bool:
        """Count ``size`` more bytes, if they fit.

        :param size: the bytes to add.
        :param limit: the most that may be held (:func:`received_limit`).
        :returns: ``True`` when they are counted now; ``False`` when they do
            not fit -- then nothing has changed.
        """

        with self._lock:
            if self.held + size > limit:
                return False
            self.held += size
            return True

    def give_back(self, size: int) -> None:
        """Return ``size`` bytes taken before."""

        with self._lock:
            self.held -= size

    def take_for(
        self, body: ArrivingBody, size: int, limit: int, now: float, *, complete: bool = False
    ) -> bool:
        """Count ``size`` more bytes for a body on its way, making room if needed.

        Without room, bodies that have been on their way for
        :data:`GIVE_WAY_SECONDS` or longer give way, the oldest first and only
        as many as the room needs. Only a body that began *before* this one
        gives way to it, so two bodies never push each other out in turn; and
        when all of them together would not make enough room, none does.

        :param body: the body the bytes belong to.
        :param size: the bytes to add.
        :param limit: the most that may be held (:func:`received_limit`).
        :param now: the current time, on the clock of ``body.since``.
        :param complete: these are its last bytes: from now on it keeps them
            and gives way no more, however long it took.
        :returns: ``True`` when they are counted now; ``False`` when there is
            no room or the body itself had to give way before.
        """

        with self._lock:
            if body.gave_way:
                return False
            missing = self.held + size - limit
            leaving: list[ArrivingBody] = []
            if missing > 0:
                for other in sorted(self._arriving, key=lambda one: one.since):
                    if other.since >= body.since or now - other.since < GIVE_WAY_SECONDS:
                        break
                    leaving.append(other)
                    missing -= other.held
                    if missing <= 0:
                        break
                if missing > 0:
                    return False
            for other in leaving:
                self._arriving.remove(other)
                self.held -= other.held
                other.held = 0
                other.gave_way = True
            if body not in self._arriving:
                self._arriving.append(body)
            if complete:
                self._arriving.remove(body)
            body.held += size
            self.held += size
        for other in leaving:
            other.give_way()
        return True

    def leave(self, body: ArrivingBody) -> None:
        """Forget a body whose request is over and return what it still holds.

        :param body: the body; one that was never counted or had to give way
            holds nothing, and a second call changes nothing.
        """

        with self._lock:
            if body in self._arriving:
                self._arriving.remove(body)
            self.held -= body.held
            body.held = 0


class NoPlace(Exception):
    """A request gave up waiting for its place (:meth:`ProcessingLane.place`)."""


@dataclass(eq=False)
class _Waiting:
    """A request waiting for its place: its weight and how to wake it."""

    size: int
    loop: asyncio.AbstractEventLoop
    turn: asyncio.Future[None]


class ProcessingLane:
    """Places for bodies in process, weighed by their size, first come first served.

    The bodies inside are together at most as large as the capacity; a single
    body larger than the capacity gets its place when the lane is empty, so no
    request waits for ever. Nobody overtakes: a large body is not kept waiting
    by a stream of smaller ones behind it.

    Safe to use from several threads and event loops (the server has one, the
    tests have many).
    """

    def __init__(self, capacity: Callable[[], int]) -> None:
        """An empty lane.

        :param capacity: tells the capacity in bytes, asked at every decision.
        """

        self._capacity = capacity
        self._lock = threading.Lock()
        self._waiting: deque[_Waiting] = deque()
        self.used = 0

    @property
    def waiting(self) -> int:
        """How many requests are waiting for a place."""

        return len(self._waiting)

    def _fits(self, size: int) -> bool:
        """Whether a body of ``size`` bytes may enter now (lock held)."""

        return self.used == 0 or self.used + size <= self._capacity()

    @asynccontextmanager
    async def place(
        self, size: int, give_up: Callable[[], Awaitable[None]] | None = None
    ) -> AsyncIterator[None]:
        """Hold a place for a body of ``size`` bytes while the block runs.

        :param size: the weight of the body in bytes (for a lane that counts
            instead of weighing: 1).
        :param give_up: returns when the request no longer wants to wait (its
            time is over, its client is gone). Called only if it has to wait at
            all, and cancelled once it has its place. Without it the request
            waits as long as it takes.
        :yields: once the body has its place. The place is given back when the
            block ends, however it ends; a request that is cancelled or gives
            up while it waits leaves the queue.
        :raises NoPlace: ``give_up`` returned before there was a place. An
            error it raises is passed on instead.
        """

        mine: _Waiting | None = None
        with self._lock:
            if not self._waiting and self._fits(size):
                self.used += size
            else:
                loop = asyncio.get_running_loop()
                mine = _Waiting(size, loop, loop.create_future())
                self._waiting.append(mine)
        if mine is not None:
            try:
                await _turn_or_give_up(mine.turn, give_up)
            except BaseException:
                with self._lock:
                    if mine in self._waiting:
                        self._waiting.remove(mine)
                    else:  # the place was already given to it
                        self.used -= size
                self._admit()
                raise
        try:
            yield
        finally:
            with self._lock:
                self.used -= size
            self._admit()

    def _admit(self) -> None:
        """Give places to the waiting requests at the front, as far as they fit."""

        with self._lock:
            while self._waiting and self._fits(self._waiting[0].size):
                first = self._waiting.popleft()
                self.used += first.size
                try:
                    first.loop.call_soon_threadsafe(_wake, first.turn)
                except RuntimeError:  # its event loop is gone, and it with it
                    self.used -= first.size


async def _turn_or_give_up(
    turn: asyncio.Future[None], give_up: Callable[[], Awaitable[None]] | None
) -> None:
    """Wait until it is the request's turn or it gives up, whichever is first.

    :param turn: done as soon as the request has its place.
    :param give_up: see :meth:`ProcessingLane.place`.
    :raises NoPlace: the request gave up. Its place may have been given to it
        in the same moment, its ``turn`` just not done yet: the caller has to
        look before it leaves the queue.
    """

    if give_up is None:
        await turn
        return
    giving_up = asyncio.ensure_future(give_up())
    try:
        await asyncio.wait({turn, giving_up}, return_when=asyncio.FIRST_COMPLETED)
        if not turn.done():
            giving_up.result()  # an error of its own is the reason then
            raise NoPlace
    finally:
        giving_up.cancel()


def _wake(turn: asyncio.Future[None]) -> None:
    """Tell a waiting request that it has its place, unless it was cancelled."""

    if not turn.done():
        turn.set_result(None)
