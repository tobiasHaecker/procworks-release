# SPDX-License-Identifier: BUSL-1.1
"""The web client answers under its own address only, and every answer carries
the protection headers -- in both ways the app is delivered.

Below ``/api`` answers the API and nothing else: no page and no script of the
client, whose headers are made for its own address. An address the API does
not know is its own 404, and a known one with a wrong method stays a 405.
The headers go on every kind of answer, also on the ones nobody meant to
give: an unexpected error, a refused request, an error the proxy answers
itself. For the proxy the configuration text is checked here.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from procworks.api import (
    SITE_SECURITY_HEADERS,
    SPA_SECURITY_HEADERS,
    _is_api_address,
    _maybe_mount_web,
)

REPO = Path(__file__).resolve().parents[2]
CADDYFILE = REPO / "deploy" / "Caddyfile"

PAGE = "<!doctype html><title>client</title>"


@pytest.fixture
def container(tmp_path: Path) -> TestClient:
    """The single container in small: a client folder and a few API routes."""

    (tmp_path / "index.html").write_text(PAGE)
    (tmp_path / "js").mkdir()
    (tmp_path / "js" / "core.js").write_text("// client")
    probe = FastAPI(redirect_slashes=False)

    @probe.get("/things")
    def _things() -> list[str]:
        return ["a"]

    @probe.get("/things/{name}")
    def _thing(name: str) -> dict[str, str]:
        return {"name": name}

    @probe.post("/things")
    def _add(body: dict[str, int]) -> dict[str, int]:
        return body

    @probe.get("/refused")
    def _refused() -> None:
        raise HTTPException(401, "no")

    @probe.get("/broken")
    def _broken() -> None:
        raise RuntimeError("unexpected")

    assert _maybe_mount_web(probe, str(tmp_path)) is True
    return TestClient(probe, raise_server_exceptions=False, follow_redirects=False)


@pytest.mark.parametrize(
    "path",
    ["/api", "/api/", "/api/index.html", "/api//index.html", "/api/js/core.js", "/api/js",
     "/api/js/", "/%61pi/index.html", "/api/..%2Findex.html", "/api/%2e%2e%2Fjs/core.js",
     "/api/gibt-es-nicht"],
)
def test_no_file_of_the_client_below_api(container: TestClient, path: str) -> None:
    res = container.get(path)

    assert res.status_code == 404, path
    assert res.json() == {"detail": "Not Found"}
    assert "client" not in res.text


def test_the_client_stays_reachable_under_its_own_address(container: TestClient) -> None:
    assert container.get("/").text == PAGE
    assert container.get("/index.html").text == PAGE
    assert container.get("/js/core.js").text == "// client"


@pytest.fixture
def container_with_pages(tmp_path: Path) -> TestClient:
    """A client folder with an index page in a subfolder, too."""

    for folder in (tmp_path, tmp_path / "hilfe", tmp_path / "hilfe" / "tief"):
        folder.mkdir(exist_ok=True)
        (folder / "index.html").write_text(PAGE)
    (tmp_path / "js").mkdir()
    (tmp_path / "js" / "core.js").write_text("// client")
    probe = FastAPI(redirect_slashes=False)
    assert _maybe_mount_web(probe, str(tmp_path)) is True
    return TestClient(probe, follow_redirects=False)


@pytest.mark.parametrize(
    ("path", "status"),
    [
        # Files, and the folders whose page a trailing slash names.
        ("/", 200), ("/index.html", 200), ("/js/core.js", 200), ("//js//core.js", 200),
        ("/js%2fcore.js", 200), ("/%6as/core.js", 200), ("/js%2f..%2findex.html", 200),
        ("/hilfe/", 200), ("/hilfe/index.html", 200), ("/hilfe/tief/", 200),
        # Folders without the slash, however they are written.
        ("/%2e", 404), ("/js%2f..", 404), ("/js%2f%2e%2e", 404), ("/js/%2e%2e", 404),
        ("//%2e", 404), ("/hilfe", 404), ("//hilfe", 404), ("/hilfe%2f%2e", 404),
        ("/hilfe/tief", 404), ("/hilfe%2ftief", 404), ("/hilfe%2ftief%2f..", 404),
        ("/hilfe?a=b", 404),
        # Folders without a page, and what does not exist.
        ("/js", 404), ("/js/", 404), ("/js%2f", 404), ("/fehlt", 404), ("/fehlt/", 404),
        ("/%2e%2e", 404), ("/%2e%2e%2findex.html", 404),
    ],
)
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_the_client_answers_with_a_file_or_a_404_never_with_another_address(
    container_with_pages: TestClient, method: str, path: str, status: int
) -> None:
    """No redirect: its address would name the scheme this process speaks,
    not the one the browser uses. The headers are those of every answer."""

    # In full, so that "//…" stays a path instead of naming another host.
    res = container_with_pages.request(method, "http://testserver" + path)

    assert (res.status_code, res.headers.get("location")) == (status, None)
    for name, value in {**SITE_SECURITY_HEADERS, **SPA_SECURITY_HEADERS}.items():
        assert res.headers.get_list(name) == [value], name
    if status == 404 and method == "GET":
        assert res.json() == {"detail": "Not Found"}


def test_a_file_the_browser_already_has_is_still_not_sent_again(
    container_with_pages: TestClient,
) -> None:
    """Revalidation (304) is an answer about the file, not another address."""

    etag = container_with_pages.get("/js/core.js").headers["etag"]
    res = container_with_pages.get("/js/core.js", headers={"If-None-Match": etag})
    assert res.status_code == 304


def test_every_file_of_the_client_folder_is_delivered() -> None:
    """The real client: each file under its own address, unchanged."""

    web = REPO / "web"
    if not web.is_dir():
        pytest.skip("no web/")
    probe = FastAPI(redirect_slashes=False)
    assert _maybe_mount_web(probe, str(web)) is True
    client = TestClient(probe, follow_redirects=False)
    files = sorted(p for p in web.rglob("*") if p.is_file())
    assert len(files) > 10
    for file in files:
        res = client.get("/" + quote(file.relative_to(web).as_posix()))
        assert (res.status_code, res.content) == (200, file.read_bytes()), file


def test_a_known_api_address_keeps_its_own_refusals(container: TestClient) -> None:
    """A wrong method is a 405 of the API, not an answer of the file server."""

    wrong = container.delete("/api/things")
    assert wrong.status_code == 405
    assert "GET" in wrong.headers["allow"] or "POST" in wrong.headers["allow"]
    assert container.post("/api/gibt-es-nicht").status_code == 404
    assert container.post("/api/things", json={"n": "x"}).status_code == 422


@pytest.mark.parametrize("name", ["李雷", "Ελένη", "jörg", "100%", "a b"])
def test_an_api_address_with_any_letters_arrives(container: TestClient, name: str) -> None:
    encoded = "".join(f"%{b:02X}" for b in name.encode())

    assert container.get(f"/api/things/{encoded}").json() == {"name": name}
    assert container.get(f"/%61pi/things/{encoded}").json() == {"name": name}


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("GET", "/", 200), ("GET", "/js/core.js", 200), ("GET", "/fehlt.js", 404),
        ("POST", "/", 405), ("GET", "/api/things", 200), ("GET", "/api/refused", 401),
        ("GET", "/api/fehlt", 404), ("DELETE", "/api/things", 405), ("POST", "/api/things", 422),
        ("GET", "/api/broken", 500), ("GET", "/broken", 500),
    ],
)
def test_every_kind_of_answer_carries_the_site_headers_once(
    container: TestClient, method: str, path: str, status: int
) -> None:
    res = container.request(method, path)

    assert res.status_code == status
    for name, value in SITE_SECURITY_HEADERS.items():
        assert res.headers.get_list(name) == [value], name


@pytest.mark.parametrize("path", ["/", "/index.html", "/js/core.js", "/fehlt", "/apifoo",
                                  "/docsfoo", "/docs/..%2Findex.html"])
def test_every_answer_outside_the_api_carries_the_client_headers(
    container: TestClient, path: str
) -> None:
    """Also under an address that only begins like an exempt one."""

    res = container.get(path)

    for name, value in SPA_SECURITY_HEADERS.items():
        assert res.headers.get_list(name) == [value], name


def test_an_unexpected_error_still_reaches_the_log(tmp_path: Path) -> None:
    """The answer is completed here, the error goes on unchanged."""

    (tmp_path / "index.html").write_text(PAGE)
    probe = FastAPI()

    @probe.get("/broken")
    def _broken() -> None:
        raise RuntimeError("the reason for the log")

    assert _maybe_mount_web(probe, str(tmp_path)) is True
    with pytest.raises(RuntimeError, match="the reason for the log"):
        TestClient(probe).get("/api/broken")
    res = TestClient(probe, raise_server_exceptions=False).get("/api/broken")
    assert (res.status_code, res.text) == (500, "Internal Server Error")


# --- the proxy ------------------------------------------------------------------

_needs_deploy = pytest.mark.skipif(not CADDYFILE.is_file(), reason="no deploy/")


def _block(text: str, opening: str) -> str:
    """The lines of the one block opened by ``opening`` one tab deep."""

    found = re.findall(rf"(?m)^\t{re.escape(opening)} \{{\n(.*?)^\t\}}", text, re.DOTALL)
    assert len(found) == 1, f"expected exactly one block {opening!r}"
    return str(found[0])


@_needs_deploy
def test_the_proxy_completes_its_own_errors_too() -> None:
    """Site and both error blocks import the one list of headers."""

    text = CADDYFILE.read_text(encoding="utf-8")
    assert re.search(r"(?m)^\(site_headers\) \{$", text)
    assert len(re.findall(r"(?m)^\timport site_headers$", text)) == 1
    for opening in ("handle_errors 413", "handle_errors"):
        assert "\t\timport site_headers\n" in _block(text, opening), opening
    # an empty answer stays empty: the client tells an outage by it
    general = _block(text, "handle_errors")
    assert "respond" not in general and "reverse_proxy" not in general


@_needs_deploy
def test_both_ways_agree_on_what_an_api_address_is() -> None:
    text = CADDYFILE.read_text(encoding="utf-8")
    assert re.findall(r"(?m)^\t@api (.*)$", text) == ["path /api /api/*"]
    assert "uri strip_prefix /api\n" in _block(text, "handle @api")
    assert [p for p in ("/api", "/api/", "/api/x", "/apifoo", "/", "/x/api/y")
            if _is_api_address(p)] == ["/api", "/api/", "/api/x"]
