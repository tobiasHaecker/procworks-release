# SPDX-License-Identifier: BUSL-1.1
"""What a document names twice or cannot be read is refused, never dropped.

Flows and settings refer to a node or a data element by its id. Two of them
under one id would leave one, joined to the flows and settings of both. And an
order between parallel steps that cannot be read would be missing in the model
without a word.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from web_vm import needs_node, run_app_js

from procworks import import_bpmn
from procworks.bpmn import BpmnError
from procworks.model import EdgeType

_BPMN = "http://www.omg.org/spec/BPMN/20100524/MODEL"


def _document(extension: object = None, more: str = "") -> str:
    """Two parallel steps a and b after t; ``more`` stands behind the nodes."""

    tags = {"s": "startEvent", "t": "task", "g": "parallelGateway", "a": "task"}
    tags |= {"b": "task", "j": "parallelGateway", "z": "endEvent"}
    flows = ["st", "tg", "ga", "gb", "aj", "bj", "jz"]
    return (
        f"<definitions xmlns='{_BPMN}'><process id='p'>"
        f"<extensionElements><model>{json.dumps(extension or {})}</model></extensionElements>"
        + "".join(f"<{tag} id='{n}' name='{n}'/>" for n, tag in tags.items())
        + more
        + "".join(f"<sequenceFlow sourceRef='{a}' targetRef='{b}'/>" for a, b in flows)
        + "</process></definitions>"
    )


@pytest.mark.parametrize("tag", ["task", "parallelGateway", "endEvent"])
def test_two_nodes_under_one_id_are_refused(tag: str) -> None:
    with pytest.raises(BpmnError) as refused:
        import_bpmn(_document(more=f"<{tag} id='a' name='Freigeben'/>"))
    assert refused.value.code == "BPMN.bad-id"
    params = refused.value.params
    assert (params["kind"], params["id"], params["problem"]) == ("node", "a", "duplicate")


def _element(element_id: str, name: str) -> dict[str, str]:
    return {"id": element_id, "name": name, "data_type": "STRING"}


def test_two_data_elements_under_one_id_are_refused() -> None:
    elements = [_element("d", "Kunde"), _element("e", "Ort"), _element("d", "Betrag")]
    with pytest.raises(BpmnError) as refused:
        import_bpmn(_document({"data_elements": elements}))
    assert refused.value.code == "BPMN.bad-id"
    params = refused.value.params
    assert (params["kind"], params["id"], params["problem"]) == ("data_element", "d", "duplicate")


def test_equal_names_under_different_ids_stay_two_elements() -> None:
    elements = [_element("d", "Kunde"), _element("e", "Kunde")]
    assert list(import_bpmn(_document({"data_elements": elements})).data_elements) == ["d", "e"]


@pytest.mark.parametrize(
    ("sync_edges", "location"),
    [
        ([{"source": "a", "target": "b"}, {"source": "a"}], "1.target"),
        ([{"source": "a", "target": 5}], "0.target"),
        (["a -> b"], "0"),
        ({"a": "b"}, "sync_edges"),
    ],
)
def test_an_order_between_steps_that_cannot_be_read_is_refused(
    sync_edges: object, location: str
) -> None:
    with pytest.raises(BpmnError) as refused:
        import_bpmn(_document({"sync_edges": sync_edges}))
    assert refused.value.code == "BPMN.bad-extension"
    assert refused.value.params == {"section": "sync_edges", "location": location}


@pytest.mark.parametrize("extension", [{}, {"sync_edges": []}, {"sync_edges": None}])
def test_a_document_without_such_an_order_has_none(extension: object) -> None:
    schema = import_bpmn(_document(extension))
    assert all(edge.type is EdgeType.CONTROL for edge in schema.edges)


def test_an_order_between_parallel_steps_is_the_one_the_document_names() -> None:
    schema = import_bpmn(_document({"sync_edges": [{"source": "b", "target": "a"}]}))
    syncs = [(e.source, e.target) for e in schema.edges if e.type is EdgeType.SYNC]
    assert syncs == [("b", "a")]


@needs_node
def test_a_repeated_id_is_worded_in_plain_german(tmp_path: Path) -> None:
    shown = run_app_js(
        r"""
const params = { kind: "node", id: "a", problem: "duplicate", max: "255" };
return { text: describeError({ status: 422,
  detail: { message: "used twice", code: "BPMN.bad-id", params } }).title };
""",
        tmp_path,
    )
    assert "„a“" in shown["text"]
    assert "In der Datei gibt es sie mehrfach" in shown["text"]
    assert "neu exportieren" in shown["text"]
