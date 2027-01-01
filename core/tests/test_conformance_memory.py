# SPDX-License-Identifier: BUSL-1.1
"""The target/actual comparison asks about what was observed, not what is possible.

In a process with many parallel branches nearly every order of two steps is
allowed. ``conformance`` therefore judges the observed transitions one by one.
These tests hold its memory to the size of the model and its answer to the
definition, ``model_directly_follows``.
"""

from __future__ import annotations

import random
import tracemalloc
from datetime import UTC, datetime
from itertools import pairwise

import pytest
from test_control_blocks import _drawn, _schema

from procworks import NodeType, ProcessSchema
from procworks.audit import (
    AuditEvent,
    EventType,
    allowed_transitions,
    conformance,
    model_directly_follows,
)
from procworks.model import SPLIT_TYPES


def _completions(schema: ProcessSchema, steps: list[str]) -> list[AuditEvent]:
    """The record of one case that completed ``steps`` in this order."""

    at = datetime(2026, 1, 1, tzinfo=UTC)
    return [
        AuditEvent(
            seq=seq,
            timestamp=at,
            event_type=EventType.ACTIVITY_COMPLETED,
            instance_id="i",
            schema_id=schema.id,
            node_id=step,
        )
        for seq, step in enumerate(steps)
    ]


def _parallel(branches: int) -> ProcessSchema:
    steps = [f"a{i}" for i in range(branches)]
    types = {"s": "START", "g": "AND_SPLIT", **dict.fromkeys(steps, "ACTIVITY")}
    ways = [pair for step in steps for pair in (("g", step), (step, "j"))]
    return _schema(
        types | {"j": "AND_JOIN", "e": "END"}, [("s", "g"), *ways, ("j", "e")]
    )


def _parallel_in_a_loop(branches: int) -> ProcessSchema:
    plain = _parallel(branches)
    types = {n.id: n.type.value for n in plain.nodes.values()}
    edges = [(e.source, e.target) for e in plain.edges if e.source != "s" and e.target != "e"]
    return _schema(
        types | {"l": "LOOP_START", "z": "LOOP_END"},
        [("s", "l"), ("l", "g"), *edges, ("j", "z"), ("z", "e")],
    )


@pytest.mark.parametrize("form", [_parallel, _parallel_in_a_loop])
@pytest.mark.parametrize("recorded", [True, False])
def test_twice_the_branches_take_about_twice_the_memory(form: object, recorded: bool) -> None:
    def peak(branches: int) -> int:
        schema = form(branches)  # type: ignore[operator]  # one of the two builders above
        steps = [n.id for n in schema.nodes.values() if n.type is NodeType.ACTIVITY]
        events = _completions(schema, steps[::-1] if recorded else [])
        tracemalloc.start()
        try:
            assert conformance(schema, events).deviations == []
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    assert peak(600) < 2.6 * peak(300)


def test_the_answer_is_that_of_the_definition() -> None:
    """On nested and on damaged graphs, for all pairs at once and for a few."""

    rng = random.Random(20261231)
    allowed = refused = again = 0
    for _ in range(600):
        schema = _drawn(rng)
        ids = [*schema.nodes, "gone"]
        pairs = [(a, b) for a in ids for b in ids]
        expected = model_directly_follows(schema)
        assert allowed_transitions(schema, pairs) == expected
        few = rng.sample(pairs, min(5, len(pairs)))
        assert allowed_transitions(schema, few) == expected & set(few)
        allowed += len(expected)
        refused += len(pairs) - len(expected)
        again += sum(a == b for a, b in expected)
    assert min(allowed, refused, again) > 300


def test_a_step_in_several_branches_is_apart_from_itself() -> None:
    """Only in a model stored before its blocks had to be nested."""

    schema = _schema(
        {"s": "START", "g": "AND_SPLIT", "a": "ACTIVITY", "b": "ACTIVITY", "c": "ACTIVITY",
         "j": "AND_JOIN", "e": "END"},
        [("s", "g"), ("g", "a"), ("g", "b"), ("a", "c"), ("b", "c"), ("c", "j"), ("j", "e")],
    )  # fmt: skip
    pairs = [(x, y) for x in "abc" for y in "abc"]
    assert allowed_transitions(schema, pairs) == model_directly_follows(schema)
    assert ("c", "c") in allowed_transitions(schema, pairs)


def test_deviations_keep_their_order_and_count() -> None:
    """Most frequent first, equally frequent ones as first observed."""

    rng = random.Random(5)
    found = 0
    for _ in range(300):
        schema = _drawn(rng)
        steps = [n.id for n in schema.nodes.values() if n.type is NodeType.ACTIVITY]
        trace = rng.choices([*steps, "gone"], k=12)
        counted: dict[tuple[str, str], int] = {}
        for pair in pairwise(trace):
            counted[pair] = counted.get(pair, 0) + 1
        expected = [
            (a, b, n)
            for (a, b), n in sorted(counted.items(), key=lambda item: -item[1])
            if (a, b) not in model_directly_follows(schema)
        ]
        report = conformance(schema, _completions(schema, trace))
        assert [(d.source, d.target, d.frequency) for d in report.deviations] == expected
        found += len(expected)
    assert found > 1_000


def test_no_split_is_followed_once_everything_is_decided(monkeypatch: pytest.MonkeyPatch) -> None:
    """A record that follows the drawn arrows needs no look at the blocks."""

    schema = _schema(
        {"s": "START", "a": "ACTIVITY", "b": "ACTIVITY", "g": "AND_SPLIT", "x": "ACTIVITY",
         "y": "ACTIVITY", "j": "AND_JOIN", "e": "END"},
        [("s", "a"), ("a", "b"), ("b", "g"), ("g", "x"), ("g", "y"), ("x", "j"), ("y", "j"),
         ("j", "e")],
    )  # fmt: skip
    assert any(n.type in SPLIT_TYPES for n in schema.nodes.values())
    monkeypatch.setattr("procworks.audit.block_join", None)
    assert conformance(schema, _completions(schema, ["a", "b", "x"])).deviations == []
