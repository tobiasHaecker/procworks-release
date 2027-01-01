# SPDX-License-Identifier: BUSL-1.1
"""OData v4 connector for the structured data layer (roadmap Q5).

Dynamics 365 (Dataverse) and SAP (via SAP Gateway) expose their business objects
as **OData v4** services. This connector fulfils the same narrow SPI as the SQL
connector (``read``/``write``/``query`` plus ``select_scalar``/``update_scalar``/
``columns``) by translating the *same* structured sketch
(:class:`~procworks.model.SqlSelectBinding` / :class:`SqlWriteBinding`) into OData
query options -- ``$select`` / ``$filter`` / ``$orderby`` / ``$top`` / ``$count``
/ ``$apply`` for reads and a keyed ``PATCH`` for writes.

Security by design (mirrors the SQL connector):
  * Column/entity **identifiers** are whitelisted against a strict pattern.
  * Filter **values** are OData-escaped literals (strings single-quoted with
    ``'`` doubled), so a crafted value cannot break out of the ``$filter``.
  * The service URL and bearer token live **server-side** in the connection
    registry, never in the schema.
  * A record **key** travels percent-encoded inside its OData literal, so a
    value from case data cannot end the path, start a query or a fragment.
  * Every request passes the server's central outbound check
    (:func:`procworks.outbox.assert_url_allowed`, as an operator-configured
    target: internal addresses allowed, the outbound lockdown honoured) --
    in :meth:`ODataConnector._request`, whatever transport is used.
  * The bearer token reaches the configured origin only: a redirect to
    another origin is never followed; within the same origin only a read
    follows one.
  * A failure names the method, the status and a reason code. The configured
    address (it may hold resolved secrets) and the external system's own text
    go to the server log only -- the address there as the resource below the
    service root -- and the token nowhere.

HTTP uses the standard library (``urllib``) through an injectable transport, so
no new runtime dependency is added and tests run without a network.
"""

from __future__ import annotations

import http.client
import json
import logging
from collections.abc import Mapping
from typing import IO, Protocol
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import quote

from procworks.dal import (
    ConnectorFailure,
    DataAccessError,
    ReadRowCountError,
    Record,
    _safe_identifier,
    received_value,
)
from procworks.model import (
    AggregateKind,
    Cardinality,
    DataType,
    FilterOperator,
    QueryFilter,
    SqlSelectBinding,
    SqlWriteBinding,
)
from procworks.outbox import WebhookError, assert_url_allowed
from procworks.web_address import UnreadableAddress, read_address, sendable_address

logger = logging.getLogger("procworks.odata")

#: Most bytes of one answer that are read. Far above any record or list a
#: process binds (a row is a few kilobytes), and small enough that an external
#: system cannot bind the server's memory with one answer.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
#: Bytes of an error answer that are read at all (only an excerpt is logged).
_ERROR_EXCERPT_BYTES = 2000

#: OData comparison operators for the scalar filter operators.
_ODATA_OP: dict[FilterOperator, str] = {
    FilterOperator.EQ: "eq",
    FilterOperator.NE: "ne",
    FilterOperator.LT: "lt",
    FilterOperator.LE: "le",
    FilterOperator.GT: "gt",
    FilterOperator.GE: "ge",
}
#: OData aggregation transforms for ``$apply=aggregate(...)`` (COUNT uses $count).
_ODATA_AGG: dict[AggregateKind, str] = {
    AggregateKind.SUM: "sum",
    AggregateKind.MIN: "min",
    AggregateKind.MAX: "max",
    AggregateKind.AVG: "average",
}


def _odata_literal(value: object) -> str:
    """Return ``value`` as an OData literal (the injection-safe value encoding)."""

    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def _odata_like(column: str, pattern: str) -> str:
    """Translate a SQL ``LIKE`` pattern into an OData string function."""

    starts = pattern.startswith("%")
    ends = pattern.endswith("%")
    core = _odata_literal(pattern.strip("%"))
    if starts and ends:
        return f"contains({column},{core})"
    if ends:
        return f"startswith({column},{core})"
    if starts:
        return f"endswith({column},{core})"
    return f"{column} eq {core}"


def _odata_clause(item: QueryFilter, value: object) -> str:
    """Build one OData ``$filter`` clause for a structured filter."""

    column = _safe_identifier(item.column)
    if item.operator in _ODATA_OP:
        return f"{column} {_ODATA_OP[item.operator]} {_odata_literal(value)}"
    if item.operator is FilterOperator.IN:
        values = value if isinstance(value, (list, tuple, set)) else [value]
        joined = ",".join(_odata_literal(v) for v in values)
        return f"{column} in ({joined})"
    if item.operator is FilterOperator.LIKE:
        return _odata_like(column, str(value))
    raise DataAccessError(
        f"operator '{item.operator}' is not supported by the OData connector"
    )


def _odata_filter(filters: list[QueryFilter], key_values: Mapping[str, object]) -> str:
    """Join the structured filters into a single OData ``$filter`` expression."""

    clauses: list[str] = []
    for item in filters:
        if item.key_element_id not in key_values:
            raise DataAccessError(
                f"filter source '{item.key_element_id}' is not set for the query"
            )
        clauses.append(_odata_clause(item, key_values[item.key_element_id]))
    return " and ".join(clauses)


def _without_annotations(row: Mapping[str, object]) -> dict[str, object]:
    """Drop OData control annotations (``@odata.etag`` ...) from a JSON object.

    Keys starting with ``@`` describe the payload, they are not business
    fields; neither a worker nor the column assistant should see them.
    """

    return {k: v for k, v in row.items() if not str(k).startswith("@")}


def _printable(text: str) -> str:
    """``text`` with every non-printable character replaced by ``?``.

    For foreign text that is written to the log: a line break or an escape
    sequence in it must not look like a log line of its own.
    """

    return "".join(char if char.isprintable() else "?" for char in text)


def _no_json_number(literal: str) -> object:
    """Refuse ``NaN``, ``Infinity`` and ``-Infinity`` while parsing an answer.

    Python's parser accepts them, JSON does not know them (OData sends such
    values as texts, ``"INF"``).

    :raises ValueError: always; the caller reports the answer as no JSON.
    """

    raise ValueError(f"{literal} is no JSON number")


def _json_to_data_type(value: object) -> DataType | None:
    """Infer a ProcWorks data type from a JSON value (for column introspection)."""

    if isinstance(value, bool):
        return DataType.BOOLEAN
    if isinstance(value, int):
        return DataType.INTEGER
    if isinstance(value, float):
        return DataType.FLOAT
    if isinstance(value, str):
        return DataType.STRING
    return None


class HttpTransport(Protocol):
    """The minimal HTTP transport the OData connector talks through."""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, str]:
        """Perform an HTTP request and return ``(status_code, response_text)``."""
        ...


def _origin(url: str) -> tuple[str, str, int | None] | None:
    """Scheme, host and port of ``url`` -- what a bearer token is bound to.

    :returns: ``(scheme, host, port)`` in lower case with the scheme's default
        port filled in; ``port`` is ``None`` for an unknown scheme without a
        port or a port that is no number (such an origin equals no other one
        that could be reached). ``None`` for an address that cannot be read:
        it has no origin.
    """

    try:
        address = read_address(url)
    except UnreadableAddress:
        return None
    port = address.port
    if port is None and not address.port_problem:
        port = {"http": 80, "https": 443}.get(address.scheme)
    return address.scheme, address.host, port


class _SameOriginRedirects(urllib_request.HTTPRedirectHandler):
    """Follow a redirect only within the origin the request was sent to.

    A request and its headers (the ``Authorization`` header among them) reach
    the origin the operator configured and no other: a redirect to another
    scheme, host or port is not followed -- the 3xx comes back as the
    answer's status and the connector reports it. Within the same origin the
    standard rules apply (reads follow, a ``PATCH`` never does), and the new
    address passes the same outbound check as the first one.
    """

    def redirect_request(
        self,
        req: urllib_request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib_request.Request | None:
        """Decide whether ``req`` may be repeated at ``newurl``.

        :returns: the follow-up request, or ``None`` to refuse -- the caller
            then raises the 3xx as an ``HTTPError``.
        """

        origin = _origin(newurl)
        if origin is None or origin != _origin(req.full_url) or _outbound_refusal(newurl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _outbound_refusal(url: str) -> DataAccessError | None:
    """The refusal of the central outbound check for ``url``, if there is one.

    The address of an OData system is operator configuration, like a push
    endpoint: it may lie in the internal network and is not resolved here,
    but the scheme must be ``http``/``https`` (only ``https`` under
    ``PROCWORKS_EGRESS_REQUIRE_HTTPS``), the URL carries no credentials, and
    the outbound lockdown (``PROCWORKS_EGRESS_DENY``) stops it.

    :param url: the address about to be requested.
    :returns: ``None`` when the request may go out; otherwise the error to
        raise -- ``DAL.egress-locked`` for the lockdown,
        ``DAL.https-required`` for an unencrypted address where only
        encrypted ones are permitted, ``DAL.unusable-address`` with the
        policy's reason code (``reason``) for an address nothing can be sent
        to. None of them names the address.
    """

    try:
        assert_url_allowed(url, allow_internal=True)
    except WebhookError as err:
        if err.code == "WH.egress-locked":
            return ConnectorFailure(
                "OData: outbound connections are locked on this server",
                code="DAL.egress-locked",
            )
        if err.code == "WH.https-required":
            return ConnectorFailure(
                "OData: the configured address must use https on this server",
                code="DAL.https-required",
            )
        return ConnectorFailure(
            f"OData: the configured address is not usable ({err.code or 'refused'})",
            code="DAL.unusable-address",
            params={"reason": err.code},
        )
    return None


def _error_excerpt(answer: urllib_error.HTTPError) -> str:
    """The beginning of an error answer's body, for the server log.

    Reading it can fail like any reading from the network: the connection
    ends, nothing more arrives in time, the chunks are malformed. The status
    has already arrived and says what happened, so the excerpt is then empty.

    :param answer: the error answer; its connection is closed afterwards.
    :returns: at most :data:`_ERROR_EXCERPT_BYTES` bytes as text.
    """

    try:
        return answer.read(_ERROR_EXCERPT_BYTES).decode("utf-8", "replace")
    except (OSError, http.client.HTTPException, ValueError):
        return ""
    finally:
        answer.close()


class UrllibHttpTransport:
    """Default :class:`HttpTransport` backed by the standard library.

    Redirects are followed within the request's origin only
    (:class:`_SameOriginRedirects`), and at most :data:`MAX_RESPONSE_BYTES` of
    an answer are read. A proxy from the environment keeps being used, as
    before -- the way to an external system is the operator's.
    """

    def __init__(self) -> None:
        """Build the opener once; it holds no state between requests."""

        self._opener = urllib_request.build_opener(_SameOriginRedirects())

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
    ) -> tuple[int, str]:
        """Send one request; an HTTP error status is returned, not raised.

        :returns: ``(status_code, response_text)`` -- also for 3xx (a redirect
            that was not followed) and 4xx/5xx answers, which the connector
            judges itself. Bytes that are no UTF-8 are replaced, never raised.
            The status of an error answer stands on its own: when its body
            does not arrive, the text is empty.
        :raises ConnectorFailure: ``DAL.response-too-large`` when the answer
            exceeds :data:`MAX_RESPONSE_BYTES`; the rest is not read.
        :raises ConnectorFailure: ``DAL.system-failed`` when no usable answer
            arrives at all (refused connection, unknown host, timeout, TLS
            failure, an address the HTTP client cannot send, a broken or
            incomplete answer) -- answered as 502 like every other connector
            failure. The message names the method and the error class only,
            never the URL or a header.
        """

        try:
            req = urllib_request.Request(url, data=body, headers=dict(headers), method=method)
            with self._opener.open(req, timeout=timeout) as resp:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
                status = int(resp.status)
                # A read with a limit does not complain about a body shorter
                # than announced; a cut-off count would pass as a smaller one.
                missing = getattr(resp, "length", None)
                if missing and len(raw) <= MAX_RESPONSE_BYTES:
                    raise http.client.IncompleteRead(b"", missing)
        except urllib_error.HTTPError as err:
            return err.code, _error_excerpt(err)
        except (OSError, http.client.HTTPException, ValueError) as err:
            # URLError, TimeoutError, ssl errors; InvalidURL, a broken status
            # line; an unknown URL type.
            raise ConnectorFailure(
                f"OData {method}: external system failed ({type(err).__name__})",
                code="DAL.system-failed",
                params={"error": type(err).__name__},
            ) from err
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ConnectorFailure(
                f"OData {method}: the answer exceeds {MAX_RESPONSE_BYTES} bytes",
                code="DAL.response-too-large",
                params={"limit": str(MAX_RESPONSE_BYTES)},
            )
        return status, raw.decode("utf-8", "replace")


class ODataConnector:
    """A connector that resolves the structured sketch against an OData service.

    ``base_url`` is the OData service root; ``token`` (optional) is sent as a
    bearer token. A root with blanks or letters of any script is requested as a
    browser would send it (:func:`procworks.web_address.sendable_address`).
    Entity sets are addressed by name and single-valued keys are
    used for keyed reads/writes.
    """

    def __init__(
        self,
        base_url: str,
        *,
        transport: HttpTransport | None = None,
        token: str | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self._base = sendable_address(base_url).rstrip("/")
        self._transport = transport or UrllibHttpTransport()
        self._token = token
        self._timeout = timeout_s

    def _headers(self, *, json_body: bool = False) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if json_body:
            headers["Content-Type"] = "application/json"
        if self._token:
            headers["Authorization"] = "Bearer " + self._token
        return headers

    def _request(self, method: str, url: str, body: object | None = None) -> str:
        """Send one request to the service and return the text of a 2xx answer.

        The one place every request of the connector leaves through: the
        central outbound check comes first (:func:`_outbound_refusal`), for
        every transport.

        :param method: ``GET`` or ``PATCH``.
        :param url: the full address, below the service root.
        :param body: a JSON body, or ``None``.
        :returns: the answer's text (empty for ``204``).
        :raises ConnectorFailure: ``DAL.egress-locked``,
            ``DAL.https-required`` or ``DAL.unusable-address`` (nothing is
            sent),
            ``DAL.redirect`` for a 3xx that was not followed,
            ``DAL.http-status`` for every other status outside 2xx. The
            message names method and status; the resource below the service
            root and an excerpt of the external system's text are logged
            (:meth:`_log_failure`).
        :raises DataAccessError: no answer at all (see the transport).
        """

        refusal = _outbound_refusal(url)
        if refusal is not None:
            raise refusal
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        status, text = self._transport.request(
            method,
            url,
            headers=self._headers(json_body=body is not None),
            body=payload,
            timeout=self._timeout,
        )
        if 200 <= status < 300:
            return text
        self._log_failure(method, url, status, text)
        if 300 <= status < 400:
            raise ConnectorFailure(
                f"OData {method} failed: HTTP {status} (redirect not followed)",
                code="DAL.redirect",
                params={"status": str(status)},
            )
        raise ConnectorFailure(
            f"OData {method} failed: HTTP {status}",
            code="DAL.http-status",
            params={"status": str(status)},
        )

    def _log_failure(self, method: str, url: str, status: int, text: str) -> None:
        """Log a refused answer for the operator, without address or token.

        Logged are the method, the status, the resource *below* the service
        root (entity, key, query -- the root itself is configuration and may
        hold resolved secrets) and the first 200 characters of the external
        system's text, with the token masked and every control character
        replaced (the text is foreign: it must not start a log line of its
        own).

        :param method: the request's method.
        :param url: the requested address.
        :param status: the answer's status.
        :param text: the answer's text.
        """

        resource = url[len(self._base):] if url.startswith(self._base) else ""
        excerpt = text[:200]
        if self._token:
            excerpt = excerpt.replace(self._token, "***")
            resource = resource.replace(self._token, "***")
        logger.warning(
            "OData %s %s answered HTTP %s: %s",
            method,
            _printable(resource) or "/",
            status,
            _printable(excerpt),
        )

    def _json(self, text: str) -> object:
        """Parse an answer as JSON whose content can be processed.

        :param text: the body of a 2xx answer.
        :returns: the parsed content, passed by
            :func:`procworks.dal.received_value`.
        :raises ConnectorFailure: ``DAL.unreadable-answer`` when the answer is
            no JSON (a login page of a proxy, an empty body, the literals
            ``NaN``/``Infinity``, which JSON does not know), is nested too
            deeply or contains half a UTF-16 surrogate pair -- the external
            system's fault like every other failure, and without its text in
            the message.
        """

        try:
            return received_value(json.loads(text, parse_constant=_no_json_number))
        except (ValueError, RecursionError) as err:
            raise ConnectorFailure(
                "unexpected OData response (not JSON)", code="DAL.unreadable-answer"
            ) from err

    def _rows(self, url: str) -> list[dict[str, object]]:
        data = self._json(self._request("GET", url))
        value = data.get("value", []) if isinstance(data, dict) else []
        if not isinstance(value, list):
            raise DataAccessError("unexpected OData response (no list of rows)")
        return [_without_annotations(row) for row in value if isinstance(row, dict)]

    def _record_url(self, entity: str, key: object) -> str:
        """URL of one keyed record: ``<base>/<EntitySet>(<key literal>)``.

        The entity name is whitelisted. The key travels as an escaped OData
        literal, percent-encoded as one path segment: ``/``, ``?``, ``#``,
        blanks and non-ASCII characters of a key from case data stay part of
        the key instead of changing the path, starting a query or making the
        address unsendable. The quote of the literal is kept as it is (legal
        in a path segment, and doubled inside the literal), so an ordinary
        key is addressed exactly as before.
        """

        literal = quote(_odata_literal(key), safe="'")
        return f"{self._base}/{_safe_identifier(entity)}({literal})"

    # -- structured scalar read/write -------------------------------------

    def select_scalar(
        self, binding: SqlSelectBinding, key_values: Mapping[str, object]
    ) -> object:
        entity = _safe_identifier(binding.entity)
        column = _safe_identifier(binding.column)
        flt = _odata_filter(binding.filters, key_values)

        if binding.aggregate is AggregateKind.COUNT:
            url = f"{self._base}/{entity}/$count"
            if flt:
                url += "?$filter=" + quote(flt)
            count = self._request("GET", url).strip()
            try:
                return int(count)
            except ValueError as err:
                raise DataAccessError("unexpected OData response (no count)") from err

        if binding.aggregate is not AggregateKind.NONE:
            transform = f"aggregate({column} with {_ODATA_AGG[binding.aggregate]} as val)"
            apply_expr = f"filter({flt})/{transform}" if flt else transform
            rows = self._rows(f"{self._base}/{entity}?$apply=" + quote(apply_expr))
            return rows[0].get("val") if rows else None

        # A KEY_UNIQUE select asks for two rows to tell one from several: a
        # "unique" key with several rows fails like the write-back on it
        # (DAL.many-rows) instead of handing on an arbitrary first row.
        by_key = binding.cardinality is Cardinality.KEY_UNIQUE
        parts = [f"$select={column}", "$top=2" if by_key else "$top=1"]
        if flt:
            parts.append("$filter=" + quote(flt))
        if binding.cardinality is Cardinality.FIRST_ORDERED and binding.order_by:
            order = ",".join(
                f"{_safe_identifier(o.column)} desc"
                if o.descending
                else _safe_identifier(o.column)
                for o in binding.order_by
            )
            parts.append("$orderby=" + quote(order))
        rows = self._rows(f"{self._base}/{entity}?" + "&".join(parts))
        if by_key and len(rows) > 1:
            raise ReadRowCountError(
                f"read of '{entity}' by a unique key matched several rows",
                code="DAL.many-rows",
            )
        return rows[0].get(binding.column) if rows else None

    def update_scalar(
        self, binding: SqlWriteBinding, value: object, key_values: Mapping[str, object]
    ) -> int:
        key_value: object | None = None
        for item in binding.filters:
            if item.operator is FilterOperator.EQ and item.column == binding.unique_column:
                if item.key_element_id not in key_values:
                    raise DataAccessError(
                        f"filter source '{item.key_element_id}' is not set for the write"
                    )
                key_value = key_values[item.key_element_id]
                break
        if key_value is None:
            raise DataAccessError(
                "OData scalar write needs an equality filter on the unique column"
            )
        url = self._record_url(binding.entity, key_value)
        _safe_identifier(binding.column)
        self._request("PATCH", url, body={binding.column: value})
        return 1

    # -- record SPI --------------------------------------------------------

    def read(self, entity: str, key: object) -> Record:
        data = self._json(self._request("GET", self._record_url(entity, key)))
        if not isinstance(data, dict):
            raise DataAccessError(f"unexpected OData response for '{entity}'")
        return _without_annotations(data)

    def write(self, entity: str, key: object, values: Record) -> None:
        self._request("PATCH", self._record_url(entity, key), body=dict(values))

    def query(self, entity: str, filters: Record) -> list[Record]:
        url = f"{self._base}/{_safe_identifier(entity)}"
        if filters:
            clauses = " and ".join(
                f"{_safe_identifier(field)} eq {_odata_literal(value)}"
                for field, value in filters.items()
            )
            url += "?$filter=" + quote(clauses)
        return list(self._rows(url))

    def sample(self, entity: str, limit: int) -> list[Record]:
        """Return the first ``limit`` records of ``entity``, in the service's order.

        The service is asked for that many only (``$top``, as in
        :meth:`columns`); a service that sends more anyway is cut to it.

        :param entity: the entity set.
        :param limit: the most records to read, at least 1.
        :raises DataAccessError: when the external system fails.
        """

        rows = self._rows(f"{self._base}/{_safe_identifier(entity)}?$top={limit}")
        return list(rows[:limit])

    def entities(self) -> list[str]:
        """List the service's entity sets (GUI offer instead of guesswork).

        Reads the OData *service document* (the service root), whose ``value``
        array names every exposed collection. Entries without a usable ``name``
        and singletons/function imports are skipped, so only addressable entity
        sets are offered. Returns a sorted list; a transport or HTTP error
        surfaces as :class:`DataAccessError` like every other read.
        """

        names = set()
        for row in self._rows(self._base):
            kind = row.get("kind")
            if kind is not None and kind != "EntitySet":
                continue
            name = row.get("name")
            if isinstance(name, str) and name:
                names.add(name)
        return sorted(names)

    def columns(self, entity: str) -> list[dict[str, object]]:
        rows = self._rows(f"{self._base}/{_safe_identifier(entity)}?$top=1")
        if not rows:
            return []
        return [
            {
                "column": column,
                "sql_type": type(value).__name__,
                "data_type": _json_to_data_type(value),
            }
            for column, value in rows[0].items()
        ]

    def ping(self) -> None:
        """Read-only reachability check against the service metadata document."""

        self._request("GET", f"{self._base}/$metadata")
