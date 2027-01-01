# SPDX-License-Identifier: BUSL-1.1
"""No way to change the organisation of a model in use goes unrecorded.

Deputy, manager, roles, department and hierarchy decide who may do a step. On a
model that is no draft such a change applies to running cases at once, so every
endpoint that makes one leaves an ``ORG_ASSIGNMENT_CHANGED`` for each relation it
changed: who, what, from what to what, in which model.

This guard names no endpoint. It takes every changing route below
``/schemas/{schema_id}`` (and ``/org-models/{org_id}``) as the application has it,
builds requests from the declared body, sends them to an organisation in use and
compares the stored organisation before and after each of them. A new route is
covered the day it is added; one the guard cannot reach has to be listed in
:data:`_NO_ORGANISATION` with the reason.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Iterator
from enum import Enum
from types import UnionType
from typing import Any, Literal, Union, get_args, get_origin

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import BaseModel
from test_staffing_audit import _post, _shared_org, _staffing, _World

import procworks.api as api_module
from procworks.api import app, get_principal
from procworks.audit import STAFFING_PSEUDO_ID, EventType
from procworks.auth import Principal
from procworks.auth_token import TokenAuthBackend
from procworks.model import LifecycleState, OrgModel

client = TestClient(app)
_tags = (f"oc{n}" for n in itertools.count(1))
_ACTOR = "guard-modeller"

#: ``{"METHOD path": reason}`` of the routes no request of this guard gets through to,
#: and why they cannot change an organisation in use. Better teach the guard the route.
_NO_ORGANISATION: dict[str, str] = {}


def _routes(routes: Iterable[Any]) -> Iterator[APIRoute]:
    """All endpoints, also those of the included routers."""

    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif getattr(route, "original_router", None) is not None:
            yield from _routes(route.original_router.routes)


def _changing(parameter: str) -> dict[str, tuple[str, APIRoute]]:
    """``{"METHOD path": (method, route)}`` of the changing routes with ``parameter``."""

    return {
        f"{method} {route.path}": (method, route)
        for route in _routes(app.routes)
        for method in sorted(route.methods - {"GET", "HEAD", "OPTIONS"})
        if f"{{{parameter}}}" in route.path and not route.path.startswith("/v1")
    }


def _example(annotation: Any) -> Any:
    """A JSON value that fits ``annotation``; a list has two entries (two branches)."""

    origin, arguments = get_origin(annotation), get_args(annotation)
    if origin in (Union, UnionType):
        return None if type(None) in arguments else _example(arguments[0])
    if origin is Literal:
        return arguments[0]
    if origin is not None and not isinstance(origin, type):  # Annotated
        return _example(arguments[0])
    if origin is not None:
        return {} if issubclass(origin, dict) else [_example(arguments[0])] * 2
    if isinstance(annotation, type):
        if issubclass(annotation, BaseModel):
            return _body(annotation)
        if issubclass(annotation, Enum):
            return next(iter(annotation)).value
        for kind, value in ((bool, True), (int, 1), (float, 1.0), (str, "x")):
            if issubclass(annotation, kind):
                return value
    return "x"


def _body(model: type[BaseModel]) -> dict[str, Any]:
    """The smallest body of ``model``: its required fields."""

    return {
        field.alias or name: _example(field.annotation)
        for name, field in model.model_fields.items() if field.is_required()
    }


def _bodies(route: APIRoute, ids: list[str]) -> list[dict[str, Any] | None]:
    """The bodies to try: each field of the request with every known id.

    Without knowing what a field means, every id (and none) goes into every one
    that takes text, alone or as a list; what does not fit is refused by the route.
    """

    model = route.body_field.field_info.annotation if route.body_field else None
    if not (isinstance(model, type) and issubclass(model, BaseModel)):
        return [None]
    base = _body(model)
    bodies = [base]
    for name, field in model.model_fields.items():
        kind = str(field.annotation)
        values: list[Any] = [None]
        if "str" in kind:
            values += [[one] for one in ids] if "list" in kind else ids
        bodies += [{**base, field.alias or name: value} for value in values]
    return bodies


def _paths(route: APIRoute, fixed: dict[str, str], ids: list[str]) -> list[str]:
    """The path with every known id for each parameter that is not fixed."""

    free = [name for name in route.param_convertors if name not in fixed]
    return [
        route.path.format(**fixed, **dict(zip(free, chosen, strict=True)))
        for chosen in itertools.product(ids, repeat=len(free))
    ]


def _stored(kind: str, key: str) -> tuple[OrgModel, bool]:
    """The organisation as it is stored, and whether running cases use it: always for
    the shared one, for that of the model ``key`` as soon as this is no draft."""

    if kind == "org_id":
        shared = api_module._org_store.get(key)
        assert shared is not None
        return shared, True
    schema = api_module._get_or_404(key)  # with the shared organisation it may use
    return schema.org_model, schema.lifecycle_state is not LifecycleState.ENTWURF


def _organisation(kind: str, *, released: bool) -> tuple[str, list[str]]:
    """An organisation with two of everything; its key and all ids known there."""

    tag = next(_tags)
    shared = [_shared_org(tag), "sb", "lt", "u1", "u2", f"{tag}_a1", f"{tag}_a2"]
    if kind == "org_id":
        return shared[0], shared
    # the step of the model needs somebody in this role: so the shared one can be linked
    _post(f"/org-models/{shared[0]}/roles", {"name": "Leitung", "role_id": "leitung"})
    _post(f"/org-models/{shared[0]}/agents", {"name": "Eva", "role_ids": ["leitung"]})
    world = _World()
    second = f"{world.unit}2"
    _post(f"/schemas/{world.sid}/org-units", {"name": "Kasse", "org_unit_id": second})
    if released:
        world.release()
    ids = ["sb", "leitung", world.unit, second, world.chef, world.mara, world.node]
    return world.sid, [*ids, shared[0]]


def _codes(answer: Any) -> set[str]:
    """The finding codes of a refusal."""

    detail = answer.json().get("detail") if answer.status_code == 422 else None
    findings = detail.get("findings", []) if isinstance(detail, dict) else []
    return {str(finding.get("code")) for finding in findings}


def _send_all(kind: str, method: str, route: APIRoute, *, released: bool = True) -> set[str]:
    """Send every request to one organisation and check what each of them recorded.

    :returns: what the route was seen to do: ``"changed"`` (relations of the
        organisation), ``"accepted"`` (no relation touched) and ``"refused"`` (only a
        draft may be changed this way). Empty: no request got that far.
    """

    key, ids = _organisation(kind, released=released)
    seen: set[str] = set()
    for path, body in itertools.product(_paths(route, {kind: key}, ids), _bodies(route, ids)):
        org, in_use = _stored(kind, key)
        before = api_module._org_assignments(org)
        recorded = len(_staffing(EventType.ORG_ASSIGNMENT_CHANGED))
        answer = client.request(method, path, json=body)
        after = api_module._org_assignments(_stored(kind, key)[0])
        events = _staffing(EventType.ORG_ASSIGNMENT_CHANGED)[recorded:]
        changed = sorted(
            (*relation, before.get(relation, ""), after.get(relation, ""))
            for relation in {*before, *after}
            if before.get(relation, "") != after.get(relation, "")
        )
        found = sorted(
            (e.detail["kind"], e.detail["subject"], e.detail["old"], e.detail["new"])
            for e in events
        )
        where = f"{method} {path} {body}"
        assert found == (changed if in_use else []), where
        for event in events:
            assert (event.detail["actor"], event.instance_id) == (_ACTOR, STAFFING_PSEUDO_ID), where
            named = event.detail.get("org") if kind == "org_id" else event.schema_id
            assert named == key, where
        if changed:
            seen.add("changed")
        elif answer.is_success:
            seen.add("accepted")
        elif _codes(answer) & {"R0.not-draft", "LC.not-draft"}:
            seen.add("refused")
    return seen


@pytest.fixture(autouse=True)
def _signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every request of this module comes from one named modeller."""

    someone = Principal(subject=_ACTOR, roles=frozenset({"modeler", "admin"}))
    monkeypatch.setattr(api_module, "_auth_backend", TokenAuthBackend({}))  # not the open mode
    monkeypatch.setitem(app.dependency_overrides, get_principal, lambda: someone)


@pytest.mark.parametrize(
    ("kind", "known"),
    [
        ("schema_id", {"manager", "parent", "deputy"}),
        ("org_id", {"manager", "parent", "deputy", "org-units", "agents", "{agent_id}"}),
    ],
    ids=["a released model", "a shared organisation"],
)
def test_every_change_of_an_organisation_in_use_is_recorded(kind: str, known: set[str]) -> None:
    seen = {
        name: _send_all(kind, method, route) for name, (method, route) in _changing(kind).items()
    }

    changing = {name.rsplit("/", 1)[-1] for name, what in seen.items() if "changed" in what}
    assert changing >= known  # the requests do reach what is known to change it
    assert {name for name, what in seen.items() if not what} == set(_NO_ORGANISATION)


def test_moving_a_department_of_a_released_model_names_both_places() -> None:
    """Below another one and back to the top; to where it already is: nothing."""

    sid, (_, _, unit, other, *_) = _organisation("schema_id", released=True)
    path = f"/schemas/{sid}/org-units/{unit}/parent"

    for parent in (other, other, None, unit):  # the last one is refused
        client.post(path, json={"parent_id": parent})

    events = _staffing(EventType.ORG_ASSIGNMENT_CHANGED, kind="parent", subject=unit)
    assert [(e.detail["old"], e.detail["new"], e.schema_id) for e in events] == [
        ("", other, sid), (other, "", sid),
    ]


def test_the_organisation_of_a_draft_leaves_no_event() -> None:
    """Building it is plain modelling, whichever way it is changed."""

    seen = {
        name: _send_all("schema_id", method, route, released=False)
        for name, (method, route) in _changing("schema_id").items()
        if "org" in name or "agents" in name
    }

    changing = {name.rsplit("/", 1)[-1] for name, what in seen.items() if "changed" in what}
    assert changing >= {"manager", "parent", "deputy", "org-units", "agents", "org-model"}
