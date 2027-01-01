# SPDX-License-Identifier: BUSL-1.1
"""The table of failed logins has a fixed upper size, and a lock holds while it is full.

``LoginThrottle`` remembers failures per login name and per client address.
Its table does not grow with what a client sends:

* the number of records is bounded, and records past their time are dropped
  by later failures (not only when the very same name comes back);
* a record's key has a fixed size, whatever the length of the name;
* making room never forgets a lock: only a record that has not led to a lock
  yet gives way, the oldest first. A record with a lock -- running or
  expired but still remembered for the doubling -- stays until its time is up;
* when every record carries a lock there is no room to make: a further
  unknown name is then refused for a short while instead of being let
  through uncounted;
* the log line of a lock is one line of bounded length, whatever the name.
"""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime, timedelta

import pytest

from procworks.auth_password import MAX_THROTTLE_ENTRIES, LoginThrottle


class _Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def _lock(throttle: LoginThrottle, login: str, address: str | None = None) -> None:
    """Fail ``login`` often enough to lock it (five free attempts, then one)."""

    for _ in range(6):
        throttle.failure(login, address)
    assert throttle.retry_after(login, None) == 30


# --- the table is bounded ---------------------------------------------------------


def test_table_stays_bounded_under_many_different_logins_and_addresses() -> None:
    """Default bound: more names and addresses than fit never exceed it."""

    throttle = LoginThrottle(now=_Clock())
    for i in range(12_000):
        throttle.failure(f"name-{i}", f"203.0.{i % 600 // 250}.{i % 250}")
        assert len(throttle._strikes) <= MAX_THROTTLE_ENTRIES
    assert MAX_THROTTLE_ENTRIES == 10_000


def test_a_small_bound_holds_at_every_step() -> None:
    throttle = LoginThrottle(now=_Clock(), max_entries=50)
    for i in range(2_000):
        throttle.failure(f"name-{i}", f"198.51.100.{i % 200}")
        assert len(throttle._strikes) <= 50


def test_records_past_their_time_are_dropped_by_a_later_failure() -> None:
    """Not only a return of the very same name removes an outdated record."""

    clock = _Clock()
    throttle = LoginThrottle(now=clock)
    for i in range(300):
        throttle.failure(f"name-{i}", None)
    assert len(throttle._strikes) == 300

    clock.now += timedelta(minutes=16)  # past the 15 minutes a record is kept
    throttle.failure("jemand-anderes", None)

    assert len(throttle._strikes) == 1


def test_key_size_does_not_depend_on_the_length_of_the_name() -> None:
    throttle = LoginThrottle(now=_Clock())
    throttle.failure("x" * 1_000_000, "203.0.113.9")
    assert max(len(key) for key in throttle._strikes) < 100


def test_spelling_variants_still_share_one_counter() -> None:
    """The fixed-size key keeps the rule: case and blanks around do not matter."""

    throttle = LoginThrottle(now=_Clock())
    for login in ("Erika.Sander", "erika.sander", " ERIKA.SANDER ", "erika.Sander",
                  "ERIKA.sander", "Erika.sander"):
        throttle.failure(login, None)
    assert throttle.retry_after("erika.sander", None) == 30
    assert len(throttle._strikes) == 1
    throttle.success("ERIKA.SANDER")
    assert throttle.retry_after("erika.sander", None) == 0
    assert len(throttle._strikes) == 0


# --- a lock holds while the table is full -------------------------------------------


def _many_others_fail(throttle: LoginThrottle, rounds: int, tag: str) -> None:
    """Fail ``rounds`` different names, each from an address of its own."""

    for i in range(rounds):
        throttle.failure(f"name-{tag}-{i}", f"192.0.2.{i % 250}:{tag}:{i}")


def test_a_running_lock_holds_while_many_other_names_fail() -> None:
    throttle = LoginThrottle(now=_Clock(), max_entries=50)
    _lock(throttle, "erika", "203.0.113.7")

    _many_others_fail(throttle, 1_000, "a")

    assert len(throttle._strikes) <= 50
    assert throttle.retry_after("erika", None) == 30


def test_the_doubling_is_remembered_while_many_other_names_fail() -> None:
    """The memory of an expired lock (the next one doubles) is kept as well."""

    clock = _Clock()
    throttle = LoginThrottle(now=clock, max_entries=50)
    _lock(throttle, "erika")
    clock.now += timedelta(seconds=31)
    assert throttle.retry_after("erika", None) == 0

    _many_others_fail(throttle, 1_000, "b")
    throttle.failure("erika", None)

    # The earlier lock is still known: this one is the doubled one.
    assert throttle.retry_after("erika", None) == 60


def test_the_lock_of_an_address_holds_while_many_other_names_fail() -> None:
    throttle = LoginThrottle(now=_Clock(), max_entries=50)
    for i in range(21):  # twenty free attempts per address, then the lock
        throttle.failure(f"person-{i}", "203.0.113.7")
    assert throttle.retry_after("neu", "203.0.113.7") == 30

    _many_others_fail(throttle, 1_000, "c")

    assert throttle.retry_after("neu", "203.0.113.7") == 30


def test_when_full_the_oldest_record_without_a_lock_makes_room() -> None:
    clock = _Clock()
    throttle = LoginThrottle(now=clock, max_entries=6)
    for login in ("a", "b", "c", "d", "e", "f"):
        throttle.failure(login, None)
        clock.now += timedelta(seconds=1)

    throttle.failure("g", None)  # full: the oldest one ("a") gives way

    assert len(throttle._strikes) == 6
    # "a" is counted from the start again (its first new failure takes the
    # place of "b", the oldest one then).
    for _ in range(5):
        throttle.failure("a", None)
    assert throttle.retry_after("a", None) == 0
    # "c" was never touched: its first failure still counts, five more lock it.
    for _ in range(5):
        throttle.failure("c", None)
    assert throttle.retry_after("c", None) == 30


# --- nothing left to give way -------------------------------------------------------


def test_a_table_full_of_locks_refuses_unknown_names_instead_of_forgetting_one() -> None:
    clock = _Clock()
    throttle = LoginThrottle(now=clock, max_entries=3)
    for login in ("a", "b", "c"):
        _lock(throttle, login)

    throttle.failure("x", None)  # no room, and no record may give way

    assert len(throttle._strikes) == 3
    for locked in ("a", "b", "c"):
        assert throttle.retry_after(locked, None) == 30
    # The failure could not be counted -- so the name is not let through
    # uncounted either, and neither is any other name without a record.
    assert throttle.retry_after("x", None) == 30
    assert throttle.retry_after("noch-jemand", None) == 30

    clock.now += timedelta(seconds=31)
    # The short refusal is over; names with a record are judged by it alone.
    assert throttle.retry_after("x", None) == 0
    assert throttle.retry_after("a", None) == 0

    throttle.failure("x", None)  # the three locks are still remembered
    assert throttle.retry_after("x", None) == 30
    assert throttle.retry_after("a", None) == 0
    assert len(throttle._strikes) == 3

    clock.now += timedelta(minutes=16)  # now the old records are past their time
    throttle.failure("x", None)
    assert throttle.retry_after("x", None) == 0  # counted as a first free attempt
    for _ in range(5):
        throttle.failure("x", None)
    assert throttle.retry_after("x", None) == 30
    assert len(throttle._strikes) == 1


def test_a_successful_login_during_the_refusal_clears_only_its_own_record() -> None:
    """Boundary: ``success`` of a name without a record changes nothing."""

    throttle = LoginThrottle(now=_Clock(), max_entries=2)
    _lock(throttle, "a")
    _lock(throttle, "b")
    throttle.failure("x", None)
    throttle.success("x")
    assert throttle.retry_after("x", None) == 30
    assert len(throttle._strikes) == 2


# --- many requests at once ------------------------------------------------------------


def test_failures_from_many_threads_keep_the_bound() -> None:
    throttle = LoginThrottle(now=_Clock(), max_entries=40)
    errors: list[BaseException] = []

    def work(worker: int) -> None:
        try:
            for i in range(400):
                throttle.failure(f"w{worker}-{i}", f"198.51.100.{worker}")
                throttle.retry_after(f"w{worker}-{i}", f"198.51.100.{worker}")
                if i % 7 == 0:
                    throttle.success(f"w{worker}-{i}")
        except BaseException as exc:  # noqa: BLE001 -- reported by the test thread
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(throttle._strikes) <= 40


# --- the log line -----------------------------------------------------------------------


def test_the_log_line_of_a_lock_is_one_bounded_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    odd = "x\nzweite zeile\r\x1b[2J\u2028y"
    long_name = "n" * 50_000
    throttle = LoginThrottle(now=_Clock())
    with caplog.at_level(logging.WARNING, logger="procworks.auth"):
        for login in (odd, long_name):
            for _ in range(6):
                throttle.failure(login, "203.0.113.9")

    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 2, messages
    for message in messages:
        assert message.isprintable(), message  # no line break, no control character
        assert len(message) < 300
        assert "locked for 0:00:30" in message
    # The name is still recognisable -- its line break is spelled out.
    assert "x\\nzweite zeile" in messages[0]
    assert "nnnnnnnn" in messages[1]
