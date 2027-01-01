# SPDX-License-Identifier: BUSL-1.1
"""The outbound target check as one table: every notation and its verdict.

Without an allow-list a webhook target must be a public address -- in every
notation, and also when the address merely *carries* another one:

* an IPv4-mapped IPv6 address is judged by the IPv4 address it carries;
* so is an address of the NAT64 prefix ``64:ff9b::/96`` (its last 32 bits):
  around a public address it stays allowed -- that is how an IPv6-only
  network reaches an IPv4-only receiver -- around an internal one it is
  internal;
* every other IPv6 address must lie in the assigned range ``2000::/3``, and an
  IPv4 address inside it (6to4, Teredo, ISATAP) must be public as well. All the
  rest is internal without being listed: the deprecated IPv4-compatible range
  ``::/96``, IPv4-translated and site-local addresses, unassigned ranges.

The table lists every notation with the verdict it keeps. Names resolve
through a fixed table, numeric host forms the way the C library reads them
(``inet_aton``) -- no test asks a resolver.
"""

from __future__ import annotations

import ipaddress
import socket

import pytest

import procworks.outbox as outbox_module
from procworks.outbox import WebhookError, _is_public, assert_url_allowed, resolve_target

PUBLIC = "93.184.216.34"
#: ``PUBLIC`` inside the NAT64 prefix, as a DNS64 resolver synthesises it.
PUBLIC_NAT64 = "64:ff9b::5db8:d822"

NAMES: dict[str, list[str]] = {
    "public.example": [PUBLIC],
    "xn--mnchen-3ya.example": [PUBLIC],
    "localhost": ["127.0.0.1"],
    "localhost.": ["127.0.0.1"],
    "mixed.example": [PUBLIC, "10.0.0.5"],
    "intern.corp": ["10.1.2.3"],
    "v6only.example": ["fd00::1"],
    "dns64.example": [PUBLIC_NAT64],
    "nat64-intern.example": ["64:ff9b::a00:5"],
    "nat64-mixed.example": [PUBLIC_NAT64, "64:ff9b::7f00:1"],
    "compat.example": ["::93.184.216.34"],
    "siit.example": ["::ffff:0:a00:5"],
}


def _table_lookup(host: str) -> list[str]:
    """Netless stand-in for the resolver.

    Literals as themselves, numeric forms as ``inet_aton`` reads them (that is
    how ``getaddrinfo`` resolves a host written as one number), names from
    :data:`NAMES`; everything else does not resolve.
    """

    try:
        return [str(ipaddress.ip_address(host))]
    except ValueError:
        pass
    try:
        return [socket.inet_ntoa(socket.inet_aton(host))]
    except OSError:
        pass
    if host in NAMES:
        return NAMES[host]
    raise OSError("unknown host " + host)


@pytest.fixture(autouse=True)
def _resolver_table(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outbox_module, "_lookup", _table_lookup)
    monkeypatch.delenv("PROCWORKS_WEBHOOK_ALLOWLIST", raising=False)
    monkeypatch.delenv("PROCWORKS_EGRESS_DENY", raising=False)


INTERNAL = "WH.internal-address"

#: (what it is, URL, refusal code -- ``None``: allowed).
TABLE: list[tuple[str, str, str | None]] = [
    # --- allowed: public targets --------------------------------------------
    ("public name", "https://public.example/hook", None),
    ("public address", f"https://{PUBLIC}/hook", None),
    ("public name, upper-case scheme", "HTTPS://public.example/hook", None),
    ("IDNA name", "http://xn--mnchen-3ya.example/", None),
    ("public IPv6", "https://[2606:4700:4700::1111]/", None),
    ("public IPv6, documentation-like host part", "https://[2a00:1450:4001::7f00:1]/", None),
    ("public IPv6, upper end of the range", "https://[3ffe:ffff::1]/", None),
    ("ISATAP around a public address", "https://[2a00:1:2:3:0:5efe:5db8:d822]/", None),
    ("IPv4-mapped public address", f"http://[::ffff:{PUBLIC}]/", None),
    ("other port of a public host", "http://public.example:8443/", None),
    ("NAT64 around a public address", f"http://[{PUBLIC_NAT64}]/", None),
    ("name a DNS64 resolver maps to a public address", "https://dns64.example/hook", None),
    # --- loopback and unspecified, in every notation --------------------------
    ("loopback", "http://127.0.0.1:8725/", INTERNAL),
    ("localhost", "http://localhost/", INTERNAL),
    ("localhost with trailing dot", "http://localhost./", INTERNAL),
    ("localhost upper case", "http://LOCALHOST/", INTERNAL),
    ("unspecified", "http://0.0.0.0/", INTERNAL),
    ("unspecified, short", "http://0/", INTERNAL),
    ("loopback, short", "http://127.1/", INTERNAL),
    ("loopback as one decimal number", "http://2130706433/", INTERNAL),
    ("loopback octal", "http://0177.0.0.1/", INTERNAL),
    ("loopback hex, dotted", "http://0x7f.0.0.1/", INTERNAL),
    ("loopback hex, one number", "http://0x7f000001/", INTERNAL),
    ("IPv6 loopback", "http://[::1]/", INTERNAL),
    ("IPv6 unspecified", "http://[::]/", INTERNAL),
    ("upper-case scheme", "HTTP://127.0.0.1/", INTERNAL),
    # --- IPv6 addresses that carry an IPv4 address ----------------------------
    ("IPv4-mapped loopback", "http://[::ffff:127.0.0.1]/", INTERNAL),
    ("IPv4-mapped loopback, hex", "http://[::ffff:7f00:1]/", INTERNAL),
    ("IPv4-mapped link-local", "http://[::ffff:169.254.169.254]/", INTERNAL),
    ("NAT64 around loopback", "http://[64:ff9b::7f00:1]/", INTERNAL),
    ("NAT64 around loopback, dotted", "http://[64:ff9b::127.0.0.1]/", INTERNAL),
    ("NAT64 around 10/8", "http://[64:ff9b::a00:5]/", INTERNAL),
    ("NAT64 around 192.168/16", "http://[64:ff9b::c0a8:101]/", INTERNAL),
    ("NAT64 around 172.16/12", "http://[64:ff9b::ac10:1]/", INTERNAL),
    ("NAT64 around link-local", "http://[64:ff9b::a9fe:a9fe]/", INTERNAL),
    ("NAT64 around carrier-grade NAT", "http://[64:ff9b::6440:1]/", INTERNAL),
    ("NAT64 around the unspecified address", "http://[64:ff9b::]/", INTERNAL),
    ("NAT64 around multicast", "http://[64:ff9b::e000:1]/", INTERNAL),
    ("NAT64, upper case", "http://[64:FF9B::7F00:1]/", INTERNAL),
    ("NAT64, written out", "http://[0064:ff9b:0000:0000:0000:0000:0a00:0005]/", INTERNAL),
    ("name resolving into NAT64 around 10/8", "http://nat64-intern.example/", INTERNAL),
    ("name with a public and an internal NAT64 address", "http://nat64-mixed.example/", INTERNAL),
    ("IPv4-compatible loopback", "http://[::127.0.0.1]/", INTERNAL),
    ("IPv4-compatible loopback, hex", "http://[::7f00:1]/", INTERNAL),
    ("IPv4-compatible 10/8", "http://[::10.0.0.5]/", INTERNAL),
    ("IPv4-compatible link-local", "http://[::169.254.169.254]/", INTERNAL),
    ("IPv4-compatible public address", f"http://[::{PUBLIC}]/", INTERNAL),
    ("IPv4-compatible, written out", "http://[0:0:0:0:0:0:a00:5]/", INTERNAL),
    ("name resolving to an IPv4-compatible address", "http://compat.example/", INTERNAL),
    ("NAT64 local-use prefix", "http://[64:ff9b:1::a00:1]/", INTERNAL),
    ("6to4 around loopback", "http://[2002:7f00:1::]/", INTERNAL),
    ("6to4 around 10/8", "http://[2002:a00:1::1]/", INTERNAL),
    ("6to4 around link-local", "http://[2002:a9fe:a9fe::1]/", INTERNAL),
    ("ISATAP around loopback", "http://[2a00:1:2:3:0:5efe:7f00:1]/", INTERNAL),
    ("ISATAP around loopback, dotted", "http://[2a00:1:2:3:0:5efe:127.0.0.1]/", INTERNAL),
    ("ISATAP around 10/8, unique bit set", "http://[2a00:1:2:3:200:5efe:a00:5]/", INTERNAL),
    ("ISATAP on link-local", "http://[fe80::5efe:5db8:d822]/", INTERNAL),
    ("IPv4-translated loopback", "http://[::ffff:0:7f00:1]/", INTERNAL),
    ("IPv4-translated link-local", "http://[::ffff:0:169.254.169.254]/", INTERNAL),
    ("IPv4-translated public address", f"http://[::ffff:0:{PUBLIC}]/", INTERNAL),
    ("NAT64 local-use prefix around a public address", "http://[64:ff9b:1::5db8:d822]/", INTERNAL),
    ("name resolving to an IPv4-translated address", "http://siit.example/", INTERNAL),
    ("Teredo", "http://[2001:0:4136:e378:8000:63bf:3fff:fdd2]/", INTERNAL),
    # --- other internal IPv6 ---------------------------------------------------
    ("unique local", "http://[fd00::1]/", INTERNAL),
    ("site-local", "http://[fec0::1]/", INTERNAL),
    ("site-local, upper end", "http://[feff:ffff::1]/", INTERNAL),
    ("segment-routing range", "http://[5f00::1]/", INTERNAL),
    ("unassigned, right above the global range", "http://[4000::1]/", INTERNAL),
    ("unassigned, right below the global range", "http://[1fff:ffff::1]/", INTERNAL),
    ("unassigned 100:0:0:1::/64", "http://[100:0:0:1::1]/", INTERNAL),
    ("unassigned 8000::/3", "http://[8000::1]/", INTERNAL),
    ("multicast IPv6, global scope", "http://[ff0e::1]/", INTERNAL),
    ("documentation IPv6", "http://[2001:db8::1]/", INTERNAL),
    ("documentation IPv6, second range", "http://[3fff::1]/", INTERNAL),
    ("link-local IPv6", "http://[fe80::1]/", INTERNAL),
    ("link-local IPv6 with zone", "http://[fe80::1%25lo0]/", INTERNAL),
    # --- internal and special IPv4 ----------------------------------------------
    ("link-local 169.254.169.254", "http://169.254.169.254/latest/meta-data/", INTERNAL),
    ("link-local", "http://169.254.1.1/", INTERNAL),
    ("carrier-grade NAT", "http://100.64.0.1/", INTERNAL),
    ("carrier-grade NAT, upper part", "http://100.100.100.200/", INTERNAL),
    ("private 10/8", "http://10.0.0.1/", INTERNAL),
    ("private 172.16/12", "http://172.16.0.1/", INTERNAL),
    ("private 192.168/16", "http://192.168.1.1/", INTERNAL),
    ("benchmark net", "http://198.18.0.1/", INTERNAL),
    ("documentation net", "http://192.0.2.1/", INTERNAL),
    ("IETF protocol assignments", "http://192.0.0.8/", INTERNAL),
    ("multicast", "http://224.0.0.1/", INTERNAL),
    ("broadcast", "http://255.255.255.255/", INTERNAL),
    ("reserved", "http://240.0.0.1/", INTERNAL),
    # --- names -------------------------------------------------------------------
    ("name with a public and a private address", "http://mixed.example/", INTERNAL),
    ("internal name", "http://intern.corp/", INTERNAL),
    ("name with a unique-local address only", "http://v6only.example/", INTERNAL),
    ("name that does not resolve", "http://gibt-es-nicht.invalid/", "WH.no-resolve"),
    ("unicode host", "http://münchen.example/", "WH.no-resolve"),
    ("full-width digits", "http://１２７.０.０.１/", "WH.no-resolve"),
    ("ideographic full stop", "http://127。0。0。1/", "WH.no-resolve"),
    ("circled digits", "http://①②⑦.0.0.1/", "WH.no-resolve"),
    # --- the URL itself ------------------------------------------------------------
    ("userinfo in front of the address", "http://public.example@127.0.0.1/", "WH.credentials"),
    ("userinfo with password", "http://u:p@public.example/", "WH.credentials"),
    ("backslash in the userinfo", "http://public.example\\@127.0.0.1/", "WH.credentials"),
    ("empty userinfo", "http://@127.0.0.1/", INTERNAL),
    ("address, then fragment with a name", "http://127.0.0.1#@public.example/", INTERNAL),
    ("address, then query with a name", "http://127.0.0.1?@public.example/", INTERNAL),
    ("tab in the scheme", "ht\ttp://127.0.0.1/", INTERNAL),
    ("file scheme", "file:///etc/passwd", "WH.scheme"),
    ("gopher scheme", "gopher://127.0.0.1:25/_x", "WH.scheme"),
    ("ftp scheme", "ftp://public.example/", "WH.scheme"),
    ("no scheme", "//127.0.0.1/", "WH.scheme"),
    ("port 0", "http://public.example:0/", "WH.port"),
    ("port out of range", "http://public.example:99999/", "WH.port"),
    ("no host", "http:///x", "WH.no-host"),
]


@pytest.mark.parametrize(
    ("url", "code"), [(url, code) for _what, url, code in TABLE], ids=[w for w, _u, _c in TABLE]
)
def test_every_notation_keeps_its_verdict(url: str, code: str | None) -> None:
    if code is None:
        assert_url_allowed(url)
        assert resolve_target(url).ip  # ... and it is pinned to an address
        return
    with pytest.raises(WebhookError) as exc:
        resolve_target(url)
    assert exc.value.code == code
    assert exc.value.status == 422


def test_the_table_has_no_duplicates_and_covers_both_verdicts() -> None:
    urls = [url for _what, url, _code in TABLE]

    assert len(urls) == len(set(urls))
    assert sum(code is None for _w, _u, code in TABLE) >= 8
    assert sum(code == INTERNAL for _w, _u, code in TABLE) >= 55


@pytest.mark.parametrize(
    ("address", "public"),
    [
        (PUBLIC_NAT64, True),
        ("64:ff9b::808:808", True),
        ("64:ff9b::7f00:1", False),
        ("64:ff9b::a00:5", False),
        ("64:ff9b::ffff:ffff", False),
        ("64:ff9b::1", False),  # carries 0.0.0.1
        ("::7f00:1", False),
        ("::5db8:d822", False),
        ("::ffff:93.184.216.34", True),
        ("::ffff:10.0.0.5", False),
        ("2606:4700:4700::1111", True),
        ("fd00::5db8:d822", False),
        ("not an address", False),
    ],
)
def test_an_address_that_carries_another_is_judged_by_it(address: str, public: bool) -> None:
    assert _is_public(address) is public


def test_only_the_assigned_range_can_be_public() -> None:
    """The first 16 bits decide, not a list of known exceptions: one address of
    every block outside ``2000::/3`` is internal, whatever Python says of it."""

    outside = [f"{top:x}::1234:5678:1" for top in range(0x10000) if top >> 13 != 1]
    assert not [address for address in outside if _is_public(address)]


def test_all_callers_share_the_one_verdict() -> None:
    """The dry run reports exactly what creating a subscription would say."""

    for _what, url, code in TABLE:
        preview = outbox_module.preview_delivery(url, "task.completed", "")
        assert (preview.allowed, preview.reason_code or None) == (code is None, code), url


def test_an_operator_target_may_still_be_any_address() -> None:
    """A server-configured push target is vouched for by the operator -- also
    inside these ranges; the table is about targets written in a model."""

    for url in ("http://[64:ff9b::a00:5]/hook", "http://[::10.0.0.5]/hook", "http://10.0.0.5/hook"):
        assert resolve_target(url, allow_internal=True).ip
