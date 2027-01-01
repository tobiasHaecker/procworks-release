# SPDX-License-Identifier: BUSL-1.1
"""Who may use the worker interface (``/v1/external-tasks/*``).

The worker endpoints are a machine interface: an outside system fetches the
work of an automatic step, reports its result and thereby advances the case.
A person completes such a step only as a supervision act through the regular
completion (modeller or administrator, with a reason). The promises guarded
here:

* a personal login without the modeller or administrator role is no worker:
  fetching, completing, failing, reporting a business error, prolonging and
  releasing a lock are refused with 403 -- and change nothing;
* reading one task follows the involvement rule of its case: a task of a case
  the caller may not read answers exactly like a missing task;
* forcing the push drive hands no task data to such a login either;
* machine identities (a service token with the scope) and modeller /
  administrator logins keep their function.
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
from procworks.model import ExternalTaskState

client = TestClient(app)
_topics = (f"worker-rights-{n}" for n in itertools.count(1))

WORKER_TOKEN = {
    "worker-token": {
        "subject": "erp-worker",
        "roles": ["integration"],
        "scopes": ["tasks:fetch", "tasks:complete"],
    },
    "reader-token": {
        "subject": "bi-reader",
        "roles": ["integration"],
        "scopes": ["data:read"],
    },
}
MACHINE = {"Authorization": "Bearer worker-token"}


def _schema(topic: str) -> tuple[str, str]:
    """Released one-step process whose step is an external task on ``topic``.

    The step reads ``iban`` and writes ``bezahlt``. Built in open mode.

    :returns: ``(schema_id, node_id)``.
    """

    sid = client.post("/schemas", json={"name": f"Zahlung {topic}"}).json()["id"]
    client.post(
        f"/schemas/{sid}/serial-insert", json={"label": "Zahlen", "after_node_id": "start"}
    )
    nodes = client.get(f"/schemas/{sid}").json()["nodes"]
    node_id = next(nid for nid, n in nodes.items() if n["type"] == "ACTIVITY")
    client.post(f"/schemas/{sid}/data-elements",
                json={"name": "IBAN", "data_type": "STRING", "element_id": "iban"})
    client.post(f"/schemas/{sid}/data-elements",
                json={"name": "Bezahlt", "data_type": "BOOLEAN", "element_id": "bezahlt"})
    client.post(f"/schemas/{sid}/service",
                json={"node_id": node_id, "name": "Zahlen", "automatic": True})
    client.post(f"/schemas/{sid}/automation",
                json={"node_id": node_id, "automation": "EXTERNAL_TASK", "topic": topic})
    client.post(f"/schemas/{sid}/data-access", json={
        "node_id": node_id, "element_id": "iban", "mode": "READ", "mandatory": False})
    client.post(f"/schemas/{sid}/data-access", json={
        "node_id": node_id, "element_id": "bezahlt", "mode": "WRITE", "mandatory": False})
    assert client.post(f"/schemas/{sid}/release").status_code == 200
    return sid, node_id


@pytest.fixture
def login() -> Iterator[Any]:
    """Switch the API to password logins plus machine tokens.

    Yields ``login(name, roles, agent_id=None)``, which creates the login and
    returns its request headers.
    """

    backend = PasswordAuthBackend(
        InMemoryCredentialStore(), machine_tokens=TokenAuthBackend(WORKER_TOKEN)
    )
    original = api_module._auth_backend
    api_module._auth_backend = backend

    def _login(name: str, roles: list[str], agent_id: str | None = None) -> dict[str, str]:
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


def _foreign_case(login: Any) -> tuple[str, str, str, dict[str, str]]:
    """A running case started by ``erika``, its task still open.

    :returns: ``(instance_id, task_id, topic, erika's headers)``.
    """

    topic = next(_topics)
    sid, _node = _schema_in_open_mode(topic)
    erika = login(f"erika-{topic}", ["operator"], "a1")
    iid = client.post(f"/schemas/{sid}/instances", headers=erika).json()["id"]
    admin = login(f"root-{topic}", ["admin"])
    put = client.put(f"/instances/{iid}/data", headers=admin,
                     json={"values": {"iban": "DE00-TEST"}, "reason": "Testdaten"})
    assert put.status_code == 200, put.text
    api_module._external_runtime().sync()  # tasks are created on the first look
    [task] = [t for t in api_module._external_tasks.list_tasks() if t.instance_id == iid]
    return iid, task.id, topic, erika


def _schema_in_open_mode(topic: str) -> tuple[str, str]:
    """Build the schema with the open backend, whatever backend is active."""

    active = api_module._auth_backend
    from procworks.auth import OpenAuthBackend

    api_module._auth_backend = OpenAuthBackend()
    try:
        return _schema(topic)
    finally:
        api_module._auth_backend = active


def _snapshot(iid: str, task_id: str) -> tuple[object, ...]:
    """What a refused worker call must leave untouched."""

    instance = api_module._instances.get(iid)
    task = api_module._external_tasks.get(task_id)
    assert instance is not None and task is not None
    return (
        instance.state,
        dict(instance.data_values),
        dict(instance.node_states),
        task.state,
        task.worker_id,
        len(api_module._audit.for_instance(iid)),
    )


# --- a personal login without modeller/admin is no worker ------------------


@pytest.mark.parametrize("roles", [["operator"], ["operator", "viewer"], ["viewer"]])
def test_a_personal_login_cannot_fetch_work(login: Any, roles: list[str]) -> None:
    iid, task_id, topic, _erika = _foreign_case(login)
    paul = login(f"paul-{topic}", roles, "a2")
    before = _snapshot(iid, task_id)

    refused = client.post("/v1/external-tasks/fetch-and-lock", headers=paul,
                          json={"worker_id": "x", "topics": [topic]})

    assert refused.status_code == 403
    assert refused.json() == {"detail": "forbidden"}
    assert _snapshot(iid, task_id) == before


def test_even_the_starter_of_the_case_cannot_fetch_its_automatic_step(login: Any) -> None:
    # Involvement lets a person read the case; working its automatic step
    # stays with the outside system.
    iid, task_id, topic, erika = _foreign_case(login)
    assert client.get(f"/instances/{iid}", headers=erika).status_code == 200

    refused = client.post("/v1/external-tasks/fetch-and-lock", headers=erika,
                          json={"worker_id": "x", "topics": [topic]})

    assert refused.status_code == 403
    stored = api_module._external_tasks.get(task_id)
    assert stored is not None and stored.state is ExternalTaskState.CREATED


@pytest.mark.parametrize(
    ("action", "body"),
    [
        ("complete", {"worker_id": "w1", "variables": {"bezahlt": True}}),
        ("failure", {"worker_id": "w1", "error_message": "x", "retries": 0}),
        ("bpmn-error", {"worker_id": "w1", "error_code": "X"}),
        ("extend-lock", {"worker_id": "w1", "lock_ms": 60_000}),
        ("unlock", {"worker_id": "w1"}),
    ],
)
def test_a_personal_login_cannot_report_for_a_worker(
    login: Any, action: str, body: dict[str, object]
) -> None:
    iid, task_id, topic, _erika = _foreign_case(login)
    # The real worker holds the lock; naming its worker id opens nothing.
    held = client.post("/v1/external-tasks/fetch-and-lock", headers=MACHINE,
                       json={"worker_id": "w1", "topics": [topic], "lock_ms": 300_000})
    assert [t["id"] for t in held.json()] == [task_id]
    paul = login(f"paul-{topic}", ["operator", "viewer"], "a2")
    before = _snapshot(iid, task_id)

    refused = client.post(f"/v1/external-tasks/{task_id}/{action}", headers=paul, json=body)

    assert refused.status_code == 403
    assert refused.json() == {"detail": "forbidden"}
    assert _snapshot(iid, task_id) == before


def test_a_personal_operator_cannot_force_the_push_drive(login: Any) -> None:
    paul = login("paul-drive", ["operator"], "a2")
    admin = login("root-drive", ["admin"])

    assert client.post("/v1/external-tasks/drive-push", headers=paul).status_code == 403
    assert client.post("/v1/external-tasks/drive-push", headers=admin).status_code == 200


# --- reading one task follows the involvement rule -------------------------


def test_a_foreign_task_reads_exactly_like_a_missing_one(login: Any) -> None:
    _iid, task_id, topic, _erika = _foreign_case(login)
    paul = login(f"paul-{topic}", ["operator"], "a2")

    foreign = client.get(f"/v1/external-tasks/{task_id}", headers=paul)
    missing = client.get("/v1/external-tasks/et_gibt_es_nicht", headers=paul)

    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["detail"]["code"] == "OP.not-found"
    assert foreign.json()["detail"]["params"] == {"kind": "external_task", "name": task_id}
    # Same answer apart from the id the caller named itself.
    assert foreign.text.replace(task_id, "ID") == missing.text.replace(
        "et_gibt_es_nicht", "ID"
    )
    assert "iban" not in foreign.text


def test_an_involved_operator_and_the_revision_role_read_the_task(login: Any) -> None:
    iid, task_id, topic, erika = _foreign_case(login)
    vera = login(f"vera-{topic}", ["viewer"])

    own = client.get(f"/v1/external-tasks/{task_id}", headers=erika)
    revision = client.get(f"/v1/external-tasks/{task_id}", headers=vera)

    assert own.status_code == 200 and own.json()["instance_id"] == iid
    assert revision.status_code == 200 and revision.json()["id"] == task_id


def test_a_stored_task_of_a_test_instance_is_hidden_from_the_revision_role(
    login: Any,
) -> None:
    # A test instance is read by modellers and administrators only; a task an
    # earlier version still stored for one follows that rule.
    topic = next(_topics)
    active = api_module._auth_backend
    from procworks.auth import OpenAuthBackend
    from procworks.model import ExternalTask

    api_module._auth_backend = OpenAuthBackend()
    try:
        sid = client.post("/schemas", json={"name": f"Entwurf {topic}"}).json()["id"]
        client.post(f"/schemas/{sid}/serial-insert",
                    json={"label": "Zahlen", "after_node_id": "start"})
        nodes = client.get(f"/schemas/{sid}").json()["nodes"]
        node_id = next(nid for nid, n in nodes.items() if n["type"] == "ACTIVITY")
        test = client.post(f"/schemas/{sid}/instances").json()
        assert test["is_test"] is True
    finally:
        api_module._auth_backend = active
    api_module._external_tasks.put(
        ExternalTask(id=f"et_{topic}", instance_id=test["id"], node_id=node_id, topic=topic)
    )
    vera = login(f"vera-{topic}", ["viewer"])
    mara = login(f"mara-{topic}", ["modeler"])

    assert client.get(f"/v1/external-tasks/et_{topic}", headers=vera).status_code == 404
    assert client.get(f"/v1/external-tasks/et_{topic}", headers=mara).status_code == 200


# --- who keeps the worker interface ----------------------------------------


def test_a_machine_token_with_the_scopes_works_the_task(login: Any) -> None:
    iid, task_id, topic, _erika = _foreign_case(login)

    fetched = client.post("/v1/external-tasks/fetch-and-lock", headers=MACHINE,
                          json={"worker_id": "w1", "topics": [topic]})
    read = client.get(f"/v1/external-tasks/{task_id}", headers=MACHINE)
    done = client.post(f"/v1/external-tasks/{task_id}/complete", headers=MACHINE,
                       json={"worker_id": "w1", "variables": {"bezahlt": True}})

    assert fetched.status_code == 200
    assert [t["input_variables"] for t in fetched.json()] == [{"iban": "DE00-TEST"}]
    assert read.status_code == 200
    assert done.status_code == 200, done.text
    stored = api_module._instances.get(iid)
    assert stored is not None and stored.data_values["bezahlt"] is True


def test_a_machine_token_without_the_scope_stays_out(login: Any) -> None:
    _iid, task_id, topic, _erika = _foreign_case(login)
    reader = {"Authorization": "Bearer reader-token"}

    assert client.post("/v1/external-tasks/fetch-and-lock", headers=reader,
                       json={"worker_id": "w1", "topics": [topic]}).status_code == 403
    assert client.get(f"/v1/external-tasks/{task_id}", headers=reader).status_code == 403


@pytest.mark.parametrize("role", ["modeler", "admin"])
def test_modeller_and_administrator_keep_the_worker_interface(login: Any, role: str) -> None:
    _iid, task_id, topic, _erika = _foreign_case(login)
    headers = login(f"{role}-{topic}", [role])

    fetched = client.post("/v1/external-tasks/fetch-and-lock", headers=headers,
                          json={"worker_id": "w1", "topics": [topic]})
    released = client.post(f"/v1/external-tasks/{task_id}/unlock", headers=headers,
                           json={"worker_id": "w1"})

    assert [t["id"] for t in fetched.json()] == [task_id]
    assert released.status_code == 200, released.text


def test_the_open_mode_keeps_the_worker_interface() -> None:
    topic = next(_topics)
    sid, _node = _schema(topic)
    iid = client.post(f"/v1/schemas/{sid}/instances").json()["id"]

    fetched = client.post("/v1/external-tasks/fetch-and-lock",
                          json={"worker_id": "w1", "topics": [topic]})

    assert fetched.status_code == 200
    assert [t["instance_id"] for t in fetched.json()] == [iid]


def test_a_token_mode_operator_keeps_the_worker_interface() -> None:
    # Static tokens are the documented integration path: a token minted with
    # the operator role works tasks as before.
    topic = next(_topics)
    sid, _node = _schema(topic)
    iid = client.post(f"/v1/schemas/{sid}/instances").json()["id"]
    original = api_module._auth_backend
    api_module._auth_backend = TokenAuthBackend(
        {"op-token": {"subject": "bridge", "roles": ["operator"]}}
    )
    try:
        fetched = client.post("/v1/external-tasks/fetch-and-lock",
                              headers={"Authorization": "Bearer op-token"},
                              json={"worker_id": "w1", "topics": [topic]})
    finally:
        api_module._auth_backend = original

    assert fetched.status_code == 200
    assert [t["instance_id"] for t in fetched.json()] == [iid]
