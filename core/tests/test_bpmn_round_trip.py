# SPDX-License-Identifier: BUSL-1.1
"""What can be exported can be imported again, and is the same model.

For every model the operations build, importing its export yields the same
nodes, flows, data and annotations, and the same findings. Left out by design
are only what points to other schemas (sub-process bindings, follow-ups), the
link to a shared organisation, and the identity of the document.
"""

from __future__ import annotations

import json
import random
import re
from typing import Any

import pytest

from procworks import (
    AccessMode,
    CorrectnessError,
    DataType,
    ValueClass,
    export_bpmn,
    import_bpmn,
    validate,
)
from procworks import operations as ops
from procworks.bpmn import BpmnError
from procworks.model import JOIN_TYPES, SPLIT_TYPES, NodeType, ProcessSchema


def _content(schema: ProcessSchema) -> dict[str, Any]:
    """The model without its identity; edges and accesses in a fixed order."""

    content: dict[str, Any] = json.loads(schema.model_dump_json())
    for key in ("id", "name", "version", "revision_of", "lifecycle_state", "org_model_id"):
        content.pop(key, None)
    content["org_model"].pop("id")
    content["edges"].sort(key=lambda edge: json.dumps(edge, sort_keys=True))
    return content


def _step(schema: ProcessSchema, label: str) -> str:
    return next(node.id for node in schema.nodes.values() if node.label == label)


def _loop(schema: ProcessSchema, after: str, name: str) -> ProcessSchema:
    schema = ops.add_data_element(schema, f"Fertig {name}", DataType.BOOLEAN, f"d_{name}")
    return ops.insert_loop(schema, after, name, discriminator=f"d_{name}")


def _decision(schema: ProcessSchema, after: str, name: str, empty: bool) -> ProcessSchema:
    """A step that writes a yes/no value, and the branches it decides."""

    schema = ops.add_data_element(schema, f"Wert {name}", DataType.BOOLEAN, f"d_{name}")
    schema = ops.serial_insert(schema, f"W{name}", after)
    writer = _step(schema, f"W{name}")
    schema = ops.connect_data(schema, writer, f"d_{name}", AccessMode.WRITE)
    schema = ops.conditional_insert(
        schema,
        writer,
        discriminator=f"d_{name}",
        branches=[
            ops.BranchSpec(label=f"J{name}", bool_value=True),
            ops.BranchSpec(label=f"N{name}", bool_value=False),
        ],
    )
    return ops.delete_node(schema, _step(schema, f"N{name}")) if empty else schema


def _two_loops_in_a_loop() -> ProcessSchema:
    schema = _loop(ops.create_empty_schema("Schleifen"), "start", "aussen")
    schema = _loop(schema, _step(schema, "aussen"), "erste")
    end = next(e.target for e in schema.edges if e.source == _step(schema, "erste"))
    return _loop(schema, end, "zweite")


def _empty_branch_in_a_loop() -> ProcessSchema:
    schema = _loop(ops.create_empty_schema("Leerer Zweig"), "start", "aussen")
    return _decision(schema, _step(schema, "aussen"), "x", empty=True)


@pytest.mark.parametrize("build", [_two_loops_in_a_loop, _empty_branch_in_a_loop])
def test_flows_running_forward_inside_a_loop_stay_forward(build: Any) -> None:
    """Whatever the order of the flows in the document."""

    schema = build()
    assert validate(schema) == []
    document = export_bpmn(schema)
    flow = re.compile(r"<bpmn:sequenceFlow\b(?:[^>]*/>|.*?</bpmn:sequenceFlow>)", re.S)
    flows = flow.findall(document)
    assert len(flows) >= len(schema.edges)
    rng = random.Random(5)
    for _ in range(25):
        order = iter(rng.sample(flows, len(flows)))
        shuffled = flow.sub(lambda _: next(order), document)  # noqa: B023 - used at once
        assert _content(import_bpmn(shuffled)) == _content(schema)


def _drawn(seed: int) -> ProcessSchema:
    """A process of up to twelve random operations."""

    rng = random.Random(seed)
    schema = ops.create_empty_schema("Zufall")
    for number in range(rng.randint(1, 12)):
        nodes = list(schema.nodes.values())
        after = rng.choice(
            [n.id for n in nodes if n.type is not NodeType.END and n.type not in SPLIT_TYPES]
        )
        steps = [n.id for n in nodes if n.type is NodeType.ACTIVITY]
        choice = rng.random()
        try:
            if choice < 0.15:
                schema = ops.serial_insert(schema, f"S{number} <&\"ü", after)
            elif choice < 0.3:
                schema = ops.parallel_insert(schema, [f"P{number}", f"Q{number}"], after)
            elif choice < 0.5:
                schema = _decision(schema, after, str(number), empty=rng.random() < 0.5)
            elif choice < 0.8:
                schema = _loop(schema, after, str(number))
            elif choice < 0.88 and len(steps) > 1:
                schema = ops.add_sync_edge(schema, *rng.sample(steps, 2))
            elif choice < 0.94 and steps:
                schema = ops.delete_node(schema, rng.choice(steps))
            elif steps:
                kind = rng.choice(list(ValueClass))
                schema = ops.set_value_class(schema, rng.choice(steps), kind)
        except (CorrectnessError, ValueError):
            continue  # not possible here; the model stays as it was
    return schema


def test_every_model_the_operations_build_survives_export_and_import() -> None:
    loops = empty = classes = 0
    for seed in range(400):
        schema = _drawn(seed)
        restored = import_bpmn(export_bpmn(schema))
        assert _content(restored) == _content(schema), seed
        assert validate(restored) == validate(schema), seed
        loops += len(schema.loop_decisions) > 2
        classes += any(node.value_class for node in schema.nodes.values())
        empty += any(
            schema.nodes[e.source].type in SPLIT_TYPES and schema.nodes[e.target].type in JOIN_TYPES
            for e in schema.edges
        )
    assert min(loops, empty, classes) > 40


def _with_classes(classes: object) -> str:
    schema = ops.serial_insert(ops.create_empty_schema("Klasse"), "Prüfen", "start")
    step = _step(schema, "Prüfen")
    schema = ops.set_value_class(schema, step, ValueClass.VALUE_ADDING)
    entry = json.dumps({step: "VALUE_ADDING"})
    document = export_bpmn(schema)
    assert entry in document
    return document.replace(entry, json.dumps(classes))


@pytest.mark.parametrize(
    ("classes", "location"),
    [({"start": "VALUE_ADDING"}, "start"), ({"weg": "VALUE_ADDING"}, "weg")],
)
def test_only_a_step_carries_a_value_class(classes: object, location: str) -> None:
    with pytest.raises(BpmnError) as refused:
        import_bpmn(_with_classes(classes))
    assert refused.value.code == "BPMN.bad-extension"
    assert refused.value.params == {"section": "value_classes", "location": location}


def test_an_unknown_value_class_is_refused() -> None:
    with pytest.raises(BpmnError) as refused:
        import_bpmn(_with_classes({"start": "PRECIOUS"}))
    assert refused.value.code == "BPMN.bad-extension"
    assert refused.value.params["section"] == "value_classes"
