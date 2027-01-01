# SPDX-License-Identifier: BUSL-1.1
"""Which documents the BPMN import reads at all.

A BPMN document needs no document type declaration, so the import refuses one
under its own code before anything in it is read. Everything else about a
document -- comments, processing instructions, character references, the five
entities XML defines -- is ordinary XML and imports as before.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from web_vm import needs_node, run_app_js

from procworks import templates
from procworks.api import app
from procworks.bpmn import BpmnError, export_bpmn, import_bpmn
from procworks.demo import _build_org, _build_urlaubsantrag
from procworks.model import ProcessSchema

_NS = 'xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL"'


def _document(prologue: str = "", label: str = "Prüfen") -> str:
    """A small, valid document: start, one task, end."""

    return (
        f'<?xml version="1.0" encoding="UTF-8"?>{prologue}'
        f'<bpmn:definitions {_NS}><bpmn:process id="p" name="P">'
        f'<bpmn:startEvent id="s"/><bpmn:task id="t" name="{label}"/><bpmn:endEvent id="e"/>'
        '<bpmn:sequenceFlow id="f1" sourceRef="s" targetRef="t"/>'
        '<bpmn:sequenceFlow id="f2" sourceRef="t" targetRef="e"/>'
        "</bpmn:process></bpmn:definitions>"
    )


@pytest.mark.parametrize(
    ("prologue", "label"),
    [
        ("<!DOCTYPE bpmn:definitions>", "Prüfen"),
        ('<!DOCTYPE bpmn:definitions SYSTEM "bpmn.dtd">', "Prüfen"),
        ('<!DOCTYPE bpmn:definitions PUBLIC "-//X//Y" "bpmn.dtd">', "Prüfen"),
        ('<!DOCTYPE bpmn:definitions [<!ENTITY name "Prüfen">]>', "&name;"),
        ('<!DOCTYPE bpmn:definitions [<!ENTITY name SYSTEM "name.txt">]>', "&name;"),
        ('<!DOCTYPE bpmn:definitions [<!ENTITY % part "x">]>', "Prüfen"),
        ("<!-- Export --> \n <!DOCTYPE bpmn:definitions>", "Prüfen"),
        # The declaration is refused where it starts: what follows is not read.
        ("<!DOCTYPE bpmn:definitions [<!ENTITY broken ", "Prüfen"),
    ],
)
def test_a_document_type_declaration_is_refused_by_name(prologue: str, label: str) -> None:
    with pytest.raises(BpmnError) as refused:
        import_bpmn(_document(prologue, label))
    assert refused.value.code == "BPMN.dtd-not-allowed"


@pytest.mark.parametrize(
    ("prologue", "label", "expected"),
    [
        ("", "Prüfen", "Prüfen"),
        ("<!-- <!DOCTYPE bpmn:definitions> -->", "Prüfen", "Prüfen"),
        ("<?tool <!DOCTYPE x> ?>", "Prüfen", "Prüfen"),
        ("", "a &lt;!DOCTYPE x&gt; b", "a <!DOCTYPE x> b"),
        ("", "&amp;&lt;&gt;&quot;&apos;&#65;&#x42;", "&<>\"'AB"),
    ],
)
def test_ordinary_xml_imports_as_before(prologue: str, label: str, expected: str) -> None:
    schema = import_bpmn(_document(prologue, label))
    assert schema.nodes["t"].label == expected


@pytest.mark.parametrize("text", ["", "kein XML", "<a>", "<!DOCTYPE", "\x00"])
def test_text_that_is_no_xml_keeps_its_own_reason(text: str) -> None:
    with pytest.raises(BpmnError) as refused:
        import_bpmn(text)
    assert refused.value.code == "BPMN.invalid-xml"


def _delivered() -> list[Callable[[], ProcessSchema]]:
    """Builders of delivered models: the demo's leave request and every template."""

    builders: list[Callable[[], ProcessSchema]] = [lambda: _build_urlaubsantrag(_build_org())]
    builders += [
        lambda template=template: template.blueprint  # type: ignore[misc]
        for template in templates.builtin_templates()
    ]
    return builders


def test_an_own_export_declares_no_document_type_and_round_trips() -> None:
    for build in _delivered():
        model = build()
        exported = export_bpmn(model)
        assert "<!DOCTYPE" not in exported
        again = import_bpmn(exported)
        assert [(n.id, n.type, n.label) for n in again.nodes.values()] == [
            (n.id, n.type, n.label) for n in model.nodes.values()
        ]
        assert again.edges == [
            edge.model_copy(update={"condition": found.condition})
            for edge, found in zip(model.edges, again.edges, strict=True)
        ]
        assert again.data_accesses == model.data_accesses
        assert again.xor_decisions == model.xor_decisions
        assert again.staff_rules == model.staff_rules
        # From here on the document is a fixed point (only the hint to a
        # shared organisation does not travel).
        once = export_bpmn(again)
        assert export_bpmn(import_bpmn(once)) == once


def test_the_import_endpoint_answers_422_with_the_code_and_stores_nothing() -> None:
    client = TestClient(app)
    before = len(client.get("/schemas").json())
    answer = client.post(
        "/bpmn-import", json={"xml": _document("<!DOCTYPE bpmn:definitions>")}
    )
    assert answer.status_code == 422
    assert answer.json()["detail"]["code"] == "BPMN.dtd-not-allowed"
    assert len(client.get("/schemas").json()) == before


@needs_node
def test_the_refusal_is_worded_in_plain_german(tmp_path: Path) -> None:
    shown = run_app_js(
        r"""
return describeError({ status: 422, detail: {
  message: "the document declares a document type (DOCTYPE); BPMN needs none",
  code: "BPMN.dtd-not-allowed", params: {} } }).title;
""",
        tmp_path,
    )
    assert shown.startswith("Die Datei enthält eine Dokumenttyp-Angabe (<!DOCTYPE …>)")
    assert "neu als BPMN 2.0 exportieren" in shown  # what to do
    assert "declares" not in shown
