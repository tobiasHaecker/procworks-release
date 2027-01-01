# SPDX-License-Identifier: BUSL-1.1
"""Static bearer-token auth backend (first production-grade backend).

Tokens and their identity/roles are configured out-of-band in a JSON file
referenced by ``PROCWORKS_TOKENS``; this keeps secrets out of the code and the
image. The format is a flat mapping of *token -> identity*::

    {
      "s3cr3t-admin": {
        "subject": "alice",
        "roles": ["admin", "modeler"],
        "display_name": "Alice (Admin)"
      },
      "s3cr3t-anna": {
        "subject": "anna",
        "agent_id": "a1",
        "roles": ["operator"],
        "display_name": "Anna Beispiel"
      }
    }

``agent_id`` binds the token to a concrete ProcWorks agent (required for
operators who complete activities). Tokens are never kept in memory in clear
text: only their SHA-256 digest is stored and compared, so the resolved
identities cannot be read back out of the running process.
"""

from __future__ import annotations

import hashlib
import os

from procworks.auth import ALL_SCOPES, KNOWN_ROLES, AuthError, Principal, bearer_token
from procworks.config_text import read_json

#: Path to the JSON file with the tokens; goes before the next one.
_TOKENS_ENV = "PROCWORKS_TOKENS"
#: The same JSON itself.
_TOKENS_JSON_ENV = "PROCWORKS_TOKENS_JSON"


def _digest(token: str) -> str:
    """SHA-256 hex digest of a bearer token -- the only form that is kept.

    Also used by :mod:`procworks.auth_password` for its session keys, so both
    backends index tokens identically.
    """

    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _known_names(
    entry: dict[str, object],
    key: str,
    noun: str,
    known: frozenset[str],
    position: int,
) -> frozenset[str]:
    """Read a list-valued field of a token entry and check it against ``known``.

    Shared by the ``roles`` and ``scopes`` fields, which follow the same rules:
    a missing field means "none", anything other than a list/tuple is a
    configuration error, and every name must be one ProcWorks knows.

    :param entry: one token entry from the configuration.
    :param key: the field to read (``"roles"`` or ``"scopes"``).
    :param noun: singular for the error message (``"role"`` or ``"scope"``).
    :param known: the admissible names.
    :param position: the number of the entry, named in every error message --
        its subject is a value like the others.
    :returns: the names as a frozenset (each coerced to ``str``).
    :raises ValueError: at start-up for a non-list field or an unknown name.
    """

    raw = entry.get(key, [])
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"token entry {position} has non-list '{key}'")
    names = frozenset(str(item) for item in raw)
    unknown = names - known
    if unknown:
        raise ValueError(
            f"token entry {position} has {len(unknown)} unknown {noun}(s); "
            f"known are {', '.join(sorted(known))}"
        )
    return names


class TokenAuthBackend:
    """Authenticate callers against a static set of bearer tokens."""

    def __init__(self, tokens: dict[str, dict[str, object]]) -> None:
        # Index by token digest so the clear-text tokens are not retained.
        self._by_digest: dict[str, Principal] = {}
        for position, (token, entry) in enumerate(tokens.items(), start=1):
            self._by_digest[_digest(token)] = self._principal_from(entry, position)

    @staticmethod
    def _principal_from(entry: dict[str, object], position: int) -> Principal:
        """The identity one entry of the configuration describes.

        :param entry: the fields of the entry.
        :param position: its number, counted from 1. Messages name nothing
            else of it: a token entered as ``subject`` must not reach the log.
        :raises ValueError: an entry without a usable field.
        """

        subject = entry.get("subject") if isinstance(entry, dict) else None
        if not isinstance(subject, str) or not subject:
            raise ValueError(
                f"token entry {position}: each token entry needs a non-empty 'subject'"
            )
        roles = _known_names(entry, "roles", "role", KNOWN_ROLES, position)
        scopes = _known_names(entry, "scopes", "scope", ALL_SCOPES, position)
        agent_id = entry.get("agent_id")
        if agent_id is not None and not isinstance(agent_id, str):
            raise ValueError(f"token entry {position} has non-string 'agent_id'")
        display_name = entry.get("display_name")
        if display_name is not None and not isinstance(display_name, str):
            raise ValueError(f"token entry {position} has non-string 'display_name'")
        return Principal(
            subject=subject,
            agent_id=agent_id,
            roles=roles,
            scopes=scopes,
            display_name=display_name,
        )

    @classmethod
    def from_env(cls) -> TokenAuthBackend:
        """Build the backend from ``PROCWORKS_TOKENS`` / ``PROCWORKS_TOKENS_JSON``.

        :raises ValueError: neither is set, or :meth:`configured` refuses it.
        """

        backend = cls.configured()
        if backend is None:
            raise ValueError(
                "PROCWORKS_AUTH=token requires PROCWORKS_TOKENS (path to a JSON "
                "token file) or PROCWORKS_TOKENS_JSON (the JSON itself)"
            )
        return backend

    @classmethod
    def configured(cls) -> TokenAuthBackend | None:
        """The backend for the configured tokens, or ``None`` without any.

        :raises ValueError: the configuration cannot be used; the message
            names the setting it comes from, the entry and the reason, never
            a token.
        """

        data = load_token_config()
        if data is None:
            return None
        try:
            return cls(data)
        except ValueError as exc:
            raise ValueError(f"Invalid {_token_setting()[0]}: {exc}") from None

    @property
    def principals(self) -> list[Principal]:
        """All configured identities in the order of the configuration (for
        start-up checks of the caller, which name an entry by its number)."""

        return list(self._by_digest.values())

    def authenticate(self, authorization: str | None) -> Principal:
        token = bearer_token(authorization)
        if token is None:
            raise AuthError("missing bearer token")
        principal = self._by_digest.get(_digest(token))
        if principal is None:
            raise AuthError("invalid token")
        return principal


def _token_setting() -> tuple[str, str]:
    """Name and text of the setting the tokens come from.

    Also used by :mod:`procworks.auth_password` to name it in a message.

    :returns: ``PROCWORKS_TOKENS`` where it is set, else
        ``PROCWORKS_TOKENS_JSON``; the text is empty when neither is.
    """

    path = os.environ.get(_TOKENS_ENV, "").strip()
    if path:
        return _TOKENS_ENV, path
    return _TOKENS_JSON_ENV, os.environ.get(_TOKENS_JSON_ENV, "").strip()


def load_token_config() -> dict[str, dict[str, object]] | None:
    """Read the static token configuration from the environment, if any.

    Two equivalent sources, the file taking precedence:

    * ``PROCWORKS_TOKENS`` -- path to a JSON file ``{token: {subject, roles, scopes}}``;
    * ``PROCWORKS_TOKENS_JSON`` -- the same JSON as a string. Added for the
      Compose stack: a variable in ``deploy/.env``
      reaches the container without mounting a file into it.

    :returns: the parsed mapping, or ``None`` when neither variable is set.
    :raises ValueError: when the file cannot be read or the content is not a
        JSON object; the message names the setting.
    """

    name, raw = _token_setting()
    if not raw:
        return None
    data = read_json(name, raw, holds="path" if name == _TOKENS_ENV else "json")
    if not isinstance(data, dict):
        raise ValueError(
            f"Invalid {name}: token configuration must be a JSON object {{token: {{...}}}}"
        )
    return data
