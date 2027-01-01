# SPDX-License-Identifier: BUSL-1.1
"""A case runs on its own ad-hoc variant, also when a sub-process moves it on.

While a sub-process runs, the case that waits for it can be changed ad hoc.
When the sub-process ends, the engine moves the waiting case on -- on the
variant that case carries, like a step completed in it directly: an added step
has to be done, a removed one never appears, and the case reaches its end.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sql_backed_api import use_sql_backend
from staffing import TEST_AGENT_ID, TEST_ROLE_ID, staff_via_api

from procworks import OrgModel, ProcessInstance, ProcessSchema, effective_schema
from procworks.api import app

client = TestClient(app)

Json = dict[str, Any]


def _post(path: str, **body: object) -> Json:
    """POST that must succeed; returns the answer."""

    response = client.post(path, json=body)
    assert response.status_code in (200, 201), f"{path}: {response.text}"
    return dict(response.json())


def _step(document: Json, label: str) -> str:
    """The id of the step called ``label`` in a schema."""

    return next(i for i, node in document["nodes"].items() if node["label"] == label)


def _released(name: str, *steps: str | tuple[str, str]) -> str:
    """A released process with ``steps`` in a row; ``(label, id)`` runs process ``id``."""

    schema_id, last = str(_post("/schemas", name=name)["id"]), "start"
    for step in steps:
        last = _append(schema_id, last, step)
    return _release(schema_id)


def _append(schema_id: str, after: str, step: str | tuple[str, str]) -> str:
    if isinstance(step, str):
        body: Json = {"label": step, "after_node_id": after}
        return _step(_post(f"/schemas/{schema_id}/serial-insert", **body), step)
    label, target = step
    body = {"label": label, "after_node_id": after, "target_schema_id": target}
    return _step(_post(f"/schemas/{schema_id}/subprocess", target_version=1, **body), label)


def _release(schema_id: str) -> str:
    staff_via_api(client, schema_id)
    _post(f"/schemas/{schema_id}/release")
    return schema_id


def _case(instance_id: str) -> Json:
    return dict(client.get(f"/instances/{instance_id}").json())


def _model(case: Json) -> Json:
    """The model the case runs on: its variant, else the released one."""

    return dict(case["ad_hoc_schema"] or client.get(f"/schemas/{case['schema_id']}").json())


def _child(instance_id: str, label: str = "T") -> str:
    """The case of the sub-process that step ``label`` is waiting for."""

    case = _case(instance_id)
    return str(case["child_instances"][_step(_model(case), label)])


def _open(instance_id: str) -> list[tuple[str, str, str]]:
    """``(label, case, step)`` of every open step of a case and its running children."""

    case = _case(instance_id)
    nodes = _model(case)["nodes"]
    ready = client.get(f"/instances/{instance_id}/worklist").json()["ready_activities"]
    found = [(nodes[step]["label"], instance_id, step) for step in ready]
    for child in case["child_instances"].values():
        if _case(child)["state"] == "RUNNING":
            found += _open(child)
    return sorted(found)


def _do(instance_id: str, label: str, **data: object) -> None:
    """Complete the open step ``label``, wherever below ``instance_id`` it is."""

    case, step = next((c, s) for name, c, s in _open(instance_id) if name == label)
    _post(f"/instances/{case}/complete", node_id=step, data=data)


def _run_to_the_end(instance_id: str) -> list[str]:
    """Complete whatever is open, one after another; the labels in this order."""

    done: list[str] = []
    while steps := _open(instance_id):
        assert len(done) < 20, done
        done.append(steps[0][0])
        _do(instance_id, steps[0][0])
    assert _case(instance_id)["state"] == "COMPLETED"
    return done


def _insert(instance_id: str, after: str, label: str = "Zusatz") -> None:
    rule = {"kind": "ROLE", "ref": TEST_ROLE_ID}
    anchor = _step(_model(_case(instance_id)), after)
    path = f"/instances/{instance_id}/adhoc/insert"
    _post(path, after_node_id=anchor, label=label, staff_rule=rule, reason="Anlass")


def _delete(instance_id: str, label: str) -> None:
    step = _step(_model(_case(instance_id)), label)
    _post(f"/instances/{instance_id}/adhoc/delete", node_id=step, reason="Anlass")


def _rename(instance_id: str, label: str, new: str) -> None:
    step = _step(_model(_case(instance_id)), label)
    _post(f"/instances/{instance_id}/adhoc/rename", node_id=step, label=new, reason="Anlass")


def _several(instance_id: str) -> None:
    _insert(instance_id, "T", "Erst")
    _insert(instance_id, "Erst", "Dann")
    _delete(instance_id, "N")
    _rename(instance_id, "O", "Neu")


@pytest.mark.parametrize("backend", ["memory", "sql"])
@pytest.mark.parametrize(
    ("change", "afterwards"),
    [
        (lambda i: _insert(i, "T"), ["Zusatz", "N", "O"]),
        (lambda i: _insert(i, "N"), ["N", "Zusatz", "O"]),
        (lambda i: _insert(i, "O"), ["N", "O", "Zusatz"]),
        (lambda i: _delete(i, "N"), ["O"]),
        (lambda i: _delete(i, "O"), ["N"]),
        (lambda i: _rename(i, "N", "Neu"), ["Neu", "O"]),
        (_several, ["Erst", "Dann", "Neu"]),
    ],
    ids=["after-it", "after-a-later-one", "at-the-end", "delete-next", "delete-last", "rename",
         "several"],
)  # fmt: skip
def test_the_case_goes_on_as_changed_when_its_subprocess_ends(
    backend: str,
    change: Callable[[str], None],
    afterwards: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    if backend == "sql":
        use_sql_backend(monkeypatch, tmp_path)
    child = _released("Kind", "K")
    instance = str(_post(f"/schemas/{_released('Eltern', ('T', child), 'N', 'O')}/instances")["id"])
    change(instance)
    assert _run_to_the_end(instance) == ["K", *afterwards]

    events = client.get(f"/instances/{instance}/audit").json()
    completed = [e["label"] for e in events if e["event_type"] == "ACTIVITY_COMPLETED"]
    assert completed == ["T", *afterwards]
    assert [e["event_type"] for e in events].count("INSTANCE_COMPLETED") == 1


def test_a_step_added_before_the_subprocess_comes_first() -> None:
    schema = _released("Eltern", "A", ("T", _released("Kind", "K")), "N")
    instance = str(_post(f"/schemas/{schema}/instances")["id"])
    _insert(instance, "A")
    _delete(instance, "N")
    assert _run_to_the_end(instance) == ["A", "Zusatz", "K"]


@pytest.mark.parametrize("changed", ["outer", "middle", "inner", "all"])
def test_every_level_of_nested_subprocesses_keeps_its_own_change(changed: str) -> None:
    inner = _released("Innen", "I", "J")
    middle = _released("Mitte", ("T", inner), "M")
    outer = str(_post(f"/schemas/{_released('Außen', ('T', middle), 'O')}/instances")["id"])
    cases = {"outer": outer, "middle": _child(outer)}
    cases["inner"] = _child(cases["middle"])
    after = {"outer": "T", "middle": "T", "inner": "I"}
    for level in cases if changed == "all" else [changed]:
        _insert(cases[level], after[level], f"Zusatz {level}")
    expected = ["I", "Zusatz inner", "J", "Zusatz middle", "M", "Zusatz outer", "O"]
    kept = {f"Zusatz {level}" for level in cases if changed in (level, "all")}
    assert _run_to_the_end(outer) == [x for x in expected if x in kept or "Zusatz" not in x]


def test_a_subprocess_in_a_parallel_branch() -> None:
    """The other branch waits at the join, for the added step as well."""

    schema_id = str(_post("/schemas", name="Eltern")["id"])
    model = _post(f"/schemas/{schema_id}/serial-insert", label="A", after_node_id="start")
    path = f"/schemas/{schema_id}/parallel-insert"
    model = _post(path, branch_labels=["P", "Q"], after_node_id=_step(model, "A"))
    _append(schema_id, _step(model, "P"), ("T", _released("Kind", "K")))
    _append(schema_id, next(i for i, n in model["nodes"].items() if n["type"] == "AND_JOIN"), "O")
    instance = str(_post(f"/schemas/{_release(schema_id)}/instances")["id"])
    for label in ("A", "P"):
        _do(instance, label)
    _insert(instance, "T")
    _insert(instance, "O", "Schluss")
    _do(instance, "K")
    assert [label for label, _, _ in _open(instance)] == ["Q", "Zusatz"]
    _do(instance, "Q")
    assert _run_to_the_end(instance) == ["Zusatz", "O", "Schluss"]


def test_a_subprocess_in_a_loop_starts_anew_and_the_added_step_too() -> None:
    schema_id = str(_post("/schemas", name="Eltern")["id"])
    _post(f"/schemas/{schema_id}/serial-insert", label="A", after_node_id="start")
    element = {"name": "nochmal", "data_type": "BOOLEAN", "element_id": "nochmal"}
    model = _post(f"/schemas/{schema_id}/data-elements", **element)
    body = {"label": "B", "after_node_id": _step(model, "A"), "discriminator": "nochmal"}
    model = _post(f"/schemas/{schema_id}/loop-insert", **body)
    start = next(i for i, n in model["nodes"].items() if n["type"] == "LOOP_START")
    _append(schema_id, start, ("T", _released("Kind", "K")))
    instance = str(_post(f"/schemas/{_release(schema_id)}/instances")["id"])
    _do(instance, "A")
    first = _child(instance)
    _insert(instance, "T")
    for repeat in (True, False):
        for label in ("K", "Zusatz"):
            assert [name for name, _, _ in _open(instance)] == [label]
            _do(instance, label)
        _do(instance, "B", nochmal=repeat)
        assert _child(instance) != first
    assert _case(instance)["state"] == "COMPLETED"


def test_the_subprocess_ending_a_round_reopens_the_added_step() -> None:
    """The sub-process itself is the last step of the loop: its end starts the
    next round, which has to be done with the added step like the first one."""

    schema_id = str(_post("/schemas", name="Eltern")["id"])
    _post(f"/schemas/{schema_id}/serial-insert", label="A", after_node_id="start")
    element = {"name": "nochmal", "data_type": "BOOLEAN", "element_id": "nochmal"}
    model = _post(f"/schemas/{schema_id}/data-elements", **element)
    body = {"label": "B", "after_node_id": _step(model, "A"), "discriminator": "nochmal"}
    model = _post(f"/schemas/{schema_id}/loop-insert", **body)
    _append(schema_id, _step(model, "B"), ("T", _released("Kind", "K")))
    instance = str(_post(f"/schemas/{_release(schema_id)}/instances")["id"])
    _insert(instance, "B")
    _do(instance, "A")
    for repeat in (True, False):
        _do(instance, "B", nochmal=repeat)
        for label in ("Zusatz", "K"):
            assert [name for name, _, _ in _open(instance)] == [label]
            _do(instance, label)
    assert _case(instance)["state"] == "COMPLETED"


def test_what_the_case_has_reached_stays_refused() -> None:
    schema = _released("Eltern", "A", ("T", _released("Kind", "K")), "N")
    instance = str(_post(f"/schemas/{schema}/instances")["id"])
    _do(instance, "A")
    before, model = _case(instance), client.get(f"/schemas/{schema}").json()
    a, t = _step(model, "A"), _step(model, "T")
    rule = {"kind": "ROLE", "ref": TEST_ROLE_ID}
    for what, body, code, message in (
        ("delete", {"node_id": a}, "R1.already-reached", f"node '{a}' is already reached"),
        ("delete", {"node_id": t}, "R1.delete-not-activity",
         "only ACTIVITY nodes can be deleted ad-hoc"),
        ("rename", {"node_id": t, "label": "X"}, "R1.already-reached",
         f"node '{t}' is already reached"),
        ("insert", {"after_node_id": a, "label": "X", "staff_rule": rule}, "R1.already-passed",
         f"edge '{a}->{t}' is already signaled"),
    ):  # fmt: skip
        body = {**body, "reason": "Anlass"}
        refused = client.post(f"/instances/{instance}/adhoc/{what}", json=body)
        assert refused.status_code == 422, refused.text
        (finding,) = refused.json()["detail"]["findings"]
        assert (finding["code"], finding["message"]) == (code, message)
    assert _case(instance) == before


def test_a_deputy_named_after_the_change_stands_in() -> None:
    """Who works a step follows the released model's organisation in every case."""

    schema_id = str(_post("/schemas", name="Vertretung")["id"])
    _append(schema_id, _append(schema_id, "start", "A"), "B")
    _post(f"/schemas/{schema_id}/roles", name="Andere", role_id="other")
    _post(f"/schemas/{schema_id}/agents", name="V", role_ids=["other"], agent_id="deputy-later")
    _release(schema_id)
    plain, changed = (str(_post(f"/schemas/{schema_id}/instances")["id"]) for _ in range(2))
    _rename(changed, "B", "C")
    _post(f"/schemas/{schema_id}/agents/{TEST_AGENT_ID}/deputy", deputy_id="deputy-later")
    window = {"start_at": "2020-01-01T00:00:00+00:00", "end_at": "2090-01-01T00:00:00+00:00"}
    absence = _post(f"/agents/{TEST_AGENT_ID}/absences", **window)["id"]
    try:
        for instance in (plain, changed):
            (task,) = client.get(f"/instances/{instance}/tasks").json()
            assert task["eligible_agents"] == [TEST_AGENT_ID, "deputy-later"], instance
    finally:
        client.delete(f"/agents/{TEST_AGENT_ID}/absences/{absence}")


def test_the_variant_carries_the_organisation_of_its_model() -> None:
    """An own organisation as well as a link to a shared one; nothing else changes."""

    plain = ProcessInstance(id="i", schema_id="m")
    model = ProcessSchema(id="m", name="Modell", org_model_id="shared")
    assert effective_schema(plain, model) is model
    variant = ProcessSchema(id="m", name="Variante", org_model=OrgModel(id="old"))
    stored = variant.model_dump_json()
    changed = ProcessInstance(id="i", schema_id="m", ad_hoc_schema=variant)
    found = effective_schema(changed, model)
    assert (found.name, found.org_model_id) == ("Variante", "shared")
    assert found.org_model == model.org_model
    assert variant.model_dump_json() == stored
