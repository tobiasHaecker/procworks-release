# SPDX-License-Identifier: BUSL-1.1
"""Pluggable authentication for the API boundary.

The domain core stays headless and correctness-only: fine-grained eligibility
(BZR/Z-rules in :mod:`procworks.assignment`) is *not* moved here. Auth is an
additional, coarse protection layer at the single API boundary
(:mod:`procworks.api`):

* it establishes a server-side :class:`Principal` for every request (identity
  comes from a verified token, never from the request body), which structurally
  closes the impersonation gap on ``/complete``; and
* it offers coarse role-based access control (RBAC) that *complements* the
  core's eligibility checks.

The backend is swappable behind the :class:`AuthBackend` protocol -- the same
protocol/factory pattern the persistence layer already uses
(``create_store`` reading ``DATABASE_URL``). The default is an open dev mode so
the quickstart, local tests and the prototype keep working unchanged.
"""

from __future__ import annotations

import os
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field

from procworks.config_text import invalid

#: Coarse RBAC roles at the boundary. The user-facing wording is German
#: (Administrator / Modellierer / Bearbeiter / Leser); the technical identifiers
#: stay English to match the rest of the codebase.
ADMIN = "admin"
MODELER = "modeler"
OPERATOR = "operator"
VIEWER = "viewer"

#: Machine role for external tools (roadmap E10). A service
#: token carrying this role may use the versioned ``/v1`` integration endpoints
#: according to its :data:`scopes`; it is *not* granted to human/open principals.
INTEGRATION = "integration"

#: Every human role -- the open dev backend grants all of them (unchanged).
ALL_ROLES: frozenset[str] = frozenset({ADMIN, MODELER, OPERATOR, VIEWER})

#: Every role a configured token may legitimately carry (humans + integration).
KNOWN_ROLES: frozenset[str] = ALL_ROLES | {INTEGRATION}

#: Fine-grained integration scopes a service token may hold (additive). They
#: only restrict :data:`INTEGRATION` identities; human roles are unaffected. The
#: wildcard ``"*"`` grants every scope.
SCOPE_INSTANCES_START = "instances:start"
SCOPE_TASKS_COMPLETE = "tasks:complete"
SCOPE_TASKS_FETCH = "tasks:fetch"
SCOPE_DATA_READ = "data:read"
SCOPE_DATA_WRITE = "data:write"
SCOPE_EVENTS_SUBSCRIBE = "events:subscribe"
SCOPE_WILDCARD = "*"
ALL_SCOPES: frozenset[str] = frozenset(
    {
        SCOPE_INSTANCES_START,
        SCOPE_TASKS_COMPLETE,
        SCOPE_TASKS_FETCH,
        SCOPE_DATA_READ,
        SCOPE_DATA_WRITE,
        SCOPE_EVENTS_SUBSCRIBE,
        SCOPE_WILDCARD,
    }
)


class AuthError(Exception):
    """Raised by a backend when no valid identity can be established (401)."""

    def __init__(self, message: str = "authentication required") -> None:
        super().__init__(message)
        self.message = message


class Principal(BaseModel):
    """The verified, server-derived identity behind a single request.

    ``agent_id`` binds the caller to a concrete ProcWorks agent. Only this id is
    handed to :func:`procworks.execution.complete_activity`; it is never taken
    from the body. ``roles`` drives the coarse boundary RBAC, orthogonal to the
    core's fine-grained BZR eligibility.
    """

    subject: str = Field(..., examples=["anna"])
    agent_id: str | None = Field(default=None, examples=["a1"])
    roles: frozenset[str] = Field(default_factory=frozenset)
    scopes: frozenset[str] = Field(default_factory=frozenset)
    display_name: str | None = Field(default=None, examples=["Anna Beispiel"])
    #: ``True`` while a password login still uses its one-off initial password
    #: (new login, start administrator, after an admin reset). The boundary then
    #: admits the principal only to ``/auth/me``, ``/auth/change-password`` and
    #: ``/auth/logout`` (``api.get_principal`` refuses everything else with 403
    #: ``PW.change-required``). Token, JWT and machine identities never set it;
    #: the value is derived per request from the stored user, so a successful
    #: change lifts the lock for the running session at once.
    must_change: bool = False

    @property
    def is_bound(self) -> bool:
        """Whether this principal is tied to a concrete agent (token/JWT)."""

        return self.agent_id is not None


@runtime_checkable
class AuthBackend(Protocol):
    """Strategy that derives a verified :class:`Principal` from a bearer token.

    Implementations receive the raw ``Authorization`` header value (or ``None``)
    rather than the framework request object, so they stay free of any web
    framework dependency and are trivial to unit-test.
    """

    def authenticate(self, authorization: str | None) -> Principal:
        """Return a verified principal or raise :class:`AuthError` (401)."""
        ...


class OpenAuthBackend:
    """Default dev/test backend: an anonymous principal with every role.

    No identity is required and ``agent_id`` is left unbound, so callers of
    ``/complete`` may still name an ``agent_id`` (the core BZR
    check keeps correctness intact). This preserves today's behaviour when no
    auth is configured.
    """

    def authenticate(self, authorization: str | None) -> Principal:
        return Principal(
            subject="anonymous",
            agent_id=None,
            roles=ALL_ROLES,
            display_name="Entwicklung (offen)",
        )


def bearer_token(authorization: str | None) -> str | None:
    """Extract the token from an ``Authorization: Bearer <token>`` header."""

    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


#: Characters of a client-chosen value a log line shows before it is cut.
LOG_VALUE_LIMIT = 80


def log_safe(value: str | None, limit: int = LOG_VALUE_LIMIT) -> str:
    """A value a client chose (login name, request path), fit for one log line.

    The promise: whatever a client chose takes up one bounded piece of one
    log line, visibly quoted -- a log line is always the server's own, and
    it reads the same in every viewer.

    The value is therefore cut to ``limit`` characters (a cut is marked with
    ``...`` and the original length) and written in Python's ``repr`` form:
    quoted, every character that is not printable spelled as an escape
    (``\\n``, ``\\x1b``, ``\\u2028``). Printable text, umlauts included,
    stays readable.

    :param value: the text as received; ``None`` (e.g. no client address) is
        written as ``-``.
    :param limit: how many characters are shown at most.
    :returns: one printable line fragment, at most ``limit`` characters of the
        value plus quotes, escapes and the cut mark.
    """

    if value is None:
        return "-"
    if len(value) <= limit:
        return repr(value)
    return f"{value[:limit]!r}... ({len(value)} characters)"


#: The variable that selects the authentication backend.
AUTH_MODE_VARIABLE = "PROCWORKS_AUTH"

#: The values :data:`AUTH_MODE_VARIABLE` may have, in the order they are
#: named to the operator.
AUTH_MODES = ("open", "token", "password", "jwt")


def auth_mode_from_env() -> str:
    """Read the authentication mode from ``PROCWORKS_AUTH``, failing closed.

    The open mode gives every caller every role without a login. It is
    therefore entered only on purpose: when the variable is not set at all
    (local development and tests) or names ``open``. Every other value must be
    one of the known modes; blanks around it and letter case are ignored
    (``" Password "`` is ``password``).

    :returns: one of :data:`AUTH_MODES`.
    :raises ValueError: for any other value -- a typo (``passwort``), a value
        with stray characters (``jwt,``, ``"password"`` with literal quotes)
        and also a variable that is set but empty. The message names the
        variable and the permitted values, never the value as written, so the
        start stops with something to act on. No value ever falls back to the open
        mode.
    """

    raw = os.environ.get(AUTH_MODE_VARIABLE)
    if raw is None:
        return "open"
    mode = raw.strip().lower()
    if mode in AUTH_MODES:
        return mode
    permitted = ", ".join(repr(known) for known in AUTH_MODES)
    raise ValueError(
        f"{invalid(AUTH_MODE_VARIABLE, raw)}: expected one of {permitted} "
        f"(not set at all = 'open', the development mode without login). The API "
        f"does not start with an unknown value, because it would otherwise run "
        f"without authentication."
    )


def create_auth_backend() -> AuthBackend:
    """Select the auth backend from the environment (default: open dev mode).

    The mode comes from :func:`auth_mode_from_env`: ``token``, ``password``
    and ``jwt`` select their backend, ``open`` -- or no variable at all --
    the open development backend. An unknown value never selects the open
    backend; it stops the start. The backends are imported lazily so the
    in-memory/dev path stays free of their file and network I/O.

    :returns: the backend for the configured mode.
    :raises ValueError: for an unknown mode (see :func:`auth_mode_from_env`)
        or an incomplete configuration of the selected backend.
    """

    mode = auth_mode_from_env()
    if mode == "token":
        from procworks.auth_token import TokenAuthBackend

        return TokenAuthBackend.from_env()
    if mode == "password":
        from procworks.auth_password import PasswordAuthBackend

        return PasswordAuthBackend.from_env()
    if mode == "jwt":
        from procworks.auth_jwt import JwtAuthBackend

        return JwtAuthBackend.from_env()
    return OpenAuthBackend()
