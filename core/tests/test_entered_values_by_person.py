# SPDX-License-Identifier: BUSL-1.1
"""What a person enters is bound by the masks of its element in every step.

A step may write an element without a field of its own for it -- it has no
mask, or its mask leaves the element out. The value range the model gives the
element elsewhere (the options of a dropdown, bounds, length, pattern) then
still holds for a person: the completion refuses what the direct data write
refuses, with the same finding.

Three limits belong to the promise and are pinned here as well: a field of
the step's own mask decides alone for its element, a value the case already
carries is passed on unjudged, and values of connected systems are bound by
the step's own mask only.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

import procworks.api as api_module
from procworks.api import app
from procworks.auth_password import (
    InMemoryCredentialStore,
    PasswordAuthBackend,
    hash_password,
)
from procworks.auth_token import TokenAuthBackend

client = TestClient(app)
_tags = (f"ev{n}" for n in itertools.count(1))

MACHINE = {"Authorization": "Bearer worker-token"}
WORKER_TOKEN = {
    "worker-token": {
        "subject": "erp-worker",
        "roles": ["integration"],
        "scopes": ["tasks:fetch", "tasks:complete"],
    },
}


def _post(path: str, body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    """POST and return the JSON body (asserting success)."""

    resp = client.post(path, json=body or {}, **kwargs)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()  # type: ignore[no-any-return]


class _Case:
    """A running case "Melden" -> "Einstufen" -> "Nachtragen" for agent ``mara``.

    * **Melden** writes ``risiko`` and ``betrag`` and has no mask (or, with
      ``topic``, is an external task).
    * **Einstufen** enters ``risiko`` from the list hoch/niedrig and
      ``betrag`` up to 1000.
    * **Nachtragen** enters ``betrag`` up to 5000 in its own mask and may
      write ``risiko``, for which its mask has no field.

    Built in open mode; every step belongs to the role of ``mara``.
    """

    def __init__(self, *, topic: str | None = None) -> None:
        tag = next(_tags)
        self.mara = f"{tag}_mara"
        self.sid = sid = _post("/schemas", {"name": f"Einstufung {tag}"})["id"]
        _post(f"/schemas/{sid}/roles", {"name": "sb", "role_id": "sb"})
        _post(
            f"/schemas/{sid}/agents",
            {"name": self.mara, "agent_id": self.mara, "role_ids": ["sb"]},
        )
        for element, dtype in (("risiko", "STRING"), ("betrag", "FLOAT")):
            _post(
                f"/schemas/{sid}/data-elements",
                {"name": element, "data_type": dtype, "element_id": element},
            )
        self.steps: dict[str, str] = {}
        after = "start"
        for label in ("Melden", "Einstufen", "Nachtragen"):
            schema = _post(
                f"/schemas/{sid}/serial-insert", {"label": label, "after_node_id": after}
            )
            after = next(n["id"] for n in schema["nodes"].values() if n["label"] == label)
            self.steps[label] = after
            if label == "Melden" and topic is not None:
                _post(
                    f"/schemas/{sid}/service",
                    {"node_id": after, "name": "Melden", "automatic": True},
                )
                _post(
                    f"/schemas/{sid}/automation",
                    {"node_id": after, "automation": "EXTERNAL_TASK", "topic": topic},
                )
                continue
            _post(
                f"/schemas/{sid}/staff-rule",
                {"node_id": after, "rule": {"kind": "ROLE", "ref": "sb"}},
            )
        for label, element, mode in (
            ("Melden", "risiko", "WRITE"),
            ("Melden", "betrag", "WRITE"),
            ("Nachtragen", "risiko", "READ_WRITE"),
        ):
            _post(
                f"/schemas/{sid}/data-access",
                {"node_id": self.steps[label], "element_id": element, "mode": mode,
                 "mandatory": False},
            )
        self._form("Einstufen", [
            {"element_id": "risiko", "widget": "DROPDOWN", "label": "Risiko",
             "options": ["hoch", "niedrig"], "required": False},
            {"element_id": "betrag", "widget": "NUMBER", "label": "Betrag",
             "max_value": 1000, "required": False},
        ])
        self._form("Nachtragen", [
            {"element_id": "betrag", "widget": "NUMBER", "label": "Betrag neu",
             "max_value": 5000, "required": False},
        ])
        _post(f"/schemas/{sid}/release")
        self.iid = str(_post(f"/schemas/{sid}/instances")["id"])

    def _form(self, label: str, fields: list[dict[str, Any]]) -> None:
        _post(f"/schemas/{self.sid}/nodes/{self.steps[label]}/form", {"fields": fields})

    def complete(self, label: str, data: dict[str, Any], **kwargs: Any) -> Any:
        return client.post(
            f"/instances/{self.iid}/complete",
            json={"node_id": self.steps[label], "data": data},
            **kwargs,
        )

    def stored(self) -> dict[str, Any]:
        instance = api_module._instances.get(self.iid)
        assert instance is not None
        return dict(instance.data_values)

    def open(self, label: str) -> bool:
        """Whether the step is still to be done."""

        instance = api_module._instances.get(self.iid)
        assert instance is not None
        return instance.node_states[self.steps[label]].value == "ACTIVATED"


@pytest.fixture
def login() -> Iterator[Any]:
    """``login(name, roles, agent_id)`` -> headers; password mode from the first call."""

    backend = PasswordAuthBackend(
        InMemoryCredentialStore(), machine_tokens=TokenAuthBackend(WORKER_TOKEN)
    )
    original = api_module._auth_backend

    def _login(name: str, roles: list[str], agent_id: str | None = None) -> dict[str, str]:
        api_module._auth_backend = backend
        backend.create_user(subject=name, login=name, roles=roles, agent_id=agent_id)
        user = backend.store.get_user(name)
        assert user is not None
        backend.store.put_user(
            user.model_copy(
                update={"password_hash": hash_password("secret-pw1"), "must_change": False}
            )
        )
        return {"Authorization": f"Bearer {backend.login(name, 'secret-pw1').token}"}

    try:
        yield _login
    finally:
        api_module._auth_backend = original


def _finding(resp: Any) -> dict[str, Any]:
    """The one finding of a 422 answer."""

    assert resp.status_code == 422, resp.text
    [finding] = resp.json()["detail"]["findings"]
    return finding  # type: ignore[no-any-return]


# --- the completion of a person ----------------------------------------------


@pytest.mark.parametrize(
    ("data", "code"),
    [({"risiko": "mittel"}, "U4.not-an-option"), ({"betrag": 1500.0}, "U4.above-max")],
    ids=["option", "bound"],
)
def test_a_step_without_a_mask_refuses_what_the_data_write_refuses(
    login: Any, data: dict[str, Any], code: str
) -> None:
    case = _Case()
    mara = login(f"{case.mara}-login", ["operator"], case.mara)

    direct = client.put(f"/instances/{case.iid}/data", json={"values": data}, headers=mara)
    completed = case.complete("Melden", data, headers=mara)
    over_v1 = client.post(
        f"/v1/instances/{case.iid}/nodes/{case.steps['Melden']}/complete",
        json={"data": data}, headers=mara,
    )

    assert _finding(direct)["code"] == code
    assert _finding(completed) == _finding(direct)
    assert _finding(over_v1) == _finding(direct)
    # Nothing was stored, the step is still open -- and a valid value passes.
    assert case.stored() == {} and case.open("Melden")
    valid = case.complete("Melden", {"risiko": "hoch", "betrag": 900.0}, headers=mara)
    assert valid.status_code == 200, valid.text
    assert case.stored() == {"risiko": "hoch", "betrag": 900.0}


def test_supervision_overrides_the_performer_not_the_value_range(login: Any) -> None:
    case = _Case()
    boss = login(f"{case.mara}-boss", ["modeler"])

    def attempt(value: str) -> Any:
        return client.post(
            f"/instances/{case.iid}/complete",
            json={"node_id": case.steps["Melden"], "data": {"risiko": value},
                  "supervision_reason": "Vertretung im Notfall"},
            headers=boss,
        )

    assert _finding(attempt("mittel"))["code"] == "U4.not-an-option"
    assert attempt("niedrig").status_code == 200


def test_a_mask_without_a_field_for_the_element_leaves_it_bound(login: Any) -> None:
    """The step has a mask, but writes ``risiko`` beside it."""

    case = _Case()
    mara = login(f"{case.mara}-login", ["operator"], case.mara)
    assert case.complete("Melden", {"risiko": "hoch"}, headers=mara).status_code == 200
    assert case.complete("Einstufen", {}, headers=mara).status_code == 200

    finding = _finding(case.complete("Nachtragen", {"risiko": "mittel"}, headers=mara))

    assert finding["code"] == "U4.not-an-option"
    assert finding["params"] == {"field": "Risiko", "options": "hoch, niedrig"}


# --- the limits of the promise -----------------------------------------------


def test_a_field_of_the_steps_own_mask_decides_alone(login: Any) -> None:
    """A later step may allow more than an earlier one (5000 instead of 1000)."""

    case = _Case()
    mara = login(f"{case.mara}-login", ["operator"], case.mara)
    for label in ("Melden", "Einstufen"):
        assert case.complete(label, {}, headers=mara).status_code == 200

    own_bound = case.complete("Nachtragen", {"betrag": 5001.0}, headers=mara)
    allowed = case.complete("Nachtragen", {"betrag": 4000.0}, headers=mara)

    assert _finding(own_bound)["params"] == {"field": "Betrag neu", "max": "5000"}
    assert allowed.status_code == 200, allowed.text
    assert case.stored()["betrag"] == 4000.0


@pytest.mark.parametrize("empty", [None, "", "  "], ids=["omitted", "empty", "blank"])
def test_no_selection_is_no_value(login: Any, empty: str | None) -> None:
    case = _Case()
    mara = login(f"{case.mara}-login", ["operator"], case.mara)

    data = {} if empty is None else {"risiko": empty}

    assert case.complete("Melden", data, headers=mara).status_code == 200


def test_a_value_of_a_connected_system_is_taken_and_passed_on(login: Any) -> None:
    """The list binds people: a machine reports its own value, and the person
    whose form shows it and sends it back unchanged completes the step."""

    topic = f"melden-{next(_tags)}"
    case = _Case(topic=topic)
    mara = login(f"{case.mara}-login", ["operator"], case.mara)
    [task] = client.post(
        "/v1/external-tasks/fetch-and-lock", headers=MACHINE,
        json={"worker_id": "w1", "topics": [topic]},
    ).json()

    reported = client.post(
        f"/v1/external-tasks/{task['id']}/complete", headers=MACHINE,
        json={"worker_id": "w1", "variables": {"risiko": "mittel"}},
    )
    assert reported.status_code == 200, reported.text
    assert case.complete("Einstufen", {}, headers=mara).status_code == 200
    changed = case.complete("Nachtragen", {"risiko": "egal"}, headers=mara)
    unchanged = case.complete("Nachtragen", {"risiko": "mittel"}, headers=mara)

    assert _finding(changed)["code"] == "U4.not-an-option"
    assert unchanged.status_code == 200, unchanged.text
    assert case.stored()["risiko"] == "mittel"


def test_a_supervisor_at_the_worker_interface_enters_values_as_a_person(login: Any) -> None:
    topic = f"melden-{next(_tags)}"
    case = _Case(topic=topic)
    boss = login(f"{case.mara}-boss", ["modeler"])
    [task] = client.post(
        "/v1/external-tasks/fetch-and-lock", headers=boss,
        json={"worker_id": "w1", "topics": [topic]},
    ).json()

    def report(value: str) -> Any:
        return client.post(
            f"/v1/external-tasks/{task['id']}/complete", headers=boss,
            json={"worker_id": "w1", "variables": {"risiko": value}},
        )

    refused = report("mittel")

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["code"] == "U4.not-an-option"
    assert case.stored() == {}
    # The task stays locked for the same worker, which reports again.
    assert report("hoch").status_code == 200
    assert case.stored() == {"risiko": "hoch"}


def test_without_personal_logins_the_steps_own_mask_decides() -> None:
    """The open mode knows no persons: completions behave as for a machine."""

    case = _Case()

    resp = client.post(
        f"/instances/{case.iid}/complete",
        json={"node_id": case.steps["Melden"], "agent_id": case.mara,
              "data": {"risiko": "mittel"}},
    )

    assert resp.status_code == 200, resp.text
