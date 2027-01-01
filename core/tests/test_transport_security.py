# SPDX-License-Identifier: BUSL-1.1
"""HTTPS is the operating mode; plain HTTP is for a test on one's own machine.

The stack starts on ``:80`` without TLS so that it runs anywhere without a
domain -- logins and session tokens then travel unencrypted. Pinned here:

* the web server sends ``Strict-Transport-Security`` on every answer that
  went out over TLS, and never on plain HTTP (a browser ignores it there,
  and a stack behind an HTTPS proxy of the operator must not announce
  something that proxy has to decide),
* the quick start and the installation guide say, right where the reader
  starts the stack, that ``:80`` is unencrypted, and name the step to HTTPS,
* the published ports can be bound to one interface through ``deploy/.env``;
  the default stays "all interfaces" (the certificate authority and the
  users in the network have to reach ports 80 and 443).

Checked as text (no Caddy in the test environment): with ``:80`` no header,
with a host name the header on every HTTPS answer (also a proxied one) and
none on the redirect from HTTP.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from operator_guides import installation_guide, quick_start

_REPO = Path(__file__).resolve().parents[2]
_CADDYFILE = _REPO / "deploy" / "Caddyfile"
_COMPOSE = _REPO / "deploy" / "docker-compose.full.yml"
_QUICK_START = quick_start()
_INSTALL_GUIDE = installation_guide()

_needs_deploy = pytest.mark.skipif(not _CADDYFILE.is_file(), reason="no deploy/")


def hsts_problems(caddyfile: str) -> list[str]:
    """Why the Caddyfile does not send HSTS exactly on TLS answers (empty =
    fine): the header must exist once, hang on a named matcher, and that
    matcher must be ``protocol https``. A header inside an unconditional
    ``header { ... }`` block would also go out over plain HTTP."""

    lines = [line.strip() for line in caddyfile.splitlines()
             if "Strict-Transport-Security" in line and not line.lstrip().startswith("#")]
    if len(lines) != 1:
        return [f"expected exactly one HSTS line, found {len(lines)}"]
    found = re.fullmatch(
        r'header (@[a-z_]+) Strict-Transport-Security "max-age=(\d+)([^"]*)"', lines[0]
    )
    if found is None:
        return [f"HSTS is not a header on a named matcher: {lines[0]}"]
    matcher, max_age, rest = found.groups()
    problems = []
    if not re.search(rf"(?m)^\s*{re.escape(matcher)} protocol https\s*$", caddyfile):
        problems.append(f"matcher {matcher} is not 'protocol https'")
    if int(max_age) < 15552000:
        problems.append(f"max-age {max_age} is below half a year")
    if "preload" in rest or "includeSubDomains" in rest:
        problems.append("HSTS must not reach beyond this host (includeSubDomains/preload)")
    return problems


@_needs_deploy
def test_the_web_server_sends_hsts_on_tls_answers_only() -> None:
    assert hsts_problems(_CADDYFILE.read_text(encoding="utf-8")) == []


_SITE = '''{$SITE_ADDRESS::80} {
	header {
		X-Content-Type-Options nosniff
%s	}
%s}
'''


@pytest.mark.parametrize(
    ("in_block", "after_block", "reason"),
    [
        ("", "", "expected exactly one HSTS line, found 0"),
        ('\t\tStrict-Transport-Security "max-age=31536000"\n', "",
         "HSTS is not a header on a named matcher"),
        ("", '\theader Strict-Transport-Security "max-age=31536000"\n',
         "HSTS is not a header on a named matcher"),
        ("", '\t@tls path /x\n\theader @tls Strict-Transport-Security "max-age=31536000"\n',
         "matcher @tls is not 'protocol https'"),
        ("", '\t@tls protocol https\n\theader @tls Strict-Transport-Security "max-age=300"\n',
         "max-age 300 is below half a year"),
        ("", '\t@tls protocol https\n'
             '\theader @tls Strict-Transport-Security "max-age=31536000; includeSubDomains"\n',
         "HSTS must not reach beyond this host"),
    ],
)
def test_the_hsts_check_names_what_is_wrong(in_block: str, after_block: str, reason: str) -> None:
    problems = hsts_problems(_SITE % (in_block, after_block))

    assert len(problems) == 1
    assert problems[0].startswith(reason)


def test_the_hsts_check_accepts_the_tls_only_header() -> None:
    site = _SITE % (
        "", '\t@over_tls protocol https\n'
            '\theader @over_tls Strict-Transport-Security "max-age=31536000"\n'
    )

    assert hsts_problems(site) == []


@_needs_deploy
def test_the_published_ports_are_settings_defaulting_to_all_interfaces() -> None:
    compose = _COMPOSE.read_text(encoding="utf-8")
    web = compose[compose.index("\n  web:\n"):compose.index("\n  backup:\n")]

    assert '      - "${PROCWORKS_HTTP_PORT:-80}:80"\n' in web
    assert '      - "${PROCWORKS_HTTPS_PORT:-443}:443"\n' in web


def _section(text: str, start: str, end: str) -> str:
    """The part of ``text`` from the heading ``start`` up to the heading ``end``."""

    assert start in text, f"heading missing: {start!r}"
    begin = text.index(start)
    stop = text.find(end, begin + len(start))
    assert stop != -1, f"nothing like {end!r} after {start!r}"
    return text[begin:stop]


@pytest.mark.skipif(not _QUICK_START.is_file(), reason="quick start not in this checkout")
def test_the_quick_start_says_that_port_80_is_unencrypted_and_how_to_switch() -> None:
    """Between the start command and the first login -- where the reader
    is when the stack comes up -- not in a chapter further down."""

    text = _QUICK_START.read_text(encoding="utf-8")
    start = _section(text, "### Standardfall: Windows Server", "#### Erste Anmeldung")

    assert "unverschlüsselt" in start
    assert "nur für den Test am eigenen Rechner" in start
    assert "#https-einschalten" in start
    step = _section(text, "### HTTPS einschalten", "\n### ")
    assert "SITE_ADDRESS=" in step and "ACME_EMAIL=" in step and "deploy/.env" in step
    assert "docker compose -f deploy/docker-compose.full.yml up -d" in step


@pytest.mark.skipif(not _INSTALL_GUIDE.is_file(), reason="installation guide not in this checkout")
def test_the_installation_guide_puts_https_before_the_first_start() -> None:
    text = _INSTALL_GUIDE.read_text(encoding="utf-8")
    step = _section(text, "### 5.3 HTTPS einschalten", "\n## 6. Stack starten")

    assert "Optional" not in step.splitlines()[0]
    assert "unverschlüsselt" in step
    assert "SITE_ADDRESS=" in step and "ACME_EMAIL=" in step
    # the firewall chapter no longer opens port 80 as "the" way in
    firewall = _section(text, "## 10. Netzwerk / Firewall", "### Anmeldesperre")
    assert "unverschlüsselt" in firewall
