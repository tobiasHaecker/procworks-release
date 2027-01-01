# SPDX-License-Identifier: BUSL-1.1
"""The blocks of one control-flow graph, worked out once per validation.

What a block *is* stands in :func:`procworks.model.block_join` (which join
closes a split, what lies on its branches) and
:func:`procworks.model.loop_block` (the same for a loop). Each of them answers
for one block by walking it, and a block inside another is walked again for
every block around it. The validator asks for all blocks of a model, so it
asks here instead: the same answers -- the same join, the same body, the same
error -- for every graph, whatever its shape.

Two ways lead to an answer:

* **A nested graph** is read once from START to END (:meth:`_read_nested`).
  The reading succeeds only when every split is closed by one join that all
  its branches and nobody else reach, and every node lies on the way. Then
  the walk from any split can only end at that join: whatever lies between
  the two is entered through the split alone, so the walk passes each inner
  block as a whole and meets no other join at depth 0. The effort grows with
  the graph, not with the depth of the nesting.
* **Any other graph** -- a draft a file describes, a model damaged outside
  the application -- is walked block by block, step for step as in the two
  functions of the model (:meth:`_walk_branch`, :meth:`_walk_loop`). What the
  walks find there depends on the order in which they go, and so do the
  findings; nothing is concluded from the shape.

The guard tests compare both with the definition in the model.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from itertools import compress

from procworks.model import (
    JOIN_TYPES,
    SPLIT_TYPES,
    EdgeType,
    NodeType,
    ProcessSchema,
)

#: How passing a node changes the depth of a walk along a branch, and of one
#: through a loop. Nodes of the other kind are plain steps for each of them.
_BRANCH_DEPTH = dict.fromkeys(SPLIT_TYPES, 1) | dict.fromkeys(JOIN_TYPES, -1)
_LOOP_DEPTH = {NodeType.LOOP_START: 1, NodeType.LOOP_END: -1}

#: In the reading of a nested graph: the end of one branch of a split.
_BRANCH_END = -1


class ControlBlocks:
    """Answers about the splits, loops and parallel branches of one graph.

    Nodes are numbers inside: their place in the topological order, nodes on
    a cycle behind all others. A set of nodes is a ``bytearray`` with a 1 per
    member, so listing it (``compress``) yields topological order.
    """

    def __init__(
        self,
        schema: ProcessSchema,
        order: Sequence[str],
        compared: Collection[tuple[str, str]] = (),
    ) -> None:
        """Index the graph and read it, if it is nested.

        :param schema: the schema to answer for. A snapshot is taken: later
            changes of the schema are not seen. Edges to or from an unknown
            node are left out, as the walks of the model do.
        :param order: the nodes in topological order; nodes on a cycle or
            behind one are missing.
        :param compared: the pairs of nodes :meth:`in_parallel_branches` will
            be asked about (the ends of each sync edge).
        """

        known = [node_id for node_id in order if node_id in schema.nodes]
        sorted_nodes = set(known)
        self._ordered = len(known)
        self._ids = known + [n for n in schema.nodes if n not in sorted_nodes]
        self._number = {node_id: i for i, node_id in enumerate(self._ids)}
        self._types = [schema.nodes[node_id].type for node_id in self._ids]
        self._branch_depth = [_BRANCH_DEPTH.get(kind, 0) for kind in self._types]
        self._loop_depth = [_LOOP_DEPTH.get(kind, 0) for kind in self._types]
        count = len(self._ids)
        self._next: list[list[int]] = [[] for _ in range(count)]
        self._previous: list[list[int]] = [[] for _ in range(count)]
        for edge in schema.edges:
            if edge.type is not EdgeType.CONTROL:
                continue
            source, target = self._number.get(edge.source), self._number.get(edge.target)
            if source is not None and target is not None:
                self._next[source].append(target)
                self._previous[target].append(source)
        self._splits = [n.id for n in schema.nodes.values() if n.type in SPLIT_TYPES]
        self._pairs = [
            (self._number[a], self._number[b])
            for a, b in dict.fromkeys(compared)
            if a in self._number and b in self._number
        ]
        self._compared = {node for pair in self._pairs for node in pair}

        #: The nodes in the order of the reading, :data:`_BRANCH_END` between.
        self._reading: list[int] = []
        #: Split -> the join that closes it (nested graph only).
        self._join: dict[int, int] = {}
        #: LOOP_START -> LOOP_END (only when all loops are nested, too).
        self._loop_end: dict[int, int] = {}
        #: The compared pairs on different branches of some AND split.
        self._parallel: set[tuple[int, int]] | None = None
        self._loops_nested = False
        self._nested = self._read_nested()
        if not self._nested:
            self._reading, self._join, self._loop_end = [], {}, {}
            self._parallel, self._loops_nested = None, False
        self._place = {n: i for i, n in enumerate(self._reading) if n != _BRANCH_END}
        #: LOOP_START -> LOOP_END and body, as far as walked.
        self._walked: dict[int, tuple[int, bytearray]] = {}
        #: The successors with plain steps left out, built when first needed.
        self._short: list[list[int]] | None = None

    # --- reading a nested graph -------------------------------------------

    def _read_nested(self) -> bool:
        """Read the graph as blocks inside each other; ``False`` if it is not.

        Goes along the first branch of every split and turns back at the join
        for the next one, so the nodes of a branch -- and of a loop body --
        stand next to each other in :attr:`_reading`. Loops are matched like
        brackets within one branch; a bracket left over leaves the splits
        read, only :attr:`_loops_nested` is then ``False``.

        Every node is met at most once: its edges in and out have the numbers
        its kind requires, and a join is passed only after as many arrivals as
        it has edges in. The reading therefore ends on every graph.
        """

        types, following, preceding = self._types, self._next, self._previous
        starts = [i for i, kind in enumerate(types) if kind is NodeType.START]
        if len(starts) != 1 or preceding[starts[0]]:
            return False
        node = starts[0]
        reading = self._reading
        # Per compared node: the AND splits above it and the branches of them
        # it lies on, each as a set of bits.
        lies: dict[int, tuple[int, int]] = {}
        loops_nested = True
        opened: list[int] = []  # loops begun on the current branch
        above = branches = 0  # AND splits above / branches of them, as bits
        next_bit = 0
        # Per open split: itself, its join once met, arrivals there, and what
        # holds again behind it (opened, above, branches).
        splits: list[tuple[int, list[int], list[int], int, int]] = []
        while True:
            kind = types[node]
            targets = following[node]
            reading.append(node)
            if node in self._compared:
                lies[node] = (above, branches)
            if len(preceding[node]) != 1 and node != starts[0]:
                return False
            if kind is NodeType.END:
                if splits or targets:
                    return False
                loops_nested = loops_nested and not opened
                break
            if kind in SPLIT_TYPES:
                if len(targets) < 2:
                    return False
                splits.append((node, [], opened, above, branches))
                opened = []
                if self._compared and kind is NodeType.AND_SPLIT:
                    above |= 1 << next_bit
                    branches |= 1 << next_bit
                    next_bit += len(targets)
            else:
                if len(targets) != 1:
                    return False
                if kind is NodeType.LOOP_START:
                    opened.append(node)
                elif kind is NodeType.LOOP_END:
                    if opened:
                        self._loop_end[opened.pop()] = node
                    else:
                        loops_nested = False
            node = targets[0]
            while types[node] in JOIN_TYPES:
                if not splits:
                    return False
                split, arrived, opened_before, above_before, branches_before = splits[-1]
                if arrived and arrived[0] != node:
                    return False
                loops_nested = loops_nested and not opened
                arrived.append(node)
                reading.append(_BRANCH_END)
                siblings = following[split]
                if len(arrived) < len(siblings):
                    opened = []
                    if above != above_before:
                        # The bit of the next branch follows that of this one.
                        own = branches ^ branches_before
                        branches = branches_before | own << 1
                    node = siblings[len(arrived)]
                    continue
                if len(preceding[node]) != len(arrived) or len(following[node]) != 1:
                    return False
                splits.pop()
                self._join[split] = node
                opened, above, branches = opened_before, above_before, branches_before
                reading.append(node)
                if node in self._compared:
                    lies[node] = (above, branches)
                node = following[node][0]
        if len(reading) - reading.count(_BRANCH_END) != len(types):
            return False
        self._loops_nested = loops_nested
        # Every AND split above both nodes of a pair contributes one branch to
        # each. Fewer branches in common than splits: different branches.
        self._parallel = {
            (a, b)
            for a, b in self._pairs
            if (lies[a][0] & lies[b][0]).bit_count() != (lies[a][1] & lies[b][1]).bit_count()
        }
        return True

    # --- walking any graph -------------------------------------------------

    def _walk_branch(
        self, first: int, successors: list[list[int]]
    ) -> tuple[set[int], bytearray]:
        """One branch of a split: the joins that close it, and its nodes.

        Step for step ``procworks.model._walk_block_branch``: the last of
        several successors first, a join at depth 0 is recorded even when the
        walk has passed it before.

        :param first: the target of the split's edge.
        :param successors: :attr:`_next`, or :meth:`_shortened` when only the
            joins matter.
        """

        change = self._branch_depth
        members = bytearray(len(change))
        closing: set[int] = set()
        waiting: list[tuple[int, int]] = [(first, 0)]
        while waiting:
            node, depth = waiting.pop()
            while True:
                if depth == 0 and change[node] < 0:
                    closing.add(node)
                    break
                if members[node]:
                    break
                members[node] = 1
                depth += change[node]
                targets = successors[node]
                if not targets:
                    break
                if len(targets) > 1:
                    waiting.extend([(target, depth) for target in targets[:-1]])
                node = targets[-1]
        return closing, members

    def _shortened(self) -> list[list[int]]:
        """:attr:`_next` with every edge led past plain steps.

        A step with one edge in and one out that is neither split nor join
        neither closes a branch nor changes the depth, and it is met only
        right after the node before it. A walk that asks for the closing
        joins alone may leave it out.
        """

        if self._short is None:
            plain = [
                change == 0 and len(self._next[i]) == len(self._previous[i]) == 1
                for i, change in enumerate(self._branch_depth)
            ]
            self._short = [[] for _ in self._types]
            for node, targets in enumerate(self._next):
                if plain[node]:
                    continue  # never the origin of a shortened edge
                for target in targets:
                    # Ends: a circle of plain steps has no edge into it.
                    while plain[target]:
                        target = self._next[target][0]
                    self._short[node].append(target)
        return self._short

    def _walk_loop(self, start: int) -> tuple[int, bytearray]:
        """LOOP_END and body of the loop beginning at ``start``.

        Step for step :func:`procworks.model.loop_block`: a node passed
        before is not looked at again, the last LOOP_END met at depth 0 wins.

        :raises ValueError: when the walk meets no LOOP_END at depth 0.
        """

        if start in self._walked:
            return self._walked[start]
        change, following = self._loop_depth, self._next
        body = bytearray(len(change))
        end = -1
        waiting = [(target, 0) for target in following[start]]
        while waiting:
            node, depth = waiting.pop()
            while not body[node]:
                if depth == 0 and change[node] < 0:
                    end = node
                    break
                body[node] = 1
                depth += change[node]
                targets = following[node]
                if not targets:
                    break
                if len(targets) > 1:
                    waiting.extend([(target, depth) for target in targets[:-1]])
                node = targets[-1]
        if end < 0:
            raise ValueError(f"loop start '{self._ids[start]}' has no matching LOOP_END")
        self._walked[start] = end, body
        return end, body

    # --- splits and joins --------------------------------------------------

    def closing_join(self, split_id: str) -> str:
        """The join :func:`procworks.model.block_join` pairs with a split.

        :param split_id: a node of the graph.
        :raises ValueError: when the branches do not agree on exactly one
            join, with the wording of ``block_join``.
        """

        split = self._number[split_id]
        if self._nested:
            return self._ids[self._join[split]]
        # The first step of a branch may be a plain one; the edge past it
        # leads to the same node the walk would reach next.
        agreed: set[int] = set()
        for first in self._shortened()[split]:
            closing, _ = self._walk_branch(first, self._shortened())
            if len(closing) != 1:
                found = sorted(self._ids[join] for join in closing)
                raise ValueError(
                    f"branch of split '{split_id}' does not close on exactly one join "
                    f"(found {found or 'none'})"
                )
            agreed |= closing
        if len(agreed) != 1:
            raise ValueError(
                f"branches of split '{split_id}' close on different joins "
                f"({sorted(self._ids[join] for join in agreed)}) -- the block is not "
                "properly nested"
            )
        return self._ids[agreed.pop()]

    def in_parallel_branches(self, a: str, b: str) -> bool:
        """Whether some AND split holds the two nodes on different branches.

        A node that several branches of a broken block reach counts for the
        first of them.

        :param a: with ``b`` one of the ``compared`` pairs.
        """

        if self._parallel is None:
            self._parallel = self._walk_parallel()
        return (self._number[a], self._number[b]) in self._parallel

    def _walk_parallel(self) -> set[tuple[int, int]]:
        """:attr:`_parallel` for a graph that is not nested."""

        found: set[tuple[int, int]] = set()
        open_pairs = self._pairs
        for split, kind in enumerate(self._types):
            if kind is not NodeType.AND_SPLIT or not open_pairs:
                continue
            branch = [0] * len(self._types)  # 0: on none
            for number, first in enumerate(self._next[split], start=1):
                _, members = self._walk_branch(first, self._next)
                for node in compress(range(len(members)), members):
                    branch[node] = branch[node] or number
            parallel = {
                (a, b) for a, b in open_pairs if branch[a] and branch[b] and branch[a] != branch[b]
            }
            if parallel:
                found |= parallel
                open_pairs = [pair for pair in open_pairs if pair not in parallel]
        return found

    # --- loops -------------------------------------------------------------

    def loop(self, start_id: str) -> tuple[str, int]:
        """The LOOP_END paired with a LOOP_START, and the size of the body.

        As :func:`procworks.model.loop_block`, with the number of nodes in
        place of the nodes.

        :raises ValueError: when no LOOP_END closes the loop.
        """

        start = self._number[start_id]
        if self._loops_nested:
            end = self._loop_end[start]
            body = self._reading[self._place[start] + 1 : self._place[end]]
            return self._ids[end], len(body) - body.count(_BRANCH_END)
        end, members = self._walk_loop(start)
        return self._ids[end], members.count(1)

    def written_every_round(
        self, loops: Mapping[str, str], writes: Mapping[str, set[str]]
    ) -> set[str]:
        """The loops whose element is written on every way through the body.

        A must-analysis per loop that begins empty at its LOOP_START: an AND
        join passes on what any branch wrote, every other node only what all
        ways to it wrote.

        :param loops: LOOP_START id -> the element asked about.
        :param writes: node id -> the elements the node is sure to write.
        :returns: the ids of ``loops`` for which it holds.
        """

        if self._loops_nested:
            return self._read_rounds(loops, writes)
        by_element: dict[str, bytearray] = {}
        for element in set(loops.values()):
            by_element[element] = bytearray(len(self._types))
        for node_id, elements in writes.items():
            node = self._number.get(node_id)
            if node is not None:
                for element in elements & by_element.keys():
                    by_element[element][node] = 1
        return {
            start_id
            for start_id, element in loops.items()
            if self._walk_round(self._number[start_id], by_element[element])
        }

    def _read_rounds(
        self, loops: Mapping[str, str], writes: Mapping[str, set[str]]
    ) -> set[str]:
        """:meth:`written_every_round` in one pass over the nested graph.

        Collects per branch what is sure to be written on it. A loop asks its
        own body, before that joins what the branch around it has. Sets are
        merged into the larger one, so an element is moved rarely.
        """

        found: set[str] = set()
        here: set[str] = set()
        around: list[set[str]] = []
        finished: list[list[set[str]]] = []
        starts = {end: start for start, end in self._loop_end.items()}
        for node in self._reading:
            if node == _BRANCH_END:
                finished[-1].append(here)
                here = set()
                continue
            kind = self._types[node]
            if kind is NodeType.LOOP_END:
                body, here = here, around.pop()
                start_id = self._ids[starts[node]]
                if loops.get(start_id) in body:
                    found.add(start_id)
                here = _united(here, body)
            elif kind in JOIN_TYPES:
                ways = finished.pop()
                here = around.pop()
                if kind is NodeType.AND_JOIN:
                    for way in ways:
                        here = _united(here, way)
                else:
                    ways.sort(key=len)
                    here = _united(here, ways[0].intersection(*ways[1:]))
            here |= writes.get(self._ids[node], set())
            if kind is NodeType.LOOP_START or kind in SPLIT_TYPES:
                around.append(here)
                here = set()
                if kind in SPLIT_TYPES:
                    finished.append([])
        return found

    def _walk_round(self, start: int, written: bytearray) -> bool:
        """Whether one element is written on every way through one loop.

        :param written: the nodes that write the element.
        """

        end, body = self._walk_loop(start)
        block = bytearray(body)
        block[start], block[end] = 0, 1
        # What lies outside the loop never holds and is asked for separately
        # only where it would count: at a node several ways lead to.
        holds = bytearray(len(self._types))
        previous = self._previous
        for node in compress(range(self._ordered), block):
            before = previous[node]
            if len(before) == 1:
                sure = holds[before[0]]
            else:
                ways = [holds[p] for p in before if block[p] or p == start]
                if self._types[node] is NodeType.AND_JOIN:
                    sure = any(ways)
                else:
                    sure = bool(ways) and all(ways)
            if node == end:
                return bool(sure)
            if sure or written[node]:
                holds[node] = 1
        return False

    def longest_through(self, start_id: str, durations: Mapping[str, float]) -> float:
        """The longest way from LOOP_START to its LOOP_END, both included.

        :param durations: node id -> seconds, none below 0; a missing node
            takes none.
        :returns: the sum along the way, added up from the start.
        :raises ValueError: when no LOOP_END closes the loop.
        """

        start = self._number[start_id]
        nodes: Iterable[int]
        if self._loops_nested:
            end = self._loop_end[start]
            nodes = self._reading[self._place[start] + 1 : self._place[end] + 1]
        else:
            end, body = self._walk_loop(start)
            block = bytearray(body)
            block[start], block[end] = 0, 1
            nodes = compress(range(self._ordered), block)
        taken = {self._number[n]: t for n, t in durations.items() if n in self._number}
        longest = [0.0] * len(self._ids)
        longest[start] = taken.get(start, 0.0)
        previous = self._previous
        for node in nodes:
            if node == _BRANCH_END:
                continue
            before = previous[node]
            # What lies outside the loop counts as 0, like no way at all.
            way = longest[before[0]] if len(before) == 1 else (
                max([longest[p] for p in before], default=0.0)
            )
            longest[node] = way + taken[node] if node in taken else way
        return longest[end]

    def crossings(self, loops: Sequence[tuple[str, str]]) -> Iterator[tuple[str, str, str]]:
        """Every loop that crosses the block of a split.

        A loop and a block cross when the body holds only one gateway of the
        block, or a branch only one end of the loop.

        :param loops: the paired loops (LOOP_START, LOOP_END), every node in
            one pair only.
        :returns: ``(loop start, split, join)`` by loop in the given order,
            within a loop by split in the order of the nodes; empty for a
            nested graph. A split that no single join closes is left out. They
            come one by one: every loop may cross every block.
        """

        if self._loops_nested or not loops:
            return
        ends: dict[int, int] = {}  # each end of a loop -> the loop as a bit
        around = [0] * len(self._types)  # node -> the loops around it, as bits
        gateways = SPLIT_TYPES | JOIN_TYPES
        for place, (start_id, _) in enumerate(loops):
            end, body = self._walk_loop(self._number[start_id])
            ends[self._number[start_id]] = ends[end] = 1 << place
            for node in compress(range(len(body)), body):
                if self._types[node] in gateways:
                    around[node] |= 1 << place
        crossed: list[tuple[str, str, int]] = []  # split, join, the loops as bits
        for split_id in self._splits:
            try:
                join_id = self.closing_join(split_id)
            except ValueError:
                continue
            crossing = around[self._number[split_id]] ^ around[self._number[join_id]]
            for first in self._next[self._number[split_id]]:
                _, members = self._walk_branch(first, self._next)
                halves = 0  # a loop with both ends on the branch cancels out
                for node, loop_bit in ends.items():
                    if members[node]:
                        halves ^= loop_bit
                crossing |= halves
            if crossing:
                crossed.append((split_id, join_id, crossing))
        for place, (start_id, _) in enumerate(loops):
            for split_id, join_id, crossing in crossed:
                if crossing >> place & 1:
                    yield start_id, split_id, join_id


def _united(a: set[str], b: set[str]) -> set[str]:
    """The union of two sets, in the larger one; both are used up."""

    if len(a) < len(b):
        a, b = b, a
    a |= b
    return a
