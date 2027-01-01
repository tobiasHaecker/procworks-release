# SPDX-License-Identifier: BUSL-1.1
"""Webhook subscriptions and the transactional outbox dispatcher (roadmap E13).

The *event* side of the maximally open API: outside tools
subscribe to domain events (``instance.started``, ``task.completed``, ...) and
ProcWorks delivers them as signed HTTP POSTs. Delivery is **robust by design**:

* **Transactional outbox** -- an emitted event is first written to the outbox in
  the same step as the triggering state, so nothing is lost on a crash; a
  dispatcher delivers it afterwards.
* **One delivery per lease, at least once** -- a dispatcher reserves an
  entry before delivering it (:meth:`OutboxDispatcher.dispatch_pending`), so
  deliveries running after every commit never send the same entry twice at
  the same time. Only when a delivery is abandoned (the process dies) is the
  entry delivered again once its lease has run out; it carries the same
  ``delivery_id``, so the receiver can de-duplicate.
* **HMAC signature** -- the raw body is signed with the subscription's secret
  (resolved from the server-side secret store, never stored inline).
* **Back-off retry + dead-letter** -- transient failures are retried with an
  exponential back-off; once the attempt budget is spent the entry becomes a
  ``DEAD`` dead-letter.
* **Circuit breaker** -- a target that keeps failing is skipped for a cool-down
  window so one bad endpoint cannot stall the queue.
* **SSRF allow-list (I6)** -- a subscription URL is checked against an allow-list
  / blocked from internal targets before it is ever stored or called.

The dispatcher is a boundary component: it never touches the pure engine, it
only observes domain events the API hands it.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from procworks import unit_of_work
from procworks.auth import log_safe
from procworks.config_text import invalid, read_json
from procworks.deadline import Deadline
from procworks.model import (
    DUE_OUTBOX_STATES,
    OutboxEntry,
    OutboxState,
    WebhookDelivery,
    WebhookSubscription,
)
from procworks.store import WebhookStore
from procworks.web_address import UnreadableAddress, ascii_host, read_address

logger = logging.getLogger("procworks.outbox")

#: The domain events a tool may subscribe to.
WEBHOOK_EVENTS = frozenset(
    {
        "instance.started",
        "instance.completed",
        "task.ready",
        "task.completed",
        "task.incident",
        "task.cancelled",
    }
)

#: Comma-separated host allow-list for webhook targets (SSRF guard, rule I6).
_ALLOWLIST_ENV = "PROCWORKS_WEBHOOK_ALLOWLIST"

#: Hard egress lockdown for the outbox HTTP layer (SSRF/egress hardening). When
#: truthy, EVERY webhook/push target is refused -- the instance makes no outbound
#: HTTP from the outbox at all, not even to allow-listed or server-configured
#: (``allow_internal``) targets. Default off. Set it on throw-away public demos so
#: a visitor cannot register a webhook that turns the instance into an egress
#: beacon or data-exfil channel; regular deployments leave it unset and keep the
#: normal allow-list / internal-only policy. Orthogonal to ``PROCWORKS_DEMO_MODE``
#: (a login convenience) -- a general hardening posture on its own env switch.
_EGRESS_DENY_ENV = "PROCWORKS_EGRESS_DENY"


#: Only encrypted targets: on, an ``http://`` target is refused by the one
#: target check (:func:`resolve_target`) -- webhooks, pushes and the addresses
#: of OData connectors alike. Default off: a tool reached by ``http`` inside
#: the operator's own network is a normal case. The signature of a delivery
#: proves origin and integrity; it does not keep the content confidential.
_REQUIRE_HTTPS_ENV = "PROCWORKS_EGRESS_REQUIRE_HTTPS"

#: Spellings of the two outbound switches that mean on / off.
_SWITCH_ON = frozenset({"1", "true", "yes", "on"})
_SWITCH_OFF = frozenset({"", "0", "false", "no", "off"})


def _egress_denied() -> bool:
    """Whether the hard outbound lockdown (``PROCWORKS_EGRESS_DENY``) is active.

    Off only for a clear "no" (``0``/``false``/``no``/``off``, an empty or
    missing variable; blanks and letter case ignored). On for a "yes"
    (``1``/``true``/``yes``/``on``) -- and for **every value that is neither**:
    an unreadable value locks. The start refuses such a value with a message
    (:func:`check_egress_switch`); this reading keeps a process that runs
    anyway on the safe side.

    :returns: ``True`` when no outbound delivery may be made.
    """

    return os.environ.get(_EGRESS_DENY_ENV, "").strip().lower() not in _SWITCH_OFF


def _https_required() -> bool:
    """Whether outbound targets must use ``https``
    (``PROCWORKS_EGRESS_REQUIRE_HTTPS``).

    Read like :func:`_egress_denied`: off only for a clear "no" or a missing
    variable; a value that is neither yes nor no counts as on, and the start
    refuses it (:func:`check_egress_switch`).

    :returns: ``True`` when an ``http://`` target is refused.
    """

    return os.environ.get(_REQUIRE_HTTPS_ENV, "").strip().lower() not in _SWITCH_OFF


def check_egress_switch() -> None:
    """Refuse an unreadable outbound switch at the start.

    Covers ``PROCWORKS_EGRESS_DENY`` and ``PROCWORKS_EGRESS_REQUIRE_HTTPS``.

    :raises ValueError: when one of them is set to something that is neither
        a yes nor a no, naming the variable, the value as written and the
        permitted spellings. A missing or empty variable is "off" and passes.
    """

    for name, raw, on, off in (
        (
            _EGRESS_DENY_ENV,
            os.environ.get(_EGRESS_DENY_ENV, ""),
            "outbound deliveries locked",
            "not locked",
        ),
        (
            _REQUIRE_HTTPS_ENV,
            os.environ.get(_REQUIRE_HTTPS_ENV, ""),
            "outbound targets only by https",
            "http permitted as well",
        ),
    ):
        if raw.strip().lower() not in _SWITCH_ON | _SWITCH_OFF:
            raise ValueError(
                f"{invalid(name, raw)}: expected 1, true, yes, on ({on}) or "
                f"0, false, no, off ({off}; the same as leaving it empty)."
            )


#: Optional operator list of the permitted signing-secret references
#: (comma-separated variable names). Set, it is exhaustive: exactly these
#: names resolve -- for new and for stored references alike. Unset or empty,
#: the naming convention decides what the API newly accepts
#: (:func:`secret_ref_allowed`). Set to anything else, it is a list in force,
#: however little of it can be read (:func:`_listed_secret_refs`); the start
#: refuses an entry that cannot be used (:func:`check_secret_refs_list`).
_SECRET_REFS_ENV = "PROCWORKS_SECRET_REFS"

#: A plain environment variable name -- what an entry of the operator's list
#: must be (either case: an installation may have named its secret so).
_VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

#: Longest variable name accepted as a new secret reference.
_SECRET_REF_MAX_LENGTH = 128

#: A new reference permitted by its name alone: ``<NAME>_SECRET``, or a name
#: in one of the two namespaces set aside for signing secrets
#: (``PROCWORKS_WEBHOOK_SECRET_...``, ``PROCWORKS_PUSH_SECRET_...``). Upper
#: case only, so a name means the same variable on every platform, also on
#: one that ignores case in variable names.
_SECRET_REF_BY_CONVENTION = re.compile(
    r"(?:[A-Z][A-Z0-9_]*_SECRET|PROCWORKS_(?:WEBHOOK|PUSH)_SECRET_[A-Z0-9_]+)"
)

#: Every environment variable the server reads for its own operation. None of
#: them is ever a signing secret -- not for a new reference, not for a stored
#: one, not when the operator's list names it.
#:
#: The set is explicit on purpose. Closing the whole ``PROCWORKS_`` prefix
#: instead would also close the names installations give their own signing
#: secrets (``PROCWORKS_WEBHOOK_SECRET``, ``PROCWORKS_ERP_PUSH_SECRET``).
#: **Whoever adds a setting enters it here**; a test that collects the
#: variables the package reads fails until then, and also when a name is left
#: here that nothing reads any more.
_SERVER_SETTINGS = frozenset(
    {
        "DATABASE_URL",
        "PROCWORKS_ADMIN_LOGIN",
        "PROCWORKS_ADMIN_NAME",
        "PROCWORKS_ADMIN_PASSWORD",
        "PROCWORKS_AUTH",
        "PROCWORKS_BACKUP_CONTROL_DIR",
        "PROCWORKS_CONNECTIONS",
        "PROCWORKS_CORS_ORIGINS",
        "PROCWORKS_DB_MAX_OVERFLOW",
        "PROCWORKS_DB_POOL_SIZE",
        "PROCWORKS_DB_POOL_TIMEOUT",
        "PROCWORKS_DB_STATEMENT_TIMEOUT",
        "PROCWORKS_DEMO_FEEDBACK_URL",
        "PROCWORKS_DEMO_MODE",
        "PROCWORKS_EGRESS_DENY",
        "PROCWORKS_EGRESS_REQUIRE_HTTPS",
        "PROCWORKS_ESCALATION_SWEEP_SECONDS",
        "PROCWORKS_IDEMPOTENCY_SECRET",
        "PROCWORKS_JWT_AGENT_CLAIM",
        "PROCWORKS_JWT_AUDIENCE",
        "PROCWORKS_JWT_AUTHORIZE_URL",
        "PROCWORKS_JWT_CLIENT_ID",
        "PROCWORKS_JWT_HS256_SECRET",
        "PROCWORKS_JWT_ISSUER",
        "PROCWORKS_JWT_JWKS_URL",
        "PROCWORKS_JWT_OIDC_SCOPES",
        "PROCWORKS_JWT_ROLES_CLAIM",
        "PROCWORKS_JWT_SCOPES_CLAIM",
        "PROCWORKS_JWT_TOKEN_URL",
        "PROCWORKS_LICENSE_CHECKOUT_URL",
        "PROCWORKS_LICENSE_CLAIM_TTL",
        "PROCWORKS_LICENSE_CLAIM_URL",
        "PROCWORKS_LICENSE_GRACE_DAYS",
        "PROCWORKS_LICENSE_PUBKEY",
        "PROCWORKS_LOAD_DEMO",
        "PROCWORKS_LOAD_O2C",
        "PROCWORKS_MAIL_FROM",
        "PROCWORKS_MAX_BODY_BYTES",
        "PROCWORKS_PUSH_ENDPOINTS",
        "PROCWORKS_SECRET_REFS",
        "PROCWORKS_SESSION_TTL_MINUTES",
        "PROCWORKS_SMTP_CA_FILE",
        "PROCWORKS_SMTP_EHLO_NAME",
        "PROCWORKS_SMTP_HOST",
        "PROCWORKS_SMTP_PASSWORD",
        "PROCWORKS_SMTP_PORT",
        "PROCWORKS_SMTP_TLS",
        "PROCWORKS_SMTP_TLS_INSECURE",
        "PROCWORKS_SMTP_USER",
        "PROCWORKS_TOKENS",
        "PROCWORKS_TOKENS_JSON",
        "PROCWORKS_TRUSTED_PROXIES",
        "PROCWORKS_WEBHOOK_ALLOWLIST",
        "PROCWORKS_WEB_DIR",
    }
)

#: Secrets of the stack around the server that it does not read itself (the
#: database's own passwords, the passphrase of the backups) -- closed in the
#: same way as its settings: no subscription names one, listed or stored.
#: ``PROCWORKS_DB_PASSWORD`` is the database password as the delivered stack
#: names it; the start script of the container builds the connection address
#: from it, so the variable is present in the server's environment.
_SECRET_REF_NEVER = frozenset(
    {"PGPASSWORD", "POSTGRES_PASSWORD", "PROCWORKS_DB_PASSWORD", "BACKUP_PASSPHRASE"}
)

#: The one wording of a refused secret reference -- as the 422 of creating or
#: previewing a subscription and as the error of a delivery that was not
#: sent. It names neither the reference nor whether such a variable exists.
SECRET_REF_REFUSED = (
    "secret reference is not permitted: a signing secret is a variable named "
    "<NAME>_SECRET, PROCWORKS_WEBHOOK_SECRET_<NAME> or PROCWORKS_PUSH_SECRET_<NAME>, "
    "or one the operator lists in PROCWORKS_SECRET_REFS; never a setting of the "
    "server itself"
)

#: ``error`` of a delivery that was not sent because of its secret reference:
#: the reason code, a colon and the wording. The code comes first so a client
#: can word the entry of the delivery log from its own catalogue.
SECRET_REF_DELIVERY_ERROR = f"WH.secret-ref: {SECRET_REF_REFUSED}"

#: What the preview shows in place of the signature. The real one is computed
#: only for a delivery that is actually sent.
SIGNATURE_PLACEHOLDER = "sha256=<computed-at-delivery>"


def _is_server_setting(name: str) -> bool:
    """Does ``name`` belong to the server's own operation?

    :param name: a variable name, in any case.
    :returns: ``True`` for exactly the names in :data:`_SERVER_SETTINGS` and
        :data:`_SECRET_REF_NEVER`, compared without regard to case because
        some platforms ignore it in variable names. Any other name is not a
        server setting -- also one under the ``PROCWORKS_`` prefix, such as
        an installation's ``PROCWORKS_WEBHOOK_SECRET``.
    """

    upper = name.upper()
    return upper in _SERVER_SETTINGS or upper in _SECRET_REF_NEVER


def _secret_ref_entries() -> list[str] | None:
    """The entries of the operator's list as written, or ``None`` without one.

    :returns: ``None`` when ``PROCWORKS_SECRET_REFS`` is missing or the empty
        string (what Compose makes of an unset ``${VAR:-}``) -- there is no
        list then. Anything else is a list, also when it consists of blanks
        only: without a list more names are permitted, so only the value that
        an unset variable leaves behind stands for "none". For a list: the
        pieces between the commas, stripped of surrounding blanks; an empty
        piece (a trailing or doubled comma) is no entry. The result can be
        empty: the variable is set but names nothing -- still a list, one
        that permits nothing.
    """

    raw = os.environ.get(_SECRET_REFS_ENV, "")
    if not raw:
        return None
    return [piece.strip() for piece in raw.split(",") if piece.strip()]


def _listed_secret_refs() -> frozenset[str] | None:
    """The names the operator's list permits, or ``None`` without a list.

    A list that is set never reads as "no list": whoever wrote something
    there meant to restrict, and only listed names are permitted from then
    on. An entry that cannot be used --
    no plain variable name, or a setting of the server itself -- is left out,
    so an unreadable list permits less, never more. The start refuses such
    an entry with a message (:func:`check_secret_refs_list`); this reading
    keeps a process that runs anyway on the safe side.

    :returns: ``None`` when there is no list (the naming rule decides);
        otherwise exactly the usable names, possibly none.
    """

    entries = _secret_ref_entries()
    if entries is None:
        return None
    return frozenset(
        entry
        for entry in entries
        if _VARIABLE_NAME.fullmatch(entry) is not None and not _is_server_setting(entry)
    )


def _not_a_variable_name(entry: str) -> str:
    """Say what keeps ``entry`` from being a variable name, without repeating it.

    The entry itself is not quoted: a list of secret *references* is an easy
    place to paste a secret *value* by mistake, and a start message ends up
    in the log. One character is enough to find the place.

    :param entry: a non-empty entry that is no plain variable name.
    :returns: ``"it starts with a digit"`` or ``"it contains '<char>'"`` for
        the first character that is no letter, digit or underscore.
    """

    for char in entry:
        if not (char.isascii() and (char.isalnum() or char == "_")):
            return f"it contains {char!r}"
    # Only letters, digits and underscores, yet no name: the first is a digit.
    return "it starts with a digit"


def check_secret_refs_list() -> None:
    """Refuse an unreadable ``PROCWORKS_SECRET_REFS`` at the start.

    A missing or empty variable means "no list" and passes. Anything else
    must be a comma-separated list in which **every** entry is a plain
    variable name (letters, digits, underscores, not starting with a digit)
    that is not a setting of the server itself, and that names at least one
    variable. A trailing or doubled comma is tolerated.

    :raises ValueError: for the first entry that cannot be used, naming the
        variable, the entry by its position and the rule it breaks: the list
        is set but names no variable (only commas or blanks); an entry is no
        variable name (quotes, a semicolon, a blank, ``=`` ...; the entry itself is
        not repeated, see :func:`_not_a_variable_name`); or an entry names a
        setting of the server (named in the message -- it is a known
        variable name, in upper case).
    """

    entries = _secret_ref_entries()
    if entries is None:
        return
    expected = (
        "Expected the names of the environment variables that hold signing "
        "secrets, separated by commas (letters, digits and underscores, not "
        "starting with a digit) -- or leave it empty, then the naming rule "
        "decides."
    )
    if not entries:
        raise ValueError(
            f"Invalid {_SECRET_REFS_ENV}: it is set but names no variable. {expected}"
        )
    for position, entry in enumerate(entries, start=1):
        where = f"entry {position} of {len(entries)}"
        if _VARIABLE_NAME.fullmatch(entry) is None:
            raise ValueError(
                f"Invalid {_SECRET_REFS_ENV}: {where} is not a variable name "
                f"({_not_a_variable_name(entry)}). {expected}"
            )
        if _is_server_setting(entry):
            raise ValueError(
                f"Invalid {_SECRET_REFS_ENV}: {where} ({entry.upper()}) is a "
                f"setting of the server itself and can never be a signing "
                f"secret. Remove it from the list."
            )


def secret_ref_allowed(secret_ref: str, *, stored: bool = False) -> bool:
    """May ``secret_ref`` be resolved from the environment as a signing secret?

    A reference is a variable *name* that reaches the server through the API
    (webhook subscriptions) or its configuration (push endpoints). It never
    resolves the server's own configuration, and a name newly accepted
    through the API is one meant to be a signing secret.

    The rule, in this order:

    1. A setting of the server itself (:func:`_is_server_setting`) is
       **never** permitted -- new or stored, listed or not.
    2. When the operator set ``PROCWORKS_SECRET_REFS`` (comma-separated,
       exhaustive), exactly the listed names are permitted -- new and stored.
       A list that is set but unreadable is still a list
       (:func:`_listed_secret_refs`): it permits its usable entries, if any,
       and never falls back to 3. and 4.
    3. Without a list, a **new** reference must follow the naming convention
       (``<NAME>_SECRET`` or one of the two namespaces, upper case, a plain
       variable name of at most 128 characters).
    4. Without a list, a **stored** reference (``stored=True``: a
       subscription accepted by an earlier version, or the operator's own
       push-endpoint configuration) is permitted under any other name, so an
       installation that named its secret differently keeps delivering
       signed.

    Read on every call, so a test (or a restart with a new list) takes effect
    without further wiring.

    :param secret_ref: the reference; the empty string means "no secret" and
        is not a reference at all (``False``).
    :param stored: the reference is not newly supplied through the API (see
        4.).
    :returns: whether :func:`_resolve_secret` may read it.
    """

    if not secret_ref or _is_server_setting(secret_ref):
        return False
    listed = _listed_secret_refs()
    if listed is not None:
        return secret_ref in listed
    if stored:
        return True
    return (
        len(secret_ref) <= _SECRET_REF_MAX_LENGTH
        and _SECRET_REF_BY_CONVENTION.fullmatch(secret_ref) is not None
    )


def check_secret_ref(secret_ref: str, *, stored: bool = False) -> None:
    """Refuse a secret reference that may not be resolved.

    :param secret_ref: the reference; empty (no secret asked for) passes.
    :param stored: see :func:`secret_ref_allowed`.
    :raises WebhookError: 422 ``WH.secret-ref`` with
        :data:`SECRET_REF_REFUSED` -- the same answer for every refused name,
        whether or not such a variable exists.
    """

    if secret_ref and not secret_ref_allowed(secret_ref, stored=stored):
        raise WebhookError(SECRET_REF_REFUSED, 422, code="WH.secret-ref")


_BACKOFF_BASE_MS = 2000
_BACKOFF_CAP_MS = 300_000

#: How long a reservation outlasts the delivery timeout. The lease is
#: ``timeout + margin``: a delivery still within its timeout is never taken
#: over, and the margin absorbs clock differences between API processes and
#: the time spent recording the outcome.
_LEASE_MARGIN_S = 60.0

#: ``last_error`` of an entry whose final attempt was abandoned (its
#: dispatcher never recorded an outcome before the lease ran out). Whether the
#: receiver got it is unknown; it is not sent again.
ABANDONED_DELIVERY = "delivery abandoned (lease expired)"

#: ``last_error`` of an entry ``DISCARDED`` because its subscription was
#: deleted: nothing more goes to the old target.
SUBSCRIPTION_DELETED = "subscription deleted"


class WebhookError(Exception):
    """A boundary error in the webhook layer, carrying an HTTP status.

    Like :class:`~procworks.validator.ValidationFinding` it stays **language
    neutral**: ``message`` is the unchanged technical basis for logs, tests and
    API users, while ``code`` plus ``params`` let a client word the same fact in
    its own language, so no English sentence reaches a German user interface
    through the webhook preview.
    """

    def __init__(
        self,
        message: str,
        status: int = 422,
        *,
        code: str = "",
        params: dict[str, str] | None = None,
    ) -> None:
        self.message = message
        self.status = status
        self.code = code
        self.params = params or {}
        super().__init__(message)


def _allowed_hosts() -> set[str]:
    raw = os.environ.get(_ALLOWLIST_ENV, "").strip()
    return {h.strip() for h in raw.split(",") if h.strip()}


def _lookup(host: str) -> list[str]:
    """Resolve ``host`` to IP address strings (monkeypatchable seam for tests).

    Literal addresses are returned as-is; names go through ``getaddrinfo``.
    Raises ``OSError`` when the name does not resolve.
    """

    try:
        return [str(ipaddress.ip_address(host))]
    except ValueError:
        pass
    return [str(info[4][0]) for info in socket.getaddrinfo(host, None)]


def _addresses_without_lookup(host: str) -> list[str] | None:
    """The addresses ``host`` stands for where no resolver may be asked.

    Used while outbound connections are locked
    (``PROCWORKS_EGRESS_DENY``): nothing leaves a locked instance, a question
    to a resolver included. Two kinds of host need none:

    * an address literal (IPv4 or IPv6, a zone suffix is ignored) stands for
      itself;
    * ``localhost`` and every name below it (``app.localhost``, with or without
      a trailing dot, any letter case) is the machine itself by definition.

    Everything else is a name -- also a host written as one number
    (``2130706433``) or with fewer than four parts (``127.1``), which only the
    resolver library reads as an address.

    :param host: the host part of a URL, without brackets.
    :returns: the addresses as text, or ``None`` for a name.
    """

    try:
        return [str(ipaddress.ip_address(host.split("%", 1)[0]))]
    except ValueError:
        pass
    name = host.rstrip(".").lower()
    if name == "localhost" or name.endswith(".localhost"):
        return ["127.0.0.1"]
    return None


#: The NAT64 well-known prefix: a translating gateway forwards such an address
#: to the IPv4 address in its last 32 bits.
_NAT64_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")
#: The one range global IPv6 addresses are assigned from. Everything outside is
#: unassigned, internal or a special form -- whatever a later Python version or
#: a local network makes of it.
_GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")
#: The interface part of an ISATAP address: this mark, then an IPv4 address in
#: the last 32 bits. A tunnel endpoint delivers to exactly that address. The
#: second form has the "globally unique" bit set.
_ISATAP_MARKS = (0x0000_5EFE, 0x0200_5EFE)


def _carried_ipv4(ip: ipaddress.IPv6Address) -> list[ipaddress.IPv4Address]:
    """The IPv4 addresses a global IPv6 address leads to by its very form.

    Covers the forms inside ``2000::/3``: 6to4 (``2002:a.b.c.d::``), Teredo
    (server and client) and ISATAP (``...:0:5efe:a.b.c.d``). A gateway that
    knows the form hands the packet to the IPv4 address, not to an IPv6 host.
    An ordinary address yields nothing.
    """

    carried: list[ipaddress.IPv4Address] = []
    if ip.sixtofour is not None:
        carried.append(ip.sixtofour)
    if ip.teredo is not None:
        carried.extend(ip.teredo)
    if (int(ip) >> 32) & 0xFFFF_FFFF in _ISATAP_MARKS:
        carried.append(ipaddress.IPv4Address(int(ip) & 0xFFFF_FFFF))
    return carried


def _is_public(address: str) -> bool:
    """Whether ``address`` is a globally routable address (SSRF rule I6).

    The rule names what is public, not what is internal: an IPv6 address must
    lie in the assigned range ``2000::/3`` **and** every IPv4 address it
    carries (:func:`_carried_ipv4`) must be public itself. Whatever nobody
    thought of -- an unassigned range, the old site-local addresses, an
    IPv4-translated ``::ffff:0:a.b.c.d``, a network's local NAT64 prefix, the
    IPv4-compatible ``::/96`` -- is therefore internal.

    Two forms outside that range stand for an IPv4 address and nothing else;
    they are judged by it alone:

    * IPv4-mapped (``::ffff:a.b.c.d``) -- whether ``ipaddress`` unwraps it on
      its own depends on the Python version, so it is done explicitly;
    * the NAT64 prefix ``64:ff9b::/96`` (last 32 bits). Around a public
      address it stays public: that is how an IPv6-only network reaches an
      IPv4-only receiver.

    On top, ``is_global`` must hold; it is False for every
    special-purpose range at once: private, loopback, link-local (cloud
    metadata ``169.254.169.254``), carrier-grade NAT ``100.64/10``, reserved,
    multicast and unspecified.

    :param address: an IP address as text; a zone suffix (``%eth0``) is
        ignored.
    :returns: ``True`` only for a globally routable, non-multicast address;
        ``False`` also for text that is no address. A NAT64 prefix other than
        the well-known one (a network's own) cannot be recognised here.
    """

    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64_PREFIX:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip not in _GLOBAL_UNICAST:
            return False
        elif not all(_is_public(str(inner)) for inner in _carried_ipv4(ip)):
            return False
    return bool(ip.is_global) and not ip.is_multicast


@dataclass(frozen=True)
class PinnedTarget:
    """A delivery target whose address was checked *and* is used for the call.

    ``path`` is as it is sent, the query included. ``ip`` is the address the
    policy approved; the connection goes to exactly that address, while
    ``host`` stays the name for the ``Host`` header and for TLS (SNI +
    certificate check). Checking one resolution and connecting after a second
    one is the DNS-rebinding gap this closes.
    """

    scheme: str
    host: str
    port: int
    path: str
    ip: str


def _unresolvable(host: str) -> WebhookError:
    """The refusal for a target host without any address (``WH.no-resolve``).

    Raised by :func:`resolve_target` both when the lookup fails and when it
    returns nothing -- one wording for one fact.
    """

    return WebhookError(
        f"webhook host '{host}' does not resolve",
        422,
        code="WH.no-resolve",
        params={"host": host},
    )


def resolve_target(
    url: str,
    *,
    allow_internal: bool = False,
    pin: bool = True,
    honour_lockdown: bool = True,
) -> PinnedTarget:
    """Validate a webhook/push target against the SSRF policy and pin its address.

    Rule I6. Order: hard egress lockdown (``PROCWORKS_EGRESS_DENY`` -> 403),
    an address that can be read at all (:func:`procworks.web_address.read_address`,
    ``WH.unreadable-address`` -- the same answer on a locked instance's dry
    run, since reading asks nobody), scheme ``http``/``https`` (only ``https`` under
    ``PROCWORKS_EGRESS_REQUIRE_HTTPS``, ``WH.https-required`` -- for every
    target, also a trusted or allow-listed one), a host. Then the name is
    resolved **once**:

    * ``allow_internal`` (trusted, server-configured push targets) or a host on
      ``PROCWORKS_WEBHOOK_ALLOWLIST``: any address is accepted -- the operator
      vouched for it -- but it is still pinned.
    * With an allow-list configured and the host not on it: refused.
    * Otherwise every resolved address must be public (:func:`_is_public`).

    Called when a subscription is created **and again at every delivery**
    (:meth:`OutboxDispatcher._deliver`): a name that resolved to a public
    address yesterday may resolve to an internal one today.

    ``pin=False`` (configuration time only) skips the lookup for a *trusted*
    host -- the verdict does not depend on it, and a transient DNS outage must
    not block configuring an allow-listed endpoint. The returned ``ip`` is then
    empty and must not be used to connect. Untrusted hosts are always resolved,
    because their verdict is the resolution.

    ``honour_lockdown=False`` is only for :func:`preview_delivery`, which sends
    nothing and reports the lockdown separately -- a real delivery always
    honours it.

    **Under the lockdown no name is resolved, whatever the flags.** With
    ``honour_lockdown`` the call ends before anything else; without it the
    dry run still judges what it can judge without asking anyone
    (:func:`_addresses_without_lookup`: an address literal, ``localhost``),
    takes a trusted host as it is (``ip`` empty, as with ``pin=False``) and
    reports every other name as not judged (403 ``WH.lookup-locked``, the same
    answer for every name).

    Raises :class:`WebhookError` (403 lockdown, 422 policy).
    """

    locked = _egress_denied()
    if honour_lockdown and locked:
        raise WebhookError(
            "outbound webhook/push delivery is disabled on this instance",
            403,
            code="WH.egress-locked",
        )
    try:
        parsed = read_address(url)
    except UnreadableAddress as exc:
        raise WebhookError(
            f"webhook url cannot be read: {exc}", 422, code="WH.unreadable-address"
        ) from None
    if parsed.scheme not in ("http", "https"):
        raise WebhookError(
            f"webhook url scheme '{parsed.scheme}' is not allowed",
            422,
            code="WH.scheme",
            params={"scheme": parsed.scheme},
        )
    if parsed.scheme == "http" and _https_required():
        raise WebhookError(
            "webhook url must use https on this instance",
            422,
            code="WH.https-required",
        )
    host = parsed.host
    if not host:
        raise WebhookError("webhook url has no host", 422, code="WH.no-host")
    if parsed.credentials:
        raise WebhookError(
            "webhook url must not carry credentials", 422, code="WH.credentials"
        )
    if parsed.port_problem:
        raise WebhookError(
            f"webhook url has an invalid port: {parsed.port_problem}", 422, code="WH.port"
        )
    # Only a *missing* port means the scheme's default. ``:0`` (or ``:00``) is
    # no usable port; ``parsed.port or default`` used to turn it silently into
    # 80/443, so the delivery would have gone to a different target than the
    # one configured. ``:080`` is port 80 and stays valid.
    if parsed.port == 0:
        raise WebhookError("webhook url has an invalid port: 0", 422, code="WH.port")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query

    allow = _allowed_hosts()
    trusted = allow_internal or host in allow
    if not trusted and allow:
        raise WebhookError(
            f"webhook host '{host}' is not in the allow-list",
            422,
            code="WH.not-allow-listed",
            params={"host": host},
        )
    if trusted and not pin:
        return PinnedTarget(scheme=parsed.scheme, host=host, port=port, path=path, ip="")
    if locked:
        # Only the dry run gets here. Nothing leaves a locked instance -- a
        # question to a resolver included.
        known = _addresses_without_lookup(host)
        if known is None:
            if trusted:
                return PinnedTarget(
                    scheme=parsed.scheme, host=host, port=port, path=path, ip=""
                )
            raise WebhookError(
                f"webhook host '{host}' is not resolved while outbound connections "
                "are disabled on this instance",
                403,
                code="WH.lookup-locked",
                params={"host": host},
            )
        addresses = known
    else:
        try:
            addresses = _lookup(host)
        except OSError as exc:
            raise _unresolvable(host) from exc
    if not addresses:
        raise _unresolvable(host)
    if not trusted and not all(_is_public(a) for a in addresses):
        raise WebhookError(
            f"webhook host '{host}' resolves to an internal address",
            422,
            code="WH.internal-address",
            params={"host": host},
        )
    return PinnedTarget(scheme=parsed.scheme, host=host, port=port, path=path, ip=addresses[0])


def assert_url_allowed(url: str, *, allow_internal: bool = False) -> None:
    """Validate a webhook/push target against the SSRF policy (rule I6).

    Thin wrapper around :func:`resolve_target` for callers that only need the
    verdict (subscription creation, push-endpoint registration).
    """

    resolve_target(url, allow_internal=allow_internal, pin=False)


def build_request(
    delivery_id: str,
    event_type: str,
    payload: dict[str, object],
    timestamp: float,
    secret: str | None,
) -> tuple[bytes, dict[str, str]]:
    """Body and headers of one delivery -- the ONE place that shapes them.

    Shared by the real delivery and :func:`preview_delivery`, so a preview
    shows the body and headers a receiver would get. The body is canonical
    JSON (sorted keys); the ``X-ProcWorks-Signature`` header is present only
    when a secret is passed -- the preview passes none and shows a placeholder
    in its place.
    """

    body = json.dumps(
        {
            "delivery_id": delivery_id,
            "event": event_type,
            "data": payload,
            "timestamp": timestamp,
        },
        sort_keys=True,
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-ProcWorks-Event": event_type,
        "X-ProcWorks-Delivery": delivery_id,
    }
    if secret:
        headers["X-ProcWorks-Signature"] = sign_body(secret, body)
    return body, headers


@dataclass(frozen=True)
class CheckedSubscription:
    """A new webhook subscription whose events and target passed the checks.

    Only :meth:`OutboxDispatcher.check_subscription` makes one, and
    :meth:`OutboxDispatcher.add_subscription` stores nothing else -- so the
    check (with its possibly slow name lookup) and the storing can run apart
    without a way to store an unchecked subscription through the dispatcher.

    :ivar subscription: the subscription, with its new id.
    """

    subscription: WebhookSubscription


@dataclass(frozen=True)
class DeliveryPreview:
    """What a delivery to ``url`` would look like -- nothing is sent.

    ``allowed``/``reason`` is the SSRF verdict (rule I6) exactly as a real
    delivery would reach it, ``resolved_address`` the address it would pin.
    ``egress_locked`` reports ``PROCWORKS_EGRESS_DENY`` separately: in a locked
    instance (public demo) the verdict is still shown, but ``would_send`` is
    False. A locked instance resolves no name: a target given as an address
    (or ``localhost``) is judged as always, a target given by name is **not
    judged** -- ``allowed`` is False and ``reason_code`` is
    ``WH.lookup-locked``, for every name alike; a host on the allow-list is
    allowed with an empty ``resolved_address``. ``signed`` tells whether the
    secret reference resolved; the
    ``X-ProcWorks-Signature`` header then carries
    :data:`SIGNATURE_PLACEHOLDER`: a signature made with the real secret
    leaves the server only in a delivery that is actually sent.

    ``reason_code``/``reason_params`` carry the same refusal in the language
    neutral form (see :class:`WebhookError`), so a client can word it itself;
    ``reason`` stays the unchanged technical sentence.

    ``resolved_port`` is the port the delivery would connect to -- the default
    (443/80) when the URL names none, ``:080`` read as 80 -- and ``0`` when the
    target is refused (there is no port to show then).

    ``secret_ref`` echoes the requested reference and ``secret_known`` says
    whether the server has it (a variable that is set but empty is no secret).
    Without those two, "not signed" was a dead end:
    a modeller typed the suggested name, saw no signature and could not tell an
    unset server-side secret from a feature that does not work. An empty ``secret_ref`` simply
    means none was asked for -- then ``secret_known`` is False without anything being wrong.
    Only a permitted reference (:func:`secret_ref_allowed`) is ever looked up,
    so ``secret_known`` says nothing about any other variable.
    """

    allowed: bool
    reason: str
    resolved_address: str
    egress_locked: bool
    would_send: bool
    signed: bool
    headers: dict[str, str]
    body: str
    reason_code: str = ""
    reason_params: dict[str, str] = field(default_factory=dict)
    secret_ref: str = ""
    secret_known: bool = False
    resolved_port: int = 0


#: Example payloads per event for the preview (same shape as the real events).
_PREVIEW_PAYLOADS: dict[str, dict[str, object]] = {
    "instance.started": {"instance_id": "instance_42", "schema_id": "schema_7",
                         "schema_version": 1, "state": "RUNNING"},
    "instance.completed": {"instance_id": "instance_42", "schema_id": "schema_7",
                           "schema_version": 1, "state": "COMPLETED"},
    "task.ready": {"instance_id": "instance_42", "node_id": "act_pruefen",
                   "label": "Antrag prüfen"},
    "task.completed": {"instance_id": "instance_42", "node_id": "act_pruefen",
                       "label": "Antrag prüfen"},
    "task.incident": {"instance_id": "instance_42", "node_id": "act_export",
                      "message": "ERP nicht erreichbar"},
}


def preview_delivery(
    url: str, event_type: str, secret_ref: str, *, now: float | None = None
) -> DeliveryPreview:
    """Dry run of a webhook delivery: verdict, headers, body. Sends nothing.

    A diagnostic for integrators (what will my receiver get, is the secret
    known to the server?) and the way to *show* the SSRF rule where outbound
    traffic is locked: an internal target is refused with the same message a
    real delivery would produce. Only the policy check runs; no connection is
    opened. The check resolves the host name -- except on a locked instance,
    where no name is resolved and a target given by name is reported as not
    judged (see :class:`DeliveryPreview`).

    The signature is **not** computed: with a known secret the header shows
    :data:`SIGNATURE_PLACEHOLDER`. A signature made with the real secret
    leaves the server only in a delivery that is actually sent.

    :param url: the target URL.
    :param event_type: the event to show an example payload for.
    :param secret_ref: the signing-secret reference (may be empty).
    :param now: the timestamp of the shown body (default: the current time).
    :returns: the preview.
    :raises WebhookError: 422 ``WH.secret-ref`` for a reference that may not
        be resolved (:func:`check_secret_ref`) -- before anything is looked
        up, the target's name included.
    """

    check_secret_ref(secret_ref)
    code, params = "", {}
    try:
        target = resolve_target(url, honour_lockdown=False)
        allowed, reason, address, port = True, "", target.ip, target.port
    except WebhookError as exc:
        allowed, reason, address, port = False, exc.message, "", 0
        code, params = exc.code, exc.params
    locked = _egress_denied()
    secret = _resolve_secret(secret_ref)
    payload = _PREVIEW_PAYLOADS.get(event_type, {"message": "ProcWorks webhook test"})
    body, headers = build_request(
        "preview", event_type, payload, time.time() if now is None else now, None
    )
    if secret:
        headers["X-ProcWorks-Signature"] = SIGNATURE_PLACEHOLDER
    return DeliveryPreview(
        allowed=allowed,
        reason=reason,
        resolved_address=address,
        resolved_port=port,
        egress_locked=locked,
        would_send=allowed and not locked,
        signed=bool(secret),
        headers=headers,
        body=body.decode("utf-8"),
        reason_code=code,
        reason_params=params,
        secret_ref=secret_ref,
        secret_known=bool(secret),
    )


def sign_body(secret: str, body: bytes) -> str:
    """Return the ``sha256=<hex>`` HMAC signature of ``body`` with ``secret``."""

    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _resolve_secret(secret_ref: str, *, stored: bool = False) -> str | None:
    """Resolve a signing-secret reference from the environment.

    The one place that turns a reference into a value -- for subscriptions,
    pushes and the preview alike.

    :param secret_ref: the reference; empty means "no secret".
    :param stored: the reference is a stored one (a delivery), not one newly
        supplied through the API -- see :func:`secret_ref_allowed`.
    :returns: the value, or ``None`` when no secret was asked for or the
        variable is not set.
    :raises WebhookError: 422 ``WH.secret-ref`` when the reference may not be
        resolved. Nothing is read then -- a caller must not fall back to
        "unsigned".
    """

    if not secret_ref:
        return None
    check_secret_ref(secret_ref, stored=stored)
    return os.environ.get(secret_ref)


#: References already reported by :func:`note_missing_secret` in this process.
#: Holds stored references only, so it stays as small as their number.
_missing_noted: set[str] = set()
_missing_lock = threading.Lock()


def note_missing_secret(secret_ref: str, *, push_endpoint: str | None = None) -> None:
    """Say once in the log that deliveries naming ``secret_ref`` go out unsigned.

    A permitted reference whose variable is not set (or empty) does not stop a
    delivery: it goes out without a signature. That is never silent -- the
    start reports it for the references it reads anyway, and a delivery for
    any other. At most one line per reference and process, whoever comes first
    -- and one per push endpoint when the configuration is read.

    A subscription's reference was checked as a name when it was stored, and
    the line repeats it. A push endpoint is configured by the operator, where
    the secret itself may have been entered instead of the name of its
    variable; the line names the endpoint and never what is entered.

    :param secret_ref: the reference of a stored subscription or a configured
        push endpoint. Nothing is logged for an empty one (no signature was
        asked for), for one whose variable is set, and for one that may not be
        resolved (it is never delivered, and reported as that). The name is
        logged quoted and bounded, never a value.
    :param push_endpoint: ``None`` for a subscription; the name of the push
        endpoint while the configuration is read; empty for a push that goes
        out, which no longer knows the name.
    """

    try:
        if not secret_ref or _resolve_secret(secret_ref, stored=True):
            return
    except WebhookError:
        return
    pushed = f"push:{secret_ref}"
    with _missing_lock:
        noted = secret_ref in _missing_noted or (
            push_endpoint is not None and pushed in _missing_noted
        )
        _missing_noted.add(secret_ref if push_endpoint is None else pushed)
    if noted and not push_endpoint:
        return
    if push_endpoint is not None:
        logger.warning(
            "push endpoint %s: the variable its 'secret_ref' names is not set on this "
            "server, so its pushes go out WITHOUT a signature and the tool cannot check "
            "where they come from. 'secret_ref' holds the name of a variable, never the "
            "secret itself. Make that variable available to the API server and restart it.",
            log_safe(push_endpoint) if push_endpoint else "of a step",
        )
        return
    logger.warning(
        "the signing secret %s is not set on this server: webhook and push "
        "deliveries that name it go out WITHOUT a signature, and their receivers "
        "cannot check where they come from. Make the variable available to the "
        "API server and restart it.",
        log_safe(secret_ref),
    )


def _backoff_ms(attempts: int) -> float:
    return float(min(_BACKOFF_BASE_MS * (2 ** max(0, attempts - 1)), _BACKOFF_CAP_MS))


#: Environment variable naming the push-endpoint source (a JSON file path or
#: inline JSON object mapping ``endpoint_ref`` -> ``{"url": ..., "secret_ref"?}``).
_PUSH_ENDPOINTS_ENV = "PROCWORKS_PUSH_ENDPOINTS"


class PushEndpointError(Exception):
    """A boundary error resolving an ``HTTP_PUSH`` endpoint reference."""

    def __init__(self, message: str, status: int = 404) -> None:
        self.message = message
        self.status = status
        super().__init__(message)


@dataclass(frozen=True)
class PushTarget:
    """A resolved push destination for an ``HTTP_PUSH`` activity binding.

    ``url`` is the concrete tool endpoint; ``secret_ref`` (optional) names the
    HMAC signing secret in the environment. Both live server-side only -- the
    schema's ``ServiceBinding.endpoint_ref`` is just the logical reference, so
    no URL or secret is ever stored in the model (rules I4/I6).
    """

    url: str
    secret_ref: str = ""


class PushEndpointRegistry:
    """Maps a logical ``endpoint_ref`` to a concrete, trusted push target.

    The registry is populated server-side (from ``PROCWORKS_PUSH_ENDPOINTS`` or
    programmatically). Keeping the mapping out of the schema lets the same model
    run against different tool endpoints per environment without edits.
    """

    def __init__(self) -> None:
        self._targets: dict[str, PushTarget] = {}

    def register(self, endpoint_ref: str, url: str, secret_ref: str = "") -> None:
        """Add or replace the target for ``endpoint_ref``."""

        self._targets[endpoint_ref] = PushTarget(url=url, secret_ref=secret_ref)

    def has(self, endpoint_ref: str) -> bool:
        return endpoint_ref in self._targets

    def refs(self) -> list[str]:
        """Return the configured endpoint references (never any URL/secret)."""

        return sorted(self._targets)

    def resolve(self, endpoint_ref: str) -> PushTarget:
        """Return the target for ``endpoint_ref`` or raise a 404 boundary error."""

        target = self._targets.get(endpoint_ref)
        if target is None:
            raise PushEndpointError(
                f"push endpoint '{endpoint_ref}' is not configured", 404
            )
        return target


def build_push_endpoint_registry() -> PushEndpointRegistry:
    """Build the registry from ``PROCWORKS_PUSH_ENDPOINTS`` (file path or JSON).

    Returns an empty registry when the variable is unset, so ``HTTP_PUSH`` is
    simply inactive by default. The source is a JSON object mapping each
    ``endpoint_ref`` to ``{"url": ..., "secret_ref"?: ...}``.

    Each URL is checked once here with the delivery's own shape rules (scheme,
    host, no credentials, valid port -- :func:`resolve_target` as for a trusted
    target, without a lookup and regardless of the egress lockdown). A URL
    that cannot be read at all ends the start: nothing could be sent to it,
    and what the operator meant is unknown. A readable one
    that can never be delivered (e.g. port ``0``) is **reported** as a warning
    naming the ``endpoint_ref`` and the reason code -- never the URL, which
    may carry a token in its path -- so the operator learns of it at start
    instead of at the first failed push. It stays registered: refusing it
    here would change the start of an existing installation, and every
    delivery refuses it anyway. The same holds for a ``secret_ref`` that may
    not be resolved -- a setting of the server itself, or a name missing from
    the operator's ``PROCWORKS_SECRET_REFS`` (:func:`secret_ref_allowed` for a
    stored reference; the naming convention does not apply to the operator's
    own configuration): reported with the ``endpoint_ref`` and
    ``WH.secret-ref``, and no push to it goes out. A permitted ``secret_ref``
    whose variable is not set is reported by :func:`note_missing_secret`,
    with the ``endpoint_ref`` and without what is entered.

    :raises PushEndpointError: the setting is no JSON object of endpoints, or
        an address cannot be read; the message names the setting, the
        ``endpoint_ref`` and the reason. Nothing of the address is in it or
        in an error chained to it.
    """

    registry = PushEndpointRegistry()
    raw = os.environ.get(_PUSH_ENDPOINTS_ENV, "").strip()
    if not raw:
        return registry
    try:
        data = read_json(_PUSH_ENDPOINTS_ENV, raw)
    except ValueError as exc:
        raise PushEndpointError(str(exc), 422) from None
    if not isinstance(data, dict):
        raise PushEndpointError(
            f"{_PUSH_ENDPOINTS_ENV} must be a JSON object of endpoint references", 422
        )
    for endpoint_ref, spec in data.items():
        if not isinstance(spec, dict) or "url" not in spec:
            raise PushEndpointError(
                f"{_PUSH_ENDPOINTS_ENV}: push endpoint '{endpoint_ref}' must be an "
                "object with a 'url'",
                422,
            )
        url = str(spec["url"])
        try:
            read_address(url)
        except UnreadableAddress as exc:
            raise PushEndpointError(
                f"{_PUSH_ENDPOINTS_ENV}: the address of push endpoint "
                f"'{endpoint_ref}' cannot be read: {exc}. Expected https://<host>/...",
                422,
            ) from None
        registry.register(str(endpoint_ref), url, str(spec.get("secret_ref", "")))
        try:
            resolve_target(url, allow_internal=True, pin=False, honour_lockdown=False)
        except WebhookError as exc:
            logger.warning(
                "push endpoint '%s' can never be delivered (%s)", endpoint_ref, exc.code
            )
        secret_ref = str(spec.get("secret_ref", ""))
        if secret_ref and not secret_ref_allowed(secret_ref, stored=True):
            logger.warning(
                "push endpoint '%s' can never be delivered (WH.secret-ref): %s",
                endpoint_ref,
                SECRET_REF_REFUSED,
            )
        note_missing_secret(secret_ref, push_endpoint=str(endpoint_ref))
    return registry


class Transport(Protocol):
    """Minimal HTTP POST transport so the dispatcher is testable without I/O."""

    def post(
        self, url: str, body: bytes, headers: dict[str, str], timeout: float
    ) -> int:
        """Deliver ``body`` to ``url`` and return the HTTP status code."""
        ...


#: Upper bound for reading a receiver's response body (the status is all we use).
_MAX_RESPONSE_BYTES = 64 * 1024


class UrllibTransport:
    """Default stdlib transport (no extra runtime dependency), SSRF-hardened.

    Two properties the former ``urllib.urlopen`` implementation lacked:

    * **Pinned address.** It connects to the address the policy approved
      (:class:`PinnedTarget`), never to a fresh resolution of the name.
    * **No redirects.** ``http.client`` does not follow them; a 3xx is returned
      as the delivery status (and counts as a failed delivery). A redirect from
      a public endpoint to an internal one therefore goes nowhere.

    TLS verifies the certificate against the *host name* (SNI), not the IP, so
    pinning does not weaken HTTPS. The name is kept for compatibility; the
    class is exported as the default transport.
    """

    def post_pinned(
        self, target: PinnedTarget, body: bytes, headers: dict[str, str], timeout: float
    ) -> int:
        """POST ``body`` to the pinned address of ``target``; return the status.

        ``timeout`` is the **total** time limit of the delivery -- connect, TLS,
        sending, status, headers and the (bounded) body together
        (:class:`procworks.deadline.Deadline`), not only of each socket
        operation. A receiver that answers drop by drop is cut off when it is
        reached, so a delivery always ends within its reservation (time limit
        plus :data:`_LEASE_MARGIN_S`) and is never taken over while it runs.

        :raises TimeoutError: the total time limit was reached.
        :raises OSError: connection errors (refused, reset ...).
        """

        with Deadline(timeout) as deadline:
            raw = socket.create_connection(
                (target.ip, target.port), timeout=deadline.remaining()
            )
            deadline.watch(raw)
            conn: http.client.HTTPConnection
            try:
                if target.scheme == "https":
                    context = ssl.create_default_context()
                    sock: socket.socket = context.wrap_socket(raw, server_hostname=target.host)
                    deadline.watch(sock)  # the wrapper took over the descriptor
                    conn = http.client.HTTPSConnection(target.host, target.port, timeout=timeout)
                else:
                    sock = raw
                    conn = http.client.HTTPConnection(target.host, target.port, timeout=timeout)
            except OSError as exc:
                raw.close()
                deadline.raise_if_expired(exc)
                raise
            conn.sock = sock  # already connected to the pinned address
            try:
                status = self._exchange(conn, target, body, headers)
                # A body cut off by the deadline may read as complete (the
                # client returns what arrived): the attempt still failed.
                deadline.raise_if_expired()
                return status
            except (OSError, http.client.HTTPException) as exc:
                deadline.raise_if_expired(exc)
                raise
            finally:
                conn.close()

    @staticmethod
    def _exchange(
        conn: http.client.HTTPConnection,
        target: PinnedTarget,
        body: bytes,
        headers: dict[str, str],
    ) -> int:
        """Send the request on the connected ``conn`` and read the status.

        :returns: the HTTP status code.
        """

        default_port = 443 if target.scheme == "https" else 80
        # Brackets for IPv6; a header carries a name in any script as the DNS does.
        host_name = f"[{target.host}]" if ":" in target.host else ascii_host(target.host)
        port_suffix = "" if target.port == default_port else f":{target.port}"
        host_header = host_name + port_suffix
        conn.putrequest("POST", target.path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", host_header)
        for name, value in headers.items():
            conn.putheader(name, value)
        conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        # Only the status matters. Read at most a small, bounded amount so a
        # hostile receiver cannot tie up memory with an endless body; the
        # connection is closed right after (no keep-alive reuse).
        resp.read(_MAX_RESPONSE_BYTES)
        return int(resp.status)

    def post(
        self, url: str, body: bytes, headers: dict[str, str], timeout: float
    ) -> int:
        """Compatibility entry point: resolve with the strict policy, then pin."""

        return self.post_pinned(resolve_target(url), body, headers, timeout)


def _new_entry(
    subscription_id: str,
    event_type: str,
    url: str,
    payload: dict[str, object],
    *,
    max_attempts: int,
    now: float,
    secret_ref: str = "",
) -> OutboxEntry:
    """A fresh, immediately due ``PENDING`` outbox entry.

    The one place the three enqueue paths of :class:`OutboxDispatcher`
    (subscription event, test ping, subscription-less push) build an entry, so
    each gets its own entry id and its own ``delivery_id`` -- the idempotency
    token a receiver de-duplicates on.

    :param subscription_id: owning subscription, ``""`` for a push (which also
        selects the relaxed, admin-trusted SSRF policy at delivery).
    :param event_type: the domain event (or ``webhook.test``).
    :param url: the delivery target.
    :param payload: the event data.
    :param max_attempts: attempt budget before the entry becomes ``DEAD``.
    :param now: creation time, also the first attempt time.
    :param secret_ref: signing secret reference; only a push carries its own,
        a subscription entry signs with the subscription's secret.
    :returns: the entry (not yet stored).
    """

    return OutboxEntry(
        id=f"ob_{uuid.uuid4().hex}",
        subscription_id=subscription_id,
        event_type=event_type,
        delivery_id=uuid.uuid4().hex,
        url=url,
        payload=payload,
        max_attempts=max_attempts,
        next_attempt_at=now,
        created_at=now,
        secret_ref=secret_ref,
    )


class OutboxDispatcher:
    """Owns subscriptions and the durable delivery of domain events."""

    def __init__(
        self,
        store: WebhookStore,
        *,
        transport: Transport | None = None,
        now: Callable[[], float] | None = None,
        max_attempts: int = 5,
        timeout_s: float = 5.0,
        circuit_threshold: int = 5,
        circuit_cooldown_s: float = 60.0,
    ) -> None:
        self._store = store
        self._transport: Transport = transport or UrllibTransport()
        self._now = now or time.time
        self._max_attempts = max_attempts
        self._timeout_s = timeout_s
        self._circuit_threshold = circuit_threshold
        self._circuit_cooldown_s = circuit_cooldown_s
        #: host -> (consecutive failures, open-until timestamp)
        self._circuit: dict[str, tuple[int, float]] = {}

    # -- subscriptions -----------------------------------------------------

    def subscribe(
        self, url: str, events: list[str], secret_ref: str
    ) -> WebhookSubscription:
        """Register a webhook subscription after validating events and URL.

        The same as :meth:`add_subscription` after :meth:`check_subscription`;
        the API calls the two apart, so the name lookup runs outside its unit
        of work.
        """

        return self.add_subscription(self.check_subscription(url, events, secret_ref))

    def check_subscription(
        self, url: str, events: list[str], secret_ref: str
    ) -> CheckedSubscription:
        """Validate a new subscription; stores nothing.

        The events first (no lookup for a request that names none or an
        unknown one), then the secret reference, then the target against the
        SSRF policy -- which resolves the host name and can therefore take as
        long as the resolver does.

        :param url: the target URL.
        :param events: the subscribed events; at least one, all known.
        :param secret_ref: the name of the signing secret (may be empty).
        :returns: the subscription to store with :meth:`add_subscription`.
        :raises WebhookError: 422 for unknown or missing events, for a secret
            reference that may not be resolved (``WH.secret-ref``), or with
            the code of the refused target (``WH.internal-address`` ...).
        """

        unknown = sorted(set(events) - WEBHOOK_EVENTS)
        if not events or unknown:
            raise WebhookError(f"unknown webhook events: {unknown or 'none given'}", 422)
        check_secret_ref(secret_ref)
        assert_url_allowed(url)
        return CheckedSubscription(
            WebhookSubscription(
                id=f"wh_{uuid.uuid4().hex}", url=url, events=list(events),
                secret_ref=secret_ref,
            )
        )

    def add_subscription(self, checked: CheckedSubscription) -> WebhookSubscription:
        """Store a subscription that passed :meth:`check_subscription`.

        Fast (no lookup). A delivery checks and pins its target again anyway,
        so a name that resolves differently later is still refused then.

        :param checked: the checked subscription.
        :returns: the stored subscription.
        """

        return self._store.put_subscription(checked.subscription)

    def list_subscriptions(self) -> list[WebhookSubscription]:
        return self._store.list_subscriptions()

    def get_subscription(self, subscription_id: str) -> WebhookSubscription | None:
        return self._store.get_subscription(subscription_id)

    def unsubscribe(self, subscription_id: str) -> None:
        """Delete a subscription and discard its open outbox entries.

        Every entry of the subscription that could still be delivered
        (``PENDING``/``FAILED``, also one waiting for its back-off or reserved
        right now) becomes ``DISCARDED`` with :data:`SUBSCRIPTION_DELETED` --
        before, they were delivered on to the removed target (unsigned, the
        secret came from the subscription). A delivery that is under way at
        this moment cannot be recalled: it completes once, its outcome is not
        recorded over the discard (:meth:`WebhookStore.finish_entry` is
        refused) and it is never attempted again. Delivered and dead entries
        keep their state (the delivery log stays).

        :param subscription_id: the subscription.
        :raises WebhookError: 404 when it does not exist.
        """

        if self._store.get_subscription(subscription_id) is None:
            raise WebhookError(f"subscription '{subscription_id}' not found", 404)
        self._store.delete_subscription(subscription_id)
        now = self._now()
        for entry in self._store.list_entries():
            if entry.subscription_id == subscription_id and entry.state in DUE_OUTBOX_STATES:
                self._store.discard_entry(entry.id, now=now, reason=SUBSCRIPTION_DELETED)

    def deliveries(self, subscription_id: str) -> list[WebhookDelivery]:
        return self._store.list_deliveries(subscription_id)

    # -- emit / dispatch ---------------------------------------------------

    def emit(self, event_type: str, payload: dict[str, object]) -> list[OutboxEntry]:
        """Enqueue ``event_type`` for every active matching subscription."""

        now = self._now()
        created: list[OutboxEntry] = []
        for sub in self._store.list_subscriptions():
            if not sub.active or event_type not in sub.events:
                continue
            entry = _new_entry(
                sub.id, event_type, sub.url, payload, max_attempts=self._max_attempts, now=now
            )
            self._store.put_entry(entry)
            created.append(entry)
        return created

    def dispatch_pending(self) -> int:
        """Deliver every due outbox entry this dispatcher can reserve.

        Runs after every commit, in every request and API process, so several
        dispatches overlap. Each due entry is therefore first **reserved**
        (:meth:`WebhookStore.claim_entry`: the attempt is counted and the
        entry is not due again before the end of a lease of the delivery
        timeout plus :data:`_LEASE_MARGIN_S`); only the dispatcher whose
        reservation was stored delivers it, the others skip it. The outcome
        is recorded only while the lease is still held
        (:meth:`WebhookStore.finish_entry`).

        An entry whose reservation ran out without an outcome (the process
        died during the delivery) is due again: it is delivered once more with
        the same ``delivery_id`` -- the deliberate at-least-once limit -- or,
        if that was its last attempt, becomes ``DEAD`` with
        :data:`ABANDONED_DELIVERY` without being sent again. A push entry has
        a budget of one attempt, so the outbox never repeats a push.

        Due entries of a host whose circuit breaker is open are skipped
        without being reserved.

        :returns: how many entries were delivered (attempted) by this call.
        """

        now = self._now()
        sent = 0
        for entry in self._store.list_entries():
            if entry.state not in DUE_OUTBOX_STATES or entry.next_attempt_at > now:
                continue
            # The clock is read again per entry: deliveries run one after the
            # other, and a lease counted from the start of a long pass could
            # already have run out when its entry is reached.
            at = max(now, self._now())
            if self._circuit_open(entry.url, at):
                continue
            lease_until = at + self._lease_seconds(None)
            claimed = self._store.claim_entry(entry.id, now=at, lease_until=lease_until)
            if claimed is None:
                continue  # another dispatcher is delivering it, or it is done
            if claimed.attempts > claimed.max_attempts:
                self._bury_abandoned(claimed, at, lease_until)
                continue
            if claimed.subscription_id and self._store.get_subscription(
                claimed.subscription_id
            ) is None:
                # Its subscription is gone (deleted after a request read it,
                # or an entry from before deletions discarded): never send.
                claimed.attempts -= 1  # nothing was attempted
                claimed.state = OutboxState.DISCARDED
                claimed.next_attempt_at = at
                claimed.last_error = SUBSCRIPTION_DELETED
                self._store.finish_entry(claimed, lease_until=lease_until)
                continue
            self._deliver(claimed, at, lease_until=lease_until)
            sent += 1
        return sent

    def test_delivery(self, subscription_id: str) -> WebhookDelivery:
        """Deliver a synthetic ping to one subscription and return the result."""

        sub = self._store.get_subscription(subscription_id)
        if sub is None:
            raise WebhookError(f"subscription '{subscription_id}' not found", 404)
        now = self._now()
        entry = _new_entry(
            sub.id,
            "webhook.test",
            sub.url,
            {"message": "ProcWorks webhook test"},
            max_attempts=1,
            now=now,
        )
        # Stored already reserved: a dispatch running meanwhile leaves it alone.
        lease_until = self._reserve_new(entry, now, None)
        return self._deliver(entry, now, lease_until=lease_until)

    def push(
        self,
        url: str,
        secret_ref: str,
        event_type: str,
        payload: dict[str, object],
        *,
        max_attempts: int = 5,
    ) -> OutboxEntry:
        """Enqueue a subscription-less push to a trusted, server-configured URL.

        Used for the ``HTTP_PUSH`` activity pattern: when an
        automatic step is activated the boundary pushes its input package to the
        bound tool endpoint. Delivery reuses the full outbox machinery (durable
        queue, HMAC signature, back-off retry, circuit breaker, delivery log).
        The target is admin-configured, so the relaxed SSRF check applies
        (scheme + host enforced, private network allowed).
        """

        assert_url_allowed(url, allow_internal=True)
        entry = _new_entry(
            "",
            event_type,
            url,
            payload,
            max_attempts=max_attempts,
            now=self._now(),
            secret_ref=secret_ref,
        )
        return self._store.put_entry(entry)

    def push_once(
        self,
        url: str,
        secret_ref: str,
        event_type: str,
        payload: dict[str, object],
        *,
        timeout_s: float | None = None,
    ) -> WebhookDelivery:
        """Deliver a push **now, exactly once**, and report the outcome.

        The ``HTTP_PUSH`` activity keeps its retry state on the external task
        (budget, back-off, incident), so the outbox must not retry the same
        package behind its back: a late second delivery would carry a callback
        token the task no longer knows. The entry is therefore created with a
        budget of one attempt -- after it, it is ``DELIVERED`` or ``DEAD``,
        never pending -- and the attempt runs at once. It still goes through
        the durable entry, signature, per-delivery target check and delivery
        log. An open circuit breaker counts as a failed attempt without
        contacting the host.

        :param url: the trusted, server-configured target (relaxed SSRF policy).
        :param secret_ref: environment variable holding the signing secret.
        :param event_type: the event name (``task.push``).
        :param payload: the package.
        :param timeout_s: how long the delivery may take (connect and
            response), in seconds -- the step's modelled request timeout.
            ``None`` or a value ``<= 0`` uses the dispatcher's default. A
            delivery that runs out of time is ``ok=False`` like any transport
            error.
        :returns: the delivery record; ``ok`` tells whether the tool accepted it
            (2xx). A transport error or an error status is ``ok=False``.
        :raises WebhookError: the URL fails the basic scheme/host check.
        """

        assert_url_allowed(url, allow_internal=True)
        now = self._now()
        entry = _new_entry(
            "", event_type, url, payload, max_attempts=1, now=now, secret_ref=secret_ref
        )
        # Stored already reserved: a dispatch running during the push (any
        # request that commits meanwhile, also the tool's own report) must
        # not deliver the package a second time. If this process dies
        # mid-push, the entry becomes DEAD after its lease, never re-sent --
        # the task's own retry pushes a new package with a new token.
        lease_until = self._reserve_new(entry, now, timeout_s)
        if self._circuit_open(url, now):
            entry.state = OutboxState.DEAD
            entry.next_attempt_at = now
            entry.last_error = "circuit open"
            self._store.finish_entry(entry, lease_until=lease_until)
            return self._store.put_delivery(
                WebhookDelivery(
                    id=f"dl_{uuid.uuid4().hex}",
                    outbox_id=entry.id,
                    subscription_id="",
                    event_type=event_type,
                    attempt=1,
                    at=now,
                    ok=False,
                    error="circuit open",
                )
            )
        return self._deliver(entry, now, lease_until=lease_until, timeout_s=timeout_s)

    # -- internal ----------------------------------------------------------

    def _lease_seconds(self, timeout_s: float | None) -> float:
        """Length of a reservation: the effective delivery timeout plus margin.

        :param timeout_s: the delivery's own timeout; ``None`` or ``<= 0``
            means the dispatcher's default (as in :meth:`_deliver`).
        :returns: seconds until a reservation without outcome is due again.
        """

        timeout = timeout_s if timeout_s is not None and timeout_s > 0 else self._timeout_s
        return timeout + _LEASE_MARGIN_S

    def _reserve_new(
        self, entry: OutboxEntry, now: float, timeout_s: float | None
    ) -> float:
        """Store a new entry that this dispatcher delivers at once, reserved.

        The entry counts its first attempt and is not due before the end of
        its lease, so no concurrent :meth:`dispatch_pending` picks it up while
        it is being delivered.

        :param entry: the fresh entry (changed in place and stored).
        :param now: the attempt time.
        :param timeout_s: the delivery timeout (for the lease length).
        :returns: the end of the lease, for :meth:`_deliver`.
        """

        lease_until = now + self._lease_seconds(timeout_s)
        entry.attempts = 1
        entry.next_attempt_at = lease_until
        self._store.put_entry(entry)
        return lease_until

    def _bury_abandoned(self, entry: OutboxEntry, now: float, lease_until: float) -> None:
        """Close an entry whose last attempt was abandoned, without sending it.

        Reached when a reservation finds the budget already spent: the
        previous holder counted the final attempt and never recorded its
        outcome. The entry becomes ``DEAD`` with :data:`ABANDONED_DELIVERY`;
        the delivery log notes the abandoned attempt (``ok=False``).

        :param entry: the reserved entry (``attempts`` one past the budget).
        :param now: the current time.
        :param lease_until: the reservation just made.
        """

        entry.attempts = entry.max_attempts
        entry.state = OutboxState.DEAD
        entry.next_attempt_at = now
        entry.last_status = None
        entry.last_error = ABANDONED_DELIVERY
        if not self._store.finish_entry(entry, lease_until=lease_until):
            return
        logger.warning(
            "outbox entry %s (%s) dead-lettered: its last delivery was abandoned",
            entry.id,
            entry.event_type,
        )
        self._store.put_delivery(
            WebhookDelivery(
                id=f"dl_{uuid.uuid4().hex}",
                outbox_id=entry.id,
                subscription_id=entry.subscription_id,
                event_type=entry.event_type,
                attempt=entry.attempts,
                at=now,
                ok=False,
                error=ABANDONED_DELIVERY,
            )
        )

    def _refuse_unsendable(
        self, entry: OutboxEntry, now: float, lease_until: float, reason: str
    ) -> WebhookDelivery:
        """Count a reserved attempt that must not be sent as failed, and say why.

        Used when the signing secret of the entry may not be resolved. The
        entry is **never sent unsigned** instead: that would silently drop
        the protection the receiver relies on. But whether a reference may be
        resolved depends on configuration that is read anew at every attempt
        (the operator's list), so the refusal is a failed attempt like any
        other, not a final verdict: the entry stays ``FAILED`` and is due
        again after the usual back-off; only once its attempt budget is spent
        does it become ``DEAD``. An event emitted while the configuration was
        wrong is thus still delivered, signed, once it has been corrected in
        time.

        Every refused attempt is written to the delivery log with ``reason``,
        and a warning names the entry, its subscription and whether it will
        be tried again (never a secret). The receiver is not contacted and
        its circuit breaker is left alone: the fault is in the configuration,
        not at the host.

        Edge cases: an entry with a budget of one attempt (the test ping, a
        push -- the step of a push keeps its own retries and reports an
        incident) is ``DEAD`` after this one refusal. If the reservation has
        meanwhile run out and been taken over, the newer outcome stands and
        only the delivery log records this attempt.

        :param entry: the reserved entry, its ``attempts`` already counting
            this attempt (changed in place).
        :param now: the attempt time.
        :param lease_until: the reservation held by this dispatcher.
        :param reason: the error text for entry and delivery log.
        :returns: the stored delivery record (``ok=False``).
        """

        given_up = entry.attempts >= entry.max_attempts
        if given_up:
            entry.state = OutboxState.DEAD
            entry.next_attempt_at = now
        else:
            entry.state = OutboxState.FAILED
            entry.next_attempt_at = now + _backoff_ms(entry.attempts) / 1000.0
        entry.last_status = None
        entry.last_error = reason
        self._store.finish_entry(entry, lease_until=lease_until)
        logger.warning(
            "outbox entry %s (%s, subscription '%s') not sent, attempt %d of %d (%s): %s",
            entry.id,
            entry.event_type,
            entry.subscription_id,
            entry.attempts,
            entry.max_attempts,
            "given up" if given_up else "will be tried again",
            reason,
        )
        return self._store.put_delivery(
            WebhookDelivery(
                id=f"dl_{uuid.uuid4().hex}",
                outbox_id=entry.id,
                subscription_id=entry.subscription_id,
                event_type=entry.event_type,
                attempt=entry.attempts,
                at=now,
                ok=False,
                error=reason,
            )
        )

    @staticmethod
    def _circuit_key(url: str) -> str:
        """The circuit-breaker key of a target: its host name (else the raw URL).

        Keyed by host, not URL, so all paths of one failing endpoint share a
        breaker.
        """

        try:
            return read_address(url).host or url
        except UnreadableAddress:
            return url

    def _circuit_open(self, url: str, now: float) -> bool:
        """Whether the breaker for ``url``'s host is open (still cooling down)."""

        state = self._circuit.get(self._circuit_key(url))
        return state is not None and state[1] > now

    def _record_circuit(self, url: str, *, ok: bool, now: float) -> None:
        """Update the breaker after a delivery: success closes, failures count.

        After ``circuit_threshold`` consecutive failures the breaker opens for
        ``circuit_cooldown_s``; a single success resets it.
        """

        host = self._circuit_key(url)
        if ok:
            self._circuit.pop(host, None)
            return
        failures = self._circuit.get(host, (0, 0.0))[0] + 1
        open_until = (
            now + self._circuit_cooldown_s
            if failures >= self._circuit_threshold
            else 0.0
        )
        self._circuit[host] = (failures, open_until)

    def _deliver(
        self,
        entry: OutboxEntry,
        now: float,
        *,
        lease_until: float,
        timeout_s: float | None = None,
    ) -> WebhookDelivery:
        """Make the reserved attempt of ``entry`` and record its outcome.

        :param entry: the outbox entry, reserved by this dispatcher -- its
            ``attempts`` already counts this attempt. Updated in place.
        :param now: the attempt time.
        :param lease_until: the reservation; the outcome is stored only while
            it is still held (:meth:`WebhookStore.finish_entry`). A holder
            whose lease was taken over logs a warning and leaves the newer
            outcome alone; the delivery log still records what it sent.
        :param timeout_s: transport timeout in seconds; ``None`` or ``<= 0``
            uses the dispatcher's default (subscription events always do).
        :returns: the stored delivery record. A stored signing-secret
            reference that may not be resolved (it names a setting of the
            server itself, or is missing from the operator's list) makes the
            attempt fail without sending -- repeated with the usual back-off
            until the budget is spent, see :meth:`_refuse_unsendable`. Any
            other stored reference keeps signing as before; one whose variable
            is not set is delivered unsigned and said so in the log
            (:func:`note_missing_secret`).
        """

        timeout = timeout_s if timeout_s is not None and timeout_s > 0 else self._timeout_s
        sub = self._store.get_subscription(entry.subscription_id)
        secret_ref = sub.secret_ref if sub is not None else entry.secret_ref
        try:
            secret = _resolve_secret(secret_ref, stored=True)
        except WebhookError:
            return self._refuse_unsendable(entry, now, lease_until, SECRET_REF_DELIVERY_ERROR)
        body, headers = build_request(
            entry.delivery_id, entry.event_type, entry.payload, now, secret
        )

        attempt = entry.attempts
        status: int | None = None
        error: str | None = None
        # A delivery cannot be taken back: a unit of work that sends one is
        # not repeated after a conflict (normally deliveries run after the
        # commit anyway, see procworks.unit_of_work.after_commit).
        unit_of_work.mark_irreversible()
        try:
            # The policy is checked again at EVERY delivery, not only when the
            # subscription was created: DNS may have changed since (rebinding),
            # and an allow-list or lockdown may have been tightened. A push
            # entry (no subscription) targets an admin-configured endpoint and
            # keeps its relaxed policy. The approved address is then the one
            # the transport connects to.
            target = resolve_target(entry.url, allow_internal=not entry.subscription_id)
            # Only what really goes out; a push has no subscription.
            note_missing_secret(
                secret_ref, push_endpoint=None if entry.subscription_id else ""
            )
            post_pinned = getattr(self._transport, "post_pinned", None)
            if post_pinned is not None:
                status = int(post_pinned(target, body, headers, timeout))
            else:
                status = self._transport.post(entry.url, body, headers, timeout)
            ok = 200 <= status < 300
            if not ok:
                error = f"HTTP {status}"
        except Exception as exc:  # noqa: BLE001 -- transport failures are reported, not raised
            ok = False
            error = str(exc)

        entry.attempts = attempt
        entry.last_status = status
        entry.last_error = error
        if ok:
            entry.state = OutboxState.DELIVERED
            entry.next_attempt_at = now
        elif attempt >= entry.max_attempts:
            entry.state = OutboxState.DEAD
            entry.next_attempt_at = now
        else:
            entry.state = OutboxState.FAILED
            entry.next_attempt_at = now + _backoff_ms(attempt) / 1000.0
        if not self._store.finish_entry(entry, lease_until=lease_until):
            current = self._store.get_entry(entry.id)
            if current is not None and current.state is OutboxState.DISCARDED:
                logger.info(
                    "outbox entry %s: subscription deleted during attempt %d; "
                    "the entry stays discarded",
                    entry.id,
                    attempt,
                )
            else:
                logger.warning(
                    "outbox entry %s: outcome of attempt %d not recorded, its "
                    "reservation had run out and was taken over",
                    entry.id,
                    attempt,
                )
        self._record_circuit(entry.url, ok=ok, now=now)

        delivery = WebhookDelivery(
            id=f"dl_{uuid.uuid4().hex}",
            outbox_id=entry.id,
            subscription_id=entry.subscription_id,
            event_type=entry.event_type,
            attempt=attempt,
            at=now,
            ok=ok,
            status_code=status,
            error=error,
        )
        return self._store.put_delivery(delivery)
