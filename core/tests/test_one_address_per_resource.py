# SPDX-License-Identifier: BUSL-1.1
"""The API answers under exactly one address and never sends a caller to another.

A redirect would have to name a full address, and the server does not know
the one it is reached by: a proxy in front ends TLS and strips a prefix
(``/api``). So an address with a trailing slash is answered like any unknown
one -- 404, nothing executed -- plus a sentence that names the reason.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import procworks.api as api_module

client = TestClient(api_module.app, follow_redirects=False)


def _assert_slash_refusal(res, path: str) -> None:  # type: ignore[no-untyped-def]
    assert res.status_code == 404, (path, res.status_code)
    assert "location" not in res.headers, path
    detail = res.json()["detail"]
    assert detail["code"] == "REQ.trailing-slash", path
    assert detail["params"] == {}
    assert "slash" in detail["message"]


@pytest.mark.parametrize(
    "path", ["/schemas/", "/schemas/x/", "/health/", "/v1/external-tasks/", "/gibt-es-nicht/",
             "/schemas//"]
)
@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_a_trailing_slash_is_a_404_with_the_reason(method: str, path: str) -> None:
    res = client.request(method, path, headers={"Host": "anderswo.example"})

    _assert_slash_refusal(res, path)
    assert "anderswo" not in res.text


def test_a_request_with_a_body_is_not_executed_and_not_sent_on() -> None:
    before = api_module._store.list_ids()

    res = client.post("/schemas/", json={"name": "Nie angelegt"})

    _assert_slash_refusal(res, "/schemas/")
    assert api_module._store.list_ids() == before


def test_no_route_of_the_api_redirects_a_trailing_slash() -> None:
    """The whole class: every documented address, with every method it knows."""

    paths = api_module.app.openapi()["paths"]
    assert len(paths) > 100
    for path, operations in paths.items():
        for method in operations:
            res = client.request(method.upper(), path.replace("{", "").replace("}", "") + "/")
            _assert_slash_refusal(res, f"{method} {path}/")


def test_the_other_answers_stay_as_they_were() -> None:
    unknown = client.get("/gibt-es-nicht")
    assert (unknown.status_code, unknown.json()) == (404, {"detail": "Not Found"})
    root = client.get("/")
    assert (root.status_code, root.json()) == (404, {"detail": "Not Found"})
    wrong_method = client.post("/health")
    assert wrong_method.status_code == 405
    assert client.get("/health").status_code == 200
