# SPDX-License-Identifier: BUSL-1.1
"""An imported process goes back where the document draws it, or it is refused.

A loop is not stored with its back flow: the model pairs its beginning and its
end by their nesting. So the import accepts a document only when this pairing
is the one the document draws. The order of the flows in the document never
decides about it.

What the document draws is spelt out here without the import: a back flow leads
to a node that every way from the start to its source passes, and of two loops
one lies inside the other or they have no step in common.
"""

from __future__ import annotations

import json
import random
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_bpmn_round_trip import _drawn
from web_vm import needs_node, run_app_js

from procworks import CorrectnessError, export_bpmn, import_bpmn, loop_block, validate
from procworks.api import app
from procworks.bpmn import BpmnError
from procworks.model import EdgeType, NodeType, ProcessSchema

_BPMN = "http://www.omg.org/spec/BPMN/20100524/MODEL"
_FLOW = f"{{{_BPMN}}}sequenceFlow"

Pair = tuple[str, str]

#: b, a and c in a row, two loop beginnings before and two loop ends behind a.
_WAY = ["s", "l1", "b", "l2", "a", "e2", "c", "e1", "z"]
_NESTED: list[Pair] = [("e2", "l2"), ("e1", "l1")]
_CROSSED: list[Pair] = [("e2", "l1"), ("e1", "l2")]


def _document(back: list[Pair], order: int = 0, writers: tuple[str, str] = ("a", "c")) -> str:
    """The row above with the given back flows, its flows in the order ``order``.

    ``writers`` are the steps that set what e2 and e1 decide by.
    """

    tags = dict.fromkeys(_WAY, "exclusiveGateway") | dict.fromkeys("abc", "task")
    tags |= {"s": "startEvent", "z": "endEvent"}
    extension = {
        "data_elements": [
            {"id": i, "name": i, "data_type": "BOOLEAN"} for i in ("d1", "d2")
        ],
        "data_accesses": [
            {"node_id": writers[0], "element_id": "d2", "mode": "WRITE"},
            {"node_id": writers[1], "element_id": "d1", "mode": "WRITE"},
        ],
        "loop_decisions": {
            "e1": {"discriminator": "d1", "max_iterations": 3},
            "e2": {"discriminator": "d2", "max_iterations": 3},
        },
    }
    flows = [*zip(_WAY, _WAY[1:], strict=False), *back]
    if order:
        random.Random(order).shuffle(flows)
    names = {"a": "Prüfen", "b": "Erfassen", "c": "Freigeben"}
    return (
        f"<definitions xmlns='{_BPMN}'><process id='p'>"
        f"<extensionElements><model>{json.dumps(extension)}</model></extensionElements>"
        + "".join(f"<{tags[n]} id='{n}' name='{names.get(n, '')}'/>" for n in _WAY)
        + "".join(f"<sequenceFlow sourceRef='{a}' targetRef='{b}'/>" for a, b in flows)
        + "</process></definitions>"
    )


def _pairs(schema: ProcessSchema) -> set[Pair]:
    """The back flows the model stands for, as (end, beginning)."""

    return {
        (loop_block(schema, node.id)[0], node.id)
        for node in schema.nodes.values()
        if node.type is NodeType.LOOP_START
    }


@pytest.mark.parametrize("order", range(12))
def test_nested_loops_go_back_where_they_are_drawn(order: int) -> None:
    schema = import_bpmn(_document(_NESTED, order))
    assert validate(schema) == []
    assert _pairs(schema) == set(_NESTED)


@pytest.mark.parametrize("order", range(12))
def test_crossed_loops_are_refused_in_every_order_of_the_flows(order: int) -> None:
    with pytest.raises(BpmnError) as refused:
        import_bpmn(_document(_CROSSED, order))
    assert refused.value.code == "BPMN.crossed-loops"
    # The back flow that e2 has: from behind "Prüfen" to before "Erfassen".
    assert refused.value.params == {"from": "Prüfen", "to": "Erfassen"}


def test_the_reason_speaks_of_the_drawing_not_of_another_model() -> None:
    """Between l1 and e2 the drawing does write what e2 decides by."""

    with pytest.raises(BpmnError) as refused:
        import_bpmn(_document(_CROSSED, writers=("b", "c")))
    assert refused.value.code == "BPMN.crossed-loops"


def test_the_api_stores_nothing_of_crossed_loops() -> None:
    with TestClient(app) as client:
        before = client.get("/schemas").json()
        answer = client.post("/bpmn-import", json={"xml": _document(_CROSSED)})
        assert answer.status_code == 422
        assert answer.json()["detail"]["code"] == "BPMN.crossed-loops"
        assert client.get("/schemas").json() == before


# --- any document ------------------------------------------------------------


def _back_flows(start: str, flows: list[Pair]) -> dict[Pair, set[str]] | None:
    """Every back flow with the nodes of its loop; ``None`` if there is no
    answer: a cycle with two ways in, a node off the start, or two loops that
    share steps without one lying inside the other. The end of a loop belongs
    to it: a loop whose back flow leaves from within a second one does not
    hold that second loop."""

    def reached(without: str | None = None) -> set[str]:
        found = {start} - {without}
        while more := {b for a, b in flows if a in found} - found - {without}:
            found |= more
        return found

    everything = {start}.union(*flows)
    if reached() != everything:
        return None
    around = {node: everything - reached(node) for node in {b for _, b in flows}}
    loops: dict[Pair, set[str]] = {}
    for a, b in flows:
        if a in around[b]:  # no way from the start to a without b
            body, more = {b}, {a}
            while more := more - body:
                body |= more
                more = {x for x, y in flows if y in more}
            loops[a, b] = body
    forward = [flow for flow in flows if flow not in loops]
    left = set(everything)
    while free := left - {b for a, b in forward if a in left}:
        left -= free
    nested = all(
        not one & other
        or (one <= other and outer_end not in one)
        or (other <= one and end not in other)
        for (end, _), one in loops.items()
        for (outer_end, _), other in loops.items()
        if one is not other
    )
    distinct = len({b for _, b in loops}) == len(loops)
    return loops if not left and nested and distinct else None


def _disturbed(rng: random.Random, document: str) -> ET.Element:
    """An export after an edit: ends of flows exchanged, turned or moved."""

    root = ET.fromstring(document)
    process = next(e for e in root if e.tag.endswith("}process"))
    flows = [e for e in process if e.tag == _FLOW]
    by_ends = {(f.get("sourceRef", ""), f.get("targetRef", "")): f for f in flows}
    backs = [f for f in flows if f.get("id", "").startswith("loopflow_")]
    kind = rng.random()
    if len(backs) > 1 and kind < 0.7:
        one, other = rng.sample(backs, 2)
    else:
        one, other = rng.sample(list(by_ends.values()), 2)
    if kind < 0.85:
        end = "targetRef" if rng.random() < 0.7 else "sourceRef"
        first, second = one.get(end, ""), other.get(end, "")
        one.set(end, second)
        other.set(end, first)
    elif kind < 0.95:
        one.set("targetRef", other.get("targetRef", ""))
    return root


def _outcome(document: str) -> tuple[str, set[Pair], set[Pair]]:
    """How the import answers: the word, the plain flows, the loops."""

    try:
        schema = import_bpmn(document)
    except BpmnError as error:
        return error.code, set(), set()
    except CorrectnessError as error:
        assert error.findings
        return "invalid", set(), set()
    plain = {(e.source, e.target) for e in schema.edges if e.type is EdgeType.CONTROL}
    return "imported", plain, _pairs(schema)


def test_an_import_is_the_drawing_or_a_refusal_whatever_the_order() -> None:
    rng = random.Random(31)
    seen: dict[str, int] = {}
    for seed in range(700):
        schema = _drawn(seed)
        if len(schema.loop_decisions) < 2:
            continue
        root = _disturbed(rng, export_bpmn(schema))
        process = next(e for e in root if e.tag.endswith("}process"))
        flows = [e for e in process if e.tag == _FLOW]
        ends = [(f.get("sourceRef", ""), f.get("targetRef", "")) for f in flows]
        answers = []
        for _ in range(4):
            answers.append(_outcome(ET.tostring(root, encoding="unicode")))
            for flow in flows:
                process.remove(flow)
            process.extend(rng.sample(flows, len(flows)))
        word, plain, loops = answers[0]
        imported = word == "imported"
        assert [a[0] == "imported" for a in answers] == [imported] * 4, seed
        seen[word] = seen.get(word, 0) + 1
        if imported:
            assert all(answer == answers[0] for answer in answers), seed
            drawn = _back_flows("start", ends)
            assert drawn is not None, seed
            assert loops == set(drawn), seed
            if not any("_split" in n or "_join" in n for n in {x for f in plain for x in f}):
                assert plain | loops == set(ends), seed
    assert seen["imported"] > 20
    assert seen["BPMN.crossed-loops"] > 20


@needs_node
def test_the_refusal_says_what_is_wrong_and_what_to_do(tmp_path: Path) -> None:
    shown: dict[str, Any] = run_app_js(
        r"""
return { text: describeError({ status: 422, detail: { message: "loops cross",
  code: "BPMN.crossed-loops", params: { from: "Prüfen", to: "Erfassen" } } }).title };
""",
        tmp_path,
    )
    assert "Zwei Schleifen in der Datei überkreuzen sich" in shown["text"]
    assert "„Prüfen“ zurück zu „Erfassen“" in shown["text"]
    assert "neu exportieren" in shown["text"]
