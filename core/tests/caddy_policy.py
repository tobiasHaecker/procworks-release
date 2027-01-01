# SPDX-License-Identifier: BUSL-1.1
"""Which Content-Security-Policy the delivered web server sends.

The policy in ``deploy/Caddyfile`` has one part an operator can narrow
(``CSP_CONNECT_SRC``). Tests that compare the policy need the header as it
goes out, for a given setting -- read here from the file itself, so that the
file stays the only place that says it.

Imported flat (``from caddy_policy import ...``); the test directory is no
package.
"""

from __future__ import annotations

import re

#: The table that turns the setting into the sources of the directive.
_TABLE = re.compile(
    r"(?m)^\s*map \{env\.CSP_CONNECT_SRC\} \{csp_connect_src\} \{\n(.*?)^\s*\}$", re.DOTALL
)
#: One row: what the setting is compared with, what the directive gets.
_ROW = re.compile(r'\s*("[^"\n]*"|default) "([^"\n]*)"')


def connect_sources(caddyfile: str, setting: str | None) -> str:
    """What ``connect-src`` names besides this server.

    Follows the web server's own rules for such a table: the rows are tried
    in order, ``""`` also fits a variable that is not set, ``"~..."`` is a
    pattern (``${0}`` is what it found), any other text has to be equal, and
    ``default`` is taken when no row fits.

    Args:
        caddyfile: text of the Caddyfile.
        setting: value of ``CSP_CONNECT_SRC``; ``None`` when it is not set.

    Returns:
        The sources, as they stand in the header.

    Raises:
        AssertionError: when the file has not exactly one such table, or a
            row this reader does not know.
    """

    tables = _TABLE.findall(caddyfile)
    assert len(tables) == 1, "expected exactly one table for CSP_CONNECT_SRC"
    rows = [(line, _ROW.fullmatch(line)) for line in tables[0].splitlines()]
    value = setting or ""
    fallback = ""
    found_result: str | None = None
    for line, row in rows:  # every row is read, also behind the one that fits
        assert row is not None, f"unknown row: {line!r}"
        pattern, result = row.group(1).strip('"'), row.group(2)
        if row.group(1) == "default":
            fallback = result
            continue
        if pattern.startswith("~"):
            # "$" is the end of the text in Go, before a final newline in Python
            found = re.search(pattern[1:].removesuffix("$") + r"\Z", value)
            hit = result.replace("${0}", found.group(0)) if found is not None else None
        else:
            hit = result if pattern == value else None
        if found_result is None:
            found_result = hit
    return fallback if found_result is None else found_result


def delivered_policy(caddyfile: str, setting: str | None) -> str:
    """The value of the policy header for a given ``CSP_CONNECT_SRC``.

    Args:
        caddyfile: text of the Caddyfile (or of the block of the web client).
        setting: value of ``CSP_CONNECT_SRC``; ``None`` when it is not set.

    Returns:
        The header value with the sources filled in.

    Raises:
        AssertionError: when the file does not set the header exactly once,
            as one quoted text.
    """

    policies = re.findall(r'(?m)^\s*Content-Security-Policy "([^"\n]*)"$', caddyfile)
    assert len(policies) == 1, "expected exactly one Content-Security-Policy"
    return policies[0].replace("{csp_connect_src}", connect_sources(caddyfile, setting))
