# SPDX-License-Identifier: BUSL-1.1
"""What a file says about the order of work is taken over or refused by name.

A step may repeat, run several times or only undo something, a start may wait
for a date, an end may stop everything else, a gateway may name a default way.
The model has no place for these, so the import refuses them with the name of
the statement and of the step. Whatever does not touch the flow --
documentation, drawing, data, resources, extensions of other tools -- is
skipped, and the model is the one the arrows describe.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path

import pytest
from web_vm import needs_node, run_app_js

from procworks import CorrectnessError, export_bpmn, import_bpmn
from procworks.bpmn import BpmnError
from procworks.model import NodeType, ProcessSchema

_BPMN = "http://www.omg.org/spec/BPMN/20100524/MODEL"
_XSI = "http://www.w3.org/2001/XMLSchema-instance"
_Flow = tuple[str, str] | tuple[str, str, str]

EVENT_KINDS = [
    "timerEventDefinition",
    "messageEventDefinition",
    "signalEventDefinition",
    "conditionalEventDefinition",
    "terminateEventDefinition",
    "errorEventDefinition",
    "escalationEventDefinition",
    "compensateEventDefinition",
    "cancelEventDefinition",
    "linkEventDefinition",
    "eventDefinitionRef",
]
REPETITIONS = ["standardLoopCharacteristics", "multiInstanceLoopCharacteristics"]


def _document(nodes: Iterable[str], flows: Iterable[_Flow], more: str = "") -> str:
    """A process from ready-made node elements and ``(from, to[, inner XML])``."""

    drawn = "".join(
        f"<b:sequenceFlow id='f_{f[0]}_{f[1]}' sourceRef='{f[0]}' targetRef='{f[1]}'>"
        f"{f[2] if len(f) > 2 else ''}</b:sequenceFlow>"
        for f in flows
    )
    return (
        f"<b:definitions xmlns:b='{_BPMN}' xmlns:xsi='{_XSI}' xmlns:v='urn:other-tool'>"
        f"<b:process id='p'>{more}{''.join(nodes)}{drawn}</b:process></b:definitions>"
    )


def _line(start: str = "", step: str = "", end: str = "", attributes: str = "", tag: str = "task",
          ) -> str:
    """start -> a step -> end, each with the given content."""

    return _document(
        [
            f"<b:startEvent id='s' name='Eingang'>{start}</b:startEvent>",
            f"<b:{tag} id='a' name='Rechnung prüfen' {attributes}>{step}</b:{tag}>",
            f"<b:endEvent id='z'>{end}</b:endEvent>",
        ],
        [("s", "a"), ("a", "z")],
    )


def _refused(xml: str) -> dict[str, str]:
    with pytest.raises(BpmnError) as refused:
        import_bpmn(xml)
    assert refused.value.code == "BPMN.unsupported"
    return refused.value.params


def _shape(schema: ProcessSchema) -> dict[str, object]:
    return json.loads(schema.model_dump_json())  # type: ignore[no-any-return]


# --- steps and events ------------------------------------------------------------------


@pytest.mark.parametrize("tag", ["task", "userTask", "serviceTask", "receiveTask"])
@pytest.mark.parametrize("repetition", REPETITIONS)
def test_a_step_that_runs_more_than_once_is_refused(tag: str, repetition: str) -> None:
    params = _refused(_line(step=f"<b:documentation/><b:{repetition}/>", tag=tag))
    assert params == {"element": repetition, "step": "Rechnung prüfen"}


@pytest.mark.parametrize("kind", EVENT_KINDS)
def test_a_kind_of_start_or_end_is_refused(kind: str) -> None:
    assert _refused(_line(start=f"<b:{kind}/>")) == {"element": kind, "step": "Eingang"}
    # Without a name the id is what the modelling tool shows.
    assert _refused(_line(end=f"<b:outgoing/><b:{kind}/>")) == {"element": kind, "step": "z"}


@pytest.mark.parametrize(
    ("attribute", "value"),
    [
        ("isForCompensation", "true"),
        ("isForCompensation", "1"),
        ("startQuantity", "2"),
        ("startQuantity", "0"),
        ("completionQuantity", "3"),
        ("completionQuantity", "viele"),
        ("startQuantity", "01x"),
        ("startQuantity", "-1"),
        ("startQuantity", "11"),
        ("startQuantity", "+ 1"),
        ("completionQuantity", "1.0"),
        ("completionQuantity", "10"),
        ("completionQuantity", "+"),
        ("startQuantity", "\uff11"),
        ("startQuantity", "9" * 5000),
        ("instantiate", "true"),
    ],
)
def test_an_attribute_that_changes_when_a_step_runs_is_refused(attribute: str, value: str) -> None:
    params = _refused(_line(attributes=f"{attribute}='{value}'", tag="receiveTask"))
    assert params == {"element": attribute, "step": "Rechnung prüfen"}


@pytest.mark.parametrize(
    "attributes",
    [
        "isForCompensation='false' startQuantity='1' completionQuantity='1' instantiate='false'",
        "isForCompensation='0' startQuantity=' 1 ' completionQuantity=''",
        "startQuantity='01' completionQuantity='+1'",
        "startQuantity=' +001 ' completionQuantity='0001'",
        "implementation='##WebService' v:asyncBefore='true' v:startQuantity='7'",
    ],
)
def test_the_values_of_an_ordinary_step_change_nothing(attributes: str) -> None:
    assert _shape(import_bpmn(_line(attributes=attributes))) == _shape(import_bpmn(_line()))


def test_something_unknown_within_bpmn_is_refused_like_at_the_process() -> None:
    assert _refused(_line(step="<b:gibtEsNicht/>"))["element"] == "gibtEsNicht"
    gateway = "<b:parallelGateway id='g'><b:timerEventDefinition/></b:parallelGateway>"
    assert _refused(_document([gateway], []))["element"] == "timerEventDefinition"


def test_a_document_without_a_namespace_is_read_the_same_way() -> None:
    def bare(xml: str) -> str:
        return re.sub(r" xmlns:b='[^']*'", "", xml).replace("b:", "")

    assert _shape(import_bpmn(bare(_line()))) == _shape(import_bpmn(_line()))
    assert _refused(bare(_line(start="<b:timerEventDefinition/>")))["step"] == "Eingang"


def test_what_does_not_touch_the_flow_is_skipped() -> None:
    """A plain file of another tool: documentation, drawing, data, resources
    and its own extensions leave the model the arrows describe."""

    common = "<b:documentation>Text</b:documentation><b:extensionElements><v:timer every='5'/>"
    common += "<v:standardLoopCharacteristics/></b:extensionElements><b:incoming>f</b:incoming>"
    common += "<b:outgoing>f</b:outgoing><b:property id='pr'/>"
    step = (
        common
        + "<b:ioSpecification><b:dataInput id='i'/><b:inputSet/><b:outputSet/></b:ioSpecification>"
        "<b:dataInputAssociation id='di'><b:sourceRef>o</b:sourceRef></b:dataInputAssociation>"
        "<b:dataOutputAssociation id='do'/><b:potentialOwner id='po'/><b:rendering/>"
        "<v:timerEventDefinition/>"
    )
    start = common + "<b:dataOutput id='x'/><b:dataOutputAssociation/><b:outputSet/>"
    end = common + "<b:dataInput id='y'/><b:dataInputAssociation/><b:inputSet/>"
    more = (
        "<b:documentation>Prozess</b:documentation><b:laneSet id='l'><b:lane id='l1'>"
        "<b:flowNodeRef>a</b:flowNodeRef></b:lane></b:laneSet><b:dataObject id='o'/>"
        "<b:dataObjectReference id='r' dataObjectRef='o'/><b:textAnnotation id='t'/>"
        "<b:association id='as' sourceRef='a' targetRef='t'/>"
    )
    nodes = [
        f"<b:startEvent id='s' name='Eingang' isInterrupting='true'>{start}</b:startEvent>",
        f"<b:userTask id='a' name='Rechnung prüfen' v:assignee='x'>{step}</b:userTask>",
        f"<b:endEvent id='z'>{end}</b:endEvent>",
    ]
    flows: list[_Flow] = [("s", "a", "<b:documentation>f</b:documentation>"), ("a", "z")]
    drawing = (
        "<di:BPMNDiagram xmlns:di='http://www.omg.org/spec/BPMN/20100524/DI'><di:BPMNPlane>"
        "<di:BPMNShape bpmnElement='a'/></di:BPMNPlane></di:BPMNDiagram></b:definitions>"
    )
    xml = _document(nodes, flows, more).replace("</b:definitions>", drawing)
    assert _shape(import_bpmn(xml)) == _shape(import_bpmn(_line()))


@pytest.mark.parametrize("direction", ["Unspecified", "Converging", "Diverging", "Mixed"])
def test_the_arrows_decide_how_a_gateway_works(direction: str) -> None:
    """``gatewayDirection`` describes the arrows; the arrows are what counts."""

    schema = import_bpmn(
        _document(
            [
                "<b:startEvent id='s'/><b:task id='a'/><b:task id='b'/><b:endEvent id='z'/>",
                f"<b:parallelGateway id='g' gatewayDirection='{direction}'/>",
                f"<b:parallelGateway id='j' gatewayDirection='{direction}'/>",
            ],
            [("s", "g"), ("g", "a"), ("g", "b"), ("a", "j"), ("b", "j"), ("j", "z")],
        )
    )
    kinds = (schema.nodes["g"].type, schema.nodes["j"].type)
    assert kinds == (NodeType.AND_SPLIT, NodeType.AND_JOIN)


# --- which way is taken ----------------------------------------------------------------


def _text(condition: str, attributes: str = "") -> str:
    condition = condition.replace("<", "&lt;")
    return f"<b:conditionExpression {attributes}>{condition}</b:conditionExpression>"


def _choice(first: str, second: str, gateway: str = "", more: str = "") -> str:
    """An exclusive split into b and c with the given content of its flows."""

    return _document(
        [
            "<b:startEvent id='s'/><b:task id='a' name='Erfassen'/><b:task id='b'/>",
            f"<b:task id='c'/><b:exclusiveGateway id='x' name='Betrag?' {gateway}/>",
            "<b:exclusiveGateway id='j'/><b:endEvent id='z'/>",
        ],
        [("s", "a"), ("a", "x"), ("x", "b", first), ("x", "c", second), ("b", "j"), ("c", "j"),
         ("j", "z")],
        more,
    )


def _two_ways(first: str = "", second: str = "", attributes: str = "") -> str:
    """A step with two flows, without a gateway."""

    return _document(
        [
            f"<b:startEvent id='s'/><b:task id='a' name='Erfassen' {attributes}/>",
            "<b:task id='b'/><b:task id='c'/><b:endEvent id='z'/>",
        ],
        [("s", "a"), ("a", "b", first), ("a", "c", second), ("b", "z"), ("c", "z")],
    )


def test_a_default_that_agrees_with_the_conditions_is_accepted() -> None:
    for first, second in (
        ("Betrag < 1000", "Betrag >= 1000"),
        ("Eilig == true", "Eilig == false"),
        ("Art : otherwise", "Art in [A, B]"),
    ):
        plain = _choice(_text(first), _text(second))
        named = _choice(_text(first), _text(second), "default='f_x_b'")
        assert _shape(import_bpmn(named)) == _shape(import_bpmn(plain))


def test_a_default_beside_the_way_for_all_other_values_is_refused() -> None:
    xml = _choice(_text("Art : otherwise"), _text("Art in [A, B]"), "default='f_x_c'")
    assert _refused(xml) == {"element": "default", "step": "Betrag?"}


def test_a_step_with_a_default_way_does_not_start_all_ways_at_once() -> None:
    assert _refused(_two_ways(attributes="default='f_a_b'")) == {
        "element": "default",
        "step": "Erfassen",
    }
    # Without it several plain flows are parallel; and one flow is no choice.
    kinds = [n.type for n in import_bpmn(_two_ways()).nodes.values()]
    assert NodeType.AND_SPLIT in kinds
    assert _shape(import_bpmn(_line(attributes="default='f_a_z'"))) == _shape(import_bpmn(_line()))


@pytest.mark.parametrize(
    "condition",
    [
        _text("", "v:resource='regel.js'"),
        _text("") + _text("Betrag < 1000"),
        "<b:conditionExpression><v:script>x</v:script></b:conditionExpression>",
        "<b:conditionExpression><b:documentation/>Betrag > 7</b:conditionExpression>",
    ],
)
def test_a_condition_that_is_not_the_text_of_the_flow_is_refused(condition: str) -> None:
    expected = {"element": "conditionExpression", "step": "Erfassen"}
    assert _refused(_two_ways(condition, condition)) == expected
    assert _refused(_choice(condition, condition))["step"] == "Betrag?"


def test_an_empty_condition_makes_no_way_unconditional() -> None:
    empty = _text("", "xsi:type='b:tFormalExpression'")
    assert _refused(_two_ways(empty, empty))["element"] == "conditionExpression"
    # And an exclusive split needs its conditions, as ever.
    with pytest.raises(CorrectnessError) as refused:
        import_bpmn(_choice(empty, empty))
    assert {f.code for f in refused.value.findings} == {"K7.no-decision"}


def _only_flow(condition: str) -> str:
    """start -> a step -> end with ``condition`` on the flow behind the step."""

    return _line().replace("targetRef='z'>", f"targetRef='z'>{condition}")


@pytest.mark.parametrize(
    "condition",
    [
        _text("", "xsi:type='b:tFormalExpression'"),
        _text("", "xml:space='preserve'"),
        _text("  ", "xml:space='preserve' xml:lang='de' xsi:type='b:tFormalExpression'"),
        _text("", "id='c' language='juel'"),
        "<b:conditionExpression><b:extensionElements/></b:conditionExpression>",
        "<b:conditionExpression xml:space='preserve'> <b:documentation/>\n"
        "<b:extensionElements> </b:extensionElements> </b:conditionExpression>",
    ],
)
def test_an_empty_condition_on_the_only_way_says_nothing(condition: str) -> None:
    assert _shape(import_bpmn(_only_flow(condition))) == _shape(import_bpmn(_line()))
    # Of several ways out of a step it still leaves open which ones run.
    assert _refused(_two_ways(condition, condition)) == {
        "element": "conditionExpression",
        "step": "Erfassen",
    }


@pytest.mark.parametrize(
    "condition",
    [
        "<b:extensionElements><v:script>x</v:script></b:extensionElements>",
        "<b:extensionElements>Betrag > 7</b:extensionElements>",
        "<b:extensionElements/>Betrag > 7",
        "<b:extensionElements v:resource='regel.js'/>",
    ],
)
def test_a_condition_inside_an_extension_is_not_an_empty_one(condition: str) -> None:
    xml = _only_flow(f"<b:conditionExpression>{condition}</b:conditionExpression>")
    assert _refused(xml) == {"element": "conditionExpression", "step": "Rechnung prüfen"}


def test_where_the_extension_decides_conditions_and_default_are_captions() -> None:
    """The export of a decision stays importable whatever another tool wrote
    beside the arrows."""

    exported = export_bpmn(import_bpmn(_choice(_text("Art in [A]"), _text("Art : otherwise"))))
    assert "<procworks:model>" in exported
    model = _shape(import_bpmn(exported))
    flow = re.search(r'id="(\w+)" sourceRef="x" targetRef="b"', exported)
    assert flow
    changed = exported.replace('exclusiveGateway id="x"',
                               f'exclusiveGateway id="x" default="{flow[1]}"')
    changed = re.sub(r"(<bpmn:conditionExpression[^>]*>)Art in \[A\]", r"\1", changed)
    assert changed.count("default=") == 1
    assert "Art in" not in changed
    again = _shape(import_bpmn(changed))
    for left in (model, again):
        for edge in left["edges"]:  # type: ignore[attr-defined]
            edge.pop("condition")
    assert again == model


# --- wording ---------------------------------------------------------------------------


#: What the advice names, so that the redrawn model is the one that was meant.
#: Leaving the statement out would import a different flow without a word.
ADVICE = {
    "standardLoopCharacteristics": ["Schleife"],
    "multiInstanceLoopCharacteristics": ["parallelen Gateway (UND)", "Schleife"],
    "isForCompensation": ["exklusives Gateway (XOR)"],
    "startQuantity": ["parallelen Gateway (UND)"],
    "completionQuantity": ["parallelen Gateway (UND)"],
    "instantiate": ["Schnittstelle"],
    "default": ["exklusives Gateway (XOR)", "alle Wege zugleich", "Bedingung"],
    "conditionExpression": ["exklusives Gateway (XOR)", "alle Wege zugleich", "Bedingung"],
    "timerEventDefinition": ["Schnittstelle"],
    "messageEventDefinition": ["Schnittstelle", "vor dem Ende"],
    "signalEventDefinition": ["Schnittstelle", "vor dem Ende"],
    "conditionalEventDefinition": ["Schnittstelle"],
    "terminateEventDefinition": ["alle parallelen Wege"],
    "errorEventDefinition": ["vor dem Ende"],
    "escalationEventDefinition": ["vor dem Ende"],
    "compensateEventDefinition": ["vor dem Ende"],
    "cancelEventDefinition": ["vor dem Ende"],
    "linkEventDefinition": ["Pfeil"],
    "eventDefinitionRef": ["Schnittstelle", "vor dem Ende"],
}


def _worded(tmp_path: Path, params: list[dict[str, str]]) -> list[str]:
    """The message of the client for each refusal, advice included."""

    shown: list[str] = run_app_js(
        f"""
return {json.dumps(params)}.map((params) => describeError({{ status: 422,
  detail: {{ message: "cannot be mapped", code: "BPMN.unsupported", params }} }}).title);
""",
        tmp_path,
    )
    return shown


@needs_node
def test_the_advice_leads_to_the_flow_that_was_meant(tmp_path: Path) -> None:
    assert set(ADVICE) == {
        *REPETITIONS, *EVENT_KINDS, "isForCompensation", "startQuantity", "completionQuantity",
        "instantiate", "default", "conditionExpression",
    }  # fmt: skip
    texts = _worded(tmp_path, [{"element": name, "step": "Prüfen"} for name in ADVICE])
    for (name, parts), text in zip(ADVICE.items(), texts, strict=True):
        for part in parts:
            assert part in text, (name, text)
    # Whatever is not known by name still gets an advice, and none that promises
    # the flow stays the same without the statement.
    (unknown,) = _worded(tmp_path, [{"element": "gibtEsNicht", "step": "Prüfen"}])
    assert "gibtEsNicht" in unknown
    assert "in ProcWorks nachbilden" in unknown


def test_a_choice_drawn_as_advised_is_a_choice() -> None:
    drawn = import_bpmn(_choice(_text("Betrag < 1000"), _text("Betrag >= 1000")))
    assert drawn.nodes["x"].type is NodeType.XOR_SPLIT
    # Leaving the statement out instead starts both ways.
    kinds = {n.type for n in import_bpmn(_two_ways()).nodes.values()}
    assert NodeType.AND_SPLIT in kinds
    assert NodeType.XOR_SPLIT not in kinds


@needs_node
def test_the_supported_elements_are_the_ones_the_import_takes(tmp_path: Path) -> None:
    """A subprocess is no such element, whichever way it is drawn; the message
    says how one gets there."""

    names = ["callActivity", "subProcess", "transaction", "adHocSubProcess", "inclusiveGateway"]
    for name in names[:-1]:
        with pytest.raises(BpmnError) as refused:
            import_bpmn(_line(tag=name))
        assert refused.value.params == {"element": name}
    texts = _worded(tmp_path, [{"element": name} for name in names])
    for name, text in zip(names, texts, strict=True):
        assert f"({name})" in text
        assert "Unterstützt werden Start, Ende, Aufgaben sowie" in text
        assert ("in einen Subprozess umwandeln" in text) is (name != "inclusiveGateway")


@needs_node
def test_every_refused_statement_is_worded_in_german(tmp_path: Path) -> None:
    names = list(ADVICE)
    shown = run_app_js(
        f"""
const say = (params) => describeError({{ status: 422,
  detail: {{ message: "cannot be mapped", code: "BPMN.unsupported", params }} }});
return {{
  steps: {json.dumps(names)}.map((element) => say({{ element, step: "Prüfen" }}).title),
  process: say({{ element: "inclusiveGateway" }}).title,
}};
""",
        tmp_path,
    )
    for name, text in zip(names, shown["steps"], strict=True):
        assert "„Prüfen“" in text
        assert f"({name})" in text  # the term of the file, behind a German one
        assert "neu exportieren" in text
    assert "ODER-Gateway" in shown["process"]
    assert "Prüfen" not in shown["process"]
