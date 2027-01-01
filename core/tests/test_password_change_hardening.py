# SPDX-License-Identifier: BUSL-1.1
"""Changing one's own password: wrong current passwords are slowed down, other sessions end.

Two promises of the password dialog:

* **The current password is checked no faster than a login.** Wrong ones are
  counted like failed logins -- five are free, then the change is locked
  with a doubling wait (429 with a code and ``Retry-After``), before any key
  derivation. **Each session counts for itself:** the change is the way to
  end a session somebody else holds, so nothing that session does may stand in
  the way of its owner. Only who knows the password gets a further session, so
  guessing gains nothing by it. And the dialog has a throttle of its own:
  whatever happens at the login never locks it, and a locked dialog never
  locks the login.
* **One attempt of a session is checked at a time.** Its place is taken before
  the key derivation, so simultaneous requests get no further checks; a double
  click leads to no lock a single click would not have led to.
* **A new password ends every access opened with the old one.** A successful
  change ends every other session of that login; the session the change was
  made with stays, so the person is not thrown out of the dialog.

The rules for the new password are unchanged.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from database_url import fresh_database_url
from fastapi.testclient import TestClient
from sql_backed_api import use_sql_backend

import procworks.api as api_module
from procworks.api import app
from procworks.auth import AuthError
from procworks.auth_password import (
    InMemoryCredentialStore,
    InMemorySessionStore,
    LoginThrottle,
    PasswordAuthBackend,
    SessionStore,
    _digest,
    _SessionInfo,
    hash_password,
)
from procworks.auth_token import TokenAuthBackend
from procworks.db import SqlAlchemyCredentialStore, SqlAlchemySessionStore

client = TestClient(app)

#: The two throttles as the API builds them. Read while this module is loaded,
#: before the fixtures put fresh ones in their place for every test.
SHIPPED = (api_module._login_throttle, api_module._password_change_throttle)

OLD = "richtig-123"
NEW = "ganz-neu-456"
WRONG = "falsch-geraten"
WORKER = {"worker-token": {"subject": "erp-worker", "roles": ["integration"]}}


class _Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def _ready(pw: PasswordAuthBackend, login: str, roles: list[str], password: str = OLD) -> None:
    pw.create_user(subject=login, login=login, roles=roles)
    user = pw.store.get_user(login)
    assert user is not None
    pw.store.put_user(
        user.model_copy(update={"password_hash": hash_password(password), "must_change": False})
    )


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> PasswordAuthBackend:
    """Password mode with the logins ``admin`` and ``erika``, both ready."""

    pw = PasswordAuthBackend(InMemoryCredentialStore())
    _ready(pw, "admin", ["admin"])
    _ready(pw, "erika", ["operator"])
    monkeypatch.setattr(api_module, "_auth_backend", pw)
    return pw


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """The API's two throttles (login, password dialog) on a clock the test moves."""

    clock = _Clock()
    monkeypatch.setattr(api_module, "_login_throttle", LoginThrottle(now=clock))
    monkeypatch.setattr(
        api_module,
        "_password_change_throttle",
        LoginThrottle(now=clock),
    )
    return clock


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _login(login: str = "admin", password: str = OLD) -> Any:
    return client.post("/auth/login", json={"login": login, "password": password})


def _token(login: str = "admin", password: str = OLD) -> str:
    resp = _login(login, password)
    assert resp.status_code == 200, resp.text
    return str(resp.json()["token"])


def _change(token: str, current: str, new: str = NEW) -> Any:
    return client.post(
        "/auth/change-password",
        json={"current_password": current, "new_password": new},
        headers=_bearer(token),
    )


def _me(token: str) -> Any:
    return client.get("/auth/me", headers=_bearer(token))


def _assert_wrong_current(resp: Any) -> None:
    assert resp.status_code == 401, resp.text
    assert resp.json()["detail"]["code"] == "AUTH.wrong-current-password"


def _lock_dialog(token: str) -> None:
    """Six wrong current passwords: five are free, the sixth arms the lock."""

    for _ in range(6):
        _assert_wrong_current(_change(token, WRONG))


def _assert_throttled(resp: Any, seconds: int) -> None:
    assert resp.status_code == 429, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "AUTH.change-throttled"
    assert detail["params"] == {"seconds": seconds}
    assert resp.headers["Retry-After"] == str(seconds)


# --- wrong current passwords are slowed down ----------------------------------------


def test_five_wrong_current_passwords_are_free_then_the_change_is_locked(
    backend: PasswordAuthBackend, clock: _Clock
) -> None:
    token = _token()
    for _ in range(6):  # five typos are free, the sixth arms the lock
        _assert_wrong_current(_change(token, "falsch"))

    _assert_throttled(_change(token, "wieder-falsch"), 30)

    clock.now += timedelta(seconds=31)
    _assert_wrong_current(_change(token, "falsch"))  # the 7th failure doubles the wait
    _assert_throttled(_change(token, "falsch"), 60)


def test_a_locked_change_refuses_the_right_password_too_and_derives_no_key(
    backend: PasswordAuthBackend, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = _token()
    for _ in range(6):
        _assert_wrong_current(_change(token, "falsch"))
    derived: list[str] = []
    prepare = backend.prepare_password_change
    monkeypatch.setattr(
        backend,
        "prepare_password_change",
        lambda *a, **k: (derived.append("prepare"), prepare(*a, **k))[1],
    )

    # While locked the answer is the same whatever is typed: nothing is checked.
    _assert_throttled(_change(token, OLD), 30)

    assert derived == []
    assert _login().status_code == 200  # the password is still the old one


def test_the_lock_runs_out_and_the_change_goes_through(
    backend: PasswordAuthBackend, clock: _Clock
) -> None:
    token = _token()
    for _ in range(6):
        _assert_wrong_current(_change(token, "falsch"))
    _assert_throttled(_change(token, OLD), 30)

    clock.now += timedelta(seconds=31)

    assert _change(token, OLD).status_code == 204
    assert _login(password=NEW).status_code == 200


def test_a_successful_change_clears_the_count(
    backend: PasswordAuthBackend, clock: _Clock
) -> None:
    token = _token()
    for _ in range(5):
        _assert_wrong_current(_change(token, "falsch"))
    assert _change(token, OLD).status_code == 204

    for _ in range(5):  # free again: the count did not survive the success
        _assert_wrong_current(_change(token, "falsch", "noch-neuer-789"))


def test_a_new_password_the_rules_refuse_does_not_count(
    backend: PasswordAuthBackend, clock: _Clock
) -> None:
    token = _token()
    for _ in range(8):
        resp = _change(token, OLD, "kurz")
        assert resp.status_code == 400
        assert resp.json()["detail"]["code"] == "PW.too-short"

    assert _change(token, OLD).status_code == 204


# --- what is NOT shared with the login ----------------------------------------------


def test_failed_logins_never_lock_the_dialog_of_a_person_who_is_logged_in(
    backend: PasswordAuthBackend, clock: _Clock
) -> None:
    """Changing the password stays possible whatever happens at the login."""

    token = _token()
    for _ in range(6):
        assert _login(password="vertippt").status_code == 401
    assert _login().status_code == 429  # the login itself is locked, as before

    assert _change(token, OLD).status_code == 204


def test_a_locked_client_address_does_not_lock_the_dialog(
    backend: PasswordAuthBackend, clock: _Clock
) -> None:
    token = _token()
    for i in range(21):  # more than the allowance of one address
        assert _login(login=f"niemand-{i}", password="vertippt").status_code == 401
    assert _login().status_code == 429  # locked by the address

    assert _change(token, OLD).status_code == 204


def test_a_locked_dialog_does_not_lock_the_login(
    backend: PasswordAuthBackend, clock: _Clock
) -> None:
    """The two counts are apart in this direction as well."""

    token = _token()
    for _ in range(6):
        _assert_wrong_current(_change(token, "falsch"))
    _assert_throttled(_change(token, OLD), 30)

    assert _login().status_code == 200


def test_a_login_table_full_of_locks_does_not_reach_the_dialog(
    backend: PasswordAuthBackend, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Names the login cannot remember any more are refused there -- the
    dialog of a person who is logged in keeps a table of its own."""

    token = _token()
    full = LoginThrottle(now=clock, max_entries=2, free_attempts=0)
    for name in ("niemand-1", "niemand-2", "niemand-3"):
        full.failure(name, None)
    monkeypatch.setattr(api_module, "_login_throttle", full)
    assert _login().status_code == 429  # refused although it never failed

    _assert_wrong_current(_change(token, WRONG))
    assert _change(token, OLD).status_code == 204


def test_failed_logins_under_many_names_do_not_clear_the_count_of_the_dialog(
    backend: PasswordAuthBackend, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full login table gives up its oldest free record -- never one of the dialog."""

    small = LoginThrottle(now=clock, max_entries=3)
    monkeypatch.setattr(api_module, "_login_throttle", small)
    token = _token()
    for _ in range(5):
        _assert_wrong_current(_change(token, WRONG))
    for i in range(10):
        small.failure(f"niemand-{i}", None)
    _assert_wrong_current(_change(token, WRONG))  # still the sixth

    _assert_throttled(_change(token, OLD), 30)


def test_the_count_belongs_to_the_session_not_to_the_login(
    backend: PasswordAuthBackend, clock: _Clock
) -> None:
    """A locked session never keeps the owner from changing the password in
    another one -- and that change ends the locked session."""

    held, own = _token(), _token()
    _lock_dialog(held)
    _assert_throttled(_change(held, OLD), 30)

    assert _change(own, OLD).status_code == 204

    assert _me(own).status_code == 200
    assert _me(held).status_code == 401
    assert _me(held).json()["detail"] == "invalid session"


def test_attempts_of_another_session_do_not_use_up_the_free_ones(
    backend: PasswordAuthBackend, clock: _Clock
) -> None:
    held, own = _token(), _token()
    for _ in range(5):
        _assert_wrong_current(_change(held, WRONG))
    for _ in range(5):
        _assert_wrong_current(_change(own, WRONG))

    assert _change(own, OLD).status_code == 204


def test_a_new_login_starts_with_a_fresh_count(
    backend: PasswordAuthBackend, clock: _Clock
) -> None:
    _lock_dialog(_token())

    assert _change(_token(), OLD).status_code == 204


def test_a_successful_login_does_not_clear_the_count_of_the_dialog(
    backend: PasswordAuthBackend, clock: _Clock
) -> None:
    token = _token()
    _lock_dialog(token)

    assert _login().status_code == 200

    _assert_throttled(_change(token, OLD), 30)


# --- simultaneous attempts ----------------------------------------------------------


@pytest.fixture
def slow_check(
    backend: PasswordAuthBackend, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[str], threading.Event]:
    """The check of the current password waits until the test lets it go on.

    :returns: the current passwords checked so far, and the event to set.
    """

    checked: list[str] = []
    go_on = threading.Event()
    prepare = backend.prepare_password_change

    def waiting(login: str, current: str, new: str) -> Any:
        checked.append(current)
        assert go_on.wait(20)
        return prepare(login, current, new)

    monkeypatch.setattr(backend, "prepare_password_change", waiting)
    return checked, go_on


def _all_at_once(
    calls: list[Callable[[], Any]], checked: list[str], go_on: threading.Event
) -> list[Any]:
    """Send ``calls`` together; the first check ends only when all others are answered."""

    with ThreadPoolExecutor(len(calls)) as pool:
        running = [pool.submit(call) for call in calls]
        deadline = threading.Event()
        for _ in range(400):
            if sum(not f.done() for f in running) <= max(1, len(checked)):
                break
            deadline.wait(0.05)
        go_on.set()
        return [f.result(20) for f in running]


def _assert_in_progress(resp: Any) -> None:
    assert resp.status_code == 429, resp.text
    assert resp.json()["detail"]["code"] == "AUTH.change-in-progress"
    assert resp.headers["Retry-After"] == "1"


def test_simultaneous_guesses_get_no_further_checks(
    backend: PasswordAuthBackend,
    clock: _Clock,
    slow_check: tuple[list[str], threading.Event],
) -> None:
    checked, go_on = slow_check
    token = _token()

    answers = _all_at_once([lambda: _change(token, WRONG)] * 20, checked, go_on)

    assert len(checked) == 1
    assert sorted(a.status_code for a in answers) == [401] + [429] * 19
    for answer in answers:
        if answer.status_code == 429:
            _assert_in_progress(answer)
    for _ in range(5):  # one of the free ones is used, not twenty
        _assert_wrong_current(_change(token, WRONG))
    _assert_throttled(_change(token, OLD), 30)
    assert len(checked) == 6


@pytest.mark.parametrize("before", [0, 4, 5])
def test_a_double_click_with_the_right_password_changes_it_and_locks_nothing(
    backend: PasswordAuthBackend,
    clock: _Clock,
    slow_check: tuple[list[str], threading.Event],
    before: int,
) -> None:
    """Also with the free attempts used up: the second click is no attempt."""

    checked, go_on = slow_check
    token = _token()
    for _ in range(before):
        api_module._password_change_throttle.failure("admin", None, session=_digest(token))

    answers = _all_at_once([lambda: _change(token, OLD)] * 2, checked, go_on)

    assert sorted(a.status_code for a in answers) == [204, 429]
    _assert_in_progress(max(answers, key=lambda a: a.status_code))
    assert api_module._password_change_throttle._strikes == {}
    assert _change(token, NEW, OLD + "-neu").status_code == 204


def test_a_double_click_with_a_wrong_password_locks_no_earlier_than_a_single_one(
    backend: PasswordAuthBackend,
    clock: _Clock,
    slow_check: tuple[list[str], threading.Event],
) -> None:
    checked, go_on = slow_check
    token = _token()
    for _ in range(4):
        api_module._password_change_throttle.failure("admin", None, session=_digest(token))

    _all_at_once([lambda: _change(token, WRONG)] * 2, checked, go_on)  # the fifth

    assert _change(token, OLD).status_code == 204


def test_a_double_click_the_rules_refuse_counts_nothing(
    backend: PasswordAuthBackend,
    clock: _Clock,
    slow_check: tuple[list[str], threading.Event],
) -> None:
    checked, go_on = slow_check
    token = _token()

    answers = _all_at_once([lambda: _change(token, OLD, "kurz")] * 2, checked, go_on)

    assert sorted(a.status_code for a in answers) == [400, 429]
    assert api_module._password_change_throttle._strikes == {}


def test_two_sessions_are_checked_side_by_side(
    backend: PasswordAuthBackend,
    clock: _Clock,
    slow_check: tuple[list[str], threading.Event],
) -> None:
    """An attempt that is running elsewhere never keeps the owner waiting."""

    checked, go_on = slow_check
    held, own = _token(), _token()

    wrong, right = _all_at_once(
        [lambda: _change(held, WRONG), lambda: _change(own, OLD)], checked, go_on
    )

    _assert_wrong_current(wrong)
    assert right.status_code == 204


def test_an_attempt_that_breaks_off_gives_its_place_back(
    backend: PasswordAuthBackend, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever ends it: an error in the check, or one while storing."""

    token = _token()

    def broken(*_args: object, **_kwargs: object) -> Any:
        raise RuntimeError("no memory left")

    for name in ("prepare_password_change", "apply_password_change"):
        with monkeypatch.context() as patch:
            patch.setattr(backend, name, broken)
            with pytest.raises(RuntimeError, match="no memory left"):
                _change(token, OLD)

    throttle = api_module._password_change_throttle
    assert throttle._running == {} and throttle._strikes == {}
    assert _change(token, OLD).status_code == 204


# --- the way out: a reset by an administrator ---------------------------------------


def test_after_a_password_reset_the_forced_first_change_is_free(
    backend: PasswordAuthBackend, clock: _Clock
) -> None:
    """The text of the lock names the reset as the way out -- so it must be one:
    the person logs in with the new initial password and changes it at once
    (a new session, a fresh count)."""

    admin, erika = _token(), _token("erika")
    _lock_dialog(erika)

    reset = client.post(
        "/users/reset-password", json={"login": "erika"}, headers=_bearer(admin)
    )
    assert reset.status_code == 200, reset.text
    initial = reset.json()["initial_password"]
    fresh = _token("erika", initial)

    assert _change(fresh, initial).status_code == 204
    assert _me(fresh).json()["must_change"] is False


def test_a_refused_reset_unlocks_nothing(
    backend: PasswordAuthBackend, clock: _Clock
) -> None:
    admin, erika = _token(), _token("erika")
    _lock_dialog(erika)

    unknown = client.post(
        "/users/reset-password", json={"login": "niemand"}, headers=_bearer(admin)
    )
    assert unknown.status_code == 404
    refused = client.post(  # erika is no administrator
        "/users/reset-password", json={"login": "erika"}, headers=_bearer(erika)
    )
    assert refused.status_code == 403

    _assert_throttled(_change(erika, OLD), 30)


def test_the_forced_first_change_is_slowed_down_as_well(
    backend: PasswordAuthBackend, clock: _Clock
) -> None:
    _user, initial = backend.create_user(subject="neu", login="neu", roles=["operator"])
    token = _token("neu", initial)
    _lock_dialog(token)
    _assert_throttled(_change(token, initial), 30)
    assert _me(token).json()["must_change"] is True  # still logged in, still due

    clock.now += timedelta(seconds=31)

    assert _change(token, initial).status_code == 204
    assert client.get("/schemas", headers=_bearer(token)).status_code == 200


# --- what an answer says ------------------------------------------------------------


def test_no_refusal_repeats_a_password(
    backend: PasswordAuthBackend, clock: _Clock
) -> None:
    token = _token()
    answers = [_change(token, WRONG, "geheim-neu-1"), _change(token, OLD, "kurz-7")]
    answers.append(_change(token, WRONG, "x" * 1025))
    answers.append(
        client.post(  # not the expected form: refused by the framework
            "/auth/change-password",
            json={"current_password": WRONG, "new_password": ["geheim-neu-1"]},
            headers=_bearer(token),
        )
    )
    for _ in range(5):
        _change(token, WRONG)
    answers.append(_change(token, WRONG, "geheim-neu-1"))

    assert [a.status_code for a in answers] == [401, 400, 422, 422, 429]
    for answer in answers:
        for secret in (WRONG, OLD, "geheim-neu-1", "kurz-7", "xxxx"):
            assert secret not in answer.text, answer.text


def test_a_machine_token_and_other_modes_are_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A machine token has no password: refused, and still valid afterwards. It
    survives the password changes of people. Without password login there is
    no such endpoint."""

    pw = PasswordAuthBackend(
        InMemoryCredentialStore(), machine_tokens=TokenAuthBackend(WORKER)
    )
    _ready(pw, "admin", ["admin"])
    monkeypatch.setattr(api_module, "_auth_backend", pw)
    _assert_wrong_current(_change("worker-token", "egal-123"))
    assert _change(_token(), OLD).status_code == 204
    assert _me("worker-token").json()["subject"] == "erp-worker"

    monkeypatch.setattr(api_module, "_auth_backend", TokenAuthBackend(WORKER))
    assert _change("worker-token", "egal-123").status_code == 404


# --- the throttle itself ------------------------------------------------------------


def test_the_api_keeps_the_two_counts_in_two_tables() -> None:
    login, dialog = SHIPPED
    assert dialog is not login
    assert dialog._strikes is not login._strikes


def test_a_session_counts_alone_and_neither_name_nor_address() -> None:
    throttle = LoginThrottle(now=_Clock())
    for _ in range(6):
        throttle.failure("admin", "203.0.113.9", session="s1")

    assert throttle.retry_after("admin", "203.0.113.9", session="s1") == 30
    assert throttle.retry_after("admin", "203.0.113.9", session="s2") == 0
    assert throttle.retry_after("admin", "203.0.113.9") == 0
    assert len(throttle._strikes) == 1
    throttle.success("admin", session="s2")
    assert throttle.retry_after("admin", None, session="s1") == 30
    throttle.success("admin", session="s1")
    assert throttle._strikes == {}


def test_the_dialog_counts_under_the_digest_and_never_the_token(
    backend: PasswordAuthBackend, clock: _Clock, caplog: pytest.LogCaptureFixture
) -> None:
    token = _token()
    with caplog.at_level(logging.WARNING, logger="procworks.auth"):
        _lock_dialog(token)

    throttle = api_module._password_change_throttle
    assert list(throttle._strikes) == ["session:" + _digest(token)]
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 1 and "'admin'" in lines[0] and "'testclient'" in lines[0], lines
    assert token not in lines[0] and _digest(token)[:12] not in lines[0]


def test_the_table_of_the_dialog_is_bounded_and_a_lock_never_gives_way() -> None:
    """However many sessions somebody opens for an own login."""

    throttle = LoginThrottle(now=_Clock(), max_entries=4)
    for _ in range(6):
        throttle.failure("erika", None, session="locked")
    for i in range(50):
        throttle.failure("kai", None, session=f"own-{i}")
        assert len(throttle._strikes) <= 4

    assert throttle.retry_after("erika", None, session="locked") == 30


def test_the_log_line_of_a_locked_dialog_names_login_and_address(
    caplog: pytest.LogCaptureFixture,
) -> None:
    throttle = LoginThrottle(now=_Clock())
    with caplog.at_level(logging.WARNING, logger="procworks.auth"):
        for _ in range(6):
            throttle.failure("erika\nzweite zeile", "203.0.113.9", session="s1")

    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 1, lines
    assert lines[0].isprintable(), lines[0]
    assert "password change" in lines[0]
    assert "'erika\\nzweite zeile'" in lines[0]
    assert "'203.0.113.9'" in lines[0]
    assert "locked for 0:00:30" in lines[0]


def test_an_attempt_is_counted_before_its_place_is_given_back() -> None:
    throttle = LoginThrottle(now=_Clock(), free_attempts=0)
    with throttle.attempt("admin", None, session="s1") as attempt:
        assert (attempt.wait, attempt.in_progress) == (0, False)
        with throttle.attempt("admin", None, session="s1") as second:
            assert (second.wait, second.in_progress) == (1, True)
        attempt.failed()
        with throttle.attempt("admin", None, session="s1") as third:
            assert (third.wait, third.in_progress) == (30, False)

    assert throttle._running == {}
    assert throttle.retry_after("admin", None, session="s1") == 30


def test_a_refused_attempt_takes_no_place_and_gives_none_back() -> None:
    throttle = LoginThrottle(now=_Clock())
    with throttle.attempt("admin", None, session="s1"):
        with throttle.attempt("admin", None, session="s1") as refused:
            assert refused.in_progress
        with throttle.attempt("admin", None, session="s1") as refused:
            assert refused.in_progress  # the first still holds its place


def test_several_attempts_at_once_never_exceed_the_free_ones() -> None:
    """``at_once`` for keys with honest simultaneous attempts: name and
    address each admit no more than sequential failures would have."""

    throttle = LoginThrottle(now=_Clock())
    throttle.failure("admin", None)
    with ExitStack() as open_attempts:
        started = [
            open_attempts.enter_context(throttle.attempt("admin", "203.0.113.9", at_once=50))
            for _ in range(50)
        ]
        admitted = [a for a in started if a.wait == 0]
        assert len(admitted) == 5  # the four free ones left and the one that locks
        for attempt in admitted:
            attempt.failed()

    assert throttle._running == {}
    assert throttle.retry_after("admin", None) == 30


# --- other sessions end, the own one stays ------------------------------------------


def test_a_change_ends_every_other_session_of_the_login_and_keeps_its_own(
    backend: PasswordAuthBackend,
) -> None:
    own, other, third = _token(), _token(), _token()
    foreign = _token("erika")

    assert _change(own, OLD).status_code == 204

    assert _me(own).status_code == 200  # not thrown out of the dialog
    for ended in (other, third):
        resp = _me(ended)
        assert resp.status_code == 401
        assert resp.json()["detail"] == "invalid session"
    assert _me(foreign).status_code == 200  # other people stay logged in
    assert _login(password=OLD).status_code == 401
    assert _me(_token(password=NEW)).status_code == 200


@pytest.mark.parametrize(
    ("current", "new", "status", "code"),
    [
        ("falsch", NEW, 401, "AUTH.wrong-current-password"),
        (OLD, "kurz", 400, "PW.too-short"),
        (OLD, OLD, 400, "PW.unchanged"),
    ],
)
def test_a_refused_change_ends_no_session(
    backend: PasswordAuthBackend, current: str, new: str, status: int, code: str
) -> None:
    own, other = _token(), _token()

    resp = _change(own, current, new)

    assert resp.status_code == status
    assert resp.json()["detail"]["code"] == code
    assert _me(own).status_code == 200
    assert _me(other).status_code == 200


def test_the_forced_first_change_keeps_the_session_it_is_made_with(
    backend: PasswordAuthBackend,
) -> None:
    """The legitimate first login: start password, own password, straight on."""

    _user, initial = backend.create_user(subject="neu", login="neu", roles=["operator"])
    earlier = _token("neu", initial)  # e.g. a second device, still on the start password
    token = _token("neu", initial)
    assert _me(token).json()["must_change"] is True

    assert _change(token, initial, "mein-eigenes-1").status_code == 204

    me = _me(token)
    assert me.status_code == 200 and me.json()["must_change"] is False
    assert client.get("/schemas", headers=_bearer(token)).status_code == 200
    assert _me(earlier).status_code == 401


def test_a_change_that_cannot_be_stored_ends_no_session(
    backend: PasswordAuthBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The password was reset in between: refused, and nobody is logged out by it."""

    own, other = _token(), _token()
    change = backend.prepare_password_change("admin", OLD, NEW)
    user = backend.store.get_user("admin")
    assert user is not None
    backend.store.put_user(user.model_copy(update={"password_hash": hash_password("anders-1")}))

    with pytest.raises(AuthError, match="invalid credentials"):
        backend.apply_password_change(change, f"Bearer {own}")

    assert _me(own).status_code == 200
    assert _me(other).status_code == 200


def test_without_a_session_to_keep_every_session_of_the_login_ends(
    backend: PasswordAuthBackend,
) -> None:
    """The one-step change of the backend names no session -- none is spared."""

    first, second = _token(), _token()
    foreign = _token("erika")

    backend.change_password("admin", OLD, NEW)

    assert _me(first).status_code == 401
    assert _me(second).status_code == 401
    assert _me(foreign).status_code == 200


def test_only_a_session_of_the_same_login_is_spared(
    backend: PasswordAuthBackend,
) -> None:
    own = _token()
    foreign = _token("erika")
    change = backend.prepare_password_change("admin", OLD, NEW)

    backend.apply_password_change(change, f"Bearer {foreign}")

    assert _me(own).status_code == 401  # not the named one, so it ends
    assert _me(foreign).status_code == 200  # another login's session is never touched


# --- the session stores -------------------------------------------------------------


def _stores(tmp_path: Path) -> list[SessionStore]:
    url = fresh_database_url(tmp_path, "keep")
    return [InMemorySessionStore(), SqlAlchemySessionStore(url, create_tables=True)]


def test_both_session_stores_can_spare_one_session(tmp_path: Path) -> None:
    later = datetime.now(UTC) + timedelta(hours=1)
    for store in _stores(tmp_path):
        for digest, login in (("a1", "ute"), ("a2", "ute"), ("a3", "ute"), ("b1", "kai")):
            store.put(digest, _SessionInfo(login=login, expires_at=later))

        store.delete_for_login("ute", keep="a2")

        assert store.get("a1") is None and store.get("a3") is None, type(store)
        kept = store.get("a2")
        assert kept is not None and kept.login == "ute"
        assert store.get("b1") is not None

        # Boundary: an unknown digest spares nothing; without ``keep`` all end
        # (password reset, deletion -- unchanged).
        store.put("a4", _SessionInfo(login="ute", expires_at=later))
        store.delete_for_login("ute", keep="gibt-es-nicht")
        assert store.get("a2") is None and store.get("a4") is None
        store.put("a5", _SessionInfo(login="ute", expires_at=later))
        store.delete_for_login("ute")
        assert store.get("a5") is None
        assert store.get("b1") is not None


def test_with_a_database_the_other_sessions_end_for_every_process(tmp_path: Path) -> None:
    url = fresh_database_url(tmp_path, "change")

    def process() -> PasswordAuthBackend:
        return PasswordAuthBackend(
            SqlAlchemyCredentialStore(url, create_tables=True),
            sessions=SqlAlchemySessionStore(url, create_tables=True),
        )

    first = process()
    _ready(first, "ute", ["operator"])
    own = first.login("ute", OLD).token
    other = process().login("ute", OLD).token
    assert _digest(own) != _digest(other)

    change = first.prepare_password_change("ute", OLD, NEW)
    first.apply_password_change(change, f"Bearer {own}")

    restarted = process()
    assert restarted.authenticate(f"Bearer {own}").subject == "ute"
    with pytest.raises(AuthError, match="invalid session"):
        restarted.authenticate(f"Bearer {other}")
    assert restarted.login("ute", NEW).token


def test_password_and_sessions_change_together_or_not_at_all(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One unit of work: a failure after the sessions ended takes back both."""

    url = use_sql_backend(monkeypatch, tmp_path)
    sessions = SqlAlchemySessionStore(url, create_tables=True)
    pw = PasswordAuthBackend(
        SqlAlchemyCredentialStore(url, create_tables=True), sessions=sessions
    )
    _ready(pw, "erika", ["operator"])
    monkeypatch.setattr(api_module, "_auth_backend", pw)
    own, other = _token("erika"), _token("erika")
    ended: list[str] = []
    end_sessions = sessions.delete_for_login

    def fail_afterwards(login: str, *, keep: str | None = None) -> None:
        end_sessions(login, keep=keep)
        ended.append(login)
        raise RuntimeError("no space left")

    with monkeypatch.context() as broken:
        broken.setattr(sessions, "delete_for_login", fail_afterwards)
        with pytest.raises(RuntimeError, match="no space left"):
            _change(own, OLD)

    assert ended == ["erika"]
    assert _me(own).status_code == 200 and _me(other).status_code == 200
    assert _login("erika", OLD).status_code == 200  # still the old password
    # And without the failure both happen, seen by the database alike.
    assert _change(own, OLD).status_code == 204
    assert _me(own).status_code == 200 and _me(other).status_code == 401
