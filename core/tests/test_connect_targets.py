# SPDX-License-Identifier: BUSL-1.1
"""An operator can limit which servers the web client contacts.

The policy the web server sends with the client names this server and -- so
that a company login works without further ado -- any server over HTTPS. With
``CSP_CONNECT_SRC`` an operator narrows the second part. Pinned here:

* without the setting (or with an empty one) the header is unchanged,
* a value changes the one directive and nothing else in the header,
* a value that is no list of sources allows this server only,
* the value is never pasted into the configuration of the web server,
* Compose, the settings template and the chart hand it to the web server.

What the web server sends is read from the Caddyfile (:mod:`caddy_policy`);
there is no Caddy in the test environment.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from caddy_policy import connect_sources, delivered_policy

_DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
_CADDYFILE = _DEPLOY / "Caddyfile"

pytestmark = pytest.mark.skipif(not _CADDYFILE.is_file(), reason="no deploy/")


def _caddyfile() -> str:
    return _CADDYFILE.read_text(encoding="utf-8")


def _directives(policy: str) -> dict[str, str]:
    """Directive name -> its sources; a name that occurs twice fails."""

    pairs = [part.strip().partition(" ")[::2] for part in policy.split(";")]
    directives = dict(pairs)
    assert len(directives) == len(pairs), "a directive occurs twice"
    return directives


@pytest.mark.parametrize("setting", [None, ""])
def test_without_the_setting_the_client_reaches_any_https_server(setting: str | None) -> None:
    policy = delivered_policy(_caddyfile(), setting)

    assert _directives(policy)["connect-src"] == "'self' https:"


@pytest.mark.parametrize(
    ("setting", "sources"),
    [
        ("self", "'self' 'self'"),
        ("'self'", "'self' 'self'"),
        ("https://login.example.com", "'self' https://login.example.com"),
        ("https://a.example https://b.example:8443",
         "'self' https://a.example https://b.example:8443"),
        ("https://[2001:db8::1]:8443", "'self' https://[2001:db8::1]:8443"),
        ("https://*.example.com", "'self' https://*.example.com"),
    ],
)
def test_the_setting_replaces_only_the_other_servers(setting: str, sources: str) -> None:
    narrowed = _directives(delivered_policy(_caddyfile(), setting))
    standard = _directives(delivered_policy(_caddyfile(), None))

    assert narrowed.pop("connect-src") == sources
    standard.pop("connect-src")
    assert narrowed == standard


@pytest.mark.parametrize(
    "setting",
    [
        "https://a.example; script-src-elem *",  # a further directive
        "https://a.example, https://b.example",  # a comma starts a second policy
        'https://a.example" b',
        'x"\n\t\t\tX-Frame-Options "ALLOWALL',
        "https://a.example\nX-Test: 1",
        "https://a.example\n",
        "{env.PATH}",
        "a`b",
        "ä",
    ],
)
def test_a_value_that_is_no_list_of_sources_allows_this_server_only(setting: str) -> None:
    assert connect_sources(_caddyfile(), setting) == "'self'"


def test_the_setting_is_a_value_and_never_part_of_the_configuration() -> None:
    """``{$NAME}`` would paste the text into the file before it is read; a
    quote in it could then end the header early."""

    text = _caddyfile()

    assert "{$CSP_CONNECT_SRC" not in text
    assert text.count("{env.CSP_CONNECT_SRC}") == 1
    assert "CSP_CONNECT_SRC" in text.split("\n{\n", 1)[0]  # named in the header comment


def test_the_setting_reaches_the_web_server() -> None:
    compose = (_DEPLOY / "docker-compose.full.yml").read_text(encoding="utf-8")
    web = compose[compose.index("\n  web:\n"):compose.index("\n  backup:\n")]
    values = (_DEPLOY / "helm" / "values.yaml").read_text(encoding="utf-8")
    template = (_DEPLOY / "helm" / "templates" / "web-deployment.yaml").read_text("utf-8")

    assert '      CSP_CONNECT_SRC: "${CSP_CONNECT_SRC:-}"\n' in web
    assert re.search(r'(?m)^  connectSrc: ""\r?$', values)
    assert re.search(
        r"- name: CSP_CONNECT_SRC\r?\n\s*value: \{\{ \.Values\.web\.connectSrc "
        r'\| default "" \| quote \}\}',
        template,
    )


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ('"" "https:"', '"" "*"', None),
        ("\t\tmap {env.CSP_CONNECT_SRC}", "\t\tmap {env.OTHER}", "exactly one table"),
        ('\t\t\tdefault "\'self\'"', "\t\t\tdefault", "unknown row"),
        ("Content-Security-Policy", "X-Other", "exactly one Content-Security-Policy"),
    ],
)
def test_the_reader_notices_a_changed_file(old: str, new: str, reason: str | None) -> None:
    changed = _caddyfile().replace(old, new)
    assert changed != _caddyfile()

    if reason is None:
        assert delivered_policy(changed, None) != delivered_policy(_caddyfile(), None)
    else:
        with pytest.raises(AssertionError, match=reason):
            delivered_policy(changed, None)
