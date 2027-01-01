# SPDX-License-Identifier: BUSL-1.1
"""The single container sends the protection headers the proxy sends.

Usually a proxy serves the web client and puts two headers on **every**
response (web client and API alike): ``X-Content-Type-Options: nosniff`` and
a ``Referrer-Policy``. When the API server delivers the web client itself
(``PROCWORKS_WEB_DIR``, one container = whole app), no proxy is in front, so
the server adds the same headers itself. The promises pinned here:

* every response of the single container carries both headers, exactly once;
* the list equals the site-wide header block of the delivered proxy
  configuration -- a header added to one of them without the other fails;
* ``Strict-Transport-Security`` is **not** among them: this process speaks
  plain HTTP, and that header belongs to whatever ends TLS in front of it;
* without the co-served web client (the proxy adds the headers) the API
  server adds nothing -- that way of running it is unchanged.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from fastapi.testclient import TestClient

from procworks import api as api_module
from procworks.api import (
    SITE_SECURITY_HEADERS,
    SPA_SECURITY_HEADERS,
    _maybe_mount_web,
)

REPO = Path(__file__).resolve().parents[2]
WEB_DIR = REPO / "web"
CADDYFILE = REPO / "deploy" / "Caddyfile"

needs_web = pytest.mark.skipif(
    not (WEB_DIR / "index.html").is_file(), reason="web/ SPA not present in this checkout"
)


def _single_container() -> FastAPI:
    """A small app that serves the web client itself, like the single container.

    It has one JSON route (reachable as ``/auth/config`` and, through the
    prefix shim, as ``/api/auth/config``) and one route whose answer already
    carries one of the headers.
    """

    probe = FastAPI()

    @probe.get("/auth/config")
    def _config() -> dict[str, bool]:
        return {"ok": True}

    @probe.get("/download")
    def _download() -> Response:
        return JSONResponse({"ok": True}, headers={"X-Content-Type-Options": "nosniff"})

    assert _maybe_mount_web(probe, str(WEB_DIR)) is True
    return probe


def _proxy_site_headers() -> dict[str, str]:
    """The headers the delivered proxy sets on every response.

    Read from the one unconditional ``header { ... }`` block of the snippet
    ``(site_headers)`` in the Caddyfile (one tab deep; the block of the web
    client's own headers sits deeper, a header bound to a matcher is a single
    line). That the site and its error answers import the snippet is checked
    in ``test_client_and_api_addresses.py``.
    Removals (``-Name``) and comments are not headers that are sent.

    :returns: header name -> value, quotes removed.
    """

    text = CADDYFILE.read_text(encoding="utf-8")
    blocks = re.findall(r"\n\theader \{\n(.*?)\n\t\}", text, flags=re.DOTALL)
    assert len(blocks) == 1, "expected exactly one site-wide header block in the Caddyfile"
    found: dict[str, str] = {}
    for raw in blocks[0].splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "-")):
            continue
        name, _, value = line.partition(" ")
        found[name] = value.strip().strip('"')
    return found


@needs_web
@pytest.mark.parametrize(
    "path",
    ["/", "/app.js", "/styles.css", "/js/core.js", "/api/auth/config", "/auth/config",
     "/docs", "/openapi.json", "/api/gibt-es-nicht.json"],
)
def test_every_response_of_the_single_container_carries_the_site_headers(path: str) -> None:
    with TestClient(_single_container()) as client:
        response = client.get(path)

    for name, value in SITE_SECURITY_HEADERS.items():
        assert response.headers.get_list(name) == [value], (path, name)


@needs_web
def test_the_site_headers_come_with_the_headers_of_the_web_client_not_instead() -> None:
    """The web client keeps its own headers; API answers keep being without them."""

    with TestClient(_single_container()) as client:
        page = client.get("/")
        api = client.get("/api/auth/config")

    assert page.status_code == 200 and api.status_code == 200
    for name, value in SPA_SECURITY_HEADERS.items():
        assert page.headers.get_list(name) == [value], name
    assert "content-security-policy" not in api.headers
    assert "cache-control" not in api.headers


@needs_web
def test_a_header_the_answer_already_carries_is_not_sent_twice() -> None:
    with TestClient(_single_container()) as client:
        response = client.get("/api/download")

    assert response.status_code == 200
    assert response.headers.get_list("x-content-type-options") == ["nosniff"]
    assert response.headers.get_list("referrer-policy") == [
        SITE_SECURITY_HEADERS["Referrer-Policy"]
    ]


def test_the_site_headers_equal_the_site_wide_block_of_the_proxy() -> None:
    """One list for both ways the app is delivered."""

    assert _proxy_site_headers() == SITE_SECURITY_HEADERS
    assert SITE_SECURITY_HEADERS == {
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "strict-origin-when-cross-origin",
    }


@needs_web
def test_the_single_container_sends_no_transport_security_header() -> None:
    """It speaks plain HTTP; the header is the business of whatever ends TLS."""

    assert "Strict-Transport-Security" not in {**SITE_SECURITY_HEADERS, **SPA_SECURITY_HEADERS}
    with TestClient(_single_container()) as client:
        for path in ("/", "/app.js", "/api/auth/config"):
            assert "strict-transport-security" not in client.get(path).headers, path


def test_without_the_co_served_web_client_the_api_adds_no_site_headers() -> None:
    """Behind the proxy the proxy sets them; the API server stays as it was."""

    plain = FastAPI()

    @plain.get("/auth/config")
    def _config() -> dict[str, bool]:
        return {"ok": True}

    assert _maybe_mount_web(plain, "") is False
    with TestClient(plain) as client:
        probe = client.get("/auth/config")
    with TestClient(api_module.app) as client:
        real = client.get("/health")

    for response in (probe, real):
        assert response.status_code == 200
        for name in SITE_SECURITY_HEADERS:
            assert name.lower() not in response.headers, name
