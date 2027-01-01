# SPDX-License-Identifier: BUSL-1.1
"""What a 422 of the request validation repeats of the request.

A request of the wrong form is answered with the framework's list of errors;
each names its place (``loc``), its kind (``type``), a sentence (``msg``) and
repeats what was received there (``input``). The promises guarded here:

* an ordinary request is answered exactly as ever, ``input`` included;
* the answer is small however large the request was: what does not fit the
  limit is replaced by a fixed note, and the error still says where and what;
* a password is never repeated: under ``/auth/`` no input is, and every route
  that takes a password lies there.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import procworks.api as api_module
from procworks.api import (
    DEFAULT_MAX_BODY_BYTES,
    INPUT_NOT_REPEATED,
    MAX_JSON_DEPTH,
    MAX_REPEATED_INPUT,
    app,
)

client = TestClient(app)

_JSON = {"Content-Type": "application/json"}
_SECRET = "Geheim-4711"

#: More than any answer below needs: the limit plus the frame of the errors.
_SMALL_ANSWER = 2 * MAX_REPEATED_INPUT


def _errors(res: Any) -> list[dict[str, Any]]:
    """The error list of a 422 of the request validation."""

    assert res.status_code == 422, res.text[:300]
    detail = res.json()["detail"]
    assert isinstance(detail, list) and detail
    return detail


# --- a password is never repeated -------------------------------------------


@pytest.mark.parametrize(
    ("path", "body", "loc", "kind"),
    [
        # The error lies at another field: its input is the whole request.
        ("/auth/login", {"password": _SECRET}, ["body", "login"], "missing"),
        ("/auth/login", {"Login": "e", "password": _SECRET}, ["body", "login"], "missing"),
        ("/auth/login", {"login": "e", "password": [_SECRET]}, ["body", "password"], "string_type"),
        ("/auth/login", ["e", _SECRET], ["body"], "model_attributes_type"),
        ("/auth/login", _SECRET, ["body"], "model_attributes_type"),
        ("/auth/change-password", {"new_password": _SECRET}, ["body", "current_password"],
         "missing"),
        ("/auth/change-password", {"current_password": _SECRET, "new_password": 4711},
         ["body", "new_password"], "string_type"),
    ],
)
def test_an_answer_never_repeats_a_password(
    path: str, body: object, loc: list[str], kind: str
) -> None:
    res = client.post(path, json=body)

    [error] = _errors(res)
    # What is wrong, and where, stays readable ...
    assert (error["loc"], error["type"]) == (loc, kind)
    assert error["msg"]
    # ... the value does not come back.
    assert error["input"] == INPUT_NOT_REPEATED
    assert _SECRET not in res.text and "4711" not in res.text


def test_a_password_in_a_body_that_is_not_json_is_not_repeated_either() -> None:
    res = client.post(
        "/auth/login",
        content=json.dumps({"login": "e", "password": _SECRET}),
        headers={"Content-Type": "text/plain"},
    )

    assert _errors(res)[0]["input"] == INPUT_NOT_REPEATED
    assert _SECRET not in res.text


def test_a_password_in_broken_json_is_not_repeated() -> None:
    res = client.post(
        "/auth/login", content='{"login": "e", "password": "' + _SECRET, headers=_JSON
    )

    assert _errors(res)[0]["type"] == "json_invalid"
    assert _SECRET not in res.text


def test_the_promise_holds_behind_a_path_prefix_of_the_deployment() -> None:
    prefixed = TestClient(app, root_path="/prozesse")

    res = prefixed.post("/prozesse/auth/login", json={"password": _SECRET})

    assert _errors(res)[0]["loc"] == ["body", "login"]
    assert _SECRET not in res.text


def _api_routes(routes: Any) -> Iterator[APIRoute]:
    """Every API route, those of the included routers too."""

    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif hasattr(route, "original_router"):
            yield from _api_routes(route.original_router.routes)


def test_every_route_that_takes_a_password_is_covered() -> None:
    """A request model with a password field belongs under ``/auth/``."""

    taking = {}
    for route in _api_routes(app.routes):
        if route.body_field is None:
            continue
        fields = getattr(route.body_field.field_info.annotation, "model_fields", {})
        if any("password" in name for name in fields):
            taking[route.path] = sorted(fields)
    assert set(taking) >= {"/auth/login", "/auth/change-password"}  # the scan sees them
    assert [path for path in taking if not path.startswith("/auth/")] == []


# --- an ordinary request is answered as ever ---------------------------------


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/schemas", {}),
        ("/schemas", {"name": ["x", 1, 2.5, None, True, {"tief": [{}]}]}),
        ("/schemas", ["kein", "Objekt"]),
        ("/v1/external-tasks/fetch-and-lock", {"worker_id": 7, "topics": "t", "lock_ms": "lang"}),
        ("/v1/webhooks", {"events": 3, "secret_ref": "WH_SECRET", "text": "ä€😀" * 100}),
    ],
)
def test_an_ordinary_refusal_repeats_its_input_exactly(
    monkeypatch: pytest.MonkeyPatch, path: str, body: object
) -> None:
    """The answer equals the framework's own error list, value for value."""

    raised: list[RequestValidationError] = []
    original = api_module._answered_errors

    def recording(exc: RequestValidationError, *, repeat: bool) -> list[Any]:
        raised.append(exc)
        return original(exc, repeat=repeat)

    monkeypatch.setattr(api_module, "_answered_errors", recording)

    detail = _errors(client.post(path, json=body))

    assert detail == jsonable_encoder(raised[0].errors())
    assert INPUT_NOT_REPEATED not in json.dumps(detail)


# --- the answer is small, however large the request --------------------------


def _filled(unit: str) -> str:
    """A JSON array of ``unit`` as large as a request may be."""

    count = (DEFAULT_MAX_BODY_BYTES - 2) // (len(unit) + 1)
    return "[" + ",".join([unit] * count) + "]"


@pytest.mark.parametrize(
    "body",
    [
        _filled("{}"),
        _filled("0"),
        _filled('""'),
        _filled("[" * (MAX_JSON_DEPTH - 1) + "]" * (MAX_JSON_DEPTH - 1)),
        '"' + "a" * (DEFAULT_MAX_BODY_BYTES - 2) + '"',
        json.dumps({f"feld{i}": i for i in range(40_000)}),
    ],
    ids=["objects", "numbers", "strings", "nested", "one-string", "many-fields"],
)
@pytest.mark.parametrize("path", ["/schemas", "/auth/login"])
def test_a_large_request_gets_a_small_answer(path: str, body: str) -> None:
    res = client.post(path, content=body, headers=_JSON)

    for error in _errors(res):
        assert error["loc"][0] == "body" and error["type"] and error["msg"]
        assert error["input"] == INPUT_NOT_REPEATED
    assert len(res.content) < _SMALL_ANSWER


def test_a_large_body_that_is_not_json_gets_a_small_answer() -> None:
    res = client.post(
        "/schemas",
        content=b"\xff" * DEFAULT_MAX_BODY_BYTES,
        headers={"Content-Type": "application/octet-stream"},
    )

    assert _errors(res)[0]["input"] == INPUT_NOT_REPEATED
    assert len(res.content) < _SMALL_ANSWER


def test_an_input_up_to_the_limit_is_repeated() -> None:
    fits = "a" * (MAX_REPEATED_INPUT - 1)  # a text costs its length and one

    [error] = _errors(client.post("/schemas", json=fits))
    assert error["input"] == fits
    [error] = _errors(client.post("/schemas", json=fits + "a"))
    assert error["input"] == INPUT_NOT_REPEATED


def test_the_limit_holds_for_all_errors_of_an_answer_together() -> None:
    """Several errors of one request may each repeat the same large value."""

    body = {"pad": "a" * (MAX_REPEATED_INPUT * 2 // 3)}

    errors = _errors(client.post("/v1/external-tasks/fetch-and-lock", json=body))

    assert [e["loc"] for e in errors] == [["body", "worker_id"], ["body", "topics"]]
    assert [e["input"] for e in errors] == [body, INPUT_NOT_REPEATED]


@pytest.mark.parametrize(
    ("value", "cost"),
    [
        (None, 1),
        (0, 1),
        ("", 1),
        ("abc", 4),
        (b"abc", 4),
        ([], 1),
        ([0, "ab"], 5),
        ({"ab": [0]}, 6),
    ],
)
def test_the_cost_of_an_input(value: object, cost: int) -> None:
    assert api_module._repeat_cost(value, 100) == cost
    # Judged no further than needed: one over the limit is the verdict.
    assert api_module._repeat_cost(value, cost) == cost
    assert api_module._repeat_cost(value, cost - 1) == cost
    assert api_module._repeat_cost([value] * 1000, 10) == 11
