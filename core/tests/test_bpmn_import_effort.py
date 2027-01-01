# SPDX-License-Identifier: BUSL-1.1
"""The BPMN import does a bounded amount of work, whatever a document contains.

Three assurances:

* a condition is read in time proportional to its length, and reads exactly
  as before;
* mapping and validating a large process stays quick for every shape of
  process -- long, wide, nested, with many sync edges or many writers;
* a process beyond the size the import maps, or an extension it cannot
  represent, is refused by name.

The time limits are generous (many times what the import needs), so a slow
machine passes; only work that grows out of proportion exceeds them.
"""

from __future__ import annotations

import json
import random
import time
from collections.abc import Callable
from itertools import combinations
from pathlib import Path

import pytest
from web_vm import needs_node, run_app_js

from procworks import ProcessSchema, validate
from procworks.bpmn import (
    MAX_IMPORT_FLOWS,
    MAX_IMPORT_NODES,
    BpmnError,
    _parse_condition,
    import_bpmn,
)
from procworks.model import AccessMode, EdgeType, NodeType
from procworks.validator import (
    MAX_PARALLEL_WRITE_FINDINGS,
    CorrectnessError,
    ValidationFinding,
)

#: CPU seconds one import in this file may take at most.
_LIMIT = 4.0


def _tag(tag: str, node_id: str) -> str:
    return f"<{tag} id='{node_id}'/>"


def _flow(source: str, target: str, condition: str | None = None) -> str:
    inner = f"<conditionExpression>{condition}</conditionExpression>" if condition else ""
    return f"<sequenceFlow sourceRef='{source}' targetRef='{target}'>{inner}</sequenceFlow>"


def _doc(body: str, extension: object = None, raw: str | None = None) -> str:
    """A document with ``body``; ``extension`` (or ``raw`` JSON) as ProcWorks extension."""

    payload = raw if raw is not None else json.dumps(extension) if extension else None
    model = f"<extensionElements><model>{payload}</model></extensionElements>" if payload else ""
    return (
        "<definitions xmlns='http://www.omg.org/spec/BPMN/20100524/MODEL'>"
        f"<process id='p'>{model}{body}</process></definitions>"
    )


def _chain(steps: int, extension: object = None, raw: str | None = None) -> str:
    """Start, ``steps`` tasks ``t0`` ..., end."""

    ids = ["s", *(f"t{i}" for i in range(steps)), "e"]
    return _doc(
        "<startEvent id='s'/><endEvent id='e'/>"
        + "".join(_tag("task", nid) for nid in ids[1:-1])
        + "".join(_flow(a, b) for a, b in zip(ids, ids[1:], strict=False)),
        extension,
        raw,
    )


def _parallel(steps: int, extension: object = None) -> str:
    """One AND block with ``steps`` branches of one task each."""

    return _doc(
        "<startEvent id='s'/><endEvent id='e'/>"
        + _tag("parallelGateway", "a")
        + _tag("parallelGateway", "j")
        + _flow("s", "a")
        + _flow("j", "e")
        + "".join(
            _tag("task", f"t{i}") + _flow("a", f"t{i}") + _flow(f"t{i}", "j")
            for i in range(steps)
        ),
        extension,
    )


def _nested(depth: int, extension: object = None) -> str:
    """``depth`` AND blocks, each inside a branch of the one before."""

    body = "<startEvent id='s'/><endEvent id='e'/>" + _tag("task", "m")
    inner = ["s", *(f"g{i}" for i in range(depth)), "m"]
    outer = ["m", *(f"j{i}" for i in reversed(range(depth))), "e"]
    for path in (inner, outer):
        body += "".join(_flow(a, b) for a, b in zip(path, path[1:], strict=False))
    for i in range(depth):
        body += _tag("parallelGateway", f"g{i}") + _tag("parallelGateway", f"j{i}")
        body += _tag("task", f"x{i}") + _flow(f"g{i}", f"x{i}") + _flow(f"x{i}", f"j{i}")
    return _doc(body, extension)


def _nested_loops(depth: int) -> str:
    """``depth`` loops, each the whole body of the one before."""

    body = "<startEvent id='s'/><endEvent id='e'/>" + _tag("task", "w") + _tag("task", "m")
    path = ["s", "w", *(f"g{i}" for i in range(depth)), "m"]
    path += [*(f"h{i}" for i in reversed(range(depth))), "e"]
    body += "".join(_flow(a, b) for a, b in zip(path, path[1:], strict=False))
    for i in range(depth):
        body += _tag("exclusiveGateway", f"g{i}") + _tag("exclusiveGateway", f"h{i}")
        body += _flow(f"h{i}", f"g{i}")
    return _doc(
        body,
        {
            "data_elements": [{"id": "again", "name": "again", "data_type": "BOOLEAN"}],
            "data_accesses": [{"node_id": "m", "element_id": "again", "mode": "WRITE"}],
            "loop_decisions": {f"h{i}": {"discriminator": "again"} for i in range(depth)},
        },
    )


def _writers(steps: int) -> dict[str, object]:
    """Extension: the tasks ``t0`` ... all write one element."""

    return {
        "data_elements": [{"id": "d", "name": "Betrag", "data_type": "STRING"}],
        "data_accesses": [
            {"node_id": f"t{i}", "element_id": "d", "mode": "WRITE"} for i in range(steps)
        ],
    }


def _syncs(prefix: str, steps: int, count: int) -> dict[str, object]:
    pairs = list(combinations(range(steps), 2))[:count]
    return {
        "sync_edges": [{"source": f"{prefix}{a}", "target": f"{prefix}{b}"} for a, b in pairs]
    }


def _timed(xml: str) -> ProcessSchema:
    """Import ``xml`` and hold the import to the time limit."""

    started = time.process_time()
    schema = import_bpmn(xml)
    assert time.process_time() - started < _LIMIT
    return schema


# --- conditions --------------------------------------------------------------


@pytest.mark.parametrize(
    ("caption", "expected"),
    [
        ("Betrag < 10", ("Betrag", {"lower": None, "upper": 10.0})),
        ("Betrag   \t <10", ("Betrag", {"lower": None, "upper": 10.0})),
        ("a < b < 5", ("a < b", {"lower": None, "upper": 5.0})),
        ("5 <= Betrag der Rechnung < 10.5", ("Betrag der Rechnung", {"lower": 5.0, "upper": 10.5})),
        ("-5<=x<10", ("x", {"lower": -5.0, "upper": 10.0})),
        ("${ Betrag >= 10 }", ("Betrag", {"lower": 10.0, "upper": None})),
        ("Freigabe == true", ("Freigabe", {"bool_value": True})),
        ("Freigabe==false", ("Freigabe", {"bool_value": False})),
        ("Art : otherwise", ("Art", {"is_else": True})),
        ("Art: x: otherwise", ("Art: x", {"is_else": True})),
        ("Art in [a, 'b c', ]", ("Art", {"values": ["a", "b c"]})),
        ("Art in []", ("Art", {"values": []})),
        ("Ort in Bonn in [a]", ("Ort in Bonn", {"values": ["a"]})),
        ("Art in [x in [y]", ("Art", {"values": ["x in [y"]})),
        ("Art\n in \n [a, b]", ("Art", {"values": ["a", "b"]})),
        ("Art in [a,\n b]", None),
        ("zwei\nZeilen in [a]", None),
        ("zwei\nZeilen < 5", None),
        ("Betrag > 10", None),
        ("< 10", None),
        ("in [a]", None),
        ("Artin [a]", None),
        ("Betrag", None),
    ],
)
def test_a_caption_reads_as_before(
    caption: str, expected: tuple[str, dict[str, object]] | None
) -> None:
    parsed = _parse_condition(caption)
    assert (None if parsed is None else (parsed[0], parsed[2])) == expected


@pytest.mark.parametrize(
    "condition",
    [
        "a" + " " * 40_000 + "!",
        "1 &lt;=" + " " * 40_000 + "!",
        "1 &lt;" + " " * 20_000 + "x" * 20_000 + "\nx",
        "a in [" + " in [" * 40_000 + "\n]",
        "a" + " &lt;" * 40_000 + " !",
        "a &lt; " + "1" * 40_000 + "x",
    ],
    ids=["blanks", "middle-cell", "two-lines", "lists", "operators", "digits"],
)
def test_a_long_condition_is_read_in_proportional_time(condition: str) -> None:
    body = "".join(
        [_tag("startEvent", "s"), _tag("endEvent", "e"), _tag("task", "w")]
        + [_tag("exclusiveGateway", "g"), _tag("exclusiveGateway", "j")]
        + [_tag("task", "x"), _tag("task", "y"), _flow("s", "w"), _flow("w", "g")]
        + [_flow("g", "x", condition), _flow("g", "y", "b &lt; 1")]
        + [_flow("x", "j"), _flow("y", "j"), _flow("j", "e")]
    )
    started = time.process_time()
    with pytest.raises((BpmnError, CorrectnessError)) as refused:
        import_bpmn(_doc(body))
    assert time.process_time() - started < _LIMIT
    code = getattr(refused.value, "code", None) or refused.value.findings[0].code  # type: ignore[union-attr]
    assert code in {"K7.no-decision", "BPMN.condition-operator"}


@pytest.mark.parametrize("condition", ["1 &lt;= &lt; 7", "1 &lt; &lt; 7", "1 &lt;=\n&lt;\n7"])
def test_a_chain_without_a_name_is_refused_as_a_bound(condition: str) -> None:
    body = "".join(
        [_tag("startEvent", "s"), _tag("endEvent", "e"), _tag("task", "w")]
        + [_tag("exclusiveGateway", "g"), _tag("exclusiveGateway", "j")]
        + [_tag("task", "x"), _tag("task", "y"), _flow("s", "w"), _flow("w", "g")]
        + [_flow("g", "x", condition), _flow("g", "y", "b &gt;= 7")]
        + [_flow("x", "j"), _flow("y", "j"), _flow("j", "e")]
    )
    with pytest.raises(BpmnError) as refused:
        import_bpmn(_doc(body))
    assert refused.value.code == "BPMN.condition-operator"


# --- large processes ---------------------------------------------------------


@pytest.mark.parametrize(
    ("build", "nodes"),
    [
        (lambda: _chain(4_500), 4_502),
        (lambda: _parallel(2_000), 2_004),
        (lambda: _chain(2_000, _writers(2_000)), 2_002),
        (lambda: _nested(300), 903),
        (lambda: _nested_loops(400), 804),
        (lambda: _parallel(150, _syncs("t", 150, 3_000)), 154),
        (lambda: _nested(100, _syncs("x", 100, 1_000)), 303),
    ],
    ids=["long", "wide", "writers", "nested", "loops", "syncs", "nested-syncs"],
)
def test_a_large_process_imports_quickly(build: Callable[[], str], nodes: int) -> None:
    assert len(_timed(build()).nodes) == nodes


def test_many_parallel_writers_are_refused_quickly_with_a_bounded_list() -> None:
    started = time.process_time()
    with pytest.raises(CorrectnessError) as refused:
        import_bpmn(_parallel(1_000, _writers(1_000)))
    assert time.process_time() - started < _LIMIT
    findings = refused.value.findings
    assert {f.code for f in findings} == {"D2.parallel-writes"}
    assert len(findings) == MAX_PARALLEL_WRITE_FINDINGS


def test_an_ordinary_number_of_parallel_writers_is_reported_in_full() -> None:
    with pytest.raises(CorrectnessError) as refused:
        import_bpmn(_parallel(20, _writers(20)))
    pairs = [(f.params["a"], f.params["b"]) for f in refused.value.findings]
    ids = sorted(f"t{i}" for i in range(20))
    assert [(f.node_id, f.code) for f in refused.value.findings] == [
        (a, "D2.parallel-writes") for a, _ in combinations(ids, 2)
    ]
    assert len(pairs) == 190


# --- the same verdicts as the definition -------------------------------------


def _random_blocks(rng: random.Random) -> ProcessSchema:
    """A random block-structured model whose steps write one of two elements."""

    nodes: dict[str, dict[str, str]] = {}
    edges: list[dict[str, str]] = []

    def node(kind: str) -> str:
        node_id = f"n{rng.randrange(1000)}_{len(nodes)}"
        nodes[node_id] = {"id": node_id, "type": kind}
        return node_id

    def link(source: str, target: str) -> None:
        edges.append({"source": source, "target": target, "type": "CONTROL"})

    def block(depth: int) -> tuple[str, str]:
        pick = rng.random()
        if depth == 0 or pick < 0.3:
            step = node("ACTIVITY")
            return step, step
        if pick < 0.55:
            first, second = block(depth - 1), block(depth - 1)
            link(first[1], second[0])
            return first[0], second[1]
        kind = "AND" if pick < 0.8 else "XOR"
        split, join = node(f"{kind}_SPLIT"), node(f"{kind}_JOIN")
        for _ in range(rng.randint(2, 3)):
            entry, leave = block(depth - 1)
            link(split, entry)
            link(leave, join)
        return split, join

    entry, leave = block(5)
    link(node("START"), entry)
    link(leave, node("END"))
    steps = [nid for nid, n in nodes.items() if n["type"] == "ACTIVITY"]
    ids = list(nodes)
    rng.shuffle(ids)
    return ProcessSchema.model_validate(
        {
            "id": "m",
            "name": "m",
            "nodes": {nid: nodes[nid] for nid in ids},
            "edges": edges,
            "data_elements": {
                e: {"id": e, "name": e, "data_type": "STRING"} for e in ("d1", "d2")
            },
            "data_accesses": [
                {"node_id": s, "element_id": rng.choice(["d1", "d2"]), "mode": "WRITE"}
                for s in steps
                if rng.random() < 0.6
            ],
        }
    )


def _parallel_writes_by_definition(schema: ProcessSchema) -> set[tuple[str, str, str]]:
    """D2 spelt out: element and pairs of writers, neither of which runs
    before the other, whose innermost common split is an AND split."""

    after: dict[str, set[str]] = {}

    def reach(node_id: str) -> set[str]:
        if node_id not in after:
            targets = [e.target for e in schema.outgoing(node_id)]
            after[node_id] = set(targets).union(*(reach(t) for t in targets))
        return after[node_id]

    splits = [
        n.id for n in schema.nodes.values() if n.type in (NodeType.AND_SPLIT, NodeType.XOR_SPLIT)
    ]
    found = set()
    for element in schema.data_elements:
        writers = {
            a.node_id
            for a in schema.data_accesses
            if a.element_id == element and a.mode is AccessMode.WRITE
        }
        for a, b in combinations(sorted(writers), 2):
            if b in reach(a) or a in reach(b):
                continue
            common = [s for s in splits if a in reach(s) and b in reach(s)]
            innermost = next(s for s in common if all(o == s or s in reach(o) for o in common))
            if schema.nodes[innermost].type is NodeType.AND_SPLIT:
                found.add((element, a, b))
    return found


def test_concurrent_writes_are_found_exactly_as_defined() -> None:
    def key(finding: ValidationFinding) -> tuple[str, str, str]:
        pair = finding.message[finding.message.rindex("(") + 1 : -1].split(", ")
        return finding.params["element"], pair[0], pair[1]

    rng = random.Random(20261)
    with_findings = 0
    for _ in range(300):
        schema = _random_blocks(rng)
        found = [key(f) for f in validate(schema) if f.rule == "D2"]
        assert len(found) == len(set(found))
        assert set(found) == _parallel_writes_by_definition(schema)
        with_findings += bool(found)
    assert 50 < with_findings < 300  # both verdicts occur


def test_sync_edges_keep_their_verdicts_in_nested_blocks() -> None:
    good = import_bpmn(_nested(3, {"sync_edges": [{"source": "x0", "target": "x2"}]}))
    assert [(e.source, e.target) for e in good.edges if e.type is EdgeType.SYNC] == [("x0", "x2")]
    serial = {"sync_edges": [{"source": "t0", "target": "t1"}]}
    with pytest.raises(CorrectnessError) as refused:
        import_bpmn(_chain(2, serial))
    assert [f.code for f in refused.value.findings] == ["K4.not-parallel"]


# --- refused by name ---------------------------------------------------------


def test_the_size_limit_itself_is_still_imported() -> None:
    assert len(_timed(_chain(MAX_IMPORT_NODES - 2)).nodes) == MAX_IMPORT_NODES


@pytest.mark.parametrize(
    ("document", "kind", "count", "limit"),
    [
        (_chain(MAX_IMPORT_NODES - 1), "nodes", MAX_IMPORT_NODES + 1, MAX_IMPORT_NODES),
        (
            _doc(_tag("startEvent", "s") + _tag("task", "t") + _flow("s", "t") * 10_001),
            "flows",
            MAX_IMPORT_FLOWS + 1,
            MAX_IMPORT_FLOWS,
        ),
    ],
    ids=["nodes", "flows"],
)
def test_a_process_beyond_the_size_limit_is_refused(
    document: str, kind: str, count: int, limit: int
) -> None:
    with pytest.raises(BpmnError) as refused:
        import_bpmn(document)
    assert refused.value.code == "BPMN.too-large"
    assert refused.value.params == {"kind": kind, "count": str(count), "limit": str(limit)}


@pytest.mark.parametrize(
    "payload",
    ["[" * 50_000, '{"a":' * 50_000, '{"deadline_seconds": ' + "9" * 4_000 + "}"],
    ids=["deep-list", "deep-object", "huge-number"],
)
def test_an_extension_beyond_what_can_be_represented_is_a_damaged_extension(payload: str) -> None:
    with pytest.raises(BpmnError) as refused:
        import_bpmn(_chain(1, raw=payload))
    assert refused.value.code == "BPMN.bad-extension"


def test_an_ordinary_deadline_is_still_read() -> None:
    assert import_bpmn(_chain(1, {"deadline_seconds": 3600})).deadline_seconds == 3600.0


@needs_node
def test_the_size_limit_is_worded_in_plain_german(tmp_path: Path) -> None:
    shown = run_app_js(
        r"""
const say = (params) => describeError({ status: 422, detail: {
  message: "the process has too many", code: "BPMN.too-large", params } }).title;
return { nodes: say({ kind: "nodes", count: "5001", limit: "5000" }),
         flows: say({ kind: "flows", count: "10001", limit: "10000" }) };
""",
        tmp_path,
    )
    assert shown["nodes"].startswith(
        "Der Prozess in der Datei ist zu groß für den Import: 5.001 Schritte, Gateways "
        "und Ereignisse, möglich sind höchstens 5.000."
    )
    assert "10.001 Pfeile, möglich sind höchstens 10.000." in shown["flows"]
    assert "Teilprozesse" in shown["nodes"]  # what to do
