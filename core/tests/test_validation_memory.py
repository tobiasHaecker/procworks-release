# SPDX-License-Identifier: BUSL-1.1
"""What a validation keeps in memory grows with the model, not with its square.

Many rules ask what is sure to have happened before a step: which data
elements are written (D1, C2, C5, C8, H2, F4, K7, N4, A3), which steps have run
(Z3). In a long process that is nearly everything for nearly every step, so
the answer is kept compactly. These tests hold the memory of one validation to
the size of the model and the answers to their definition: *sure* is what
holds in every possible run of the process.
"""

from __future__ import annotations

import itertools
import random
import tracemalloc
from collections.abc import Callable
from typing import Any

import pytest
from test_control_blocks import _Drawing, _drawn, _schema

from procworks import NodeType, ProcessSchema, validate
from procworks.model import EdgeType
from procworks.validator import performer_reference_candidates


def _chain(steps: int, **more: Any) -> ProcessSchema:
    """START, ``a0`` .. ``a<steps - 1>``, END, with further parts of a model."""

    ids = ["s", *(f"a{i}" for i in range(steps)), "e"]
    types = {"s": "START", "e": "END"}
    return ProcessSchema.model_validate(
        {
            "id": "m",
            "name": "m",
            "nodes": {n: {"id": n, "type": types.get(n, "ACTIVITY")} for n in ids},
            "edges": [{"source": a, "target": b} for a, b in itertools.pairwise(ids)],
            **more,
        }
    )


def _elements(count: int) -> dict[str, Any]:
    return {f"d{i}": {"id": f"d{i}", "name": f"d{i}", "data_type": "STRING"} for i in range(count)}


def _each_writes_its_own(steps: int, **more: Any) -> ProcessSchema:
    writes = [{"node_id": f"a{i}", "element_id": f"d{i}", "mode": "WRITE"} for i in range(steps)]
    return _chain(steps, data_elements=_elements(steps), data_accesses=writes, **more)


def _own_elements(steps: int) -> Callable[[], object]:
    schema = _each_writes_its_own(steps)
    return lambda: validate(schema)


def _performer_of_the_step_before(steps: int) -> Callable[[], object]:
    rules: dict[str, Any] = {"a0": {"kind": "ROLE", "ref": "r"}}
    for i in range(1, steps):
        rules[f"a{i}"] = {"kind": "NODE_PERFORMING_AGENT", "ref": f"a{i - 1}"}
    org = {
        "roles": {"r": {"id": "r", "name": "r"}},
        "agents": {"p": {"id": "p", "name": "p", "role_ids": ["r"]}},
    }
    schema = _chain(steps, staff_rules=rules, org_model=org)
    return lambda: validate(schema)


def _candidates_for_the_last_step(steps: int) -> Callable[[], object]:
    schema = _chain(steps)
    return lambda: performer_reference_candidates(schema, f"a{steps - 1}") and None


def _template_input(steps: int) -> Callable[[], object]:
    last = f"a{steps - 1}"
    schema = _each_writes_its_own(
        steps,
        activity_templates={
            "t": {
                "id": "t",
                "name": "t",
                "executor": "SERVICE",
                "inputs": [{"name": "x", "data_type": "STRING"}],
            }
        },
        service_bindings={
            last: {
                "node_id": last,
                "name": "t",
                "automatic": True,
                "template_id": "t",
                "parameter_mapping": {"x": "d0"},
            }
        },
    )
    return lambda: validate(schema)


def _output_of_a_long_subprocess(steps: int) -> Callable[[], object]:
    child = _each_writes_its_own(steps, lifecycle_state="RELEASED")
    parent = _chain(
        1,
        id="parent",
        data_elements=_elements(1),
        sub_process_bindings={
            "a0": {
                "node_id": "a0",
                "target_schema_id": child.id,
                "target_version": child.version,
                "output_mapping": {"d0": "d0"},
            }
        },
    )
    parent.nodes["a0"].type = NodeType.SUBPROCESS
    return lambda: validate(parent, lambda _id, _version: child)


def _peak(run: Callable[[], object]) -> int:
    """Largest amount of memory in use at a time during ``run``, which finds nothing."""

    tracemalloc.start()
    try:
        assert not run()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize(
    "form",
    [
        _own_elements,
        _performer_of_the_step_before,
        _candidates_for_the_last_step,
        _template_input,
        _output_of_a_long_subprocess,
    ],
)
def test_twice_the_steps_take_about_twice_the_memory(
    form: Callable[[int], Callable[[], object]],
) -> None:
    form(3)()  # what a first run loads once does not count
    once, twice = _peak(form(500)), _peak(form(1_000))

    assert twice < 2.6 * once


# --- the answers ----------------------------------------------------------


def _runs(schema: ProcessSchema) -> list[dict[str, set[str]]]:
    """Every run of the process: for each node it reaches, the nodes before it.

    There is one run for every combination of the exclusive choices. A run
    takes one way out of an XOR split and all ways out of any other node; what
    lies before a node in it is whatever has a way there within the run.
    """

    ways: dict[str, list[str]] = {node_id: [] for node_id in schema.nodes}
    for edge in schema.edges:
        ways[edge.source].append(edge.target)
    choices = [n.id for n in schema.nodes.values() if n.type is NodeType.XOR_SPLIT]
    runs = []
    for taken in itertools.product(*(ways[split] for split in choices)):
        run = {**ways, **{split: [way] for split, way in zip(choices, taken, strict=True)}}
        before: dict[str, set[str]] = {"s": set()}
        waiting = ["s"]
        while waiting:  # hand on what is known until nothing new arrives
            node_id = waiting.pop()
            arriving = before[node_id] | {node_id}
            for following in run[node_id]:
                known = before.get(following)
                if known is None or not arriving <= known:
                    before[following] = (known or set()) | arriving
                    waiting.append(following)
        runs.append(before)
    return runs


def _nested(rng: random.Random) -> ProcessSchema:
    while True:
        drawing = _Drawing(rng, rng.choice([4, 9, 16, 24]))
        if sum(kind == "XOR_SPLIT" for kind in drawing.types.values()) <= 4:
            return _schema(drawing.types, drawing.edges)


def test_sure_is_what_holds_in_every_run() -> None:
    rng = random.Random(20261231)
    refused = supplied = 0
    for _ in range(250):
        schema = _nested(rng)
        steps = [n.id for n in schema.nodes.values() if n.type is NodeType.ACTIVITY]
        if not steps:
            continue
        elements = [f"d{i}" for i in range(4)]
        writers = {(rng.choice(steps), rng.choice(elements)) for _ in range(rng.randint(1, 8))}
        reads = [(step, element) for step in steps for element in elements]
        accesses = [
            {"node_id": step, "element_id": element, "mode": mode}
            for mode, pairs in (("WRITE", sorted(writers)), ("READ", reads))
            for step, element in pairs
        ]
        schema = ProcessSchema.model_validate(
            {
                **schema.model_dump(),
                "data_elements": _elements(4),
                "data_accesses": accesses,
            }
        )
        runs = _runs(schema)

        for step in steps:
            before = set.intersection(*(run[step] for run in runs if step in run))
            expected = sorted(before.intersection(steps))
            assert performer_reference_candidates(schema, step) == expected

        # Every step reads every element: D1 names exactly those not sure to
        # be written -- in some run no writer came before the step.
        found = {
            (f.node_id, f.params["element"])
            for f in validate(schema)
            if f.code == "D1.read-before-write"
        }
        for step, element in reads:
            writing = {s for s, e in writers if e == element}
            written = all(writing & run[step] for run in runs if step in run)
            assert ((step, element) not in found) is written
            supplied += written
            refused += not written
    assert supplied > 500 and refused > 500


def test_on_any_graph_the_answer_follows_the_edges() -> None:
    """Crossed, cut and circular graphs too: the rule at each node decides.

    An AND join passes on what any way to it brings, every other node what all
    ways bring. A node on a circle or behind one is sure of nothing.
    """

    rng = random.Random(7)
    circular = 0
    for _ in range(300):
        schema = _drawn(rng)
        steps = {n.id for n in schema.nodes.values() if n.type is NodeType.ACTIVITY}
        previous: dict[str, list[str]] = {node_id: [] for node_id in schema.nodes}
        for edge in schema.edges:
            if edge.type is EdgeType.CONTROL:
                previous[edge.target].append(edge.source)
        behind_a_circle = {n for n in previous if _circle_before(n, previous)}
        circular += bool(behind_a_circle)
        sure = {n: set(performer_reference_candidates(schema, n)) for n in schema.nodes}
        for node_id, ways in previous.items():
            brought = [sure[w] | ({w} & steps) for w in ways]
            if node_id in behind_a_circle or not brought:
                expected: set[str] = set()
            elif schema.nodes[node_id].type is NodeType.AND_JOIN:
                expected = set().union(*brought)
            else:
                expected = set.intersection(*brought)
            assert sure[node_id] == expected
    assert circular > 10


def _circle_before(node_id: str, previous: dict[str, list[str]]) -> bool:
    """Whether a circle leads to ``node_id`` (or it lies on one)."""

    def back_from(start: str) -> set[str]:
        seen: set[str] = set()
        waiting = [start]
        while waiting:
            for earlier in previous[waiting.pop()]:
                if earlier not in seen:
                    seen.add(earlier)
                    waiting.append(earlier)
        return seen

    return any(n in back_from(n) for n in back_from(node_id) | {node_id})
