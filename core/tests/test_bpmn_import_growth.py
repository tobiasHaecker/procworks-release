# SPDX-License-Identifier: BUSL-1.1
"""The work of the BPMN mapping grows with the size of a process, not faster.

Two assurances:

* **Effort:** a process of twice the size takes about twice the steps to map
  and to export, for every shape of flows. Counted are the lines executed in
  the module, not seconds: the result is the same on every machine.
* **Result:** which gateway joins flows that meet without one follows the
  nearest common split, exactly as spelt out in this file -- for tidy and for
  tangled graphs, with loops, and in every order of the document.
"""

from __future__ import annotations

import random
import sys
from collections.abc import Callable
from types import FrameType
from typing import Any

import pytest

from procworks import bpmn
from procworks.bpmn import _normalize_implicit_gateways, _split_loop_back_flows
from procworks.model import ProcessSchema

Flow = tuple[str, str, str | None]
Graph = tuple[dict[str, tuple[str, str]], list[Flow]]

TASK, AND, XOR = "task", "parallelGateway", "exclusiveGateway"


def _lines_run(call: Callable[[], object]) -> int:
    """How many lines of the BPMN module ``call`` executes (loops count per round)."""

    count = 0
    source = bpmn.__file__

    def local(frame: FrameType, event: str, arg: Any) -> Any:
        nonlocal count
        count += event == "line"
        return local

    def start(frame: FrameType, event: str, arg: Any) -> Any:
        return local if frame.f_code.co_filename == source else None

    before = sys.gettrace()
    sys.settrace(start)
    try:
        call()
    finally:
        sys.settrace(before)
    return count


def _graph(nodes: dict[str, str], flows: list[tuple[str, ...]]) -> Graph:
    return {n: (tag, "") for n, tag in nodes.items()}, [
        (f[0], f[1], f[2] if len(f) > 2 else None) for f in flows
    ]


def _skipping(steps: int) -> Graph:
    """A chain in which every step also leads to the one after the next."""

    ids = [f"a{i}" for i in range(steps)]
    return _graph(
        dict.fromkeys(ids, TASK),
        [*zip(ids, ids[1:], strict=False), *zip(ids, ids[2:], strict=False)],
    )


def _skipping_with_choices(steps: int) -> Graph:
    """The same with an exclusive gateway in place of every third step."""

    nodes, flows = _skipping(steps)
    return {n: (XOR if i % 3 == 2 else TASK, "") for i, n in enumerate(nodes)}, flows


def _shortcuts(blocks: int) -> Graph:
    """Exclusive blocks in a row, each with an empty branch (split to join)."""

    nodes, flows, last = {"s": TASK}, [], "s"
    for i in range(blocks):
        nodes |= {f"g{i}": XOR, f"b{i}": TASK, f"j{i}": XOR}
        flows += [(last, f"g{i}"), (f"g{i}", f"b{i}"), (f"b{i}", f"j{i}"), (f"g{i}", f"j{i}")]
        last = f"j{i}"
    return _graph(nodes, flows)


def _alternating_nest(depth: int) -> Graph:
    """Blocks inside each other, AND and XOR in turn, merging in a plain step."""

    nodes = {"m": TASK}
    way = [*(f"g{i}" for i in range(depth)), "m", *(f"j{i}" for i in reversed(range(depth)))]
    flows: list[tuple[str, ...]] = list(zip(way, way[1:], strict=False))
    for i in range(depth):
        nodes |= {f"g{i}": (AND, XOR)[i % 2], f"x{i}": TASK, f"j{i}": TASK}
        flows += [(f"g{i}", f"x{i}"), (f"x{i}", f"j{i}")]
    return _graph(nodes, flows)


def _unrelated(steps: int) -> Graph:
    """Two chains of splits without a common origin, merging at every step."""

    nodes: dict[str, str] = {}
    flows: list[tuple[str, ...]] = []
    for i in range(steps):
        nodes |= {f"a{i}": XOR, f"b{i}": AND, f"m{i}": TASK}
        flows += [(f"a{i}", f"m{i}"), (f"b{i}", f"m{i}")]
        if i:
            flows += [(f"a{i - 1}", f"a{i}"), (f"b{i - 1}", f"b{i}")]
    return _graph(nodes, flows)


def _map(graph: Graph) -> None:
    nodes, flows = graph
    _split_loop_back_flows(nodes, _normalize_implicit_gateways(nodes, flows))


@pytest.mark.parametrize(
    "shape",
    [_skipping, _skipping_with_choices, _shortcuts, _alternating_nest, _unrelated],
)
def test_twice_the_process_takes_about_twice_the_work(shape: Callable[[int], Graph]) -> None:
    once, twice = shape(150), shape(300)
    assert _lines_run(lambda: _map(twice)) < 2.5 * _lines_run(lambda: _map(once))


def test_deriving_decisions_takes_work_in_proportion() -> None:
    def document(splits: int) -> str:
        body, last = "<startEvent id='s'/><endEvent id='e'/>", "s"

        def flow(source: str, target: str, condition: str = "") -> str:
            text = f"<conditionExpression>{condition}</conditionExpression>" if condition else ""
            return f"<sequenceFlow sourceRef='{source}' targetRef='{target}'>{text}</sequenceFlow>"

        for i in range(splits):
            body += f"<task id='w{i}'/><task id='x{i}'/>"
            body += f"<exclusiveGateway id='g{i}'/><exclusiveGateway id='j{i}'/>"
            # Names without a letter: the derived ids all start from one stem.
            name = "!" * (i + 1)
            body += flow(last, f"w{i}") + flow(f"w{i}", f"g{i}") + flow(f"x{i}", f"j{i}")
            body += flow(f"g{i}", f"x{i}", f"{name} == true")
            body += flow(f"g{i}", f"j{i}", f"{name} == false")
            last = f"j{i}"
        body += flow(last, "e")
        xmlns = "http://www.omg.org/spec/BPMN/20100524/MODEL"
        return f"<definitions xmlns='{xmlns}'><process id='p'>{body}</process></definitions>"

    once, twice = document(60), document(120)
    schema = bpmn.import_bpmn(once)
    assert len(schema.xor_decisions) == len(schema.data_elements) == 60
    assert list(schema.data_elements)[:3] == ["merkmal", "merkmal_2", "merkmal_3"]
    assert _lines_run(lambda: bpmn.import_bpmn(twice)) < 2.5 * _lines_run(
        lambda: bpmn.import_bpmn(once)
    )


def test_an_export_takes_work_in_proportion() -> None:
    def model(steps: int, wide: bool) -> ProcessSchema:
        ids = [f"t{i}" for i in range(steps)]
        nodes = {i: {"id": i, "type": "ACTIVITY"} for i in ids}
        nodes |= {"s": {"id": "s", "type": "START"}, "e": {"id": "e", "type": "END"}}
        if wide:
            nodes |= {"a": {"id": "a", "type": "AND_SPLIT"}, "j": {"id": "j", "type": "AND_JOIN"}}
            flows = [("s", "a"), ("j", "e"), *(("a", i) for i in ids), *((i, "j") for i in ids)]
        else:
            way = ["s", *ids, "e"]
            flows = list(zip(way, way[1:], strict=False))
        return ProcessSchema.model_validate(
            {
                "id": "m",
                "name": "m",
                "nodes": nodes,
                "edges": [{"source": a, "target": b, "type": "CONTROL"} for a, b in flows],
                "org_model": {"agents": {i: {"id": i, "name": i} for i in ids}},
                # One lane per step, except for every other step.
                "staff_rules": {i: {"kind": "AGENT", "ref": i} for i in ids[::2]},
            }
        )

    for wide in (False, True):
        once, twice = model(100, wide), model(200, wide)
        assert _lines_run(lambda m=twice: bpmn.export_bpmn(m)) < 2.5 * _lines_run(
            lambda m=once: bpmn.export_bpmn(m)
        )


# --- the same result as the definition ---------------------------------------


def _by_definition(nodes: dict[str, tuple[str, str]], flows: list[Flow]) -> list[Flow]:
    """The normalisation spelt out: rebuild the list for every gateway.

    For each merge, every source is walked back over the flows as they are at
    that moment; of the splits all walks met, the smallest sum of distances
    decides, then the smaller id.
    """

    def distances(origin: str, current: list[Flow]) -> dict[str, int]:
        found, frontier, level = {origin: 0}, [origin], 0
        while frontier:
            level += 1
            following = {f[0] for f in current if f[1] in frontier} - set(found)
            found |= dict.fromkeys(following, level)
            frontier = list(following)
        return found

    def fresh(base: str) -> str:
        candidate, n = base, 2
        while candidate in nodes:
            candidate, n = f"{base}_{n}", n + 1
        return candidate

    result = list(flows)
    for node in list(nodes):
        leaving = [f for f in result if f[0] == node]
        if nodes[node][0] == TASK and len(leaving) > 1 and not any(f[2] for f in leaving):
            split = fresh(f"{node}_split")
            nodes[split] = (AND, "")
            result = [f for f in result if f[0] != node] + [(node, split, None)]
            result += [(split, f[1], None) for f in leaving]
    for node in list(nodes):
        entering = [f for f in result if f[1] == node]
        if nodes[node][0] != TASK or len(entering) < 2:
            continue
        splits = {
            n for n, (tag, _) in nodes.items()
            if tag != TASK and sum(f[0] == n for f in result) > 1
        }
        maps = [distances(f[0], result) for f in entering]
        common = splits.intersection(*maps)
        kind = XOR
        if common:
            kind = nodes[min(common, key=lambda g: (sum(m[g] for m in maps), g))][0]
        join = fresh(f"{node}_join")
        nodes[join] = (kind, "")
        result = [f for f in result if f[1] != node]
        result += [(f[0], join, f[2]) for f in entering] + [(join, node, None)]
    return result


def _loops_by_definition(
    nodes: dict[str, tuple[str, str]], flows: list[Flow], start: str
) -> dict[str, str] | None:
    """End -> beginning of the loops, told by the ways alone.

    A flow leads back when every way from the start to its source passes its
    target. ``None`` where that does not settle the loops: a node the start
    does not reach, or a cycle with a second way in, which no back flow closes.
    """

    def reached(without: str | None = None) -> set[str]:
        found: set[str] = set()
        more = {start} - {without}
        while more:
            found |= more
            more = {f[1] for f in flows if f[0] in found} - found - {without}
        return found

    if reached() != set(nodes):
        return None
    passing = {target: reached(target) for target in {f[1] for f in flows}}
    back = {(f[0], f[1]) for f in flows if f[0] not in passing[f[1]]}
    left = set(nodes)
    while free := left - {f[1] for f in flows if f[0] in left and (f[0], f[1]) not in back}:
        left -= free
    if left:
        return None

    def degrees(node: str) -> tuple[int, int]:
        return sum(f[1] == node for f in flows), sum(f[0] == node for f in flows)

    return {
        source: target
        for source, target in back
        if nodes[source][0] == nodes[target][0] == XOR
        and (degrees(source), degrees(target)) == ((1, 2), (2, 1))
    }


def _tangled(rng: random.Random) -> Graph:
    """A random graph: mostly forward flows, a few back, any order of the document."""

    count = rng.randint(3, 22)
    ids = [f"n{rng.randrange(100)}_{i}" for i in range(count)]
    span = rng.choice([2, 4, count])
    flows: list[Flow] = []
    for i in range(count - 1):
        for _ in range(rng.choice([1, 1, 2, 3])):
            a, b = ids[i], ids[min(count - 1, i + rng.randint(1, span))]
            if rng.random() < 0.08:
                a, b = b, a
            flows.append((a, b, "x" if rng.random() < 0.3 else None))
    order = list(ids)
    if rng.random() < 0.5:
        rng.shuffle(order)
        rng.shuffle(flows)
    return {n: (rng.choice([TASK, TASK, AND, XOR]), "") for n in order}, flows


def test_inserted_gateways_and_loops_are_those_of_the_definition() -> None:
    rng = random.Random(20264)
    kinds: dict[str, int] = {AND: 0, XOR: 0}
    for _ in range(5_000):
        nodes, flows = _tangled(rng)
        expected_nodes = dict(nodes)
        expected = _by_definition(expected_nodes, list(flows))
        mapped = _normalize_implicit_gateways(nodes, flows)
        assert mapped == expected
        assert list(nodes.items()) == list(expected_nodes.items())
        for node_id, (tag, _) in nodes.items():
            if node_id.endswith("_join"):
                kinds[tag] += 1
    assert min(kinds.values()) > 500  # both kinds occur


def _with_loops(rng: random.Random) -> Graph:
    """Loops and choices, one after the other and inside each other.

    One flow in four documents is bent to another target, so that a cycle
    may also have a second way in.
    """

    nodes, flows = {"s": ("startEvent", "")}, []

    def add(tag: str, *before: str) -> str:
        node = f"n{rng.randrange(1000)}_{len(nodes)}"
        nodes[node] = (tag, "")
        flows.extend((b, node, None) for b in before)
        return node

    def row(last: str, depth: int) -> str:
        for _ in range(rng.randint(0 if depth < 3 else 1, 3)):
            kind = rng.random() if depth else 0.0
            if kind < 0.3:
                last = add(TASK, last)
            elif kind < 0.75:
                beginning = add(XOR, last)
                last = add(XOR, row(beginning, depth - 1))
                flows.append((last, beginning, None))
            else:
                split = add(XOR, last)
                last = add(XOR, row(split, depth - 1), split)
        return last

    add("endEvent", row("s", 3))
    if rng.random() < 0.25:
        bent = rng.randrange(len(flows))
        flows[bent] = (flows[bent][0], rng.choice(flows)[1], None)
    rng.shuffle(flows)
    return nodes, flows


def test_the_loops_are_those_of_the_definition() -> None:
    rng = random.Random(3112)
    several = unsettled = 0
    for _ in range(1_500):
        nodes, flows = _with_loops(rng)
        settled = _loops_by_definition(nodes, flows, "s")
        if settled is None:
            unsettled += 1
            continue
        _, found = _split_loop_back_flows(nodes, flows)
        assert found == settled
        several += len(found) > 1
    assert several > 300
    assert 50 < unsettled < 500


def test_a_nest_keeps_its_kinds_when_the_search_is_cut_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In a block-structured process the last common split is the nearest one."""

    nodes, flows = _alternating_nest(40)
    unlimited = dict(nodes)
    _normalize_implicit_gateways(unlimited, flows)
    monkeypatch.setattr(bpmn, "MAX_MERGE_SEARCH_STEPS", 10)
    _normalize_implicit_gateways(nodes, flows)
    assert nodes == unlimited
    assert [nodes[f"j{i}_join"][0] for i in range(4)] == [AND, XOR, AND, XOR]
