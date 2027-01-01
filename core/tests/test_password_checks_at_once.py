# SPDX-License-Identifier: BUSL-1.1
"""Only a few passwords are checked at the same time.

Checking or setting a password derives a key, and each derivation takes 16 MiB
while it runs. The promises guarded here, counted in derivations and places --
no measurement of memory:

* at most ``KEY_DERIVATIONS_AT_ONCE`` keys are derived at once in a process,
  whoever asks for them, and always on the same few threads (a thread keeps
  the memory of its last derivation);
* a request waits for its turn **before** it takes a worker thread, for a login
  that exists and for one that does not alike;
* whoever waits too long gets 503 ``REQ.busy``. Nothing was checked then, so it
  counts as no failed attempt;
* a place is given back however the request ends -- a lost one would keep
  everybody out until the restart.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Coroutine, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import anyio.to_thread
import pytest
from fastapi.testclient import TestClient
from test_simulations_at_once import _Request, _run, _until

import procworks
import procworks.api as api_module
from procworks import auth_password, hash_password, verify_password
from procworks.auth_password import (
    KEY_DERIVATIONS_AT_ONCE,
    InMemoryCredentialStore,
    PasswordAuthBackend,
)
from procworks.auth_token import TokenAuthBackend
from procworks.request_load import (
    LARGE_WAITING_PASSWORD_BYTES,
    LARGEST_WAITING_PASSWORD_BODY,
    ORDINARY_PASSWORD_BODY,
    SMALL_BODY_BYTES,
    SMALL_LANE_BYTES,
    WAITING_PASSWORD_BYTES,
    WAITING_PASSWORD_CHECKS,
    WAITING_SIMULATION_BYTES,
)

client = TestClient(api_module.app)

OLD = "altes-passwort"
NEW = "neues-passwort-9"


@pytest.fixture(autouse=True)
def _every_place_is_given_back() -> Iterator[None]:
    """After every test nobody holds a place or waits for one."""

    yield
    lane = api_module._password_checks
    assert (lane.used, lane.waiting) == (0, 0)
    assert api_module._waiting_password_checks.held == 0
    assert api_module._large_waiting_passwords.held == 0
    assert api_module._small_bodies.used == api_module._large_bodies.used == 0
    assert api_module._password_change_throttle._running == {}


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> PasswordAuthBackend:
    """Password logins ``chef`` (admin) and ``erika``, both with :data:`OLD`."""

    pw = PasswordAuthBackend(InMemoryCredentialStore())
    for login, roles in (("chef", ["admin"]), ("erika", ["operator"])):
        _user, initial = pw.create_user(subject=login, login=login, roles=roles)
        pw.change_password(login, initial, OLD)
    monkeypatch.setattr(api_module, "_auth_backend", pw)
    return pw


class _Derivations:
    """Holds every key derivation until the test lets it go on, and counts them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.go_on = threading.Event()
        self.started = 0
        self.inside = 0
        self.peak = 0
        self.threads: set[int] = set()
        self._lock = threading.Lock()
        self._real = hashlib.scrypt
        monkeypatch.setattr(hashlib, "scrypt", self._held)

    def _held(self, *args: Any, **kwargs: Any) -> bytes:
        with self._lock:
            self.started += 1
            self.inside += 1
            self.peak = max(self.peak, self.inside)
            self.threads.add(threading.get_ident())
        try:
            assert self.go_on.wait(20), "the test never let the derivation go on"
            return self._real(*args, **kwargs)
        finally:
            with self._lock:
                self.inside -= 1


def _post(path: str, body: dict[str, Any], token: str | None = None) -> _Request:
    return _Request(path, json.dumps(body).encode(), token=token)


def _login(login: str = "erika", password: str = OLD) -> _Request:
    return _post("/auth/login", {"login": login, "password": password})


def _token(login: str = "chef") -> str:
    answer = client.post("/auth/login", json={"login": login, "password": OLD})
    assert answer.status_code == 200, answer.text
    return str(answer.json()["token"])


def _change(token: str, current: str = OLD, new: str = NEW) -> _Request:
    body = {"current_password": current, "new_password": new}
    return _post("/auth/change-password", body, token)


def _assert_busy(request: _Request) -> None:
    assert request.status == 503
    assert dict(request.sent[0]["headers"])[b"retry-after"] == b"5"
    assert request.detail["code"] == "REQ.busy"
    assert request.detail["params"] == {"busy_with": "password_checks"}


def _play(derivations: _Derivations, scenario: Coroutine[Any, Any, None]) -> None:
    """Run a scenario; when it fails, nothing it holds keeps the test waiting."""

    async def guarded() -> None:
        try:
            await scenario
        finally:
            derivations.go_on.set()

    _run(guarded())


async def _all_places_taken(derivations: _Derivations) -> list[asyncio.Task[_Request]]:
    """Start as many logins as there are places; each stops in its derivation."""

    tasks = [asyncio.create_task(_login().run()) for _ in range(KEY_DERIVATIONS_AT_ONCE)]
    await _until(lambda: derivations.started == KEY_DERIVATIONS_AT_ONCE, "all places taken")
    return tasks


# --- the one gate every derivation goes through ----------------------------------


def test_every_derivation_goes_through_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Also for callers that hold no place: hashing and checking, from many threads."""

    encoded = hash_password(OLD)
    derivations = _Derivations(monkeypatch)
    with ThreadPoolExecutor(12) as pool:
        checks = [pool.submit(verify_password, OLD, encoded) for _ in range(6)]
        hashes = [pool.submit(hash_password, NEW) for _ in range(6)]
        while derivations.started < KEY_DERIVATIONS_AT_ONCE:
            pass
        derivations.go_on.set()
        assert all(check.result(20) for check in checks)
        assert all(one.result(20).startswith("scrypt$") for one in hashes)

    assert derivations.started == 12
    assert derivations.peak == KEY_DERIVATIONS_AT_ONCE
    # Never on the threads of the callers: each would keep 16 MiB for itself.
    assert len(derivations.threads) <= KEY_DERIVATIONS_AT_ONCE
    assert threading.get_ident() not in derivations.threads


def test_nothing_else_in_the_package_derives_a_key() -> None:
    """One mention of ``scrypt`` as a function, inside the gate."""

    package = Path(procworks.__file__).parent
    found = []
    for path in sorted(package.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in ast.walk(tree):
            if isinstance(function, ast.FunctionDef):
                found += [
                    (path.name, function.name)
                    for node in ast.walk(function)
                    if (isinstance(node, ast.Attribute) and node.attr in _DERIVING)
                    or (isinstance(node, ast.Name) and node.id in _DERIVING)
                ]
    assert found == [("auth_password.py", "_derive_key")]


_DERIVING = {"scrypt", "pbkdf2_hmac", "Scrypt", "PBKDF2HMAC"}


def test_an_unusable_hash_is_refused_as_before() -> None:
    """What the derivation refuses arrives at the caller, not in its thread."""

    salt, key = "00" * 16, "00" * 32
    for encoded in (
        f"scrypt$3$8$1${salt}${key}",  # no power of two
        f"scrypt${2**20}$8$1${salt}${key}",  # more memory than permitted
        f"scrypt$16384$8$1${salt}$",
        "scrypt$16384$8$1$zz$00",
        "md5$1$1$1$00$00",
        "",
    ):
        assert verify_password(OLD, encoded) is False
    assert verify_password("\ud800", hash_password(OLD)) is False


@pytest.mark.skipif(not hasattr(os, "fork"), reason="no fork on this system")
def test_a_forked_process_derives_with_threads_of_its_own() -> None:
    """A server that forks after its start: the threads stay in the parent."""

    code = (
        "import os, signal, time, warnings; warnings.simplefilter('ignore')\n"
        "from procworks import hash_password, verify_password\n"
        "encoded = hash_password('x' * 9)\n"
        "time.sleep(0.5)\n"  # its thread is idle now: the child would rely on it
        "child = os.fork()\n"
        "if not child:\n"
        "    signal.alarm(10)\n"  # never left behind when it hangs
        "    os._exit(0 if verify_password('x' * 9, encoded) else 3)\n"
        "print(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PYTHONPATH": str(Path(procworks.__file__).parents[1])},
    )
    assert done.stdout.strip() == "0", done.stderr


# --- waiting for a place ----------------------------------------------------------


@pytest.mark.parametrize("login", ["erika", "gibt-es-nicht"], ids=["known", "unknown"])
def test_further_logins_wait_before_they_take_a_thread(
    backend: PasswordAuthBackend, monkeypatch: pytest.MonkeyPatch, login: str
) -> None:
    """More of them than worker threads -- whether the login exists or not --
    and everything else is answered meanwhile."""

    token = _token()
    looked_up: list[str] = []
    get_user = backend.store.get_user
    derivations = _Derivations(monkeypatch)

    async def run() -> None:
        threads = int(anyio.to_thread.current_default_thread_limiter().total_tokens)
        first = await _all_places_taken(derivations)
        monkeypatch.setattr(
            backend.store, "get_user", lambda one: (looked_up.append(one), get_user(one))[1]
        )
        waiting = [_login(login, OLD) for _ in range(threads + 10)]
        tasks = [asyncio.create_task(request.run()) for request in waiting]
        await _until(lambda: api_module._password_checks.waiting == len(waiting), "all wait")

        saved = await asyncio.wait_for(_post("/schemas", {"name": "Daneben"}, token).run(), 10)
        assert saved.status == 201
        assert login not in looked_up  # nobody waiting has looked its name up
        assert derivations.started == KEY_DERIVATIONS_AT_ONCE

        # The throttle locks a name after six wrong ones; that is not the point here.
        monkeypatch.setattr(api_module._login_throttle, "failure", lambda *_: None)
        derivations.go_on.set()
        await asyncio.gather(*first, *tasks)
        assert {r.status for r in waiting} == {200 if login == "erika" else 401}

    _play(derivations, run())
    assert derivations.peak == KEY_DERIVATIONS_AT_ONCE


def test_everybody_who_logs_in_at_the_same_moment_gets_in(
    backend: PasswordAuthBackend,
) -> None:
    async def run() -> None:
        answers = await asyncio.gather(*(_login().run() for _ in range(50)))
        assert [answer.status for answer in answers] == [200] * 50

    _run(run())


@pytest.mark.parametrize("kind", ["login", "change", "create", "reset", "reset-by-name"])
def test_whoever_waits_too_long_is_refused_as_busy(
    backend: PasswordAuthBackend, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Every endpoint that checks or sets a password; nothing was done."""

    token = _token()
    own = _token("erika")
    before = {user.login: user for user in backend.store.list_users()}
    request = {
        "login": lambda: _login(),
        "change": lambda: _change(own),
        "create": lambda: _post("/users", {"login": "neu", "roles": ["operator"]}, token),
        "reset": lambda: _Request("/users/erika/reset-password", b"", token=token),
        "reset-by-name": lambda: _post("/users/reset-password", {"login": "erika"}, token),
    }[kind]
    derivations = _Derivations(monkeypatch)
    monkeypatch.setattr(api_module, "PASSWORD_WAIT_SECONDS", 0.05)

    async def run() -> None:
        first = await _all_places_taken(derivations)
        for _ in range(8):  # more often than failed attempts are free
            _assert_busy(await request().run())
        assert derivations.started == KEY_DERIVATIONS_AT_ONCE
        derivations.go_on.set()
        await asyncio.gather(*first)

    _play(derivations, run())
    assert {user.login: user for user in backend.store.list_users()} == before
    assert api_module._login_throttle._strikes == {}
    assert api_module._password_change_throttle._strikes == {}
    # No attempt is used up: the same request succeeds now.
    assert client.post("/auth/login", json={"login": "erika", "password": OLD}).status_code == 200


def test_whoever_hangs_up_leaves_the_queue(
    backend: PasswordAuthBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    derivations = _Derivations(monkeypatch)

    async def run() -> None:
        first = await _all_places_taken(derivations)
        gone = [_login() for _ in range(3)]
        tasks = [asyncio.create_task(request.run()) for request in gone]
        await _until(lambda: api_module._password_checks.waiting == 3, "three wait")
        for request in gone:
            request.hangs_up.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 20)
        assert api_module._password_checks.waiting == 0
        derivations.go_on.set()
        await asyncio.gather(*first)

    _play(derivations, run())
    assert derivations.started == KEY_DERIVATIONS_AT_ONCE


def test_the_refusals_that_need_no_check_do_not_wait(
    backend: PasswordAuthBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a session or the role, with a locked dialog, or a second click."""

    own, locked = _token("erika"), _token("erika")
    for _ in range(6):
        answer = client.post(
            "/auth/change-password",
            json={"current_password": "falsch", "new_password": NEW},
            headers={"Authorization": f"Bearer {locked}"},
        )
        assert answer.status_code == 401
    derivations = _Derivations(monkeypatch)

    async def run() -> None:
        first = await _all_places_taken(derivations)
        for request, status, code in (
            (_change("falsch"), 401, None),
            (_post("/users", {"login": "neu", "roles": ["admin"]}, own), 403, None),
            (_Request("/users/chef/reset-password", b"", token=own), 403, None),
            (_change(locked), 429, "AUTH.change-throttled"),
        ):
            answer = await asyncio.wait_for(request.run(), 10)
            assert answer.status == status
            if code:
                assert answer.detail["code"] == code
        assert api_module._password_checks.waiting == 0

        waits = asyncio.create_task(_change(own).run())
        await _until(lambda: api_module._password_checks.waiting == 1, "the change waits")
        second = await asyncio.wait_for(_change(own).run(), 10)
        assert (second.status, second.detail["code"]) == (429, "AUTH.change-in-progress")
        derivations.go_on.set()
        assert (await waits).status == 204
        await asyncio.gather(*first)

    _play(derivations, run())


def test_without_password_logins_nobody_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        api_module, "_auth_backend", TokenAuthBackend({"t": {"subject": "t", "roles": ["admin"]}})
    )

    async def run() -> None:
        async with api_module._password_checks.place(KEY_DERIVATIONS_AT_ONCE):
            answer = await asyncio.wait_for(_login().run(), 10)
            assert answer.status == 404

    _run(run())


# --- the place is given back --------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "broken", "status"),
    [
        ({"login": "erika", "password": OLD}, None, 200),
        ({"login": "erika", "password": "falsch"}, None, 401),
        ({"login": "erika", "password": "x" * 1025}, None, 422),
        ({"login": "erika"}, None, 422),
        ({"login": "erika", "password": OLD}, "verify_login", 500),
        ({"login": "erika", "password": OLD}, "open_session", 500),
    ],
    ids=["right", "wrong", "too-long", "incomplete", "check-breaks", "session-breaks"],
)
def test_the_place_is_given_back_however_the_login_ends(
    backend: PasswordAuthBackend,
    monkeypatch: pytest.MonkeyPatch,
    body: dict[str, str],
    broken: str | None,
    status: int,
) -> None:
    def breaks(*_args: object) -> Any:
        raise RuntimeError("no memory left")

    if broken:
        monkeypatch.setattr(backend, broken, breaks)
    quiet = TestClient(api_module.app, raise_server_exceptions=False)
    for _ in range(KEY_DERIVATIONS_AT_ONCE + 1):
        assert quiet.post("/auth/login", json=body).status_code == status
        assert api_module._password_checks.used == 0


@pytest.mark.parametrize("while_waiting", [True, False], ids=["waiting", "checking"])
def test_a_login_that_is_cancelled_gives_its_place_back(
    backend: PasswordAuthBackend, monkeypatch: pytest.MonkeyPatch, while_waiting: bool
) -> None:
    derivations = _Derivations(monkeypatch)

    async def run() -> None:
        first = await _all_places_taken(derivations)
        last = asyncio.create_task(_login().run())
        await _until(lambda: api_module._password_checks.waiting == 1, "one waits")
        (last if while_waiting else first[0]).cancel()
        await _until(lambda: api_module._password_checks.waiting == 0, "nobody waits any more")
        derivations.go_on.set()
        ended = await asyncio.gather(*first, last, return_exceptions=True)
        assert sum(isinstance(one, asyncio.CancelledError) for one in ended) == 1

    _play(derivations, run())
    assert client.post("/auth/login", json={"login": "erika", "password": OLD}).status_code == 200


# --- who does not wait at all ---------------------------------------------------------

_TOO_LONG = "x" * (auth_password.MAX_PASSWORD_LENGTH + 1)


def _lock(login: str, address: str) -> None:
    """Lock a login name and an address by failed attempts of both."""

    for _ in range(25):
        api_module._login_throttle.failure(login, address)


def _locked_detail(request: _Request) -> str:
    """The text of the 429 with its seconds blanked, checked against the header."""

    assert request.status == 429
    seconds = dict(request.sent[0]["headers"])[b"retry-after"].decode()
    assert int(seconds) > 0
    detail = str(request.detail)
    assert f" {seconds} Sekunden" in detail
    return detail.replace(seconds, "N")


@pytest.mark.parametrize("login", ["chef", "gibt-es-nicht"], ids=["known", "unknown"])
@pytest.mark.parametrize("locked", ["login", "address"])
def test_a_locked_login_is_refused_without_waiting(
    backend: PasswordAuthBackend,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    login: str,
    locked: str,
) -> None:
    """The same answer as with a free place, at once, and nothing is left behind."""

    derivations = _Derivations(monkeypatch)

    async def run() -> None:
        first = await _all_places_taken(derivations)
        if locked == "login":
            _lock(login, "10.9.9.9")
        else:
            _lock("jemand-anderes", "127.0.0.1")
        strikes = api_module._login_throttle._strikes
        before = {key: one.model_copy() for key, one in strikes.items()}
        caplog.clear()
        refused = await asyncio.wait_for(_login(login, "falsch").run(), 5)
        while_taken = _locked_detail(refused)
        assert api_module._password_checks.waiting == 0
        assert derivations.started == KEY_DERIVATIONS_AT_ONCE
        assert [one for one in caplog.records if one.name.startswith("procworks")] == []
        assert strikes == before
        derivations.go_on.set()
        await asyncio.gather(*first)
        assert _locked_detail(await _login(login, OLD).run()) == while_taken

    _play(derivations, run())
    assert derivations.started == KEY_DERIVATIONS_AT_ONCE


@pytest.mark.parametrize("login", ["chef", "gibt-es-nicht"], ids=["known", "unknown"])
def test_a_lock_that_begins_while_a_login_waits_counts(
    backend: PasswordAuthBackend, monkeypatch: pytest.MonkeyPatch, login: str
) -> None:
    derivations = _Derivations(monkeypatch)

    async def run() -> None:
        first = await _all_places_taken(derivations)
        later = _login(login)
        waits = asyncio.create_task(later.run())
        await _until(lambda: api_module._password_checks.waiting == 1, "it waits")
        _lock(login, "10.9.9.9")
        derivations.go_on.set()
        await asyncio.gather(*first, waits)
        _locked_detail(later)

    _play(derivations, run())
    assert derivations.started == KEY_DERIVATIONS_AT_ONCE


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ({"login": "chef"}, ("missing", ["body", "password"])),
        ({"login": 7, "password": OLD}, ("string_type", ["body", "login"])),
        ({"login": "chef", "password": _TOO_LONG}, "AUTH.password-too-long"),
        ({"login": _TOO_LONG, "password": _TOO_LONG}, "AUTH.login-too-long"),
    ],
    ids=["no-password", "no-text", "long-password", "long-login"],
)
@pytest.mark.parametrize("locked", [False, True], ids=["free", "locked"])
def test_what_can_never_log_in_does_not_wait(
    backend: PasswordAuthBackend,
    monkeypatch: pytest.MonkeyPatch,
    body: dict[str, Any],
    reason: object,
    locked: bool,
) -> None:
    """The reason is the same with a free place, and it goes before a lock."""

    derivations = _Derivations(monkeypatch)

    async def run() -> None:
        first = await _all_places_taken(derivations)
        if locked:
            _lock("chef", "127.0.0.1")
        refused = await asyncio.wait_for(_post("/auth/login", body).run(), 5)
        assert refused.status == 422
        if isinstance(reason, str):
            assert refused.detail["code"] == reason
        else:
            assert [(one["type"], one["loc"]) for one in refused.detail] == [reason]
        assert api_module._password_checks.waiting == 0
        derivations.go_on.set()
        await asyncio.gather(*first)
        again = await _post("/auth/login", body).run()
        assert (again.status, again.detail) == (422, refused.detail)

    _play(derivations, run())
    assert derivations.started == KEY_DERIVATIONS_AT_ONCE


def test_outside_the_password_mode_there_is_no_login_whatever_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """404 before the lengths and the throttle are asked, as ever."""

    monkeypatch.setattr(api_module, "_auth_backend", TokenAuthBackend({}))
    _lock("erika", "testclient")
    for password in (OLD, _TOO_LONG):
        answer = client.post("/auth/login", json={"login": "erika", "password": password})
        assert answer.status_code == 404
    assert client.post("/auth/login", json={"login": "erika"}).status_code == 422


def test_the_description_of_the_login_names_its_body_directly() -> None:
    """Login name and password stand in the body itself, not in a field of it."""

    login = api_module.app.openapi()["paths"]["/auth/login"]["post"]
    assert login["requestBody"] == {
        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/LoginRequest"}}},
        "required": True,
    }
    assert "parameters" not in login


# --- how many may wait ----------------------------------------------------------------


def _padded(size: int) -> _Request:
    """A right login of exactly ``size`` bytes (the padding is ignored)."""

    frame = json.dumps({"login": "erika", "password": OLD, "pad": ""}).encode()
    return _Request("/auth/login", frame[:-2] + b"a" * (size - len(frame)) + frame[-2:])


@pytest.mark.parametrize(
    ("size", "fitting"),
    [
        (100, WAITING_PASSWORD_CHECKS),
        (ORDINARY_PASSWORD_BODY, WAITING_PASSWORD_CHECKS),
        (ORDINARY_PASSWORD_BODY + 1, LARGE_WAITING_PASSWORD_BYTES // (ORDINARY_PASSWORD_BODY + 1)),
        # As many as the bytes of the larger ones allow: unpacked, a dense body
        # takes up to fifty times its size.
        (LARGEST_WAITING_PASSWORD_BODY, 64),
        (LARGEST_WAITING_PASSWORD_BODY + 1, 0),
        (SMALL_BODY_BYTES + 1, 0),
    ],
    ids=["short", "ordinary", "beyond", "largest", "too-large", "large"],
)
def test_only_as_many_wait_as_there_is_room_for(
    backend: PasswordAuthBackend, monkeypatch: pytest.MonkeyPatch, size: int, fitting: int
) -> None:
    derivations = _Derivations(monkeypatch)

    async def run() -> None:
        first = await _all_places_taken(derivations)
        requests = [_padded(size) for _ in range(fitting + 3)]
        tasks = [asyncio.create_task(request.run()) for request in requests]
        await _until(
            lambda: sum(task.done() for task in tasks) == 3
            and api_module._password_checks.waiting == fitting,
            "those that fit wait and the others are refused",
        )
        for request, task in zip(requests, tasks, strict=True):
            if task.done():
                _assert_busy(request)
        for request in requests:
            request.hangs_up.set()
        await asyncio.gather(*tasks)
        derivations.go_on.set()
        await asyncio.gather(*first)
        # With a free place the size does not matter.
        assert (await _padded(size).run()).status == 200

    _play(derivations, run())


def test_padded_logins_never_take_the_room_of_the_ordinary_ones(
    backend: PasswordAuthBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As many padded ones as may wait, and every other place is still there.

    One of them that hangs up makes room for one more, and every one that waits
    counts the same: together they are never more than the places.
    """

    derivations = _Derivations(monkeypatch)
    padded_ones = LARGE_WAITING_PASSWORD_BYTES // LARGEST_WAITING_PASSWORD_BODY

    async def run() -> None:
        def waiting(number: int) -> Callable[[], bool]:
            return lambda: api_module._password_checks.waiting == number

        first = await _all_places_taken(derivations)
        requests = [_padded(LARGEST_WAITING_PASSWORD_BODY) for _ in range(padded_ones)]
        tasks = [asyncio.create_task(one.run()) for one in requests]
        await _until(waiting(padded_ones), "the padded ones wait")
        _assert_busy(await _padded(LARGEST_WAITING_PASSWORD_BODY).run())

        ordinary = [_login() for _ in range(WAITING_PASSWORD_CHECKS - padded_ones)]
        tasks += [asyncio.create_task(one.run()) for one in ordinary]
        await _until(waiting(WAITING_PASSWORD_CHECKS), "the ordinary ones wait beside them")
        _assert_busy(await _login().run())

        requests[0].hangs_up.set()
        await tasks[0]
        next_one = _padded(LARGEST_WAITING_PASSWORD_BODY)
        tasks.append(asyncio.create_task(next_one.run()))
        await _until(waiting(WAITING_PASSWORD_CHECKS), "the next padded one waits in its stead")

        for one in [*requests, *ordinary, next_one]:
            one.hangs_up.set()
        await asyncio.gather(*tasks)
        derivations.go_on.set()
        await asyncio.gather(*first)

    _play(derivations, run())


def test_who_waits_leaves_half_of_the_connections_to_the_others() -> None:
    """A waiting login holds an open connection, and a process has 1024 files.

    That is the usual limit of a container; the database, the log and everybody
    who is logged in need theirs as well.
    """

    usual_file_limit = 1024
    assert usual_file_limit // 2 >= WAITING_PASSWORD_CHECKS


def test_the_small_lane_has_room_for_every_thread_beside_all_who_wait() -> None:
    async def threads() -> float:
        return anyio.to_thread.current_default_thread_limiter().total_tokens

    # All who wait, whatever they send: each an ordinary body, and the larger
    # ones what they have beyond that.
    everybody = WAITING_PASSWORD_CHECKS * ORDINARY_PASSWORD_BODY + LARGE_WAITING_PASSWORD_BYTES
    assert everybody <= WAITING_PASSWORD_BYTES
    # What waits for a password check takes nothing from the simulations.
    assert WAITING_SIMULATION_BYTES == 384 * 1024
    # The lane is open to every small body, and a dense one takes up to fifty
    # times its size unpacked: each MiB here costs about 50 MiB of memory.
    assert SMALL_LANE_BYTES == 1536 * 1024
    waiting = WAITING_SIMULATION_BYTES + WAITING_PASSWORD_BYTES
    assert anyio.run(threads) * SMALL_BODY_BYTES + waiting <= SMALL_LANE_BYTES
    # The longest login and password in plain characters may wait as well.
    longest = {
        "current_password": "x" * auth_password.MAX_PASSWORD_LENGTH,
        "new_password": "x" * auth_password.MAX_PASSWORD_LENGTH,
    }
    assert len(json.dumps(longest)) <= LARGEST_WAITING_PASSWORD_BODY
    # Long names and passphrases are still ordinary.
    usual = {"current_password": "x" * 128, "new_password": "x" * 128, "login": "x" * 64}
    assert len(json.dumps(usual)) <= ORDINARY_PASSWORD_BODY
