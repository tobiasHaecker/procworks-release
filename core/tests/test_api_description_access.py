# SPDX-License-Identifier: BUSL-1.1
"""The API description is only handed to somebody who is logged in.

The machine-readable description (``/openapi.json``) lists every endpoint of
the API, the administrative ones included. As soon as a login is active it is
read like every other content of the API: with a verified identity that holds
a role -- a service token counts, a session that still carries its initial
password does not. Where people log in, the origin of the application runs
only scripts the application delivers itself: the two interactive pages
(``/docs``, ``/redoc``) load theirs from another server, so they exist only
in the open mode of local development and are unknown paths everywhere else.

The open mode itself is pinned as it always was: description and both pages
without a token, the pages exactly as the framework builds them.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.testclient import TestClient

import procworks.api as api_module
from procworks.api import _maybe_mount_web, app
from procworks.auth_jwt import JwtAuthBackend
from procworks.auth_password import (
    InMemoryCredentialStore,
    PasswordAuthBackend,
    hash_password,
)
from procworks.auth_token import TokenAuthBackend

client = TestClient(app)

DESCRIPTION = "/openapi.json"
#: The two interactive pages and the helper page Swagger UI redirects to.
PAGES = ("/docs", "/redoc", "/docs/oauth2-redirect")

ROLES = ("admin", "modeler", "operator", "viewer")
PASSWORD = "ein-langes-passwort-1"
WORKER = {
    "worker-geheim": {
        "subject": "erp-worker",
        "roles": ["integration"],
        "scopes": ["tasks:fetch"],
    }
}
TOKENS = {
    "viewer-token": {"subject": "leo", "roles": ["viewer"]},
    "service-token": {"subject": "erp", "roles": ["integration"], "scopes": ["data:read"]},
}

JWT_NOW = 1_754_700_000.0
JWT_ISSUER = "https://idp.example.org/realm"
JWT_AUDIENCE = "procworks"
JWT_SECRET = "ein-gemeinsames-geheimnis-mit-mehr-als-32-zeichen"


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _jwt(**claims: Any) -> str:
    """A signed HS256 token of the test identity provider (valid for ten minutes)."""

    payload: dict[str, Any] = {
        "iss": JWT_ISSUER,
        "aud": JWT_AUDIENCE,
        "exp": JWT_NOW + 600,
        "sub": "anna",
        "roles": ["operator"],
    }
    payload.update(claims)
    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = _b64(json.dumps(payload).encode())
    signature = hmac.new(JWT_SECRET.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64(signature)}"


@pytest.fixture
def password_mode() -> Iterator[PasswordAuthBackend]:
    """Password login with one ready login per role and one service token."""

    backend = PasswordAuthBackend(
        InMemoryCredentialStore(), machine_tokens=TokenAuthBackend(WORKER)
    )
    ready = hash_password(PASSWORD)
    for role in ROLES:
        backend.create_user(subject=role, roles=[role], login=role)
        user = backend.store.get_user(role)
        assert user is not None
        backend.store.put_user(
            user.model_copy(update={"password_hash": ready, "must_change": False})
        )
    original = api_module._auth_backend
    api_module._auth_backend = backend
    try:
        yield backend
    finally:
        api_module._auth_backend = original


@pytest.fixture
def token_mode() -> Iterator[None]:
    """Static tokens: one reader and one service token."""

    original = api_module._auth_backend
    api_module._auth_backend = TokenAuthBackend(TOKENS)
    try:
        yield
    finally:
        api_module._auth_backend = original


@pytest.fixture
def jwt_mode() -> Iterator[None]:
    """Tokens of an identity provider, checked with a shared secret."""

    original = api_module._auth_backend
    api_module._auth_backend = JwtAuthBackend(
        issuer=JWT_ISSUER,
        audience=JWT_AUDIENCE,
        hs256_secret=JWT_SECRET,
        now=lambda: JWT_NOW,
    )
    try:
        yield
    finally:
        api_module._auth_backend = original


def _is_the_description(body: Any) -> bool:
    """``body`` is the OpenAPI document of this API (not an error answer)."""

    return (
        isinstance(body, dict)
        and "openapi" in body
        and "/schemas" in body.get("paths", {})
        and "/admin/reset" in body.get("paths", {})
    )


def _assert_unknown_path(resp: Any) -> None:
    """The answer is the one of a path the API does not know, and loads nothing."""

    assert resp.status_code == 404, resp.text
    assert resp.json() == {"detail": "Not Found"}
    assert "http://" not in resp.text and "https://" not in resp.text
    assert "<script" not in resp.text


# --- open mode: unchanged --------------------------------------------------


def test_open_mode_serves_the_description_without_a_token() -> None:
    resp = client.get(DESCRIPTION)
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/json"
    assert _is_the_description(resp.json())
    # The document is the one the application builds for itself.
    assert resp.json() == app.openapi()


def test_open_mode_serves_both_interactive_pages_as_the_framework_builds_them() -> None:
    docs = client.get("/docs")
    assert docs.status_code == 200
    assert docs.headers["content-type"].startswith("text/html")
    expected_docs = get_swagger_ui_html(
        openapi_url="/openapi.json",
        title=f"{app.title} - Swagger UI",
        oauth2_redirect_url="/docs/oauth2-redirect",
    )
    assert docs.content == expected_docs.body

    redoc = client.get("/redoc")
    assert redoc.status_code == 200
    expected_redoc = get_redoc_html(openapi_url="/openapi.json", title=f"{app.title} - ReDoc")
    assert redoc.content == expected_redoc.body

    redirect = client.get("/docs/oauth2-redirect")
    assert redirect.status_code == 200
    assert redirect.headers["content-type"].startswith("text/html")


def test_the_description_does_not_list_its_own_paths() -> None:
    """Description and pages describe the API, they are not part of it."""

    paths = app.openapi()["paths"]
    for path in (DESCRIPTION, *PAGES):
        assert path not in paths


# --- password mode ---------------------------------------------------------


def test_description_needs_a_login_in_password_mode(
    password_mode: PasswordAuthBackend,
) -> None:
    anonymous = client.get(DESCRIPTION)
    assert anonymous.status_code == 401, anonymous.text
    assert anonymous.headers["WWW-Authenticate"] == "Bearer"
    assert not _is_the_description(anonymous.json())
    assert "paths" not in anonymous.text

    wrong = client.get(DESCRIPTION, headers=_bearer("kein-gueltiges-token"))
    assert wrong.status_code == 401, wrong.text
    assert "paths" not in wrong.text


@pytest.mark.parametrize("role", ROLES)
def test_every_role_reads_the_description(
    password_mode: PasswordAuthBackend, role: str
) -> None:
    session = password_mode.login(role, PASSWORD).token
    resp = client.get(DESCRIPTION, headers=_bearer(session))
    assert resp.status_code == 200, resp.text
    assert _is_the_description(resp.json())


def test_a_service_token_reads_the_description(
    password_mode: PasswordAuthBackend,
) -> None:
    """An integration is built against the description, so its token reads it."""

    resp = client.get(DESCRIPTION, headers=_bearer("worker-geheim"))
    assert resp.status_code == 200, resp.text
    assert _is_the_description(resp.json())


def test_a_pending_initial_password_does_not_read_the_description(
    password_mode: PasswordAuthBackend,
) -> None:
    _user, initial = password_mode.create_user(subject="neu", roles=["admin"], login="neu")
    session = password_mode.login("neu", initial).token
    resp = client.get(DESCRIPTION, headers=_bearer(session))
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["code"] == "PW.change-required"
    assert "paths" not in resp.text


@pytest.mark.parametrize("page", PAGES)
def test_interactive_pages_are_unknown_paths_in_password_mode(
    password_mode: PasswordAuthBackend, page: str
) -> None:
    _assert_unknown_path(client.get(page))
    # Not a question of rights: an administrator does not get them either.
    admin = password_mode.login("admin", PASSWORD).token
    _assert_unknown_path(client.get(page, headers=_bearer(admin)))


# --- token mode ------------------------------------------------------------


def test_description_needs_a_token_in_token_mode(token_mode: None) -> None:
    anonymous = client.get(DESCRIPTION)
    assert anonymous.status_code == 401, anonymous.text
    assert "paths" not in anonymous.text
    for token in ("viewer-token", "service-token"):
        resp = client.get(DESCRIPTION, headers=_bearer(token))
        assert resp.status_code == 200, resp.text
        assert _is_the_description(resp.json())


@pytest.mark.parametrize("page", PAGES)
def test_interactive_pages_are_unknown_paths_in_token_mode(
    token_mode: None, page: str
) -> None:
    _assert_unknown_path(client.get(page))
    _assert_unknown_path(client.get(page, headers=_bearer("viewer-token")))


# --- JWT mode --------------------------------------------------------------


def test_description_needs_a_valid_token_in_jwt_mode(jwt_mode: None) -> None:
    anonymous = client.get(DESCRIPTION)
    assert anonymous.status_code == 401, anonymous.text
    assert "paths" not in anonymous.text

    resp = client.get(DESCRIPTION, headers=_bearer(_jwt()))
    assert resp.status_code == 200, resp.text
    assert _is_the_description(resp.json())


def test_an_identity_without_any_role_does_not_read_the_description(
    jwt_mode: None,
) -> None:
    """A token of the identity provider that carries no role of this application."""

    stranger = _jwt(sub="fremd", roles=["rolle-eines-anderen-systems"])
    # The identity itself is valid ...
    assert client.get("/auth/me", headers=_bearer(stranger)).status_code == 200
    # ... but like every other content, the description needs a role.
    resp = client.get(DESCRIPTION, headers=_bearer(stranger))
    assert resp.status_code == 403, resp.text
    assert resp.json() == {"detail": "forbidden"}


@pytest.mark.parametrize("page", PAGES)
def test_interactive_pages_are_unknown_paths_in_jwt_mode(jwt_mode: None, page: str) -> None:
    _assert_unknown_path(client.get(page))
    _assert_unknown_path(client.get(page, headers=_bearer(_jwt(roles=["admin"]))))


# --- no script of a foreign server once logins are on -------------------------


def test_no_answer_names_a_script_of_a_foreign_server_once_logins_are_on(
    password_mode: PasswordAuthBackend,
) -> None:
    """Neither the pages nor the unprotected endpoints point a browser elsewhere."""

    for path in (*PAGES, DESCRIPTION, "/health", "/auth/config"):
        text = client.get(path).text
        assert "cdn." not in text, path
        assert "<script" not in text, path


# --- the application served together with the client ------------------------


def _co_served_probe(tmp_path: Path) -> TestClient:
    """An application of its own that serves a client folder like the product.

    It keeps the framework's own ``/docs`` page, so the test sees what the
    protection headers do with such a page independently of whether the
    product still serves one.
    """

    (tmp_path / "index.html").write_text("<!doctype html><title>spa</title>", encoding="utf-8")
    probe = FastAPI()
    assert _maybe_mount_web(probe, str(tmp_path)) is True
    return TestClient(probe)


def test_co_served_pages_keep_their_exemption_in_open_mode(tmp_path: Path) -> None:
    """Open mode: the pages work as before, so the script policy leaves them out."""

    probe = _co_served_probe(tmp_path)
    assert "content-security-policy" in probe.get("/").headers
    for page in ("/docs", "/redoc"):
        resp = probe.get(page)
        assert resp.status_code == 200
        assert "content-security-policy" not in resp.headers, page


def test_co_served_pages_have_no_exemption_once_logins_are_on(
    tmp_path: Path, token_mode: None
) -> None:
    """With a login nothing outside the API paths is left out of the script policy."""

    probe = _co_served_probe(tmp_path)
    for page in ("/docs", "/redoc", DESCRIPTION):
        resp = probe.get(page)
        assert resp.headers["content-security-policy"] == (
            api_module.SPA_SECURITY_HEADERS["Content-Security-Policy"]
        ), page
        assert resp.headers["x-frame-options"] == "DENY", page
    # API answers stay as they were: no script policy on JSON of the API.
    assert "content-security-policy" not in probe.get("/api/openapi.json").headers
