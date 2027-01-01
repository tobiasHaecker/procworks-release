# SPDX-License-Identifier: BUSL-1.1
"""Password-based auth backend: self-contained login for standalone deployments.

This is the second concrete :class:`procworks.auth.AuthBackend`. It exists so a
deployment can offer a real login screen (username + password, self-service
password change) without an external identity provider.

Design decisions:

* **Credentials are not part of the org model.** An :class:`procworks.model.Agent`
  is a *modelling* artefact (CbC-validated, persisted, shareable across models);
  a :class:`User` is *operational security state*. They are linked only by
  ``agent_id``. Users live in a dedicated :class:`CredentialStore` (in-memory or
  SQLAlchemy), never inside a schema.
* **Passwords are hashed with the standard library** (:func:`hashlib.scrypt`),
  so no extra runtime dependency is pulled in. Each user gets a random salt;
  verification is constant-time.
* **Sessions are opaque bearer tokens** issued on login and kept *in memory*
  (only their SHA-256 digest). Losing them on restart simply forces a re-login;
  the durable part (the users) lives in the credential store.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import math
import os
import re
import secrets
import threading
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import NamedTuple, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from procworks.auth import (
    ALL_ROLES,
    INTEGRATION,
    AuthError,
    Principal,
    bearer_token,
    log_safe,
)
from procworks.auth_token import TokenAuthBackend, _digest, _token_setting
from procworks.config_text import whole_number

#: Login used for the auto-provisioned initial admin when none is configured.
DEFAULT_ADMIN_LOGIN = "admin"

_logger = logging.getLogger("procworks.auth")

#: Minimum length enforced for a self-chosen password.
MIN_PASSWORD_LENGTH = 8

#: Upper length of a login name, in characters: the longest e-mail address
#: (254), the longest name anybody legitimately types. The API refuses a
#: longer one before it is looked up, hashed against or remembered by the
#: throttle, and no longer login can be created -- it could never log in.
MAX_LOGIN_LENGTH = 254

#: Upper length of a password, in characters. Generous on purpose, so every
#: passphrase fits. The API checks it before any key derivation.
MAX_PASSWORD_LENGTH = 1024

#: How many keys (login names and client addresses) :class:`LoginThrottle`
#: remembers at most -- its table has a fixed upper size. Far above what an
#: installation needs: the number of names and addresses that failed within
#: the last 15 minutes.
MAX_THROTTLE_ENTRIES = 10_000

# scrypt cost parameters (interactive login defaults). 128*N*r*p bytes of memory
# => ~16 MiB here, comfortably under scrypt's default 32 MiB ceiling.
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_DKLEN = 32
_SALT_BYTES = 16

#: How many keys one process derives at the same time (:func:`_derive_key`).
#: A derivation is pure calculation: more of them than processors finish
#: nothing earlier, they only take memory. Two let an ordinary login pass
#: beside another one, take 32 MiB together, and are more than the share of
#: a processor the delivered Kubernetes deployment gives the server.
KEY_DERIVATIONS_AT_ONCE = 2


def _new_key_threads() -> ThreadPoolExecutor:
    """The threads keys are derived on; none is started before the first key."""

    return ThreadPoolExecutor(KEY_DERIVATIONS_AT_ONCE, thread_name_prefix="key-derivation")


_key_threads = _new_key_threads()


def _renew_key_threads() -> None:
    """Give a forked process threads of its own: those of its parent do not
    exist in it, and a derivation handed to them would never end."""

    global _key_threads
    _key_threads = _new_key_threads()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_renew_key_threads)


def _derive_key(password: str, salt: bytes, n: int, r: int, p: int, length: int) -> bytes:
    """Derive one key -- **the only place that does**, for checking and setting.

    So :data:`KEY_DERIVATIONS_AT_ONCE` holds for every caller: whoever comes
    in addition waits here for its turn. That wait keeps the thread of the
    caller; the API therefore lets a request take a thread only once it has a
    place (:func:`procworks.api._password_place`), and only callers without one
    (the example logins of a data set) can meet somebody here at all.

    The derivations run on **threads of their own**, always the same few, and
    not merely one after the other on the threads of the callers. The memory
    allocator keeps the block a thread has just used for the next use *in that
    thread*: with every worker thread of the server deriving in turn, each
    would end up holding 16 MiB although only two derive at any moment.

    :param password: the clear-text password.
    :param salt: the salt.
    :param n: scrypt cost parameter N (a power of two).
    :param r: scrypt block size.
    :param p: scrypt parallelism.
    :param length: length of the key in bytes.
    :returns: the derived key.
    :raises ValueError: unusable parameters, more than 32 MiB of memory, or a
        password that cannot be encoded -- raised to the caller.
    """

    return _key_threads.submit(
        hashlib.scrypt, password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=length
    ).result()


class PasswordPolicyError(ValueError):
    """Raised when a chosen password or login violates the policy (400).

    ``code``/``params`` name the concrete reason for clients (the web client
    words it in its message catalogue); the English message stays the
    technical base for logs and API users. Without them a client could only
    guess -- "too short or identical to the old one" -- which of two
    different rules had refused the password.

    :param message: technical English description
    :param code: stable reason code, e.g. ``PW.too-short``
    :param params: values the reason refers to (strings)
    """

    def __init__(
        self, message: str, *, code: str, params: dict[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.params: dict[str, str] = dict(params or {})


def hash_password(password: str) -> str:
    """Hash a clear-text password with a random salt (stdlib scrypt)."""

    salt = secrets.token_bytes(_SALT_BYTES)
    derived = _derive_key(password, salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P, _DKLEN)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${derived.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    """Constant-time check of a clear-text password against a stored hash."""

    try:
        scheme, n_s, r_s, p_s, salt_hex, hash_hex = encoded.split("$")
        if scheme != "scrypt":
            return False
        expected = bytes.fromhex(hash_hex)
        derived = _derive_key(
            password, bytes.fromhex(salt_hex), int(n_s), int(r_s), int(p_s), len(expected)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(derived, expected)


@cache
def _reference_hash() -> str:
    """A throw-away hash to verify against when the login is unknown.

    ``login`` must cost the same whether the login exists or not, otherwise
    the answer time tells which logins exist. Hashing a fresh random password
    per unknown login (as before) cost a second key derivation on top of the
    verification -- unknown logins answered measurably slower. This value is
    computed once per process (lazily, so importing the module stays cheap)
    and with the same parameters as every new hash, so verifying against it
    costs exactly what verifying a real user's hash costs.

    :returns: an encoded scrypt hash of a random secret nobody knows; a
        verification against it never succeeds in practice, and ``login``
        refuses an unknown user regardless of the result.
    """

    return hash_password(secrets.token_hex(16))


def generate_initial_password() -> str:
    """A high-entropy initial password shown once to the admin on provisioning."""

    return secrets.token_urlsafe(9)


class InitialPassword(NamedTuple):
    """A one-off initial password together with its stored hash.

    Made by :func:`new_initial_password` *before* the store is touched: the key
    derivation is the slow part of creating or resetting a login, and the API
    runs it outside its unit of work, so it never holds up the other writers
    of the process (in memory their units run one after another).

    :ivar clear: the password shown once to the admin.
    :ivar hashed: its encoded scrypt hash, as :func:`hash_password` makes it.
    """

    clear: str
    hashed: str


def new_initial_password() -> InitialPassword:
    """Draw an initial password and derive its hash (no store access).

    :returns: the clear password and its hash; pass it to
        :meth:`PasswordAuthBackend.create_user` or
        :meth:`PasswordAuthBackend.reset_password` (``initial=``).
    """

    clear = generate_initial_password()
    return InitialPassword(clear=clear, hashed=hash_password(clear))


class PasswordChange(NamedTuple):
    """A checked self-service password change, ready to be stored.

    Made by :meth:`PasswordAuthBackend.prepare_password_change` (both key
    derivations: checking the current password, hashing the new one) and
    stored by :meth:`PasswordAuthBackend.apply_password_change`, which accepts
    it only while the login still carries the hash that was checked.

    :ivar login: the login whose password changes.
    :ivar verified_hash: the stored hash the current password matched.
    :ivar new_hash: the hash of the new password.
    """

    login: str
    verified_hash: str
    new_hash: str


#: Unicode categories no login name contains: control and format characters,
#: lone surrogates, line and paragraph separators.
_UNPRINTABLE = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})

_UMLAUTS = str.maketrans(
    {
        "ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss",
        "Ä": "ae", "Ö": "oe", "Ü": "ue",
    }
)


def login_name_problem(login: str) -> str | None:
    """Why ``login`` cannot be the name of a **new** login, or ``None`` if it can.

    A login name is typed by a person, written into log lines and protocols,
    and named in the address of the endpoints that manage it
    (``/users/<login>/...``). So it consists of characters that mean the same
    in all of these places and stay one step of an address, however a browser
    or a proxy on the way encodes it. E-mail addresses, dots, hyphens,
    umlauts, letters of any script and a space between two words all fit.

    Asked only where a login is created
    (:meth:`PasswordAuthBackend.check_new_user`). A stored login keeps its
    name: its owner logs in as before, and an administrator resets or removes
    it (the endpoints that take the name in the body).

    :param login: the name as given, unchanged (nothing is trimmed).
    :returns: the first problem, or ``None``:

        * ``"space"`` -- white space at the beginning or the end (nobody sees
          it, and the login form would drop it); also a name of nothing else;
        * ``"control"`` -- a control, format or line-break character, or a
          lone surrogate (not text at all);
        * ``"slash"`` -- a slash or a backslash;
        * ``"percent"`` -- ``%`` followed by two hex digits, which a server
          on the way may take for an encoded character;
        * ``"dots"`` -- only dots (``.`` and ``..`` are steps in an address).
    """

    if login != login.strip():
        return "space"
    if any(unicodedata.category(c) in _UNPRINTABLE for c in login):
        return "control"
    if "/" in login or "\\" in login:
        return "slash"
    if re.search(r"%[0-9A-Fa-f]{2}", login):
        return "percent"
    if not login.strip("."):
        return "dots"
    return None


def suggest_login(name: str, existing: Iterable[str] = ()) -> str:
    """Derive a stable login like ``erika.musterfrau`` from a display name.

    Umlauts/diacritics are transliterated, the result is lowercased and joined
    with dots. Collisions get a numeric suffix (``...2``, ``...3``). The returned
    login is only a *suggestion*; once stored it is independent of the name.
    """

    transliterated = name.translate(_UMLAUTS)
    ascii_only = (
        unicodedata.normalize("NFKD", transliterated)
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    parts = [p for p in re.split(r"[^a-zA-Z0-9]+", ascii_only.lower()) if p]
    base = ".".join(parts) or "user"
    taken = {e.lower() for e in existing}
    if base not in taken:
        return base
    suffix = 2
    while f"{base}{suffix}" in taken:
        suffix += 1
    return f"{base}{suffix}"


class User(BaseModel):
    """A login identity with a hashed password, linked to an agent.

    ``password_hash`` never leaves the server; use :class:`UserView` for any
    client-facing response.
    """

    login: str
    password_hash: str
    subject: str
    agent_id: str | None = None
    roles: frozenset[str] = Field(default_factory=frozenset)
    display_name: str | None = None
    must_change: bool = True


class UserView(BaseModel):
    """Client-safe projection of a :class:`User` (no password hash)."""

    login: str
    subject: str
    agent_id: str | None = None
    roles: frozenset[str] = Field(default_factory=frozenset)
    display_name: str | None = None
    must_change: bool = True


def user_view(user: User) -> UserView:
    return UserView(
        login=user.login,
        subject=user.subject,
        agent_id=user.agent_id,
        roles=user.roles,
        display_name=user.display_name,
        must_change=user.must_change,
    )


def _principal_of(user: User) -> Principal:
    # ``subject`` is the stable login, so /auth/change-password can find the user.
    return Principal(
        subject=user.login,
        agent_id=user.agent_id,
        roles=user.roles,
        display_name=user.display_name or user.login,
        must_change=user.must_change,
    )


class LoginConflict(Exception):
    """A new login names a login name or a person that is already taken.

    Raised by :meth:`CredentialStore.add_user` -- the store holds the rule
    itself, so two creations at the same moment (two requests, two API
    processes) cannot both pass a check that read "free" and then both store.
    :meth:`PasswordAuthBackend.create_user` turns it into the usual
    ``USERS.agent-taken`` / ``USERS.login-taken``.

    :param login: the login that was to be added.
    """

    def __init__(self, login: str) -> None:
        super().__init__(f"login '{login}' or its person is already taken")
        self.login = login


@runtime_checkable
class CredentialStore(Protocol):
    """Persistence interface for login users (durable part of the backend).

    ``add_user`` creates, ``put_user`` updates (or seeds without checks);
    ``duplicate_bindings`` reports persons that more than one login names
    (left over from versions before the rule was held by the store).
    """

    def get_user(self, login: str) -> User | None: ...

    def lock_user(self, login: str) -> User | None:
        """Read ``login`` and hold it against other changes until the transaction ends.

        For every store part that decides on a login's password: opening a
        session, storing a password change, a reset, a deletion. Their slow
        part (the key derivation) ran before, outside the unit of work, and
        what it verified may have changed since. A plain read cannot tell: on
        a database it does not see a reset that has stored its new password
        but not committed yet -- the login would then open its session after
        the reset ended the sessions it could see, and a change would store
        only the columns that differ from its stale read (losing the reset's
        forced-change flag, or the reset altogether). Under this lock the
        second of two such units waits until the first one commits and then
        reads its result.

        :param login: the login name.
        :returns: the login as currently stored, or ``None`` when unknown.

        An **unknown** login holds nothing on PostgreSQL (a row lock needs a
        row; SQLite takes its database write lock either way): a creation
        under that name does not wait. None is needed -- every caller ends
        without writing an unknown login (no session, 404 for a reset, a
        no-op deletion, a refused password change), so a creation at the
        same moment simply counts as later; and two creations of the same
        name are kept apart by the unique login index (:meth:`add_user`).
        """
        ...

    def add_user(self, user: User) -> User: ...

    def put_user(self, user: User) -> User: ...

    def duplicate_bindings(self) -> dict[str, list[str]]: ...

    def list_users(self) -> list[User]: ...

    def delete_user(self, login: str) -> None: ...

    def lock_admin_changes(self) -> None:
        """Serialise changes to the set of admins until the transaction ends.

        Taken before "is this the last admin?" is checked and the login
        deleted (``DELETE /users``, the wipe of a reset): a second caller
        waits until the first one's change is committed, then checks against
        it. Without it, two admins deleting each other at the same moment both
        saw the other one still present and both succeeded -- leaving no admin
        and nobody able to repair it through the application. The check and
        the deletion are committed together with the request, so the lock has
        to last until that commit, not just until the deletion.

        :returns: nothing; on a database the lock is released by the commit or
            rollback of the running unit of work.
        """
        ...


def _duplicates(users: Iterable[User]) -> dict[str, list[str]]:
    """Persons named by more than one login: ``{agent_id: sorted logins}``."""

    by_agent: dict[str, list[str]] = {}
    for user in users:
        if user.agent_id is not None:
            by_agent.setdefault(user.agent_id, []).append(user.login)
    return {agent: sorted(logins) for agent, logins in sorted(by_agent.items())
            if len(logins) > 1}


class InMemoryCredentialStore:
    """A trivial dict-backed user store (default without ``DATABASE_URL``)."""

    def __init__(self) -> None:
        self._users: dict[str, User] = {}
        self._lock = threading.Lock()

    def get_user(self, login: str) -> User | None:
        return self._users.get(login)

    def lock_user(self, login: str) -> User | None:
        """The login as stored (see :meth:`CredentialStore.lock_user`).

        A plain read: in memory there is one process, and the API runs its
        units of work one after another (its write lock), so no other unit
        can change the login between this read and the end of the unit.
        Called outside a unit (tests, seeds), nothing is held either way.
        """

        return self._users.get(login)

    def add_user(self, user: User) -> User:
        """Store a *new* login -- unless its name or its person is taken.

        Check and store happen under one lock, the in-memory counterpart of
        the unique index of the database store.

        :raises LoginConflict: the login name exists, or another login names
            the same person.
        """

        with self._lock:
            if user.login in self._users or (
                user.agent_id is not None
                and any(u.agent_id == user.agent_id for u in self._users.values())
            ):
                raise LoginConflict(user.login)
            self._users[user.login] = user
        return user

    def duplicate_bindings(self) -> dict[str, list[str]]:
        """Persons with more than one login (see :class:`CredentialStore`)."""

        return _duplicates(list(self._users.values()))

    def put_user(self, user: User) -> User:
        self._users[user.login] = user
        return user

    def list_users(self) -> list[User]:
        return list(self._users.values())

    def delete_user(self, login: str) -> None:
        self._users.pop(login, None)

    def lock_admin_changes(self) -> None:
        """No-op: in memory there is one process, and its units of work run
        one after another (the API's write lock), so the check and the
        deletion of one request are never interleaved with another's."""


def create_credential_store() -> CredentialStore:
    """Build the credential store from the environment (mirrors ``create_store``)."""

    url = os.environ.get("DATABASE_URL")
    if url:
        from procworks.db import SqlAlchemyCredentialStore

        return SqlAlchemyCredentialStore(url, create_tables=True)
    return InMemoryCredentialStore()


class _SessionInfo:
    __slots__ = ("login", "expires_at")

    def __init__(self, login: str, expires_at: datetime) -> None:
        self.login = login
        self.expires_at = expires_at


@runtime_checkable
class SessionStore(Protocol):
    """Where login sessions live.

    Keys are the SHA-256 **digests** of the bearer tokens -- the clear token is
    never stored, so a leaked table cannot be replayed. Sessions used to live
    only in the backend's memory: every ``docker compose restart api`` and
    every update logged everybody out. With ``DATABASE_URL`` they are now kept
    in the database (``auth_session``) and survive a restart.
    """

    def get(self, digest: str) -> _SessionInfo | None: ...

    def put(self, digest: str, info: _SessionInfo) -> None: ...

    def delete(self, digest: str) -> None: ...

    def delete_for_login(self, login: str, *, keep: str | None = None) -> None:
        """End the sessions of ``login``.

        :param login: the login whose sessions end.
        :param keep: the digest of one session to spare (the one a password
            change was made with), or ``None`` to end all of them (password
            reset, deletion). A digest that is no session of ``login`` spares
            nothing; sessions of other logins are never touched.
        """
        ...

    def purge_expired(self, now: datetime) -> None: ...


class InMemorySessionStore:
    """Sessions in process memory (default without ``DATABASE_URL``)."""

    def __init__(self) -> None:
        self._sessions: dict[str, _SessionInfo] = {}

    def get(self, digest: str) -> _SessionInfo | None:
        return self._sessions.get(digest)

    def put(self, digest: str, info: _SessionInfo) -> None:
        self._sessions[digest] = info

    def delete(self, digest: str) -> None:
        self._sessions.pop(digest, None)

    def delete_for_login(self, login: str, *, keep: str | None = None) -> None:
        """End the sessions of ``login``, all but ``keep`` (see ``SessionStore``).

        Works on a copy of the entries: a request outside any unit of work may
        drop an expired session at the same moment (``authenticate``).
        """

        for digest, info in list(self._sessions.items()):
            if info.login == login and digest != keep:
                self._sessions.pop(digest, None)

    def purge_expired(self, now: datetime) -> None:
        for digest in [d for d, i in self._sessions.items() if i.expires_at <= now]:
            del self._sessions[digest]


def create_session_store() -> SessionStore:
    """Build the session store from the environment (mirrors the credential store)."""

    url = os.environ.get("DATABASE_URL")
    if url:
        from procworks.db import SqlAlchemySessionStore

        return SqlAlchemySessionStore(url, create_tables=True)
    return InMemorySessionStore()


class LoginResult(BaseModel):
    """Outcome of a successful login (the SPA stores ``token`` as a bearer)."""

    token: str
    principal: Principal
    must_change: bool


class PasswordAuthBackend:
    """Authenticate via opaque session tokens issued by username+password login.

    The richer operations (``login``/``logout``/``change_password``) are called
    directly by the dedicated ``/auth/*`` endpoints; the generic
    :meth:`authenticate` only validates an existing session bearer token.
    """

    def __init__(
        self,
        store: CredentialStore,
        *,
        session_ttl: timedelta = timedelta(hours=12),
        sessions: SessionStore | None = None,
        machine_tokens: TokenAuthBackend | None = None,
    ) -> None:
        self._store = store
        self._ttl = session_ttl
        self._sessions: SessionStore = sessions or InMemorySessionStore()
        #: Static tokens of machine identities (role ``integration``), accepted
        #: next to the session tokens of people -- see :meth:`authenticate`.
        self._machine_tokens = machine_tokens

    @property
    def store(self) -> CredentialStore:
        return self._store

    @classmethod
    def from_env(cls) -> PasswordAuthBackend:
        ttl = timedelta(minutes=whole_number("PROCWORKS_SESSION_TTL_MINUTES", 12 * 60))
        backend = cls(
            create_credential_store(),
            session_ttl=ttl,
            sessions=create_session_store(),
            machine_tokens=machine_tokens_from_env(),
        )
        backend._bootstrap_admin()
        # Derive the reference hash at boot, not on the first unknown login:
        # otherwise that one attempt would still cost a second derivation.
        _reference_hash()
        return backend

    def _bootstrap_admin(self) -> None:
        """Seed an initial admin so password mode is usable on a fresh store.

        Without this, a brand-new credential store has no user and nobody could
        log in to create the first one. Two paths:

        * ``PROCWORKS_ADMIN_LOGIN`` / ``PROCWORKS_ADMIN_PASSWORD`` provision
          exactly one admin with a known password (idempotent across restarts).
        * Otherwise, when the store holds *no users at all*, a default admin
          (login ``admin``) is created with a freshly generated password that is
          written to the server log once -- the operator reads it from the log
          and must change it on first login.
        """

        login = os.environ.get("PROCWORKS_ADMIN_LOGIN")
        password = os.environ.get("PROCWORKS_ADMIN_PASSWORD")
        display_name = os.environ.get("PROCWORKS_ADMIN_NAME")

        if login and password:
            if self._store.get_user(login) is None:
                self._put_initial_admin(login, password, display_name)
            return

        # No explicit admin password configured: only seed when the store is
        # completely fresh, so we never resurrect a deleted admin or clobber an
        # existing deployment.
        if self._store.list_users():
            return
        login = login or DEFAULT_ADMIN_LOGIN
        password = generate_initial_password()
        self._put_initial_admin(login, password, display_name)
        _logger.warning(
            "Initial admin account created (login=%r, temporary password=%r). "
            "Log in and change this password immediately; it will not be shown "
            "again.",
            login,
            password,
        )

    def _put_initial_admin(
        self, login: str, password: str, display_name: str | None
    ) -> None:
        """Store the initial administrator of :meth:`_bootstrap_admin`.

        Both seeding paths create the same kind of account: subject equal to
        the login, only the role ``admin``, and ``must_change`` set so the
        password -- configured or generated -- is replaced on first login.

        :param login: login (and subject) of the new administrator.
        :param password: clear-text initial password; only its hash is stored.
        :param display_name: optional display name (``PROCWORKS_ADMIN_NAME``).
        """

        self._store.put_user(
            User(
                login=login,
                password_hash=hash_password(password),
                subject=login,
                roles=frozenset({"admin"}),
                display_name=display_name,
                must_change=True,
            )
        )

    # -- AuthBackend protocol ----------------------------------------------

    def authenticate(self, authorization: str | None) -> Principal:
        """Resolve a bearer token: a person's session, else a machine token.

        People log in with a password and get a session token. A worker or an
        ERP bridge cannot do that sensibly (sessions expire, a password is a
        person's secret) -- without machine tokens an integration in the
        delivered stack would need a personal operator account. When static machine tokens are
        configured (:func:`machine_tokens_from_env`), an unknown session token is tried against
        them; they carry only the ``integration`` role with its scopes.
        """

        token = bearer_token(authorization)
        if token is None:
            raise AuthError("missing session token")
        digest = _digest(token)
        session = self._sessions.get(digest)
        if session is None and self._machine_tokens is not None:
            return self._machine_tokens.authenticate(authorization)
        if session is None:
            raise AuthError("invalid session")
        if session.expires_at <= datetime.now(UTC):
            self._sessions.delete(digest)
            raise AuthError("session expired")
        user = self._store.get_user(session.login)
        if user is None:
            self._sessions.delete(digest)
            raise AuthError("unknown user")
        return _principal_of(user)

    # -- password operations -----------------------------------------------

    def login(self, login: str, password: str) -> LoginResult:
        """Check the password and open a session in one go.

        The same as :meth:`open_session` after :meth:`verify_login`; the API
        calls the two apart, so the key derivation runs outside its unit of
        work.

        :raises AuthError: ``invalid credentials`` (unknown login or wrong
            password, one uniform refusal).
        """

        return self.open_session(self.verify_login(login, password))

    def verify_login(self, login: str, password: str) -> User:
        """Check a login's password -- the slow part of a login; stores nothing.

        Verifies even when the login is unknown, against a precomputed hash:
        exactly one key derivation either way, so the answer time does not
        tell whether a login exists (same message, same status, same work).

        :param login: the login name.
        :param password: the clear-text password.
        :returns: the user as read for the check; hand it to
            :meth:`open_session`.
        :raises AuthError: ``invalid credentials``.
        """

        user = self._store.get_user(login)
        reference = user.password_hash if user else _reference_hash()
        ok = verify_password(password, reference)
        if user is None or not ok:
            raise AuthError("invalid credentials")
        return user

    def open_session(self, verified: User) -> LoginResult:
        """Issue a session for a user :meth:`verify_login` accepted.

        Fast (no key derivation) -- the store part of a login. It re-reads the
        login: between the check and this call the password may have been
        reset or changed, or the login deleted. A session opened with the old
        password then would outlive the reset that was meant to end every
        access, so it is refused like a wrong password.

        The re-read holds the login until the unit commits
        (:meth:`CredentialStore.lock_user`), and the session is stored in the
        same unit. So a reset or deletion running at the same moment is
        either committed before (this login is refused) or waits for this
        unit and then ends the session it opened -- never neither. Called
        outside a unit of work (tests, :meth:`login`), nothing is held.

        :param verified: the user returned by :meth:`verify_login`.
        :returns: the session token, the principal and the forced-change flag.
        :raises AuthError: ``invalid credentials`` -- the login is gone or its
            password hash is no longer the one that was checked.
        """

        user = self._store.lock_user(verified.login)
        if user is None or user.password_hash != verified.password_hash:
            raise AuthError("invalid credentials")
        token = secrets.token_urlsafe(32)
        now = datetime.now(UTC)
        # Expired sessions are cleaned up on each login -- no scheduler needed.
        self._sessions.purge_expired(now)
        self._sessions.put(
            _digest(token), _SessionInfo(login=user.login, expires_at=now + self._ttl)
        )
        return LoginResult(
            token=token, principal=_principal_of(user), must_change=user.must_change
        )

    def logout(self, authorization: str | None) -> None:
        token = bearer_token(authorization)
        if token is not None:
            self._sessions.delete(_digest(token))

    @staticmethod
    def session_key(authorization: str | None) -> str | None:
        """What the password dialog counts the attempts of a session under.

        The digest under which the session is stored as well: fixed size, and
        the token cannot be derived from it.

        :param authorization: the ``Authorization`` header of the caller.
        :returns: the digest of its token; ``None`` without a bearer token
            (no authenticated request of the password mode).
        """

        token = bearer_token(authorization)
        return None if token is None else _digest(token)

    def change_password(self, login: str, current: str, new: str) -> None:
        """Self-service change in one go: :meth:`prepare_password_change`, then
        :meth:`apply_password_change` (the API calls them apart).

        Names no session to keep, so **every** session of the login ends with
        the change; the API passes the caller's session instead.

        :raises AuthError: wrong current password.
        :raises PasswordPolicyError: ``PW.too-short``, ``PW.unchanged``.
        """

        self.apply_password_change(self.prepare_password_change(login, current, new))

    def prepare_password_change(self, login: str, current: str, new: str) -> PasswordChange:
        """Check a self-service change and hash the new password; stores nothing.

        The slow part of a password change (two key derivations). Order of the
        checks as before: the current password first, then the policy.

        :param login: the caller's login.
        :param current: the current password, as typed.
        :param new: the new password.
        :returns: the change, for :meth:`apply_password_change`.
        :raises AuthError: ``invalid credentials`` -- unknown login or wrong
            current password.
        :raises PasswordPolicyError: ``PW.too-short`` (with ``params.min``) or
            ``PW.unchanged``.
        """

        user = self._store.get_user(login)
        if user is None or not verify_password(current, user.password_hash):
            raise AuthError("invalid credentials")
        if len(new) < MIN_PASSWORD_LENGTH:
            raise PasswordPolicyError(
                f"password must be at least {MIN_PASSWORD_LENGTH} characters",
                code="PW.too-short",
                params={"min": str(MIN_PASSWORD_LENGTH)},
            )
        if new == current:
            raise PasswordPolicyError(
                "new password must differ from the current one", code="PW.unchanged"
            )
        return PasswordChange(
            login=login, verified_hash=user.password_hash, new_hash=hash_password(new)
        )

    def apply_password_change(
        self, change: PasswordChange, authorization: str | None = None
    ) -> None:
        """Store a prepared change, clear the forced-change flag and end the
        other sessions of the login.

        Fast -- the store part. Re-reads the login: if its password was reset
        or changed since the check, the typed "current" password is no longer
        current, and if the login was deleted, storing would bring it back.
        Both are refused like a wrong current password.

        The re-read holds the login until the unit commits
        (:meth:`CredentialStore.lock_user`): a reset at the same moment either
        commits first (this change is refused and the reset stands) or waits
        and then overwrites this change completely -- new password *and*
        forced-change flag, never a mix of both.

        **Every other session of the login ends** with the change, in the
        same unit of work: a new password ends every access opened with the
        old one. Only the session named by ``authorization`` stays -- the one
        the change is made with, so the person works on without interruption.
        A login running at the same moment with the old password waits for
        the hold above and is then refused (:meth:`open_session`), or it
        committed before and its session ends here -- never neither. A
        refused change ends no session.

        :param change: from :meth:`prepare_password_change`.
        :param authorization: the ``Authorization`` header of the caller, or
            ``None``. Its session is spared when it is a session of
            ``change.login``; ``None``, a session of another login or
            anything else spares nothing (all sessions of the login end).
        :raises AuthError: ``invalid credentials`` -- the login is gone or no
            longer carries ``change.verified_hash``.
        """

        user = self._store.lock_user(change.login)
        if user is None or user.password_hash != change.verified_hash:
            raise AuthError("invalid credentials")
        self._store.put_user(
            user.model_copy(update={"password_hash": change.new_hash, "must_change": False})
        )
        self._sessions.delete_for_login(change.login, keep=self.session_key(authorization))

    # -- provisioning ------------------------------------------------------

    def create_user(
        self,
        *,
        subject: str,
        roles: Iterable[str],
        agent_id: str | None = None,
        login: str | None = None,
        display_name: str | None = None,
        initial: InitialPassword | None = None,
    ) -> tuple[User, str]:
        """Create a user and return it together with the one-off initial password.

        Rules (each a :class:`PasswordPolicyError` with its own code, nothing
        stored on refusal):

        * at least one role (``USERS.no-role``) -- a login without any role
          gets 403 everywhere and can never work;
        * only known roles (``USERS.unknown-role``);
        * **one login per person:** ``agent_id`` may not be bound to another
          login yet (``USERS.agent-taken``, ``params.login`` names it). Two
          logins for one person would split their history and their licence
          seat; a login *without* a person (administrator, modeller) is not
          limited;
        * the login name is at most :data:`MAX_LOGIN_LENGTH` characters long
          (``USERS.login-too-long``) -- a longer one could never log in;
        * the login name fits the profile of :func:`login_name_problem`
          (``USERS.login-characters``, ``params.reason``);
        * the login name is free (``USERS.login-taken``).

        Whether ``agent_id`` names an existing person is the caller's matter
        (the backend does not know the organisations; the API checks it).

        :param subject: the stable identity recorded in the audit.
        :param roles: the RBAC roles; must not be empty.
        :param agent_id: the person behind the login, or ``None``.
        :param login: the login name, or ``None`` to suggest one.
        :param display_name: the name shown in the client.
        :param initial: the initial password with its hash, derived
            beforehand (:func:`new_initial_password`, as the API does outside
            its unit of work); ``None`` draws and hashes one here, only once
            the rules passed (:meth:`check_new_user`). A refusal stores
            nothing either way.
        :returns: the stored user and the one-off initial password.
        :raises PasswordPolicyError: one of the codes above.
        """

        role_set = frozenset(str(r) for r in roles)
        chosen = self.check_new_user(
            subject=subject,
            roles=role_set,
            agent_id=agent_id,
            login=login,
            display_name=display_name,
        )
        if initial is None:
            initial = new_initial_password()
        user = User(
            login=chosen,
            password_hash=initial.hashed,
            subject=subject,
            agent_id=agent_id,
            roles=role_set,
            display_name=display_name,
            must_change=True,
        )
        try:
            self._store.add_user(user)
        except LoginConflict as exc:
            # Another creation stored between the checks above and this add
            # (a second request or API process): answer as if it had come first.
            raise self._taken(chosen, agent_id) from exc
        return user, initial.clear

    def check_new_user(
        self,
        *,
        subject: str,
        roles: Iterable[str],
        agent_id: str | None = None,
        login: str | None = None,
        display_name: str | None = None,
    ) -> str:
        """Check the rules of :meth:`create_user` without storing or hashing anything.

        The cheap part of a creation, in the same order and with the same
        codes as :meth:`create_user` (which calls it): roles, one login per
        person, a free login name. The API calls it once more *before* the
        key derivation of the initial password, so a request that is refused
        anyway costs no derivation. That early answer is only a forecast:
        another creation may take the name or the person before the store
        part runs -- :meth:`create_user` checks again (and the store's unique
        index has the last word).

        :param subject: the stable identity (used for a suggested login).
        :param roles: the RBAC roles; must not be empty.
        :param agent_id: the person behind the login, or ``None``.
        :param login: the login name, or ``None`` to suggest one.
        :param display_name: the name shown in the client (used for a
            suggested login).
        :returns: the login name the creation would use (``login``, or the
            suggestion for ``display_name``/``subject`` among the stored
            logins).
        :raises PasswordPolicyError: ``USERS.no-role``, ``USERS.unknown-role``,
            ``USERS.agent-taken``, ``USERS.login-too-long`` (the given or the
            suggested login exceeds :data:`MAX_LOGIN_LENGTH`; ``params.max``),
            ``USERS.login-characters`` (:func:`login_name_problem`;
            ``params.reason``) or ``USERS.login-taken``.
        """

        role_set = frozenset(str(r) for r in roles)
        if not role_set:
            raise PasswordPolicyError(
                "a login needs at least one role", code="USERS.no-role"
            )
        unknown = role_set - ALL_ROLES
        if unknown:
            raise PasswordPolicyError(
                f"unknown role(s): {sorted(unknown)}",
                code="USERS.unknown-role",
                params={"roles": ", ".join(sorted(unknown))},
            )
        if agent_id is not None:
            holder = next(
                (u for u in self._store.list_users() if u.agent_id == agent_id), None
            )
            if holder is not None:
                raise PasswordPolicyError(
                    f"person '{agent_id}' already has the login '{holder.login}'",
                    code="USERS.agent-taken",
                    params={"agent": agent_id, "login": holder.login},
                )
        chosen = login or suggest_login(
            display_name or subject, {u.login for u in self._store.list_users()}
        )
        if len(chosen) > MAX_LOGIN_LENGTH:
            # The login endpoint refuses a longer name, so this login could
            # never log in. The refusal names the limit, not the name.
            raise PasswordPolicyError(
                f"a login name has at most {MAX_LOGIN_LENGTH} characters",
                code="USERS.login-too-long",
                params={"max": str(MAX_LOGIN_LENGTH)},
            )
        problem = login_name_problem(chosen)
        if problem is not None:
            # Names the reason, not the name: it may hold unprintable characters.
            raise PasswordPolicyError(
                f"the login name cannot be used ({problem})",
                code="USERS.login-characters",
                params={"reason": problem},
            )
        if self._store.get_user(chosen) is not None:
            raise PasswordPolicyError(
                f"login '{chosen}' already exists",
                code="USERS.login-taken",
                params={"login": chosen},
            )
        return chosen

    def _taken(self, login: str, agent_id: str | None) -> PasswordPolicyError:
        """The refusal for a login the store would not add (see :meth:`create_user`).

        :param login: the login name that was to be added.
        :param agent_id: its person, or ``None``.
        :returns: ``USERS.agent-taken`` naming the login that holds the person,
            else ``USERS.login-taken``.
        """

        holder = next(
            (u for u in self._store.list_users()
             if agent_id is not None and u.agent_id == agent_id and u.login != login),
            None,
        )
        if holder is not None:
            return PasswordPolicyError(
                f"person '{agent_id}' already has the login '{holder.login}'",
                code="USERS.agent-taken",
                params={"agent": str(agent_id), "login": holder.login},
            )
        return PasswordPolicyError(
            f"login '{login}' already exists",
            code="USERS.login-taken",
            params={"login": login},
        )

    def reset_password(self, login: str, *, initial: InitialPassword | None = None) -> str:
        """Set a fresh initial password (forces change) and return it once.

        :param login: the login to reset.
        :param initial: the new initial password with its hash, derived
            beforehand (:func:`new_initial_password`, as the API does outside
            its unit of work); ``None`` draws and hashes one here.
        :returns: the clear initial password.
        :raises KeyError: the login does not exist (also when it was deleted
            after ``initial`` was derived -- it is never brought back).

        The login is read under :meth:`CredentialStore.lock_user`, and the new
        password and the end of the sessions are stored in the same unit: a
        login or a password change of the same login running at the same
        moment either commits before (its session is ended here, its change
        overwritten as a whole) or waits and then sees the reset (refused).
        """

        user = self._store.lock_user(login)
        if user is None:
            raise KeyError(login)
        if initial is None:
            initial = new_initial_password()
        self._store.put_user(
            user.model_copy(update={"password_hash": initial.hashed, "must_change": True})
        )
        # A reset usually means "this account is no longer safe": sessions now
        # survive restarts, so they must end here explicitly.
        self.revoke_sessions(login)
        return initial.clear

    def revoke_sessions(self, login: str) -> None:
        """End every session of ``login`` (password reset, deleted user)."""

        self._sessions.delete_for_login(login)


# -- brute-force throttling ------------------


class _Strikes(BaseModel):
    """Failure record of one throttle key (login name, client address, session)."""

    count: int = 0
    last_failure: datetime | None = None
    locked_until: datetime | None = None


class ThrottledAttempt:
    """One attempt under :meth:`LoginThrottle.attempt`: admitted or not, and how it ended.

    ``wait`` is ``0`` for an admitted attempt, otherwise the whole seconds to
    wait. ``in_progress`` tells the reason of a refusal apart: ``True`` when
    other attempts under the same key are still being checked, ``False`` for
    a lock. An admitted attempt that ends without :meth:`failed` or
    :meth:`succeeded` leaves no trace.
    """

    def __init__(
        self,
        wait: int,
        in_progress: bool,
        on_failure: Callable[[], None],
        on_success: Callable[[], None],
    ) -> None:
        """Made by :meth:`LoginThrottle.attempt` only.

        :param wait: seconds to wait, ``0`` when admitted.
        :param in_progress: refused because of attempts still running.
        :param on_failure: counts the attempt.
        :param on_success: clears the count.
        """

        self.wait = wait
        self.in_progress = in_progress
        self._on_failure = on_failure
        self._on_success = on_success

    def failed(self) -> None:
        """The password was wrong: count it (:meth:`LoginThrottle.failure`)."""

        self._on_failure()

    def succeeded(self) -> None:
        """The attempt succeeded: clear the count (:meth:`LoginThrottle.success`)."""

        self._on_success()


class LoginThrottle:
    """Slow down password guessing per login **and** per client address.

    Wrong passwords must not be answerable at full speed. The policy:

    * ``free_attempts`` consecutive failures per key cost nothing (typos);
    * every further failure locks the key for ``base_lock`` doubled per extra
      failure, capped at ``max_lock`` (30 s, 60 s, 120 s ... 15 min);
    * a key's record is forgotten after ``forget_after`` without a failure;
    * login keys are case-folded, so ``Admin``/``admin`` share one counter;
    * a successful login clears the **login** key only -- an attacker who owns
      one account must not be able to reset the address counter with it.

    The address key has a higher allowance (``free_attempts_per_address``),
    because an office behind one NAT address shares it.

    **The password dialog has a throttle of its own** (a second instance, so a
    separate table) and counts **per session** (``session=``): wrong current
    passwords are slowed down with the same allowance and the same locks,
    but neither name nor address counts.

    * Whatever happens at the login -- failed logins, a locked address, a
      table full of locks -- neither locks the dialog of a person who is
      logged in nor clears its count, and a locked dialog never locks the
      login.
    * Changing the password ends the other sessions of a login, so no other
      session may stand in the way of it: a session is locked by its own
      attempts only. A further session is opened only by who knows the
      password; guessing gains no free attempts by it.
    * An attempt takes its place **before** the password is checked
      (:meth:`attempt`), so simultaneous requests get no further checks.

    **The table is bounded:** nothing here grows with what a client sends.

    * a login key is a digest of the case-folded name -- fixed size;
    * at most ``max_entries`` records exist. Records past their time are
      dropped by later failures (not only when the same key comes back);
    * when the table is full, the **oldest record without a lock** gives way.
      A record that led to a lock -- running, or run out but still
      remembered so the next one doubles -- never does: a lock and its
      doubling hold, however many other names fail meanwhile;
    * when every record carries a lock, nothing may give way. A failure
      under a further name cannot be counted then -- so names without a
      record are refused for ``base_lock`` instead of being let through
      uncounted (:meth:`retry_after`).

    In-memory and per process (a restart forgets the strikes -- acceptable
    for a speed bump, and it never locks anybody out permanently). **Several
    API processes each count for themselves**: with K processes a name gets
    K times the free attempts. All methods are safe to call from several
    threads. ``now`` is injectable for tests.
    """

    def __init__(
        self,
        *,
        free_attempts: int = 5,
        free_attempts_per_address: int = 20,
        base_lock: timedelta = timedelta(seconds=30),
        max_lock: timedelta = timedelta(minutes=15),
        forget_after: timedelta = timedelta(minutes=15),
        max_entries: int = MAX_THROTTLE_ENTRIES,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        """Create an empty throttle.

        :param free_attempts: failures per login name that cost nothing.
        :param free_attempts_per_address: the same per client address.
        :param base_lock: the first lock; doubled per further failure.
        :param max_lock: the longest lock.
        :param forget_after: how long a record is kept after its last failure.
        :param max_entries: how many keys are remembered at most.
        :param now: the clock (tests).
        """

        self._free = free_attempts
        self._free_address = free_attempts_per_address
        self._base = base_lock
        self._max = max_lock
        self._forget = forget_after
        self._max_entries = max_entries
        self._now = now or (lambda: datetime.now(UTC))
        # Kept in the order of the last failure, oldest first: a failure
        # moves its key to the end (see ``failure``).
        self._strikes: dict[str, _Strikes] = {}
        # Until when names without a record are refused (table full of locks).
        self._refuse_unknown_until: datetime | None = None
        # How many attempts per key are being checked right now (``attempt``).
        # Holds running requests only; apart from the table above, so nothing
        # that ages or makes room there can touch it.
        self._running: dict[str, int] = {}
        # Requests run in a thread pool; counting and making room are several
        # steps over the table.
        self._lock = threading.Lock()

    @staticmethod
    def _login_key(login: str) -> str:
        """The table key of a login name: fixed size, spelling variants united.

        :param login: the name as typed (any length, any characters).
        :returns: ``login:`` plus the SHA-256 digest of the name without
            surrounding blanks and case-folded.
        """

        folded = login.strip().casefold().encode("utf-8", "surrogatepass")
        return "login:" + hashlib.sha256(folded).hexdigest()

    @classmethod
    def _keys(
        cls, login: str, address: str | None, session: str | None = None
    ) -> list[tuple[str, bool]]:
        """The keys one attempt counts against: ``(key, is_address)`` each.

        A login counts against the login name and, when known, the client
        address; an attempt within a session against that session only.
        """

        if session is not None:
            return [("session:" + session, False)]
        keys = [(cls._login_key(login), False)]
        if address:
            keys.append(("addr:" + address, True))
        return keys

    def _outdated(self, record: _Strikes, now: datetime) -> bool:
        """Whether ``record`` is past its time: kept long enough, no running lock."""

        if record.last_failure is None or now - record.last_failure <= self._forget:
            return False
        return record.locked_until is None or record.locked_until <= now

    def _current(self, key: str, now: datetime) -> _Strikes | None:
        """The record of ``key``, or ``None``; an outdated one is removed."""

        record = self._strikes.get(key)
        if record is None:
            return None
        if self._outdated(record, now):
            del self._strikes[key]
            return None
        return record

    def _drop_outdated(self, now: datetime) -> None:
        """Remove outdated records from the old end of the table.

        The table is ordered by last failure, so the outdated ones stand at
        the front; the walk ends at the first record that is still kept.
        """

        while self._strikes:
            key = next(iter(self._strikes))
            if not self._outdated(self._strikes[key], now):
                return
            del self._strikes[key]

    def _make_room(self, now: datetime) -> bool:
        """Make sure one more record fits.

        :returns: ``False`` when the table is full and every record carries a
            lock (running or remembered) -- none of them may give way.
        """

        if len(self._strikes) < self._max_entries:
            return True
        # Full: first whatever is outdated, wherever it stands ...
        for key in [k for k, r in self._strikes.items() if self._outdated(r, now)]:
            del self._strikes[key]
        if len(self._strikes) < self._max_entries:
            return True
        # ... then the oldest record that has not led to a lock.
        for key, record in self._strikes.items():
            if record.locked_until is None:
                del self._strikes[key]
                return True
        return False

    def retry_after(
        self, login: str, address: str | None, *, session: str | None = None
    ) -> int:
        """Seconds until the next attempt is allowed (0 = allowed now).

        The longest running lock of the login name and the address decides.
        A name **without a record** is additionally refused while the table
        is full of locks (see the class text): its failures could not be
        counted. A name with a record is judged by that record alone.

        :param login: the login name as typed.
        :param address: the client address, or ``None``.
        :param session: the digest of a session, to ask for the password
            dialog of that session; name and address do not decide then.
        :returns: whole seconds to wait, rounded up; ``0`` when allowed.
        """

        with self._lock:
            return self._wait(self._keys(login, address, session), self._now())

    def _wait(self, keys: list[tuple[str, bool]], now: datetime) -> int:
        """:meth:`retry_after` for ``keys``; the caller holds the lock."""

        wait = 0.0
        name_known = False
        for key, is_address in keys:
            record = self._current(key, now)
            if record is None:
                continue
            if not is_address:
                name_known = True
            if record.locked_until is not None:
                wait = max(wait, (record.locked_until - now).total_seconds())
        if not name_known and self._refuse_unknown_until is not None:
            wait = max(wait, (self._refuse_unknown_until - now).total_seconds())
        return math.ceil(wait) if wait > 0 else 0

    @contextmanager
    def attempt(
        self,
        login: str,
        address: str | None,
        *,
        session: str | None = None,
        at_once: int = 1,
    ) -> Iterator[ThrottledAttempt]:
        """Hold a place for one attempt from before the check until its end.

        Asking (:meth:`retry_after`) and counting (:meth:`failure`) are two
        steps with the key derivation in between; every request that asks in
        the meantime would be let through. Here the place is taken in the
        same step that asks. The caller looks at ``wait`` first, checks the
        password only when it is ``0`` and then reports
        :meth:`ThrottledAttempt.failed` or
        :meth:`ThrottledAttempt.succeeded`; neither means the attempt does
        not count (a new password the policy refused). The place is given
        back when the block is left, **however** it is left, and after the
        count, so there is no gap between the two.

        Used by the password dialog, where simultaneous attempts of one
        session have no purpose (``at_once=1``: a double click is one attempt,
        the second is refused and not counted). The login asks and counts in
        two steps: several people, or one with several devices, log in at the
        same moment. Using this there means choosing ``at_once``.

        :param login: the login name as typed.
        :param address: the client address, or ``None``.
        :param session: as for :meth:`retry_after`.
        :param at_once: how many attempts under one key may be checked at the
            same time. Whatever is given, never more than sequential failures
            would have been let through (the free ones left and the one that
            leads to the lock).
        :returns: a context manager that yields the attempt.
        """

        keys = self._keys(login, address, session)
        with self._lock:
            now = self._now()
            wait = self._wait(keys, now)
            in_progress = not wait and any(
                self._is_full(key, is_address, at_once, now) for key, is_address in keys
            )
            admitted = not wait and not in_progress
            if admitted:
                for key, _ in keys:
                    self._running[key] = self._running.get(key, 0) + 1
        try:
            yield ThrottledAttempt(
                1 if in_progress else wait,
                in_progress,
                lambda: self.failure(login, address, session=session),
                lambda: self.success(login, session=session),
            )
        finally:
            if admitted:
                with self._lock:
                    for key, _ in keys:
                        self._running[key] -= 1
                        if not self._running[key]:
                            del self._running[key]

    def _is_full(self, key: str, is_address: bool, at_once: int, now: datetime) -> bool:
        """Whether ``key`` admits no further attempt beside the running ones.

        The caller holds the lock and has made sure that ``key`` is not locked.
        """

        running = self._running.get(key, 0)
        if not running:
            return False  # one attempt is always admitted once a lock ran out
        record = self._current(key, now)
        failures = record.count if record is not None else 0
        free = self._free_address if is_address else self._free
        return running >= at_once or failures + running > free

    def failure(
        self, login: str, address: str | None, *, session: str | None = None
    ) -> None:
        """Record one failed attempt against its keys (:meth:`_keys`).

        A key without a record needs room (:meth:`_make_room`); when there
        is none, the failure is not counted and names without a record are
        refused for ``base_lock`` instead (:meth:`retry_after`).

        :param login: the login name as typed (never stored, only its digest;
            the log line shows it cut and escaped).
        :param address: the client address, or ``None``. Every line of a
            lock names it: for a login the address of the last failure.
        :param session: the digest of a session, for a wrong current password
            in its password dialog: counted against that session alone. The
            log line names login and address, never the session.
        """

        with self._lock:
            now = self._now()
            self._drop_outdated(now)
            for key, is_address in self._keys(login, address, session):
                # Taken out and put back at the end: the table stays ordered
                # by last failure.
                record = self._strikes.pop(key, None)
                if record is not None and self._outdated(record, now):
                    record = None
                if record is None:
                    if not self._make_room(now):
                        self._refuse_unknown(now, in_session=session is not None)
                        continue
                    record = _Strikes()
                record.count += 1
                record.last_failure = now
                free = self._free_address if is_address else self._free
                if record.count > free:
                    extra = record.count - free - 1
                    lock = min(self._base * (2 ** min(extra, 20)), self._max)
                    record.locked_until = now + lock
                    if is_address:
                        _logger.warning(
                            "login throttled: address %s locked for %s",
                            log_safe(address),
                            lock,
                        )
                    else:
                        _logger.warning(
                            "password change throttled: login %s locked for %s "
                            "(last from address %s)"
                            if session is not None
                            else "login throttled: login %s locked for %s "
                            "(last from address %s)",
                            log_safe(login),
                            lock,
                            log_safe(address),
                        )
                self._strikes[key] = record

    def _refuse_unknown(self, now: datetime, *, in_session: bool = False) -> None:
        """Refuse names without a record for ``base_lock`` (no room to count them).

        Logged once per refusal period, not per failure.

        :param now: the time of the failure that found no room.
        :param in_session: the table is that of the password dialog; only the
            wording of the log line depends on it.
        """

        if self._refuse_unknown_until is None or self._refuse_unknown_until <= now:
            _logger.warning(
                "password change throttle full: all %d remembered sessions are "
                "locked; those without a record are refused for %s"
                if in_session
                else "login throttle full: all %d remembered keys are locked; logins "
                "without a record are refused for %s",
                len(self._strikes),
                self._base,
            )
        self._refuse_unknown_until = now + self._base

    def success(self, login: str, *, session: str | None = None) -> None:
        """Clear the login key after a successful login (not the address).

        :param login: the login name as typed.
        :param session: the digest of a session, after a successful change in
            its password dialog: clears the count of that session instead.
        """

        with self._lock:
            for key, is_address in self._keys(login, None, session):
                if not is_address:
                    self._strikes.pop(key, None)


def machine_tokens_from_env() -> TokenAuthBackend | None:
    """Static machine tokens for the password mode, or ``None``.

    Same configuration as the token mode (``PROCWORKS_TOKENS`` or
    ``PROCWORKS_TOKENS_JSON``), with one restriction: every entry must carry
    exactly the role ``integration``. A token is a long-lived secret without a
    password behind it; next to personal password logins it must never stand
    in for a person or an administrator.

    :raises ValueError: at start-up, when an entry has any other role. The
        message names the setting and the number of the entry, no value.
    """

    backend = TokenAuthBackend.configured()
    if backend is None:
        return None
    for position, principal in enumerate(backend.principals, start=1):
        if principal.roles != frozenset({INTEGRATION}):
            raise ValueError(
                f"Invalid {_token_setting()[0]}: token entry {position}: in password mode "
                f"only machine tokens with exactly the role '{INTEGRATION}' are allowed"
            )
    return backend
