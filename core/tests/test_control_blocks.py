# SPDX-License-Identifier: BUSL-1.1
"""The blocks of a graph are those the model defines, for every graph.

``procworks.model`` defines for one block what closes it and what lies in it
(``block_join``, ``loop_block``); ``ControlBlocks`` answers for all blocks of
a model at once. These tests compare the two on nested graphs, on graphs in
which blocks cross, on wrong counts, cycles and missing edges -- and the
questions about loops and parallel branches with their definition, spelt out
here.
"""

from __future__ import annotations

import random

import pytest

from procworks.control_blocks import ControlBlocks
from procworks.model import (
    JOIN_TYPES,
    SPLIT_TYPES,
    NodeType,
    ProcessSchema,
    block_join,
    control_successors,
    loop_block,
)
from procworks.validator import _topological_order, validate

Edges = list[tuple[str, str]]


def _schema(types: dict[str, str], edges: Edges) -> ProcessSchema:
    return ProcessSchema.model_validate(
        {
            "id": "p",
            "name": "p",
            "nodes": {n: {"id": n, "type": kind} for n, kind in types.items()},
            "edges": [{"source": a, "target": b, "type": "CONTROL"} for a, b in edges],
        }
    )


def _blocks(schema: ProcessSchema, with_pairs: bool = False) -> ControlBlocks:
    steps = list(schema.nodes)
    pairs = [(a, b) for a in steps for b in steps] if with_pairs else []
    return ControlBlocks(schema, _topological_order(schema), pairs)


class _Drawing:
    """A random block-structured process, drawn from its START to its END."""

    def __init__(self, rng: random.Random, size: int) -> None:
        self.rng, self.types, self.edges = rng, {"s": "START"}, []
        last = self._sequence("s", size)
        self.types["e"] = "END"
        self.edges.append((last, "e"))

    def _step(self, kind: str) -> str:
        name = f"n{self.rng.randrange(100)}_{len(self.types)}"
        self.types[name] = kind
        return name

    def _sequence(self, last: str, size: int) -> str:
        while size > 0:
            choice = self.rng.random()
            inner = self.rng.randint(0, max(0, size - 2))
            if choice < 0.4 or size < 3:
                node, end = (self._step("ACTIVITY"),) * 2
                inner = -1
            elif choice < 0.7:
                kind = self.rng.choice(["AND", "XOR"])
                node = self._step(f"{kind}_SPLIT")
                parts = [inner // 2, inner - inner // 2, *[0] * self.rng.randint(0, 1)]
                ends = [self._sequence(node, part) for part in parts]
                end = self._step(f"{kind}_JOIN")
                self.edges += [(way, end) for way in ends]
            else:
                node = self._step("LOOP_START")
                way = self._sequence(node, inner)
                end = self._step("LOOP_END")
                self.edges.append((way, end))
            self.edges.append((last, node))
            last, size = end, size - inner - 2
        return last


def _drawn(rng: random.Random) -> ProcessSchema:
    """A random process: a third nested, the others with something moved."""

    drawing = _Drawing(rng, rng.choice([4, 9, 16, 30]))
    types, edges = drawing.types, drawing.edges
    for _ in range(rng.choice([0, 1, 1, 2, 3])):
        a, b = rng.sample(range(len(edges)), 2)
        what = rng.random()
        if what < 0.5:  # degrees and counts stay right, the blocks cross
            (s1, t1), (s2, t2) = edges[a], edges[b]
            edges[a], edges[b] = (s1, t2), (s2, t1)
        elif what < 0.75:  # kinds trade places
            x, y = edges[a][0], edges[b][1]
            types[x], types[y] = types[y], types[x]
        elif what < 0.87:
            edges.append((edges[a][0], edges[b][1]))
        else:
            edges.pop(a)
    if rng.random() < 0.3:
        rng.shuffle(edges)
    return _schema(types, edges)


@pytest.fixture(scope="module")
def graphs() -> list[ProcessSchema]:
    rng = random.Random(20261230)
    return [_drawn(rng) for _ in range(1_200)]


def test_every_split_is_paired_as_defined(graphs: list[ProcessSchema]) -> None:
    paired = refused = 0
    for schema in graphs:
        blocks = _blocks(schema)
        for node in schema.nodes.values():
            if node.type not in SPLIT_TYPES:
                continue
            try:
                expected, _ = block_join(schema, node.id)
            except ValueError as exc:
                with pytest.raises(ValueError) as given:
                    blocks.closing_join(node.id)
                assert str(given.value) == str(exc)
                refused += 1
            else:
                assert blocks.closing_join(node.id) == expected
                paired += 1
    assert paired > 1_000 and refused > 300


def test_every_loop_is_paired_as_defined(graphs: list[ProcessSchema]) -> None:
    paired = refused = 0
    for schema in graphs:
        blocks = _blocks(schema)
        for node in schema.nodes.values():
            if node.type is not NodeType.LOOP_START:
                continue
            try:
                end, body = loop_block(schema, node.id)
            except ValueError as exc:
                with pytest.raises(ValueError) as given:
                    blocks.loop(node.id)
                assert str(given.value) == str(exc)
                refused += 1
            else:
                assert blocks.loop(node.id) == (end, len(body))
                paired += 1
    assert paired > 1_000 and refused > 100


def _loops(schema: ProcessSchema) -> dict[str, tuple[str, set[str]]]:
    found = {}
    for node in schema.nodes.values():
        if node.type is NodeType.LOOP_START:
            try:
                found[node.id] = loop_block(schema, node.id)
            except ValueError:
                continue
    return found


def test_what_a_round_is_sure_to_write_follows_the_ways_through_the_body(
    graphs: list[ProcessSchema],
) -> None:
    def by_definition(
        schema: ProcessSchema, start: str, writes: dict[str, set[str]]
    ) -> set[str]:
        end, body = loop_block(schema, start)
        block = body | {start, end}
        after: dict[str, set[str]] = {start: set()}
        for node in _topological_order(schema):
            if node not in block or node == start:
                continue
            ways = [after.get(e.source, set()) for e in schema.incoming(node) if e.source in block]
            if schema.nodes[node].type is NodeType.AND_JOIN:
                sure = set().union(*ways)
            else:
                sure = ways[0].intersection(*ways[1:]) if ways else set()
            if node == end:
                return sure
            after[node] = sure | writes.get(node, set())
        return set()

    rng = random.Random(7)
    answers = [0, 0]
    for schema in graphs:
        writes = {n: {rng.choice("xyz")} for n in schema.nodes if rng.random() < 0.5}
        loops = _loops(schema)
        asked = {start: rng.choice("xyz") for start in loops}
        expected = {s for s in loops if asked[s] in by_definition(schema, s, writes)}
        assert _blocks(schema).written_every_round(asked, writes) == expected
        answers[0] += len(loops) - len(expected)
        answers[1] += len(expected)
    assert min(answers) > 300


def test_the_longest_way_through_a_loop_is_added_up_from_its_start(
    graphs: list[ProcessSchema],
) -> None:
    def by_definition(schema: ProcessSchema, start: str, takes: dict[str, float]) -> float:
        end, body = loop_block(schema, start)
        block = body | {start, end}
        longest = {start: takes.get(start, 0.0)}
        for node in _topological_order(schema):
            if node in block and node != start:
                ways = [
                    longest.get(e.source, 0.0)
                    for e in schema.incoming(node)
                    if e.source in block
                ]
                longest[node] = max(ways, default=0.0) + takes.get(node, 0.0)
        return longest.get(end, 0.0)

    rng = random.Random(11)
    for schema in graphs:
        takes = {n: rng.choice([0.1, 0.7, 3.3]) for n in schema.nodes if rng.random() < 0.6}
        blocks = _blocks(schema)
        for start in _loops(schema):
            # Exactly equal: the deadline check compares and shows the number.
            assert blocks.longest_through(start, takes) == by_definition(schema, start, takes)


def test_loops_cross_the_blocks_they_share_only_one_gateway_with(
    graphs: list[ProcessSchema],
) -> None:
    crossed = 0
    for schema in graphs:
        loops: list[tuple[str, str, set[str]]] = []
        ends: set[str] = set()
        for start, (end, body) in _loops(schema).items():
            if end not in ends:  # K6 asks only with every node in one pair
                ends.add(end)
                loops.append((start, end, body))
        expected = []
        for start, end, body in loops:
            for node in schema.nodes.values():
                if node.type not in SPLIT_TYPES:
                    continue
                try:
                    join, branches = block_join(schema, node.id)
                except ValueError:
                    continue
                if (node.id in body) != (join in body) or any(
                    (start in branch) != (end in branch) for branch in branches
                ):
                    expected.append((start, node.id, join))
        assert list(_blocks(schema).crossings([(s, e) for s, e, _ in loops])) == expected
        crossed += len(expected)
    assert crossed > 50


def test_two_nodes_are_parallel_on_different_branches_of_an_and_split(
    graphs: list[ProcessSchema],
) -> None:
    def branches(schema: ProcessSchema, split: str) -> list[set[str]]:
        successors, found = control_successors(schema), []
        for first in successors[split]:
            members: set[str] = set()
            waiting = [(first, 0)]
            while waiting:
                node, depth = waiting.pop()
                kind = schema.nodes[node].type
                if node in members or (kind in JOIN_TYPES and depth == 0):
                    continue
                members.add(node)
                depth += (kind in SPLIT_TYPES) - (kind in JOIN_TYPES)
                waiting += [(target, depth) for target in successors[node]]
            found.append(members)
        return found

    parallel = 0
    for schema in graphs[:400]:
        blocks = _blocks(schema, with_pairs=True)
        numbered = []
        for node in schema.nodes.values():
            if node.type is NodeType.AND_SPLIT:
                branch_of: dict[str, int] = {}
                for number, members in enumerate(branches(schema, node.id)):
                    for member in members:
                        branch_of.setdefault(member, number)
                numbered.append(branch_of)
        for a in schema.nodes:
            for b in schema.nodes:
                expected = any(a in of and b in of and of[a] != of[b] for of in numbered)
                assert blocks.in_parallel_branches(a, b) == expected
                parallel += expected
    assert parallel > 300


# --- a fixed selection through the whole validation --------------------------

_CROSSED: Edges = [
    ("s", "g"), ("g", "h"), ("g", "a"), ("h", "b"), ("h", "c"),
    ("a", "i"), ("b", "i"), ("i", "j"), ("c", "j"), ("j", "e"),
]  # fmt: skip


def _codes(kinds: str, edges: Edges) -> list[tuple[str | None, str | None]]:
    short = {
        "s": "START", "e": "END", "A": "AND_SPLIT", "a": "AND_JOIN",
        "X": "XOR_SPLIT", "x": "XOR_JOIN", "L": "LOOP_START", "l": "LOOP_END",
        ".": "ACTIVITY",
    }  # fmt: skip
    types = dict(item.split("=") for item in kinds.split())
    findings = validate(_schema({n: short[k] for n, k in types.items()}, edges))
    return [(f.code, f.node_id) for f in findings if f.rule in ("K1", "K2", "K6")]


@pytest.mark.parametrize(
    ("kinds", "edges", "expected"),
    [
        pytest.param(
            "s=s g=A h=A a=. b=. c=. i=a j=a e=e",
            _CROSSED,
            [("K1.unpaired", "g"), ("K1.unpaired", "h")],
            id="crossed-blocks",
        ),
        pytest.param(
            "s=s g=A h=A a=. b=. c=. i=a e=e",
            [*_CROSSED[:7], ("c", "i"), ("i", "e")],
            [("K1.unbalanced", None)],
            id="wrong-count",
        ),
        pytest.param(
            "s=s g=A a=. b=. j=x h=X c=. d=. i=a e=e",
            [("s", "g"), ("g", "a"), ("g", "b"), ("a", "j"), ("b", "j"), ("j", "h"),
             ("h", "c"), ("h", "d"), ("c", "i"), ("d", "i"), ("i", "e")],
            [("K1.wrong-join", "g"), ("K1.wrong-join", "h")],
            id="wrong-kind",
        ),
        pytest.param(
            "s=s l=L g=A a=. r=l b=. j=a e=e",
            [("s", "l"), ("l", "g"), ("g", "a"), ("a", "r"), ("r", "j"), ("g", "b"),
             ("b", "j"), ("j", "e")],
            [("K6.no-decision", "r")],
            id="loop-over-a-branch",
        ),
        pytest.param(
            "s=s a=. e=e c=. d=.",
            [("s", "a"), ("a", "e"), ("c", "d"), ("d", "c")],
            [],
            id="circle-without-a-loop",
        ),
        pytest.param(
            "s=s j=a g=A a=. b=. e=e",
            [("s", "j"), ("j", "g"), ("g", "a"), ("g", "b"), ("a", "j"), ("b", "e")],
            [("K1.unpaired", "g")],
            id="circle-through-gateways",
        ),
        pytest.param(
            "s=s a=. e=e",
            [("s", "a"), ("a", "e"), ("a", "gone")],
            [("K1.dangling-edge", "a")],
            id="edge-into-nowhere",
        ),
    ],
)  # fmt: skip
def test_findings_on_the_structure(
    kinds: str, edges: Edges, expected: list[tuple[str | None, str | None]]
) -> None:
    assert _codes(kinds, edges) == expected
