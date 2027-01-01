# SPDX-License-Identifier: BUSL-1.1
"""One engine operation looks up the edges of a model once, and only for itself.

The marking rules ask for the edges of every waiting node again and again.
``_Edges`` answers from one pass over the model. It must give exactly what the
model gives, in the model's order, and must not outlive the operation: the
model may be a different one at the next step.
"""

from __future__ import annotations

import random

import pytest
from test_control_blocks import _drawn, _schema

from procworks import (
    EdgeType,
    ExecutionError,
    LifecycleState,
    NodeState,
    ProcessSchema,
    complete_activity,
    instantiate,
)
from procworks.execution import _Edges
from procworks.model import ControlEdge
from procworks.simulation import simulate


def _two_parallel_steps() -> ProcessSchema:
    """START, then ``a`` and ``b`` in parallel, then ``c``, END; released."""

    schema = _schema(
        {"s": "START", "g": "AND_SPLIT", "a": "ACTIVITY", "b": "ACTIVITY", "j": "AND_JOIN",
         "c": "ACTIVITY", "e": "END"},
        [("s", "g"), ("g", "a"), ("g", "b"), ("a", "j"), ("b", "j"), ("j", "c"), ("c", "e")],
    )  # fmt: skip
    schema.lifecycle_state = LifecycleState.RELEASED
    return schema


def test_the_lookup_gives_what_the_model_gives() -> None:
    """The same edges in the same order for every node, also on damaged graphs."""

    rng = random.Random(20270101)
    waits = several = 0
    for _ in range(400):
        schema = _drawn(rng)
        ids = list(schema.nodes)
        for _ in range(rng.randint(0, 4)):
            wait = ControlEdge(source=rng.choice(ids), target=rng.choice(ids), type=EdgeType.SYNC)
            schema.edges.insert(rng.randrange(len(schema.edges) + 1), wait)
        edges = _Edges(schema)
        for node_id in [*ids, "gone"]:
            assert list(edges.outgoing(node_id)) == schema.outgoing(node_id)
            assert list(edges.incoming(node_id)) == schema.incoming(node_id)
            assert list(edges.sync_outgoing(node_id)) == schema.sync_outgoing(node_id)
            assert list(edges.sync_incoming(node_id)) == schema.sync_incoming(node_id)
            waits += len(schema.sync_incoming(node_id))
            several += len(schema.outgoing(node_id)) > 1
    assert waits > 300 and several > 300


def test_no_step_of_the_engine_goes_through_all_edges_for_one_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Start, completion and simulation ask the lookup, not the model."""

    def refused(schema: ProcessSchema, node_id: str) -> list[ControlEdge]:
        raise AssertionError(f"asked the model for the edges of {node_id}")

    schema = _two_parallel_steps()
    for name in ("outgoing", "incoming", "sync_outgoing", "sync_incoming"):
        monkeypatch.setattr(ProcessSchema, name, refused)
    instance = instantiate(schema)
    for step in ("a", "b"):
        instance = complete_activity(instance, schema, step)
    assert instance.node_states["c"] is NodeState.ACTIVATED
    assert simulate(schema).node_states["b"] is NodeState.COMPLETED


def test_a_model_changed_between_two_steps_counts_as_it_is_then() -> None:
    """A lookup kept with the model or under its id would let ``b`` start early."""

    schema = _two_parallel_steps()
    instance = instantiate(schema)
    released = complete_activity(instance, schema, "a")
    assert released.node_states["c"] is NodeState.NOT_ACTIVATED
    schema.edges = [e for e in schema.edges if (e.source, e.target) != ("b", "j")]
    changed = complete_activity(instance, schema, "a")
    assert changed.node_states["c"] is NodeState.ACTIVATED


def test_the_engine_leaves_no_trace_on_the_model() -> None:
    schema = _two_parallel_steps()
    private = dict(schema.__pydantic_private__ or {})
    before, attributes = schema.model_dump_json(), set(vars(schema))
    instance = complete_activity(instantiate(schema), schema, "a")
    with pytest.raises(ExecutionError) as refused:
        complete_activity(instance, schema, "a")
    assert refused.value.code == "EX.not-ready"
    assert schema.model_dump_json() == before
    assert set(vars(schema)) == attributes
    assert schema.__pydantic_private__ == private
