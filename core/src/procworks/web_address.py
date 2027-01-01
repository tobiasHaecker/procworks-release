# SPDX-License-Identifier: BUSL-1.1
"""Reading web addresses, and loading the ones the operator configured.

**Reading** -- every address a caller or a setting names (webhook, push and
OData targets, the two settings below) is taken apart by :func:`read_address`
and nowhere else. What cannot be read is a refused input with a reason
(:class:`UnreadableAddress`), known before a name is looked up or a connection
opened.

**Loading** -- two settings name an address the server fetches something from with the
standard library: the signing keys of the identity provider
(``PROCWORKS_JWT_JWKS_URL``) and the licence claims
(``PROCWORKS_LICENSE_CLAIM_URL``). Both follow one rule, kept here once:

* the address is ``https://<host>/...``, or ``http://<host>/...`` inside a
  network the operator trusts -- :func:`check_web_address` refuses anything
  else at the start, also an address that can never be loaded (its port is no
  port), and notes ``http`` to another machine in the log;
* loading keeps to that rule: :func:`open_web_address` opens nothing but
  ``http``/``https`` and follows a redirect only to an equally protected
  address.

A new setting of this kind uses these two functions, never ``urlopen``.
Whether a webhook, push or OData target is *permitted* is decided by their own,
stricter check (:func:`procworks.outbox.resolve_target`).
"""

from __future__ import annotations

import http.client
import ipaddress
import logging
import re
import string
import unicodedata
import urllib.request
from dataclasses import dataclass
from typing import IO, Any
from urllib.parse import quote, urlsplit

_logger = logging.getLogger("procworks.web_address")

#: The schemes an address of the operator may have.
_WEB_SCHEMES = ("http", "https")


class UnreadableAddress(ValueError):
    """An address that cannot be taken apart, so nothing can be sent to it.

    The message says what is wrong and never repeats the address -- it may
    hold a token or a password. Neither does anything chained to it: it is
    raised ``from None``, because the errors of the libraries quote the server
    part with the user name and password in front of it.
    """


@dataclass(frozen=True)
class WebAddress:
    """The parts of an address; whether they are permitted is not judged here.

    ``host`` is in lower case and without brackets, empty when the address
    names none. ``port`` is ``None`` when none is written, and
    ``port_problem`` says that a written one is no port number (the policy
    words that as a reason of its own), without repeating it: behind an
    unencoded slash in a password, the password is what stands there.
    ``path`` and ``query`` are as they are sent (:func:`_on_the_wire`).
    ``credentials``: a user name or password is written into the address.
    ``server_in_doubt``: further back stands an ``@`` or something that may be
    one, so what was read as the server may be part of a password
    (:func:`_may_hold_an_at_sign`).
    """

    scheme: str
    host: str
    port: int | None
    port_problem: str
    path: str
    query: str
    credentials: bool
    server_in_doubt: bool = False


#: The most characters of a host name, the closing dot included.
_MAX_HOST_NAME = 254
#: What no host name contains: control characters, spaces and the characters
#: that separate the parts of an address.
_NOT_IN_A_NAME = re.compile(r"[\x00-\x20\x7f\s\"#%/:<>?@\[\\\]^`{|}]")


#: What stands around an address without being part of it: blanks and control
#: characters, as every browser drops them.
_AROUND = "".join(map(chr, range(33)))


def _on_the_wire(part: str) -> str:
    """A path or query as a request line can carry it: ASCII without blanks.

    Every other character is written as the percent signs of its UTF-8 bytes,
    like a browser does (``/über uns`` -> ``/%C3%BCber%20uns``). Printable
    ASCII stays as it is written, a percent sign included: what is encoded
    already is not encoded again.

    :raises UnreadableAddress: half of a surrogate pair, which has no bytes.
    """

    try:
        return quote(part, safe=string.punctuation)
    except UnicodeEncodeError:
        raise UnreadableAddress("its path has a character that cannot be sent") from None


def _may_hold_an_at_sign(text: str) -> bool:
    """Whether ``text`` has an ``@`` in it, however it is written.

    :param text: everything behind the server part of an address: path, query
        and fragment.
    :returns: ``True`` for the sign itself, for a character that stands for it
        in another width, and for any percent sign -- what is encoded there
        is not looked at, it counts as possible.
    """

    plain = unicodedata.normalize("NFKC", text)
    return "@" in plain or "%" in plain


def ascii_host(host: str) -> str:
    """A host as :func:`read_address` gives it, the way a ``Host`` header names it.

    :param host: a name in any script (``müller.example``) or an address.
    :returns: the name as the DNS knows it (``xn--mller-kva.example``); an
        ASCII name or an address unchanged.
    """

    return host if host.isascii() else host.encode("idna").decode("ascii")


def sendable_address(url: str) -> str:
    """The same address in ASCII, for a client that sends it as it is given.

    :param url: an address, permitted or not -- nothing is judged here.
    :returns: the address with its server name and path as they are sent and
        without a fragment; unchanged when it is ASCII without blanks already,
        carries credentials or cannot be read (its use is refused then).
    """

    if url.isascii() and url.isprintable() and " " not in url:
        return url
    try:
        parts = read_address(url)
    except UnreadableAddress:
        return url
    if not parts.host or parts.credentials or parts.port_problem:
        return url
    host = f"[{parts.host}]" if ":" in parts.host else ascii_host(parts.host)
    port = "" if parts.port is None else f":{parts.port}"
    query = f"?{parts.query}" if parts.query else ""
    return f"{parts.scheme}://{host}{port}{parts.path}{query}"


def read_address(url: str) -> WebAddress:
    """Take an address apart -- the one place that does.

    A host is a name the resolver can be asked for (labels of 1 to 63
    characters once encoded for the DNS, letters of any script) or an address;
    brackets hold an IPv6 address. The path may be written with blanks and
    letters of any script; it is given back as it is sent, so an address that
    can be read can be sent to. Blanks around the address do not count. No
    name is looked up here.

    :param url: the address as a caller or a setting names it.
    :returns: its parts.
    :raises UnreadableAddress: brackets that do not hold an IPv6 address or
        with something behind them, a host name with characters no name has, or
        a host name or path that cannot be encoded.
    """

    url = url.strip(_AROUND)
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        credentials = bool(parts.username or parts.password)
    except ValueError:
        raise UnreadableAddress("its server part is malformed") from None
    try:
        port, port_problem = parts.port, ""
    except ValueError:
        port, port_problem = None, "it is no number from 0 to 65535"
    written = parts.netloc.rpartition("@")[2]
    if "[" in written or "]" in written:
        # Depending on its version the library accepts text behind the
        # closing bracket or something else between them.
        inside, _, behind = written.removeprefix("[").partition("]")
        try:
            ipaddress.IPv6Address(inside)
        except ValueError:
            raise UnreadableAddress("the brackets hold no IPv6 address") from None
        if not written.startswith("[") or (behind and not behind.startswith(":")):
            raise UnreadableAddress("something stands beside the bracketed address")
    elif host:
        if len(host) > _MAX_HOST_NAME or _NOT_IN_A_NAME.search(host):
            raise UnreadableAddress("the server name is too long or has characters no name has")
        try:
            host.encode("idna")
        except UnicodeError:
            raise UnreadableAddress(
                "the server name has an empty or overlong part, or characters no name has"
            ) from None
    return WebAddress(
        scheme=parts.scheme,
        host=host,
        port=port,
        port_problem=port_problem,
        path=_on_the_wire(parts.path),
        query=_on_the_wire(parts.query),
        credentials=credentials,
        server_in_doubt=_may_hold_an_at_sign(parts.path + parts.query + parts.fragment),
    )


def _never_loaded(url: str, address: WebAddress) -> str:
    """Why nothing can ever be loaded from a web address that can be read.

    Asked of the parts of the standard library that load it, so an address
    that has worked so far keeps working however unusual it is written.

    :param url: the configured ``http``/``https`` address.
    :param address: the same address as it was read.
    :returns: the reason without anything of the address, or nothing.

    Edge case: over ``http`` a proxy of the environment gets the address as a
    whole and may make something of a user name in it; it passes then.
    """

    host = urllib.request.Request(sendable_address(url)).host or ""
    try:
        # Takes the port off the name; nothing is connected.
        connection = http.client.HTTPConnection(host)
    except http.client.InvalidURL:
        port_is_usable = False
    else:
        # A colon left in the name belongs to a second port, unless the whole
        # name is a bracketed address (whose brackets are gone then).
        name = connection.host
        second = "[" in name or (":" in name and not host.startswith("["))
        digits = host.rpartition(":")[2].isascii()
        port_is_usable = 1 <= connection.port <= 65535 and digits and not second
    if "@" in host:
        proxied = address.scheme == "http" and "http" in urllib.request.getproxies()
        return "" if proxied else "it contains a user name or password, which is never sent"
    if not port_is_usable:
        return "its port is no number from 1 to 65535"
    return ""


def _is_own_machine(host: str) -> bool:
    """Whether ``host`` is this machine: ``localhost`` or a loopback address.

    Decided from the text alone; no name is looked up. Any other name counts
    as another machine, also one that happens to resolve to a loopback address.
    """

    if host.lower().rstrip(".") == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _server_to_show(address: WebAddress) -> str:
    """The server name as a message or a log line may show it.

    :param address: the address as it was read.
    :returns: the name, or nothing where the text that was read as one may be
        something else: no server, a port that is none, or an ``@`` further
        back in path, query or fragment (``ftp://user:pa/ss@host``). In doubt
        nothing is shown.
    """

    return "" if address.port_problem or address.server_in_doubt else address.host


def _scheme_and_server(address: WebAddress) -> str:
    """Scheme and server of a refused address, for a message about it.

    :param address: the address as it was read.
    :returns: ``" (ftp://idp.example)"``, or nothing where the server name is
        not shown (:func:`_server_to_show`).
    """

    server = _server_to_show(address)
    return f" ({address.scheme}://{server})" if server else ""


def check_web_address(variable: str, url: str, *, content: str) -> None:
    """Refuse a configured address that is none; note an unprotected one.

    Called once per setting, while the server starts.

    :param variable: name of the setting, for the message.
    :param url: the configured address.
    :param content: what is loaded from it (plural, e.g. ``"the signing keys
        of the identity provider"``), for the log.
    :raises ValueError: another scheme, no host, no address at all, or one
        nothing can ever be loaded from (:func:`_never_loaded`). The
        message names the variable, the reason and what is permitted; of the
        address it shows the scheme and the server at most, and neither where
        the server name may be part of a password (:func:`_server_to_show`);
        never the path, the query, the fragment or credentials. The same
        holds for the note in the log.
    """

    expected = (
        "Expected a web address, https://<host>/... (or http://<host>/... "
        "inside a trusted network)."
    )
    try:
        address = read_address(url)
    except UnreadableAddress as exc:
        raise ValueError(
            f"Invalid {variable}: the address cannot be read: {exc}. {expected}"
        ) from None
    scheme, host = address.scheme, address.host
    if scheme not in _WEB_SCHEMES:
        raise ValueError(
            f"Invalid {variable}{_scheme_and_server(address)}: the address does not "
            f"begin with https:// or http://. {expected}"
        )
    if not host:
        raise ValueError(f"Invalid {variable}: the address names no server. {expected}")
    if problem := _never_loaded(url, address):
        raise ValueError(
            f"Invalid {variable}: nothing can be loaded from the address: {problem}. {expected}"
        )
    if scheme == "http" and not _is_own_machine(host):
        _logger.warning(
            "%s uses http: %s are loaded from %s without transport protection. "
            "Use https, or keep this to a network you trust.",
            variable,
            content,
            repr(shown) if (shown := _server_to_show(address)) else "another machine",
        )


class _WebRedirectsOnly(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to an equally protected web address.

    From ``https`` only to ``https``, from ``http`` to either; never to
    another scheme. A redirect that is not followed comes back as an
    ``HTTPError`` and is a failed fetch like any other.
    """

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        """Decide whether the content may be loaded from ``newurl`` instead.

        :returns: the follow-up request, or ``None`` to refuse.
        """

        permitted = ("https",) if req.type == "https" else _WEB_SCHEMES
        if urlsplit(newurl).scheme.lower() not in permitted:
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


#: Like ``urlopen`` it uses a proxy from the environment; it holds no state
#: between requests.
_opener = urllib.request.build_opener(_WebRedirectsOnly())


def open_web_address(url: str, *, timeout: float) -> Any:
    """Send a ``GET`` to ``url`` and return the response (a context manager).

    The scheme is judged here as well, not only at the start: an address may
    have been stored under an earlier configuration.

    :param url: the address.
    :param timeout: limit of each socket operation, in seconds.
    :returns: the response, as ``urllib.request.urlopen`` returns it.
    :raises ValueError: the address is no ``http``/``https`` address; nothing
        is opened then. A path with blanks or letters of any script is sent
        encoded (:func:`sendable_address`).
    :raises OSError: no usable answer -- an error status and a redirect that
        is not followed (:class:`_WebRedirectsOnly`) included.
    """

    url = sendable_address(url)
    if urlsplit(url).scheme not in _WEB_SCHEMES:
        raise ValueError("only http and https addresses are loaded")
    return _opener.open(url, timeout=timeout)
