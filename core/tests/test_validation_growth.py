# SPDX-License-Identifier: BUSL-1.1
"""The work of a validation grows with the size of a model, not faster.

``validate`` runs with every change of a model and with every import. However
deep the blocks and loops of a model are nested, a model of twice the size
takes about twice the steps. Counted are the lines executed in the modules of
the kernel, not seconds: the result is the same on every machine.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from types import FrameType
from typing import Any

import pytest

import procworks
from procworks.model import ProcessSchema
from procworks.validator import validate

_PACKAGE = str(Path(procworks.__file__).parent)


def _lines_run(call: Callable[[], object]) -> int:
    """How many lines of the package ``call`` executes (loops count per round)."""

    count = 0

    def local(frame: FrameType, event: str, arg: Any) -> Any:
        nonlocal count
        count += event == "line"
        return local

    def start(frame: FrameType, event: str, arg: Any) -> Any:
        return local if frame.f_code.co_filename.startswith(_PACKAGE) else None

    before = sys.gettrace()
    sys.settrace(start)
    try:
        call()
    finally:
        sys.settrace(before)
    return count


def _model(types: dict[str, str], way: list[tuple[str, str]], **more: Any) -> ProcessSchema:
    types = {"s": "START", **types, "e": "END"}
    return ProcessSchema.model_validate(
        {
            "id": "m",
            "name": "m",
            "nodes": {n: {"id": n, "type": kind} for n, kind in types.items()},
            "edges": [{"source": a, "target": b, "type": "CONTROL"} for a, b in way]
            + more.pop("sync", []),
            **more,
        }
    )


def _nest(depth: int, opening: str, closing: str, beside: bool) -> tuple[dict[str, str], Any]:
    """Blocks (``beside``: with a second branch each) or loops inside each other."""

    types = {"c": "ACTIVITY"}
    line = [*(f"g{i}" for i in range(depth)), "c", *(f"j{i}" for i in reversed(range(depth)))]
    way = list(zip(["s", *line], [*line, "e"], strict=True))
    for i in range(depth):
        types |= {f"g{i}": opening, f"j{i}": closing}
        if beside:
            types[f"b{i}"] = "ACTIVITY"
            way += [(f"g{i}", f"b{i}"), (f"b{i}", f"j{i}")]
    return types, way


def _blocks(depth: int) -> ProcessSchema:
    return _model(*_nest(depth, "AND_SPLIT", "AND_JOIN", True))


def _blocks_in_step(depth: int) -> ProcessSchema:
    sync = [{"source": f"b{i}", "target": f"b{i + 1}", "type": "SYNC"} for i in range(depth - 1)]
    return _model(*_nest(depth, "AND_SPLIT", "AND_JOIN", True), sync=sync)


def _loops(depth: int) -> ProcessSchema:
    names = [f"d{i}" for i in range(depth)]
    return _model(
        *_nest(depth, "LOOP_START", "LOOP_END", False),
        data_elements={d: {"id": d, "name": d, "data_type": "BOOLEAN"} for d in names},
        data_accesses=[{"node_id": "c", "element_id": d, "mode": "WRITE"} for d in names],
        loop_decisions={
            f"j{i}": {"discriminator": d, "kind": "BOOLEAN", "repeat_value": True}
            for i, d in enumerate(names)
        },
    )


def _looked_up(size: int) -> ProcessSchema:
    """Many steps, each reading an element a connector fetches by the same key."""

    steps = ["w", *(f"a{i}" for i in range(size))]
    elements: dict[str, Any] = {"k": {"id": "k", "name": "k", "data_type": "INTEGER"}}
    for i in range(size):
        elements[f"x{i}"] = {
            "id": f"x{i}",
            "name": "x",
            "data_type": "STRING",
            "source": "EXTERNAL",
            "external": {
                "connector_id": "c", "entity": "t", "key_element_id": "k", "field": "f",
            },
        }  # fmt: skip
    return _model(
        dict.fromkeys(steps, "ACTIVITY"),
        list(zip(["s", *steps], [*steps, "e"], strict=True)),
        connectors={"c": {"id": "c", "name": "c", "kind": "MS_SQL"}},
        data_elements=elements,
        data_accesses=[{"node_id": "w", "element_id": "k", "mode": "WRITE"}]
        + [{"node_id": f"a{i}", "element_id": f"x{i}", "mode": "READ"} for i in range(size)],
    )


@pytest.mark.parametrize("shape", [_blocks, _blocks_in_step, _loops])
def test_twice_the_depth_takes_about_twice_the_work(
    shape: Callable[[int], ProcessSchema],
) -> None:
    once, twice = shape(40), shape(80)
    assert validate(once) == validate(twice) == []
    assert _lines_run(lambda: validate(twice)) < 2.4 * _lines_run(lambda: validate(once))


def test_the_structure_is_judged_once_however_many_elements_ask() -> None:
    few, many = _looked_up(10), _looked_up(40)
    assert validate(few) == validate(many) == []
    # Four times the elements and steps; the reads of each are searched per
    # element, which is why this grows somewhat faster than the model.
    assert _lines_run(lambda: validate(many)) < 6 * _lines_run(lambda: validate(few))


def test_blocks_that_cross_are_walked_once_per_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    """A graph that is not nested is walked split by split -- in one validation once."""

    from procworks.control_blocks import ControlBlocks

    depth = 30
    types, way = _nest(depth, "AND_SPLIT", "AND_JOIN", True)
    swap = {("b10", "j10"): ("b10", "j11"), ("b11", "j11"): ("b11", "j10")}
    model = _model(types, [swap.get(edge, edge) for edge in way])
    walks: list[int] = []
    walk = ControlBlocks._walk_branch

    def counted(self: ControlBlocks, first: int, successors: list[list[int]]) -> Any:
        walks.append(first)
        return walk(self, first, successors)

    monkeypatch.setattr(ControlBlocks, "_walk_branch", counted)
    assert {f.code for f in validate(model)} == {"K1.unpaired"}
    assert len(walks) <= 2 * depth
