# SPDX-License-Identifier: BUSL-1.1
"""An edit does not make a model larger than the import would accept.

Every edit checks the whole model, so its size stays within a fixed limit. The
limit is on growing alone: a model that is larger already stays readable, runs,
can be changed, released, revised, copied and made smaller.
"""

from __future__ import annotations

import itertools
import tracemalloc
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from staffing import staffed
from web_vm import needs_node, run_app_js

from procworks import (
    BranchSpec,
    CorrectnessError,
    DataType,
    ProcessSchema,
    adhoc,
    api,
    bpmn,
    execution,
    migration,
    validate,
    validator,
)
from procworks import operations as op
from procworks.model import InstanceState, StaffRule, StaffRuleKind
from procworks.store import InMemorySchemaStore

Edit = Callable[[ProcessSchema], object]


def _chain(steps: int, **more: Any) -> ProcessSchema:
    ids = ["start", *(f"a{i}" for i in range(steps)), "end"]
    types = {"start": "START", "end": "END"}
    return ProcessSchema.model_validate(
        {
            "id": "m",
            "name": "m",
            "nodes": {n: {"id": n, "type": types.get(n, "ACTIVITY"), "label": n} for n in ids},
            "edges": [{"source": a, "target": b} for a, b in itertools.pairwise(ids)],
            **more,
        }
    )


def _small() -> ProcessSchema:
    """Two steps, then two parallel ones; the first step writes ``ok``."""

    schema = op.add_data_element(_chain(2), "ok", DataType.BOOLEAN, "ok")
    schema = op.connect_data(schema, "a0", "ok", "WRITE")
    schema = op.parallel_insert(schema, ["left", "right"], "a1")
    return staffed(schema)


def _side(schema: ProcessSchema, label: str) -> str:
    return next(n.id for n in schema.nodes.values() if n.label == label)


def _full(schema: ProcessSchema, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the present size of ``schema`` the largest one."""

    monkeypatch.setattr(validator, "MAX_MODEL_NODES", len(schema.nodes))
    monkeypatch.setattr(validator, "MAX_MODEL_EDGES", len(schema.edges))
    monkeypatch.setattr(validator, "MAX_MODEL_ELEMENTS", len(schema.data_elements))


def _refusal(edit: Callable[[], object]) -> dict[str, str]:
    with pytest.raises(CorrectnessError) as refused:
        edit()
    [finding] = refused.value.findings
    assert (finding.rule, finding.code) == ("OP", "OP.model-too-large")
    return finding.params


def _refusal_and_memory(edit: Callable[[], object]) -> tuple[dict[str, str], int]:
    """The parameters of the refusal and the most memory taken on the way (bytes)."""

    tracemalloc.start()
    try:
        return _refusal(edit), tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_the_limits_are_those_of_the_import() -> None:
    assert validator.MAX_MODEL_NODES == bpmn.MAX_IMPORT_NODES
    assert validator.MAX_MODEL_EDGES == bpmn.MAX_IMPORT_FLOWS


def test_the_last_step_fits_and_the_next_one_does_not() -> None:
    schema = _chain(validator.MAX_MODEL_NODES - 3)

    largest = op.serial_insert(schema, "last", "start")

    assert len(largest.nodes) == 5_000
    assert _refusal(lambda: op.serial_insert(largest, "one more", "start")) == {
        "kind": "nodes",
        "count": "5001",
        "limit": "5000",
    }


BRANCHES = [BranchSpec(label="yes", bool_value=True), BranchSpec(label="no", bool_value=False)]
GROWING: dict[str, tuple[str, int, Edit]] = {
    "a step": ("nodes", 1, lambda s: op.serial_insert(s, "x", "a0")),
    "parallel steps": ("nodes", 5, lambda s: op.parallel_insert(s, ["x", "y", "z"], "a0")),
    "a decision": (
        "nodes",
        4,
        lambda s: op.conditional_insert(s, "a0", discriminator="ok", branches=BRANCHES),
    ),
    "a loop": ("nodes", 3, lambda s: op.insert_loop(s, "a0", "x", discriminator="ok")),
    "a step across branches": (
        "nodes",
        1,
        lambda s: op.insert_between_node_sets(s, "x", [_side(s, "left")], [_side(s, "right")]),
    ),
    "a sub-process": ("nodes", 1, lambda s: op.insert_subprocess(s, "a0", "other", 1)),
    "an order of parallel steps": (
        "edges",
        1,
        lambda s: op.add_sync_edge(s, _side(s, "left"), _side(s, "right")),
    ),
    "a data element": ("elements", 1, lambda s: op.add_data_element(s, "x", DataType.DATE)),
}


@pytest.mark.parametrize("what", GROWING)
def test_every_operation_that_adds_is_limited(what: str, monkeypatch: pytest.MonkeyPatch) -> None:
    kind, added, edit = GROWING[what]
    schema = _small()
    edit(schema)  # allowed as long as there is room
    _full(schema, monkeypatch)
    present = {
        "nodes": len(schema.nodes),
        "edges": len(schema.edges),
        "elements": len(schema.data_elements),
    }[kind]

    assert _refusal(lambda: edit(schema)) == {
        "kind": kind,
        "count": str(present + added),
        "limit": str(present),
    }


def test_a_change_of_one_running_case_is_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    schema = op.release(_small())
    instance = execution.instantiate(schema, "i")
    rule = StaffRule(kind=StaffRuleKind.ROLE, ref="r-test")

    def insert() -> object:
        return adhoc.adhoc_insert_activity(instance, schema, "a0", "x", staff_rule=rule)

    insert()
    _full(schema, monkeypatch)
    assert _refusal(insert)["kind"] == "nodes"


def test_too_many_orders_of_parallel_steps_are_refused_before_one_is_built() -> None:
    schema = _small()
    before, after = [_side(schema, "left")] * 50_000, [_side(schema, "right")] * 50_000

    params, peak = _refusal_and_memory(
        lambda: op.insert_between_node_sets(schema, "x", before, after)
    )

    count = str(len(schema.edges) + 100_002)
    assert params == {"kind": "edges", "count": count, "limit": "10000"}
    assert peak < 3_000_000


@pytest.mark.parametrize(
    "insert",
    [
        lambda schema, count: op.parallel_insert(schema, ["x"] * count, "a0"),
        lambda schema, count: op.conditional_insert(
            schema, "a0", discriminator="ok", branches=[BRANCHES[0]] * count
        ),
    ],
)
def test_too_many_branches_are_refused_before_one_is_built(
    insert: Callable[[ProcessSchema, int], object],
) -> None:
    schema = _small()
    params, peak = _refusal_and_memory(lambda: insert(schema, 100_000))
    assert params["count"] == str(len(schema.nodes) + 100_002)
    assert peak < 3_000_000  # the list of the caller itself takes 0.8 MB


# --- a model that is larger already ------------------------------------------


UNLIMITED: dict[str, Edit] = {
    "rename": lambda s: op.rename_node(s, "a0", "new"),
    "delete a step": lambda s: op.delete_node(s, "a1"),
    "move a step": lambda s: op.move_node(s, "a0", "a1"),
    "connect data": lambda s: op.connect_data(s, "a1", "ok", "READ"),
    "delete a branch": lambda s: op.delete_node(s, _side(s, "left")),
    "release": op.release,
    "revise": lambda s: op.new_revision(op.release(s)),
    "copy as template": lambda s: op.instantiate_template(
        op.save_as_template(s, name="t", template_id="t")
    ),
}


@pytest.mark.parametrize("what", UNLIMITED)
def test_a_larger_model_can_still_be_worked_with(
    what: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    schema = _small()
    for limit in ("MAX_MODEL_NODES", "MAX_MODEL_EDGES", "MAX_MODEL_ELEMENTS"):
        monkeypatch.setattr(validator, limit, 0)

    assert validate(schema) == []
    UNLIMITED[what](schema)


def test_a_larger_model_runs_to_its_end(monkeypatch: pytest.MonkeyPatch) -> None:
    schema = op.release(_small())
    monkeypatch.setattr(validator, "MAX_MODEL_NODES", 1)
    instance = execution.instantiate(schema, "i")
    while ready := execution.worklist(instance, schema):
        data = {"ok": True} if ready[0] == "a0" else None
        instance = execution.complete_activity(instance, schema, ready[0], data)
    assert instance.state is InstanceState.COMPLETED


def test_a_case_of_a_larger_model_changes_by_removal_and_moves_to_the_next_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = op.release(_small())
    new = op.release(op.new_revision(old))
    instance = execution.instantiate(old, "i")
    monkeypatch.setattr(validator, "MAX_MODEL_NODES", 1)

    moved = migration.migrate_instance(instance, old, new)
    assert moved.schema_version == new.version

    shorter = adhoc.adhoc_delete_node(instance, old, "a1")
    assert "a1" not in adhoc.effective_schema(shorter, old).nodes


# --- what a person sees ------------------------------------------------------


def test_the_api_refuses_with_the_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "_store", InMemorySchemaStore())
    client = TestClient(api.app)
    schema_id = client.post("/schemas", json={"name": "P"}).json()["id"]

    answer = client.post(
        f"/schemas/{schema_id}/parallel-insert",
        json={"branch_labels": ["x"] * 5_000, "after_node_id": "start"},
    )

    assert answer.status_code == 422
    [finding] = answer.json()["detail"]["findings"]
    assert finding["code"] == "OP.model-too-large"
    assert finding["params"] == {"kind": "nodes", "count": "5004", "limit": "5000"}
    assert len(client.get(f"/schemas/{schema_id}").json()["nodes"]) == 2


@needs_node
def test_the_client_says_what_is_too_much_and_what_to_do(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const line = (kind) => describeError({ status: 422, detail: { findings: [
  { rule: "OP", code: "OP.model-too-large", params: { kind, count: "5001", limit: "5000" } },
] } }).lines[0];
return { nodes: line("nodes"), edges: line("edges"), elements: line("elements") };
""",
        tmp_path,
    )
    assert "5.001 Schritte, Gateways und Ereignisse" in res["nodes"]
    assert "höchstens 5.000" in res["nodes"] and "Teilprozess" in res["nodes"]
    # The same refusal meets a step inserted into one running case.
    assert "laufenden Vorgang geht das nicht" in res["nodes"]
    assert "5.001 Pfeile" in res["edges"]
    assert "5.001 Datenelemente" in res["elements"] and "löschen" in res["elements"]
