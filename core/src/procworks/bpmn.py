# SPDX-License-Identifier: BUSL-1.1
"""BPMN 2.0 import/export (Section 2.3, roadmap step 14).

The internal block-structured meta-model is the single source of truth for
correctness and execution; BPMN 2.0 is supported as an interchange format on
the *checked, executable subset* (Sequence, AND, XOR, Sub-Process).

Export maps a schema to semantic BPMN XML. Import does the opposite, but -- in
line with the no-bypass principle (Section 1.1.3) -- the mapped graph is run
through the correctness validator before it is returned: an unstructured BPMN
graph (e.g. arbitrary or inclusive-OR gateways) is rejected, never stored as an
incorrect model.

The mapping covers the semantic model plus the
*drawn* diagram: an export carries lanes (one per staff rule), diagram
interchange (BPMNDI shapes, edges and lane bands) and the ProcWorks extension
that round-trips everything BPMN cannot say -- staff rules, the organisation
they resolve against, forms, times, priorities, escalations. Import ignores
lanes and diagram entirely: both are presentation, the model comes from the
semantic elements and the extension.

    START          <-> bpmn:startEvent
    END            <-> bpmn:endEvent
    ACTIVITY       <-> bpmn:task (userTask/serviceTask/... import as ACTIVITY)
    AND_SPLIT/JOIN <-> bpmn:parallelGateway   (role inferred from degree)
    XOR_SPLIT/JOIN <-> bpmn:exclusiveGateway  (role inferred from degree)
    SUBPROCESS     ->  bpmn:callActivity       (export only; calledElement)
    ControlEdge    <-> bpmn:sequenceFlow (+ conditionExpression on XOR branches)
    LOOP_START/END <-> bpmn:exclusiveGateway pair + loop-back sequenceFlow

A step, event or flow that states more about the flow than its counterpart can
hold (a repetition, a timer, a ``default`` way, ...) is refused, not reduced to
the ordinary one; documentation, data, resources, drawing and the extensions of
other tools do not touch the flow and are skipped (:func:`_refuse_flow_details`).

Loops (K6, stage S3): a loop exports as the canonical REPEAT-UNTIL gateway
pattern -- an exclusiveGateway pair whose back flow ``LOOP_END -> LOOP_START``
carries the derived repeat predicate. Internally the back edge is never a
datum (the stored graph stays acyclic); it exists only in the interchange
document. The import recognises the pattern structurally *before* node-type
resolution: a flow between two exclusive gateways of the right degrees whose
*target still reaches its source without that flow* is a loop-back edge (that
reachability test is what tells a loop apart from an empty XOR branch, where
the join can never reach the split). The back flow is dropped, the pair is
retyped to LOOP_START/LOOP_END, and the structured ``LoopDecision`` comes from
the ProcWorks extension -- a recognised cycle without one fails K6b in the
validating import (No-Bypass), it is never stored undecidable.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Container, Iterable, Mapping
from typing import Any
from xml.parsers import expat

from pydantic import BaseModel, TypeAdapter, ValidationError

from procworks.control_blocks import ControlBlocks
from procworks.ids import (
    MAX_ID_LENGTH,
    RESERVED_IDS,
    id_problem,
    parameter_name_problem,
    shown_id,
)
from procworks.model import (
    AccessMode,
    ActivityTemplate,
    ConnectorDescriptor,
    ControlEdge,
    DataAccess,
    DataElement,
    DataSourceKind,
    DataType,
    EdgeType,
    EscalationPolicy,
    Form,
    LoopDecision,
    MailBinding,
    Node,
    NodeType,
    OrgModel,
    ProcessSchema,
    ServiceBinding,
    StaffRule,
    TimeConstraint,
    ValueClass,
    WorkItemPriority,
    XorBranch,
    XorDecision,
    XorDecisionKind,
    control_successors,
    loop_block,
    loop_condition_text,
    staff_rule_text,
)
from procworks.validator import SchemaResolver, node_name, raise_if_invalid


class _SyncOrder(BaseModel):
    """One sync edge in the extension: ``target`` waits for ``source`` (K4)."""

    source: str
    target: str


_SYNC_EDGES = TypeAdapter(list[_SyncOrder])
_DATA_ELEMENTS = TypeAdapter(list[DataElement])
_DATA_ACCESSES = TypeAdapter(list[DataAccess])
_XOR_DECISIONS = TypeAdapter(dict[str, XorDecision])
_LOOP_DECISIONS = TypeAdapter(dict[str, LoopDecision])
_FORMS = TypeAdapter(dict[str, Form])
_CONNECTORS = TypeAdapter(dict[str, ConnectorDescriptor])
_STAFF_RULES = TypeAdapter(dict[str, StaffRule])
_ORG_MODEL = TypeAdapter(OrgModel)
_SERVICE_BINDINGS = TypeAdapter(dict[str, ServiceBinding])
_ACTIVITY_TEMPLATES = TypeAdapter(dict[str, ActivityTemplate])
_NODE_PRIORITIES = TypeAdapter(dict[str, WorkItemPriority])
_MAIL_BINDINGS = TypeAdapter(dict[str, MailBinding])
_TIME_CONSTRAINTS = TypeAdapter(dict[str, TimeConstraint])
_ESCALATION_POLICIES = TypeAdapter(dict[str, EscalationPolicy])
_VALUE_CLASSES = TypeAdapter(dict[str, ValueClass])


def _extension_part[T](
    adapter: TypeAdapter[T], model: Mapping[str, object], section: str, default: object
) -> T:
    """Read one part of the ``procworks:model`` extension, refusing a type error.

    The extension is JSON a person may have edited by hand. A value of the
    wrong type (``"abc"``, ``1.5`` or ``1e400`` for an integer setting, an
    entry that is no object) used to escape as a pydantic error -- a 500 of
    the import. It is now a :class:`BpmnError` like any other damaged
    extension, naming where the problem is; nothing is imported.

    :param adapter: the type of the part (one of the ``_*`` adapters above).
    :param model: the parsed extension (:func:`_procworks_model_of`).
    :param section: the key of the part, e.g. ``"service_bindings"``.
    :param default: the value of an absent part (empty list or dict).
    :returns: the validated part.
    :raises BpmnError: ``BPMN.bad-extension`` with ``params.section`` and
        ``params.location`` (the path inside the part, dot-separated, of the
        first error -- e.g. ``act_1.retry_backoff_ms``).
    """

    value = model.get(section)
    try:
        return adapter.validate_python(default if value is None else value)
    except ValidationError as exc:
        first = exc.errors()[0]
        location = ".".join(str(part) for part in first["loc"]) or section
        raise BpmnError(
            f"procworks:model payload: '{section}' has an invalid value at "
            f"'{location}': {first['msg']}",
            code="BPMN.bad-extension",
            params={"section": section, "location": location},
        ) from exc

#: BPMN 2.0 semantic model namespace (OMG / ISO 19510).
BPMN_NS = "http://www.omg.org/spec/BPMN/20100524/MODEL"
#: BPMN diagram interchange namespaces (shapes, edges, geometry).
BPMNDI_NS = "http://www.omg.org/spec/BPMN/20100524/DI"
DC_NS = "http://www.omg.org/spec/DD/20100524/DC"
DI_NS = "http://www.omg.org/spec/DD/20100524/DI"
#: XML Schema instance namespace (for conditionExpression xsi:type).
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
XML_NS = "http://www.w3.org/XML/1998/namespace"
#: ProcWorks extension namespace, used to round-trip the structured XOR branch
#: partition (K7) -- which standard BPMN cannot express -- via extensionElements.
PROCWORKS_NS = "https://procworks/bpmn/ext"
#: Target namespace of exported definitions.
TARGET_NS = "https://procworks/bpmn"


class BpmnError(ValueError):
    """Raised when a BPMN document cannot be mapped onto the checked subset.

    ``str(exc)`` stays the technical English message. ``code``/``params`` let
    the web client explain the refusal in German instead of showing
    "unsupported BPMN element 'inclusiveGateway'" raw.
    """

    def __init__(
        self, message: str, *, code: str = "BPMN.invalid", params: dict[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.params = params or {}


# --- export --------------------------------------------------------------

#: Internal node type -> BPMN element local name (split and join collapse onto
#: the same gateway element; the role is reconstructed from the degree).
_EXPORT_TAG: dict[NodeType, str] = {
    NodeType.START: "startEvent",
    NodeType.END: "endEvent",
    NodeType.ACTIVITY: "task",
    NodeType.SUBPROCESS: "callActivity",
    NodeType.AND_SPLIT: "parallelGateway",
    NodeType.AND_JOIN: "parallelGateway",
    NodeType.XOR_SPLIT: "exclusiveGateway",
    NodeType.XOR_JOIN: "exclusiveGateway",
    NodeType.LOOP_START: "exclusiveGateway",
    NodeType.LOOP_END: "exclusiveGateway",
}


def export_bpmn(schema: ProcessSchema) -> str:
    """Serialise a schema to semantic BPMN 2.0 XML *with* a drawn diagram.

    A ``SUBPROCESS`` node is exported as ``bpmn:callActivity`` (its bound target
    schema id as ``calledElement``); the I/O mapping is not carried by BPMN.

    A loop (K6) exports as the canonical gateway pattern: LOOP_START/LOOP_END
    become an ``exclusiveGateway`` pair and the -- internally never stored --
    loop-back edge is emitted as an extra ``sequenceFlow`` from the end to the
    start gateway, carrying the derived repeat predicate as its
    ``conditionExpression`` (the exit flow stays uncaptioned: on re-import the
    back flow is dropped, and only edges leaving an XOR split may carry a
    caption). The structured ``LoopDecision`` itself round-trips through the
    ProcWorks extension (stage S3).

    Three things the export carries beyond the bare control flow, because a
    foreign tool is otherwise handed a document it cannot draw and a re-import
    loses half the model:

    * **Lanes** -- one ``bpmn:lane`` per distinct staff rule, named by
      :func:`~procworks.model.staff_rule_text`, so the document shows who does
      what. Lanes are pure presentation; on import they are ignored and the
      staff rules come back from the ProcWorks extension.
    * **Diagram interchange** -- a ``bpmndi:BPMNDiagram`` with a shape per node,
      an edge per flow and a band per lane (see :func:`_export_diagram`).
    * **The staffing and annotation layers** in the ProcWorks extension, so the
      round-trip keeps the staff rules, the organisation they resolve against,
      forms, times, priorities, escalations and mail bindings.

    The element order follows the BPMN XSD sequence of ``tProcess``
    (extensionElements, laneSet, flow elements), so a strict validator accepts
    the document.
    """

    ET.register_namespace("bpmn", BPMN_NS)
    ET.register_namespace("bpmndi", BPMNDI_NS)
    ET.register_namespace("dc", DC_NS)
    ET.register_namespace("di", DI_NS)
    ET.register_namespace("xsi", XSI_NS)
    ET.register_namespace("procworks", PROCWORKS_NS)
    definitions = ET.Element(
        f"{{{BPMN_NS}}}definitions",
        {"id": f"defs_{schema.id}", "targetNamespace": TARGET_NS},
    )
    process = ET.SubElement(
        definitions,
        f"{{{BPMN_NS}}}process",
        {"id": schema.id, "name": schema.name, "isExecutable": "true"},
    )
    # 1. extensionElements, 2. laneSet, 3. flow elements -- the XSD order.
    _export_procworks_model(process, schema)
    lanes = _export_lanes(process, schema)
    for node in schema.nodes.values():
        attrib = {"id": node.id}
        if node.label:
            attrib["name"] = node.label
        if node.type is NodeType.SUBPROCESS:
            binding = schema.sub_process_bindings.get(node.id)
            if binding is not None:
                attrib["calledElement"] = binding.target_schema_id
        ET.SubElement(process, f"{{{BPMN_NS}}}{_EXPORT_TAG[node.type]}", attrib)
    control_edges = [e for e in schema.edges if e.type is EdgeType.CONTROL]
    flows: list[tuple[str, str, str]] = []  # (flow id, source, target)
    for index, edge in enumerate(control_edges, start=1):
        flow_id = f"flow_{index}"
        flow = ET.SubElement(
            process,
            f"{{{BPMN_NS}}}sequenceFlow",
            {"id": flow_id, "sourceRef": edge.source, "targetRef": edge.target},
        )
        flows.append((flow_id, edge.source, edge.target))
        if edge.condition:
            _condition_expression(flow, edge.condition)
    flows.extend(_export_loop_back_flows(process, schema))
    _export_diagram(definitions, schema, flows, lanes)
    ET.indent(definitions)
    return ET.tostring(definitions, encoding="unicode", xml_declaration=True)


def _lane_key(schema: ProcessSchema, node_id: str) -> str | None:
    """Lane a node belongs to: its staff rule's canonical form, or ``None``.

    Nodes without a staff rule (events, gateways, automatic steps) belong to no
    lane -- BPMN permits that, and inventing a catch-all lane would claim an
    assignment the model does not make.
    """

    rule = schema.staff_rules.get(node_id)
    return None if rule is None else rule.model_dump_json()


def _export_lanes(process: ET.Element, schema: ProcessSchema) -> list[tuple[str, str, list[str]]]:
    """Emit one ``bpmn:lane`` per distinct staff rule; return the lane model.

    The order is the order in which the rules first appear along the node
    order, so the lanes read like the process. Returns ``(lane id, name, node
    ids)`` triples for the diagram; an empty list when the model assigns nobody
    (then no ``laneSet`` is written at all).
    """

    order: list[str] = []
    members: dict[str, list[str]] = {}
    names: dict[str, str] = {}
    for node_id in schema.nodes:
        key = _lane_key(schema, node_id)
        if key is None:
            continue
        if key not in members:
            order.append(key)
            members[key] = []
            names[key] = staff_rule_text(schema.staff_rules[node_id], schema)
        members[key].append(node_id)
    if not order:
        return []
    lane_set = ET.SubElement(
        process, f"{{{BPMN_NS}}}laneSet", {"id": f"lanes_{schema.id}"}
    )
    lanes: list[tuple[str, str, list[str]]] = []
    for index, key in enumerate(order, start=1):
        lane_id = f"lane_{index}"
        lane = ET.SubElement(
            lane_set, f"{{{BPMN_NS}}}lane", {"id": lane_id, "name": names[key]}
        )
        for node_id in members[key]:
            ref = ET.SubElement(lane, f"{{{BPMN_NS}}}flowNodeRef")
            ref.text = node_id
        lanes.append((lane_id, names[key], members[key]))
    return lanes


def _export_loop_back_flows(
    process: ET.Element, schema: ProcessSchema
) -> list[tuple[str, str, str]]:
    """Emit the canonical loop-back sequenceFlow per loop pair (K6, S3).

    The back edge is never stored internally (the graph stays acyclic); in the
    interchange document it is what makes the exported gateway pair a real
    BPMN REPEAT-UNTIL loop. It carries the derived repeat predicate as caption
    so foreign tools and readers see the condition; on re-import the flow is
    recognised structurally and dropped again (:func:`_split_loop_back_flows`).

    Returns the emitted ``(flow id, source, target)`` triples so the diagram can
    draw them (they are routed backwards, below the nodes).
    """

    emitted: list[tuple[str, str, str]] = []
    starts = [
        nid for nid, n in schema.nodes.items() if n.type is NodeType.LOOP_START
    ]
    successors = control_successors(schema)
    for index, start_id in enumerate(sorted(starts), start=1):
        try:
            end_id, _body = loop_block(schema, start_id, successors)
        except ValueError:  # pragma: no cover - K6a guards released schemas
            continue
        emitted.append((f"loopflow_{index}", end_id, start_id))
        flow = ET.SubElement(
            process,
            f"{{{BPMN_NS}}}sequenceFlow",
            {
                "id": f"loopflow_{index}",
                "sourceRef": end_id,
                "targetRef": start_id,
            },
        )
        decision = schema.loop_decisions.get(end_id)
        if decision is None:  # pragma: no cover - K6b guards released schemas
            continue
        element = schema.data_elements.get(decision.discriminator)
        caption = loop_condition_text(
            element.name if element is not None else decision.discriminator,
            decision,
        )
        _condition_expression(flow, caption)
    return emitted


def _condition_expression(flow: ET.Element, text: str) -> None:
    """Attach a ``bpmn:conditionExpression`` carrying *text* to a sequence flow.

    The one place that writes a flow condition -- for the XOR branch captions
    as well as for the derived loop-back predicate -- so both are typed the same
    way (``xsi:type="bpmn:tFormalExpression"``) and the import reads them back
    through the same :func:`_condition_of`.

    :param flow: the ``bpmn:sequenceFlow`` element to extend
    :param text: the caption, stored verbatim as the element text
    """

    condition = ET.SubElement(
        flow,
        f"{{{BPMN_NS}}}conditionExpression",
        {f"{{{XSI_NS}}}type": "bpmn:tFormalExpression"},
    )
    condition.text = text


def _export_procworks_model(process: ET.Element, schema: ProcessSchema) -> None:
    """Round-trip everything BPMN cannot express (data, staffing, annotations).

    Standard BPMN only carries control flow; the structured XOR partition (K7),
    the loop decisions (K6) and the typed discriminators live in a ProcWorks
    extension so an exported document re-imports to the very same,
    still-correct schema.

    **Staffing travels with it**: the
    staff rules *and* the organisation they resolve against. Rules alone would
    not survive -- the validating import would reject them under Z1/Z2 because
    the target has no matching roles, units or agents. The organisation is
    therefore embedded as the imported schema's own master data; the id of a
    shared model travels only as a hint (``org_model_id``), never as a link,
    because the importing installation need not know that model.

    Deliberately **not** carried: ``sub_process_bindings`` and
    ``follow_up_links``. They reference *other schemas* by id, which the
    importing installation generally does not have -- a dangling reference would
    fail validation and cost the whole import.

    Everything else a model holds is carried, so importing an export yields
    the same model. A new part of the model is added here and in
    :func:`import_bpmn`.
    """

    sync_edges = [e for e in schema.edges if e.type is EdgeType.SYNC]
    payload: dict[str, object] = {
        "data_elements": [e.model_dump(mode="json") for e in schema.data_elements.values()],
        "data_accesses": [a.model_dump(mode="json") for a in schema.data_accesses],
        "xor_decisions": _dump_mapping(schema.xor_decisions),
        "loop_decisions": _dump_mapping(schema.loop_decisions),
        # K4 sync edges are no BPMN sequence flows (ordering-only); they
        # round-trip through the extension like the structured decisions.
        "sync_edges": [
            {"source": e.source, "target": e.target} for e in sync_edges
        ],
        "forms": _dump_mapping(schema.forms),
        "connectors": _dump_mapping(schema.connectors),
        "staff_rules": _dump_mapping(schema.staff_rules),
        "org_model": (
            schema.org_model.model_dump(mode="json")
            if (schema.org_model.roles or schema.org_model.org_units or schema.org_model.agents)
            else None
        ),
        "org_model_id": schema.org_model_id,
        "service_bindings": _dump_mapping(schema.service_bindings),
        "activity_templates": _dump_mapping(schema.activity_templates),
        "node_priorities": _dump_mapping(schema.node_priorities),
        "mail_bindings": _dump_mapping(schema.mail_bindings),
        "time_constraints": _dump_mapping(schema.time_constraints),
        "escalation_policies": _dump_mapping(schema.escalation_policies),
        "value_classes": {
            node.id: node.value_class.value
            for node in schema.nodes.values()
            if node.value_class is not None
        },
        "deadline_seconds": schema.deadline_seconds,
        "is_library_subprocess": schema.is_library_subprocess,
        # Presentation, but lost otherwise: which elements name an instance.
        "display_fields": list(schema.display_fields),
    }
    # Empty layers are left out entirely; a pure control-flow model therefore
    # stays a plain BPMN document without any extension element.
    payload = {key: value for key, value in payload.items() if value}
    if not payload:
        return
    extensions = ET.SubElement(process, f"{{{BPMN_NS}}}extensionElements")
    model = ET.SubElement(extensions, f"{{{PROCWORKS_NS}}}model")
    model.text = json.dumps(payload)


def _dump_mapping(mapping: Mapping[str, BaseModel]) -> dict[str, object]:
    """JSON-ready copy of an id-keyed model layer for the ProcWorks extension.

    Keeps the key order of the schema (so the same schema always exports the
    same bytes) and dumps each value in JSON mode -- the form the import's
    type adapters read back.

    :param mapping: e.g. ``schema.forms`` (node id -> ``Form``)
    :returns: key -> ``model_dump(mode="json")``; empty for an empty layer, which
        :func:`_export_procworks_model` then leaves out entirely
    """

    return {key: value.model_dump(mode="json") for key, value in mapping.items()}


# --- diagram interchange (BPMNDI) ----------------------------------------
#
# A BPMN document without diagram interchange is semantically complete but
# *invisible*: foreign tools open it and show an empty canvas. The layout below is deliberately
# simple and deterministic -- the same schema always yields the same picture -- and it is
# presentation only: nothing here ever reaches the model, and the import ignores the whole diagram.

#: Shape size per node type, in the proportions BPMN tools expect.
_SHAPE_SIZE: dict[NodeType, tuple[int, int]] = {
    NodeType.START: (36, 36),
    NodeType.END: (36, 36),
    NodeType.ACTIVITY: (120, 70),
    NodeType.SUBPROCESS: (120, 70),
    NodeType.AND_SPLIT: (50, 50),
    NodeType.AND_JOIN: (50, 50),
    NodeType.XOR_SPLIT: (50, 50),
    NodeType.XOR_JOIN: (50, 50),
    NodeType.LOOP_START: (50, 50),
    NodeType.LOOP_END: (50, 50),
}
#: Width of the lane label strip, horizontal step per layer, vertical step per
#: row, and the outer margin -- all in the BPMN coordinate unit (px).
_LANE_LABEL_W = 30
_COL_W = 180
_ROW_H = 100
_MARGIN = 40


def _layer_of(schema: ProcessSchema) -> dict[str, int]:
    """Longest-path layering of the control flow (the x position of each node).

    The stored graph is acyclic (a loop's back edge is derived, never stored),
    so a topological pass suffices. A node that is not reachable from START --
    which a valid schema does not have, but a defensive layout must survive --
    keeps layer 0.
    """

    successors: dict[str, list[str]] = {nid: [] for nid in schema.nodes}
    indegree = {nid: 0 for nid in schema.nodes}
    for edge in schema.edges:
        if edge.type is not EdgeType.CONTROL:
            continue  # SYNC edges are ordering-only and are not drawn
        successors[edge.source].append(edge.target)
        indegree[edge.target] += 1
    layer = {nid: 0 for nid in schema.nodes}
    queue = [nid for nid, deg in indegree.items() if deg == 0]
    while queue:
        current = queue.pop(0)
        for target in successors[current]:
            layer[target] = max(layer[target], layer[current] + 1)
            indegree[target] -= 1
            if indegree[target] == 0:
                queue.append(target)
    return layer


def _band_of(
    schema: ProcessSchema, lanes: list[tuple[str, str, list[str]]], layer: dict[str, int]
) -> dict[str, int]:
    """Assign every node the band (lane row) it is *drawn* in.

    Nodes with a staff rule belong to their lane. Events, gateways and automatic
    steps carry no assignment -- they inherit the band of the step they follow
    (or, at the start of the process, of the step they lead to), which is how a
    BPMN diagram is drawn by hand. Without this the spine zigzagged between a
    separate band and the lanes on every second node.

    The laneSet itself stays untouched by this: a lane claims only the steps the
    model really assigns. This is geometry, not a statement about who works.
    """

    band = {
        node_id: index
        for index, (_lane_id, _name, members) in enumerate(lanes)
        for node_id in members
    }
    if not lanes:
        return dict.fromkeys(schema.nodes, 0)
    successors = control_successors(schema)
    predecessors: dict[str, list[str]] = {}
    for source, targets in successors.items():
        for target in targets:
            predecessors.setdefault(target, []).append(source)
    by_layer = sorted(schema.nodes, key=lambda n: (layer[n], n))
    for node_id in by_layer:  # forwards: inherit from an earlier step
        if node_id in band:
            continue
        candidates = [
            band[source] for source in predecessors.get(node_id, []) if source in band
        ]
        if candidates:
            band[node_id] = min(candidates)
    for node_id in reversed(by_layer):  # backwards: START and its like
        if node_id in band:
            continue
        candidates = [
            band[target] for target in successors[node_id] if target in band
        ]
        band[node_id] = min(candidates) if candidates else 0
    return band


def _place_nodes(
    schema: ProcessSchema, lanes: list[tuple[str, str, list[str]]]
) -> tuple[dict[str, tuple[float, float]], list[tuple[str, float, float]], float, float]:
    """Assign every node a centre point, grouped into lane bands.

    The layer gives the column, the band gives the lane, and within a band a node
    takes the first row whose column is still free -- so parallel branches stack
    instead of overlapping while the spine stays on one line.

    :returns: ``(centre per node, (lane id, y, height) per lane, width, height)``
    """

    layer = _layer_of(schema)
    columns = max(layer.values(), default=0) + 1
    band = _band_of(schema, lanes, layer)
    band_count = max(band.values(), default=0) + 1

    centres: dict[str, tuple[float, float]] = {}
    lane_boxes: list[tuple[str, float, float]] = []
    y = float(_MARGIN)
    members: list[list[str]] = [[] for _ in range(band_count)]
    for node_id in sorted(schema.nodes, key=lambda n: (layer[n], n)):
        members[band[node_id]].append(node_id)
    for index in range(band_count):
        filled: dict[int, int] = {}  # column -> rows taken, always from the top
        rows = 1
        for node_id in members[index]:
            column = layer[node_id]
            row = filled.get(column, 0)
            filled[column] = row + 1
            rows = max(rows, row + 1)
            centres[node_id] = (
                _MARGIN + _LANE_LABEL_W + _COL_W * column + _COL_W / 2,
                y + _ROW_H * row + _ROW_H / 2,
            )
        height = _ROW_H * rows
        if index < len(lanes):
            lane_boxes.append((lanes[index][0], y, height))
        y += height
    width = _MARGIN + _LANE_LABEL_W + _COL_W * columns + _MARGIN
    return centres, lane_boxes, width, y


def _bounds(parent: ET.Element, x: float, y: float, w: float, h: float) -> None:
    """Append a ``dc:Bounds`` child with integer-rounded geometry."""

    ET.SubElement(
        parent,
        f"{{{DC_NS}}}Bounds",
        {"x": f"{x:.0f}", "y": f"{y:.0f}", "width": f"{w:.0f}", "height": f"{h:.0f}"},
    )


def _waypoint(parent: ET.Element, x: float, y: float) -> None:
    """Append a ``di:waypoint`` to a ``BPMNEdge``."""

    ET.SubElement(parent, f"{{{DI_NS}}}waypoint", {"x": f"{x:.0f}", "y": f"{y:.0f}"})


def _route(
    source: tuple[float, float, int, int],
    target: tuple[float, float, int, int],
    floor: float,
) -> list[tuple[float, float]]:
    """Orthogonal waypoints between two shapes (centre + size each).

    Forward flows leave the source on the right and enter the target on the
    left, with one vertical jog in between when the rows differ. A **backward**
    flow -- only the derived loop-back edge is one -- is routed below everything
    (``floor``), which is how a REPEAT-UNTIL loop is drawn by hand as well.
    """

    sx, sy, sw, sh = source
    tx, ty, tw, th = target
    if tx > sx:
        start, end = (sx + sw / 2, sy), (tx - tw / 2, ty)
        if abs(sy - ty) < 1:
            return [start, end]
        middle = (start[0] + end[0]) / 2
        return [start, (middle, sy), (middle, ty), end]
    low = floor + _ROW_H / 2
    return [(sx, sy + sh / 2), (sx, low), (tx, low), (tx, ty + th / 2)]


def _export_diagram(
    definitions: ET.Element,
    schema: ProcessSchema,
    flows: list[tuple[str, str, str]],
    lanes: list[tuple[str, str, list[str]]],
) -> None:
    """Emit the ``bpmndi:BPMNDiagram`` for the exported process.

    One shape per node, one band per lane and one edge per sequence flow
    (including the derived loop-back flows, so a loop is visible as such).
    """

    centres, lane_boxes, width, height = _place_nodes(schema, lanes)
    diagram = ET.SubElement(
        definitions, f"{{{BPMNDI_NS}}}BPMNDiagram", {"id": f"diagram_{schema.id}"}
    )
    plane = ET.SubElement(
        diagram,
        f"{{{BPMNDI_NS}}}BPMNPlane",
        {"id": f"plane_{schema.id}", "bpmnElement": schema.id},
    )
    for lane_id, y, lane_height in lane_boxes:
        shape = ET.SubElement(
            plane,
            f"{{{BPMNDI_NS}}}BPMNShape",
            {"id": f"shape_{lane_id}", "bpmnElement": lane_id, "isHorizontal": "true"},
        )
        _bounds(shape, _MARGIN, y, width - 2 * _MARGIN, lane_height)
    for node_id, node in schema.nodes.items():
        cx, cy = centres[node_id]
        w, h = _SHAPE_SIZE[node.type]
        shape = ET.SubElement(
            plane,
            f"{{{BPMNDI_NS}}}BPMNShape",
            {"id": f"shape_{node_id}", "bpmnElement": node_id},
        )
        _bounds(shape, cx - w / 2, cy - h / 2, w, h)
    for flow_id, source_id, target_id in flows:
        source_node, target_node = schema.nodes[source_id], schema.nodes[target_id]
        edge = ET.SubElement(
            plane,
            f"{{{BPMNDI_NS}}}BPMNEdge",
            {"id": f"edge_{flow_id}", "bpmnElement": flow_id},
        )
        points = _route(
            (*centres[source_id], *_SHAPE_SIZE[source_node.type]),
            (*centres[target_id], *_SHAPE_SIZE[target_node.type]),
            height,
        )
        for x, y in points:
            _waypoint(edge, x, y)


# --- import --------------------------------------------------------------

#: BPMN flow-node local names that map onto an ACTIVITY.
_ACTIVITY_TAGS = frozenset(
    {
        "task",
        "userTask",
        "serviceTask",
        "manualTask",
        "scriptTask",
        "businessRuleTask",
        "sendTask",
        "receiveTask",
    }
)
#: BPMN gateway local names whose split/join role is inferred from the degree.
_GATEWAY_TAGS = frozenset({"parallelGateway", "exclusiveGateway"})
#: The two events of the subset; what kind of event is refused, see
#: :func:`_refuse_flow_details`.
_EVENT_TAGS = frozenset({"startEvent", "endEvent"})
#: Non-flow metadata elements that are ignored on import.
_IGNORED_TAGS = frozenset(
    {
        "documentation",
        "extensionElements",
        "laneSet",
        "ioSpecification",
        "property",
        "dataObject",
        "dataObjectReference",
        "textAnnotation",
        "association",
        "group",
    }
)

#: What a step, event, gateway or flow may contain without saying anything
#: about the order of work: documentation, back references to the flows
#: (``sourceRef``/``targetRef`` are what counts), data in and out, who might do
#: it, how the form is drawn, and what a script contains. Everything else BPMN
#: defines there -- repetition, several executions, the kinds of events -- does
#: (:func:`_refuse_flow_details`). A new entry needs that argument.
_DETAILS_WITHOUT_FLOW = frozenset(
    {
        "documentation",
        "extensionElements",
        "auditing",
        "monitoring",
        "categoryValueRef",
        "incoming",
        "outgoing",
        "property",
        "ioSpecification",
        "dataInput",
        "dataOutput",
        "inputSet",
        "outputSet",
        "dataInputAssociation",
        "dataOutputAssociation",
        "resourceRole",
        "performer",
        "humanPerformer",
        "potentialOwner",
        "rendering",
        "script",
        "conditionExpression",
    }
)
#: Attributes of a step that change when or how often it runs -> the values
#: that leave it an ordinary step (compared in lower case, without blanks).
#: Absent and empty mean the default of BPMN, which is such a value. A quantity
#: is a number: every way XML writes the 1 counts (``01``, ``+1``).
_PLAIN_STEP_VALUES: dict[str, re.Pattern[str]] = {
    "isForCompensation": re.compile(r"(false|0)?"),
    "startQuantity": re.compile(r"(\+?0*1)?"),
    "completionQuantity": re.compile(r"(\+?0*1)?"),
    "instantiate": re.compile(r"(false|0)?"),
}


def _localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find_process(root: ET.Element) -> ET.Element:
    for child in root.iter():
        if _localname(child.tag) == "process":
            return child
    raise BpmnError("no <process> element found in the BPMN document", code="BPMN.no-process")


def _condition_of(flow: ET.Element) -> str | None:
    for child in flow:
        if _localname(child.tag) == "conditionExpression":
            text = (child.text or "").strip()
            return text or None
    return None


def _unsupported_detail(element: str, step: str) -> BpmnError:
    """The refusal of something a step, event or flow states.

    :param element: name of the element or attribute as BPMN spells it; the
        client words the known ones (``bpmnElementName``).
    :param step: label of the step or event it stands at, its id when unnamed;
        for a flow the one the flow leaves.
    :returns: the error, ``BPMN.unsupported`` with ``params`` ``element`` and
        ``step`` -- an unsupported element of the process itself has no
        ``step``.
    """

    return BpmnError(
        f"'{element}' at '{step}' changes the flow and cannot be mapped",
        code="BPMN.unsupported",
        params={"element": element, "step": step},
    )


def _is_foreign(child: ET.Element, parent: ET.Element) -> bool:
    """Whether ``child`` belongs to another vocabulary than BPMN.

    :param child: an element inside ``parent``.
    :param parent: a BPMN element as the import accepted it. Its namespace
        counts as BPMN: elements are recognised by their local name, so older
        documents and those without a namespace are read as well.
    :returns: ``True`` only for a namespace that is neither of the two.
    """

    if not child.tag.startswith("{"):
        return False
    namespace = child.tag[1:].partition("}")[0]
    return namespace != BPMN_NS and not parent.tag.startswith(f"{{{namespace}}}")


def _refuse_flow_details(element: ET.Element, step: str) -> None:
    """Refuse what a node or flow states about the flow beyond its own kind.

    The model knows a step that runs once each time it is reached, a start by
    whoever starts the instance, and an end reached when all work is done. A
    repetition or several executions at a step, a kind of event (timer,
    message, terminate, ...) or a step that runs only as compensation says
    something else; the import names it instead of building the ordinary step.

    Skipped is what does not touch the flow (``_DETAILS_WITHOUT_FLOW``) and
    every element of another vocabulary: extensions of other tools describe
    the operation there. Anything unknown *within* BPMN is refused, as for the
    children of the process (:func:`_read_flow_elements`).

    ``gatewayDirection`` is not read on purpose: it describes the arrows, and
    they alone decide how a gateway works.

    :param element: a flow node or ``sequenceFlow`` of the process.
    :param step: how the refusal names it (:func:`_unsupported_detail`).
    :raises BpmnError: ``BPMN.unsupported`` for the first such statement,
        attributes before children.
    """

    if _localname(element.tag) in _ACTIVITY_TAGS:
        for attribute, plain in _PLAIN_STEP_VALUES.items():
            if not plain.fullmatch((element.get(attribute) or "").strip().lower()):
                raise _unsupported_detail(attribute, step)
    for child in element:
        local = _localname(child.tag)
        if local not in _DETAILS_WITHOUT_FLOW and not _is_foreign(child, element):
            raise _unsupported_detail(local, step)


def _condition_is_elsewhere(flow: ET.Element) -> bool:
    """Whether a flow has a condition that its text does not give.

    :param flow: a ``sequenceFlow``.
    :returns: ``True`` if the condition stands in an attribute of another
        vocabulary (a script file, for instance), in or behind a nested
        element, or in a second ``conditionExpression``. An empty expression
        states nothing: ``False`` -- also with attributes that only tell a
        parser how to read it (``xml:space``, ``xsi:type``) and with
        documentation or an empty ``extensionElements`` in it.
    """

    conditions = [c for c in flow if _localname(c.tag) == "conditionExpression"]
    if len(conditions) > 1:
        return True
    for condition in conditions:
        if any((part.tail or "").strip() for part in condition):
            return True
        if (condition.text or "").strip():
            continue
        for name in condition.keys():
            if name.startswith("{") and name[1:].partition("}")[0] not in (XML_NS, XSI_NS):
                return True
        for part in condition:
            kind = _localname(part.tag)
            says_nothing = not (len(part) or part.keys() or (part.text or "").strip())
            if kind != "documentation" and not (kind == "extensionElements" and says_nothing):
                return True
    return False


def _refuse_unread_routing(process: ET.Element, decided: Container[str]) -> None:
    """Refuse a choice of the way that the import would not take over.

    Which flow is taken is read from the text of its condition or from the
    ProcWorks extension. Three things say more than that:

    * a condition that is not written as the text of the flow
      (:func:`_condition_is_elsewhere`) -- the flow would count as
      unconditional;
    * a step with several flows where one is the ``default`` or has an empty
      condition: only some of them are meant to run, while several
      unconditional flows run all at once;
    * an exclusive gateway whose ``default`` is a branch for listed values
      (``x in [...]``) although "every other value" is a branch of its own.

    A ``default`` that agrees with the conditions needs no mention: thresholds
    and yes/no conditions cover every value, or the split is refused.

    :param process: the ``<process>`` element of the document.
    :param decided: the gateways the extension decides. There the conditions
        and the ``default`` are captions, the extension is what counts.
    :raises BpmnError: ``BPMN.unsupported`` with ``element``
        ``conditionExpression`` or ``default``, for the first flow in the
        order of the document.
    """

    nodes = {i: c for c in process if (i := c.get("id")) and _is_flow_node(c)}
    outgoing: dict[str, int] = {}
    flows = [c for c in process if _localname(c.tag) == "sequenceFlow"]
    for flow in flows:
        source = flow.get("sourceRef", "")
        outgoing[source] = outgoing.get(source, 0) + 1
    for flow in flows:
        source = flow.get("sourceRef", "")
        if source in decided:
            continue
        node = nodes[source]
        kind = _localname(node.tag)
        step = node.get("name") or source
        condition = _condition_of(flow)
        splits = kind not in _GATEWAY_TAGS and outgoing[source] > 1
        empty = condition is None and any(
            _localname(c.tag) == "conditionExpression" for c in flow
        )
        if _condition_is_elsewhere(flow) or (splits and empty):
            raise _unsupported_detail("conditionExpression", step)
        if not node.get("default"):
            continue
        parsed = _parse_condition(condition) if condition else None
        if (splits and kind in _ACTIVITY_TAGS) or (
            kind == "exclusiveGateway"
            and node.get("default") == flow.get("id")
            and parsed is not None
            and "values" in parsed[2]
        ):
            raise _unsupported_detail("default", step)


def _is_flow_node(element: ET.Element) -> bool:
    """Whether an element of the process is a step, gateway or event we map."""

    local = _localname(element.tag)
    return local in _ACTIVITY_TAGS or local in _GATEWAY_TAGS or local in _EVENT_TAGS


def _procworks_model_of(process: ET.Element) -> dict[str, object]:
    """Parse the ProcWorks data-layer extension (elements, accesses, K7).

    :param process: the ``<process>`` element of the document.
    :returns: the payload of the first ``model`` element; empty without one.
    :raises BpmnError: ``BPMN.bad-extension`` for a payload that is no JSON
        object -- also for JSON nested deeper than the parser follows.
    """

    for descendant in process.iter():
        if _localname(descendant.tag) == "model":
            text = (descendant.text or "").strip()
            if not text:
                return {}
            try:
                parsed = json.loads(text)
            except (ValueError, RecursionError) as exc:
                raise BpmnError(
                    f"invalid procworks:model payload: {exc}", code="BPMN.bad-extension"
                ) from exc
            if not isinstance(parsed, dict):
                raise BpmnError(
                    "procworks:model payload must be an object", code="BPMN.bad-extension"
                )
            return parsed
    return {}


#: Most flow nodes (steps, gateways, events) of one imported process. Far
#: beyond any model a person reads: a process of this size is split into
#: sub-processes long before.
MAX_IMPORT_NODES = 5_000
#: Most sequence flows of one imported process. A block-structured process has
#: at most about two flows per node.
MAX_IMPORT_FLOWS = 2 * MAX_IMPORT_NODES


def _refuse_oversized_process(nodes: int, flows: int) -> None:
    """Refuse a process larger than the import maps and validates.

    Together with the limit on the request body this bounds the work of one
    import, whatever the document describes. Counted is what the document
    itself contains, before gateways are added for implicit splits.

    :param nodes: number of flow nodes read.
    :param flows: number of sequence flows read.
    :raises BpmnError: ``BPMN.too-large`` with ``params`` ``kind`` (``nodes``
        or ``flows``), ``count`` and ``limit``; the nodes are checked first.
    """

    for kind, count, limit in (
        ("nodes", nodes, MAX_IMPORT_NODES),
        ("flows", flows, MAX_IMPORT_FLOWS),
    ):
        if count > limit:
            raise BpmnError(
                f"the process has {count} {kind}; the import accepts at most {limit}",
                code="BPMN.too-large",
                params={"kind": kind, "count": str(count), "limit": str(limit)},
            )


class _PrologueRead(Exception):
    """Ends the scan of :func:`_refuse_document_type` at the root element."""


def _refuse_document_type(xml: str) -> None:
    """Refuse a document that declares a document type (``<!DOCTYPE``).

    BPMN is described by a schema, no BPMN document needs a document type
    declaration -- and entities can be declared nowhere else. So the import
    knows only the five entities XML itself defines and character references;
    a document means the same whichever XML library reads it.

    Read by the XML parser itself, not searched in the text: ``<!DOCTYPE`` in
    a comment or a label is ordinary content. Only the part before the root
    element is read, because the declaration can stand nowhere else.

    :param xml: the document as received.
    :raises BpmnError: ``BPMN.dtd-not-allowed``, at the start of the
        declaration -- nothing it contains has been read by then.

    Edge case: text that is no XML passes here; :func:`import_bpmn` reports
    it as ``BPMN.invalid-xml``.
    """

    def refuse(*_declaration: object) -> None:
        raise BpmnError(
            "the document declares a document type (DOCTYPE); BPMN needs none",
            code="BPMN.dtd-not-allowed",
        )

    def stop(*_element: object) -> None:
        raise _PrologueRead

    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = refuse
    parser.StartElementHandler = stop
    try:
        parser.Parse(xml, True)
    except (_PrologueRead, expat.ExpatError):
        return


def import_bpmn(
    xml: str,
    *,
    schema_id: str | None = None,
    name: str | None = None,
    resolver: SchemaResolver | None = None,
) -> ProcessSchema:
    """Map a BPMN 2.0 document onto a validated block-structured schema.

    Raises ``BpmnError`` for malformed XML, a document type declaration
    (:func:`_refuse_document_type`), a process beyond the size limits
    (:func:`_refuse_oversized_process`), an id outside the profile for ids
    from outside (:func:`_usable_id`), loops that cross
    (:func:`_refuse_crossed_loops`), statements at a step, event or flow that
    change the flow and have no counterpart in the model
    (:func:`_refuse_flow_details`, :func:`_refuse_unread_routing`) or
    constructs outside the checked subset, and ``CorrectnessError`` if the
    mapped graph is not block-structured (the import is validated before it is
    returned -- no bypass).

    The id of the ``<process>`` element is judged only when it becomes the id
    of the model, i.e. without an explicit ``schema_id``.
    """

    _refuse_document_type(xml)
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise BpmnError(f"invalid BPMN XML: {exc}", code="BPMN.invalid-xml") from exc

    process = _find_process(root)
    if schema_id:
        new_id = _usable_id(schema_id, "schema")
    else:
        new_id = _usable_id(process.get("id") or "imported", "process")
    raw_nodes, flows = _read_flow_elements(process)
    _refuse_oversized_process(len(raw_nodes), len(flows))

    # Implicit splits/merges (a task with several outgoing or incoming flows)
    # become explicit gateways first -- they are ordinary BPMN, and the
    # block-structure check then sees what the document means.
    flows = _normalize_implicit_gateways(raw_nodes, flows)

    # Loop recognition must run before node-type resolution: after dropping a
    # loop-back flow both gateways have in=1/out=1, which is neither a pure
    # split nor a pure join.
    flows, back_flows = _split_loop_back_flows(raw_nodes, flows)
    loop_roles = dict.fromkeys(back_flows, NodeType.LOOP_END)
    loop_roles |= dict.fromkeys(back_flows.values(), NodeType.LOOP_START)

    nodes = _typed_nodes(raw_nodes, flows, loop_roles)

    edges = [
        ControlEdge(source=s, target=t, type=EdgeType.CONTROL, condition=c)
        for s, t, c in flows
    ]
    # Parsed once, here -- the first place that needs it (sync edges), so a
    # malformed payload is still reported at the same point of the import.
    model = _procworks_model_of(process)
    value_classes = _extension_part(_VALUE_CLASSES, model, "value_classes", {})
    _classify_nodes(nodes, value_classes)
    for order in _extension_part(_SYNC_EDGES, model, "sync_edges", []):
        edges.append(
            ControlEdge(source=order.source, target=order.target, type=EdgeType.SYNC)
        )
    data_elements: dict[str, DataElement] = {}
    for element in _extension_part(_DATA_ELEMENTS, model, "data_elements", []):
        if element.id in data_elements:
            raise _bad_id(element.id, "data_element", "duplicate")
        data_elements[element.id] = element
    data_accesses = _extension_part(_DATA_ACCESSES, model, "data_accesses", [])
    xor_decisions = _extension_part(_XOR_DECISIONS, model, "xor_decisions", {})
    loop_decisions = _extension_part(_LOOP_DECISIONS, model, "loop_decisions", {})
    _refuse_unread_routing(process, {*xor_decisions, *loop_decisions})
    # Splits the extension does not decide: read the decision from the
    # standard conditionExpression texts. Adds missing discriminator
    # elements and, where nothing writes one, a write at the step before.
    _decisions_from_conditions(nodes, flows, data_elements, data_accesses, xor_decisions)
    forms = _extension_part(_FORMS, model, "forms", {})
    connectors = _extension_part(_CONNECTORS, model, "connectors", {})
    # Staffing and the annotation layers (see _export_procworks_model). Absent
    # keys are the normal case for a foreign document and for anything exported
    # before these layers travelled -- every one of them defaults to empty.
    staff_rules = _extension_part(_STAFF_RULES, model, "staff_rules", {})
    org_model = _extension_part(_ORG_MODEL, model, "org_model", {})
    schema = ProcessSchema(
        id=new_id,
        name=name or process.get("name") or "Imported",
        nodes=nodes,
        edges=edges,
        data_elements=data_elements,
        data_accesses=data_accesses,
        xor_decisions=xor_decisions,
        loop_decisions=loop_decisions,
        forms=forms,
        connectors=connectors,
        staff_rules=staff_rules,
        # The organisation comes along as the imported schema's OWN master data
        # (org_model_id stays unset): the importing installation need not know
        # the shared model the export came from, and a dangling link would fail
        # validation. Linking it to a shared model afterwards is a normal,
        # validated operation (link_org_model). Own master data have no id
        # -- the id of the shared model stays behind like the link.
        org_model=org_model.model_copy(update={"id": None}),
        service_bindings=_extension_part(_SERVICE_BINDINGS, model, "service_bindings", {}),
        activity_templates=_extension_part(
            _ACTIVITY_TEMPLATES, model, "activity_templates", {}
        ),
        node_priorities=_extension_part(_NODE_PRIORITIES, model, "node_priorities", {}),
        mail_bindings=_extension_part(_MAIL_BINDINGS, model, "mail_bindings", {}),
        time_constraints=_extension_part(_TIME_CONSTRAINTS, model, "time_constraints", {}),
        escalation_policies=_extension_part(
            _ESCALATION_POLICIES, model, "escalation_policies", {}
        ),
        deadline_seconds=_optional_float(model.get("deadline_seconds")),
        is_library_subprocess=bool(model.get("is_library_subprocess", False)),
        display_fields=_string_list(model.get("display_fields")),
    )
    _refuse_unusable_ids(schema)
    if back_flows:
        _refuse_crossed_loops(schema, back_flows)
    return raise_if_invalid(schema, resolver)


def _refuse_crossed_loops(schema: ProcessSchema, back_flows: Mapping[str, str]) -> None:
    """Refuse a document whose back flows are not the loops of the model.

    The model does not store a back flow; it pairs the beginning and the end
    of a loop by their nesting. Where the loops of the document cross, the
    pairing would send the process back to another step than the drawing does.
    Every back flow taken out of the document therefore has to connect one of
    the pairs. Where beginnings and ends do not pair one to one the trouble is
    another one -- a loop and a branch that cross, say --, and ``validate()``
    refuses the model for it (K6).

    Together with ``validate()`` this makes the answer independent of the
    order of the flows in the document: in a nested model whose pairs are the
    removed flows, every loop has one way in, and then the recognition finds
    these same flows in any order.

    Asked before the validation: its findings would speak of the pairs of the
    model, i.e. of loops the document does not contain.

    :param schema: the mapped model, not validated yet.
    :param back_flows: loop end -> loop beginning, as drawn
        (:func:`_split_loop_back_flows`).
    :raises BpmnError: ``BPMN.crossed-loops`` for the first loop, in the order
        of the nodes, that differs. ``params``: ``from`` is the last step
        before the drawn back flow, ``to`` the first one behind its target.
    """

    drawn = {start: end for end, start in back_flows.items()}
    pairs = _paired_loops(schema)
    if len(set(pairs.values())) < len(drawn):
        return
    for start, end in pairs.items():
        if drawn[start] != end:
            raise BpmnError(
                f"the loop that goes back from '{drawn[start]}' to '{start}' crosses "
                "another one: loops must follow each other or lie inside each other",
                code="BPMN.crossed-loops",
                params={
                    "from": _step_beside(schema, drawn[start], ahead=False),
                    "to": _step_beside(schema, start, ahead=True),
                },
            )


def _paired_loops(schema: ProcessSchema) -> dict[str, str]:
    """Which LOOP_END belongs to every LOOP_START by the nesting of the model.

    The pairing of ``procworks.model.loop_block``, which K6 and the engine work
    with, for all loops at once (:class:`procworks.control_blocks.ControlBlocks`,
    the same answer for every graph).

    :param schema: the mapped model; it need not be correct.
    :returns: LOOP_START -> LOOP_END, in the order of the nodes. A LOOP_START
        without an end is absent (``K6.start-unpaired``); in an incorrect
        model two of them may have the same end (``K6.end-claimed-twice``).
    """

    # The order of the nodes matters for questions about data, not for this one.
    blocks = ControlBlocks(schema, order=())
    pairs: dict[str, str] = {}
    for node in schema.nodes.values():
        if node.type is NodeType.LOOP_START:
            try:
                pairs[node.id], _ = blocks.loop(node.id)
            except ValueError:
                continue
    return pairs


def _step_beside(schema: ProcessSchema, node_id: str, *, ahead: bool) -> str:
    """The name of the step next to a gateway, for a message.

    Gateways rarely have a name of their own, so the message names the step
    a reader finds beside them. Of several ways the smallest id is followed:
    the answer does not depend on the order of the flows.

    :param schema: the mapped model; it need not be correct.
    :param node_id: the gateway to start from.
    :param ahead: ``True`` to look along the flows, ``False`` against them.
    :returns: the label of the first node that is no gateway -- or, where the
        way ends or turns in a circle before, of the last node on it
        (:func:`procworks.validator.node_name`, never empty).
    """

    beside: dict[str, str] = {}
    for edge in schema.edges:
        if edge.type is EdgeType.CONTROL:
            here, there = (edge.source, edge.target) if ahead else (edge.target, edge.source)
            beside[here] = min(there, beside.get(here, there))
    passed: set[str] = set()
    while node_id not in passed and schema.nodes[node_id].type not in _STEP_LIKE:
        passed.add(node_id)
        node_id = beside.get(node_id, node_id)
    return node_name(schema, node_id)


#: The nodes a message names on their own; all others are gateways.
_STEP_LIKE = frozenset({NodeType.START, NodeType.END, NodeType.ACTIVITY})


def _classify_nodes(nodes: Mapping[str, Node], classes: Mapping[str, ValueClass]) -> None:
    """Give the imported steps their value-adding classification.

    Kept to what ``operations.set_value_class`` permits: only a step that
    performs work carries one.

    :param nodes: the imported nodes, changed in place.
    :param classes: node id -> classification, from the extension.
    :raises BpmnError: ``BPMN.bad-extension`` for an entry that names no such
        step.
    """

    for node_id, value_class in classes.items():
        node = nodes.get(node_id)
        if node is None or node.type is not NodeType.ACTIVITY:
            raise BpmnError(
                f"procworks:model payload: 'value_classes' names '{node_id}', "
                "which is no step of the process",
                code="BPMN.bad-extension",
                params={"section": "value_classes", "location": node_id},
            )
        node.value_class = value_class


def _usable_id(value: str, kind: str) -> str:
    """``value``, provided it fits the profile for ids from outside.

    A document is the one input that brings ids for many new objects at once;
    each of them passes here (:func:`procworks.ids.id_problem`).

    :param value: the id as the document (or the caller) names it.
    :param kind: what it identifies -- ``process``, ``schema`` (chosen by the
        caller), ``node``, ``data_element``, ``connector``,
        ``activity_template``, ``role``, ``org_unit``, ``agent`` or
        ``form_field``.
    :returns: ``value`` unchanged.
    :raises BpmnError: ``BPMN.bad-id`` (:func:`_bad_id`).
    """

    problem = id_problem(value)
    if problem is None:
        return value
    raise _bad_id(value, kind, problem)


def _bad_id(value: str, kind: str, problem: str) -> BpmnError:
    """The refusal ``BPMN.bad-id`` of an id the document names.

    :param value: the refused id.
    :param kind: what it identifies (:func:`_usable_id`), also
        ``template_parameter`` for the name of a service parameter.
    :param problem: ``empty``, ``length``, ``reserved``, ``characters``,
        ``mismatch`` for an object filed under another id than it carries, or
        ``duplicate`` for a second object of the kind under the same id.
    :returns: the error, with ``params`` ``kind``, ``id`` (shortened),
        ``problem`` and ``max``.
    """

    return BpmnError(
        f"the id {shown_id(value)!r} ({kind}) is not usable ({problem}): letters, digits, "
        f"'_', '-' and '.' are allowed, at most {MAX_ID_LENGTH} characters",
        code="BPMN.bad-id",
        params={
            "kind": kind,
            "id": shown_id(value),
            "problem": problem,
            "max": str(MAX_ID_LENGTH),
        },
    )


def _refuse_unusable_ids(schema: ProcessSchema) -> None:
    """Judge every id the ``procworks:model`` extension brought into ``schema``.

    The ids of the process and its flow nodes are judged where they are read.
    What remains comes from the extension, and the import takes no more than
    the operation that creates the same object:

    * data elements, connectors, service templates, the organisation's roles,
      departments and persons: the id fits the profile and is the key the
      object is filed under;
    * the fields of a mask: the id fits the profile (the operation always
      assigns one itself);
    * per-step settings: the key names a step, and so does the ``node_id``
      inside, if there is one;
    * service parameters -- of a template, and the keys of a mapping without
      template --: the name is usable
      (:func:`procworks.ids.parameter_name_problem`).

    What only *refers* to an object (a branch's element, a person's role or
    department) is not judged here; ``validate()`` checks that it exists.

    :param schema: the mapped model, not validated yet.
    :raises BpmnError: ``BPMN.bad-id`` (:func:`_bad_id`) for the first one
        that is not usable.
    """

    org = schema.org_model
    filed: list[tuple[str, Mapping[str, Any]]] = [
        ("data_element", schema.data_elements),
        ("connector", schema.connectors),
        ("activity_template", schema.activity_templates),
        ("role", org.roles),
        ("org_unit", org.org_units),
        ("agent", org.agents),
    ]
    for kind, objects in filed:
        for key, item in objects.items():
            _usable_id(key, kind)
            if _usable_id(item.id, kind) != key:
                raise _bad_id(item.id, kind, "mismatch")
    per_step: list[Mapping[str, Any]] = [
        schema.xor_decisions,
        schema.loop_decisions,
        schema.forms,
        schema.staff_rules,
        schema.service_bindings,
        schema.node_priorities,
        schema.mail_bindings,
        schema.time_constraints,
        schema.escalation_policies,
    ]
    for settings in per_step:
        for node_id, setting in settings.items():
            _usable_id(node_id, "node")
            if getattr(setting, "node_id", node_id) != node_id:
                raise _bad_id(setting.node_id, "node", "mismatch")
    for form in schema.forms.values():
        for field in form.fields:
            _usable_id(field.id, "form_field")
    parameters = [
        parameter.name
        for template in schema.activity_templates.values()
        for parameter in [*template.inputs, *template.outputs]
    ]
    for binding in schema.service_bindings.values():
        if binding.template_id is None:
            parameters.extend(binding.parameter_mapping)
    for name in parameters:
        problem = parameter_name_problem(name)
        if problem is not None:
            raise _bad_id(name, "template_parameter", problem)


def _read_flow_elements(
    process: ET.Element,
) -> tuple[dict[str, tuple[str, str]], list[tuple[str, str, str | None]]]:
    """Read the flow nodes and sequence flows of a ``<process>`` element.

    First stage of :func:`import_bpmn`: a purely syntactic scan of the direct
    children, in document order. Supported flow nodes (activities, gateways,
    start/end events) and ``sequenceFlow`` elements are collected; tags in
    ``_IGNORED_TAGS`` (documentation, lanes, the extension, ...) are skipped;
    anything else is rejected, so no construct outside the checked subset is
    dropped silently. After the scan every flow must connect two collected
    nodes.

    :param process: the ``<process>`` element of the document
    :returns: ``(raw_nodes, flows)`` -- ``raw_nodes`` maps each node id to its
        BPMN tag (local name) and label (``""`` when unnamed); ``flows`` lists
        ``(source, target, condition)`` in document order.
    :raises BpmnError: ``BPMN.flow-incomplete`` for a flow without
        sourceRef/targetRef (reported during the scan) or one pointing at an
        unknown node (reported after it), ``BPMN.missing-id`` for a flow node
        without id, ``BPMN.bad-id`` for one whose id is outside the profile
        (:func:`_usable_id`) or already names another one -- a flow could mean
        either of them --, ``BPMN.unsupported`` for any other element and for
        what a node or flow states beyond its kind
        (:func:`_refuse_flow_details`) -- whichever the scan meets first
    """

    raw_nodes: dict[str, tuple[str, str]] = {}
    flows: list[tuple[str, str, str | None]] = []
    for child in process:
        local = _localname(child.tag)
        if local == "sequenceFlow":
            source = child.get("sourceRef")
            target = child.get("targetRef")
            if not source or not target:
                raise BpmnError(
                    "sequenceFlow is missing sourceRef/targetRef", code="BPMN.flow-incomplete"
                )
            _refuse_flow_details(child, source)
            flows.append((source, target, _condition_of(child)))
        elif _is_flow_node(child):
            node_id = child.get("id")
            if not node_id:
                raise BpmnError(
                    f"<{local}> is missing its id",
                    code="BPMN.missing-id",
                    params={"element": local},
                )
            if node_id in raw_nodes:
                raise _bad_id(node_id, "node", "duplicate")
            label = child.get("name") or ""
            usable = _usable_id(node_id, "node")
            _refuse_flow_details(child, label or usable)
            raw_nodes[usable] = (local, label)
        elif local in _IGNORED_TAGS:
            continue
        else:
            raise BpmnError(
                f"unsupported BPMN element '{local}'",
                code="BPMN.unsupported",
                params={"element": local},
            )

    for source, target, _ in flows:
        if source not in raw_nodes or target not in raw_nodes:
            raise BpmnError(
                "sequenceFlow references an unknown flow node", code="BPMN.flow-incomplete"
            )
    return raw_nodes, flows


def _typed_nodes(
    raw_nodes: dict[str, tuple[str, str]],
    flows: list[tuple[str, str, str | None]],
    loop_roles: Mapping[str, NodeType],
) -> dict[str, Node]:
    """Build the ProcWorks nodes, deriving each node type from its degrees.

    Runs after implicit gateways were made explicit and loop-back flows were
    removed, so in-/out-degrees are final. A gateway recognised as a loop
    boundary keeps the role from ``loop_roles``; every other node gets its type
    from :func:`_resolve_node_type` (BPMN tag plus in-/out-degree).

    :param raw_nodes: node id -> (BPMN tag, label), as read from the document
    :param flows: the normalised sequence flows (loop-back flows removed)
    :param loop_roles: LOOP_START/LOOP_END per recognised loop gateway
    :returns: the nodes keyed by id, in the order of ``raw_nodes``
    :raises BpmnError: from :func:`_resolve_node_type` for a tag/degree
        combination outside the supported subset (first offending node in
        ``raw_nodes`` order)
    """

    indegree, outdegree = _flow_degrees(raw_nodes, flows)
    nodes: dict[str, Node] = {}
    for node_id, (local, label) in raw_nodes.items():
        node_type = loop_roles.get(node_id) or _resolve_node_type(
            local, indegree[node_id], outdegree[node_id]
        )
        nodes[node_id] = Node(id=node_id, type=node_type, label=label)
    return nodes


# --- normalisation of standard BPMN ---------


def _flow_degrees(
    raw_nodes: Mapping[str, object],
    flows: list[tuple[str, str, str | None]],
) -> tuple[dict[str, int], dict[str, int]]:
    """In- and out-degree of every raw flow node over the given sequence flows.

    :param raw_nodes: the flow nodes of the document (only the ids are used);
        every flow endpoint must be one of them -- :func:`import_bpmn` checks
        that before the first call
    :param flows: ``(source, target, condition)`` triples
    :returns: ``(indegree, outdegree)``, each with an entry for every node
    """

    indegree = dict.fromkeys(raw_nodes, 0)
    outdegree = dict.fromkeys(raw_nodes, 0)
    for source, target, _ in flows:
        outdegree[source] += 1
        indegree[target] += 1
    return indegree, outdegree


#: Room for what the import appends to an id it derives from another one
#: (``_split``, ``_join``, ``_<n>``), so a derived id stays within the
#: longest permitted one and an export of the model can be imported again.
_DERIVED_ID_ROOM = 20


def _id_stem(value: str) -> str:
    """The part of ``value`` a derived id begins with (see :data:`_DERIVED_ID_ROOM`)."""

    return value[: MAX_ID_LENGTH - _DERIVED_ID_ROOM]


def _unique_id(base: str, taken: Container[str], tried: dict[str, int]) -> str:
    """*base* itself, or the first ``base_2``, ``base_3``, ... not yet taken.

    Used wherever the import has to invent an id next to the document's own
    (inserted gateways, derived discriminator elements), so an invented id never
    shadows an existing one.

    :param base: the preferred id
    :param taken: the ids already in use (checked with ``in`` only); between
        two calls with the same ``tried`` ids are added, never removed
    :param tried: per base the first number not looked at yet, kept by the
        caller across its calls (start with an empty dict) -- many ids from
        one base then do not start over each time
    :returns: the first free candidate
    """

    candidate, n = base, tried.get(base, 2)
    while candidate in taken:
        candidate, n = f"{base}_{n}", n + 1
    tried[base] = n
    return candidate


def _flows_by(
    flows: list[tuple[str, str, str | None]], end: int
) -> dict[str, list[tuple[str, str, str | None]]]:
    """Group sequence flows by one of their ends, keeping their order.

    :param flows: ``(source, target, condition)`` triples.
    :param end: ``0`` to group by source, ``1`` to group by target.
    :returns: node id -> its flows in list order; nodes without one are absent.
    """

    grouped: dict[str, list[tuple[str, str, str | None]]] = {}
    for flow in flows:
        grouped.setdefault(flow[0] if end == 0 else flow[1], []).append(flow)
    return grouped


def _flow_components(
    node_ids: Iterable[str], flows: list[tuple[str, str, str | None]]
) -> dict[str, int]:
    """Number the strongly connected components of the flow graph along the flows.

    Two nodes share a number exactly when each reaches the other, i.e. when
    they lie on a common cycle; a node on no cycle has a number of its own.
    Takes two passes over nodes and flows, without recursion (a process may be
    thousands of steps long): the first orders the nodes by when everything
    after them is done, the second collects, in the reverse of that order,
    what leads back to a node.

    :param node_ids: all flow nodes; every flow endpoint is one of them.
    :param flows: the sequence flows, loop-back flows included.
    :returns: node id -> number; a flow never leads to a smaller number.
    """

    succ: dict[str, list[str]] = {node_id: [] for node_id in node_ids}
    pred: dict[str, list[str]] = {node_id: [] for node_id in succ}
    for source, target, _ in flows:
        succ[source].append(target)
        pred[target].append(source)

    finished: list[str] = []
    seen: set[str] = set()
    for root in succ:
        if root in seen:
            continue
        seen.add(root)
        path = [(root, iter(succ[root]))]
        while path:
            node_id, rest = path[-1]
            following = next((t for t in rest if t not in seen), None)
            if following is None:
                path.pop()
                finished.append(node_id)
            else:
                seen.add(following)
                path.append((following, iter(succ[following])))

    component: dict[str, int] = {}
    count = 0
    for root in reversed(finished):
        if root in component:
            continue
        component[root] = count
        pending = [root]
        while pending:
            for before in pred[pending.pop()]:
                if before not in component:
                    component[before] = count
                    pending.append(before)
        count += 1
    return component


def _returning_flows(
    raw_nodes: Mapping[str, tuple[str, str]], flows: list[tuple[str, str, str | None]]
) -> set[tuple[str, str]]:
    """The flows that lead back to a node every step so far has come through.

    The graph is walked in depth from the start event. A flow returns when it
    leads to a node that lies on the way the walk took to its source. In a
    process of blocks and loops there is one way into every loop -- through
    its beginning --, so these are exactly the flows from the end of a loop to
    its beginning, whatever the order of the flows in the document. A flow
    that runs forward *inside* a loop around it does not return, although its
    two ends lie on a common cycle.

    :param raw_nodes: node id -> (BPMN tag, label); every flow endpoint is one
        of them. Nodes the start event does not reach are walked afterwards.
    :param flows: the sequence flows.
    :returns: ``(source, target)`` of the returning flows. Without them the
        graph has no cycle.
    """

    leaving: dict[str, list[str]] = {node_id: [] for node_id in raw_nodes}
    for source, target, _ in flows:
        leaving[source].append(target)
    returning: set[tuple[str, str]] = set()
    seen: set[str] = set()
    on_the_way: set[str] = set()
    for origin in sorted(raw_nodes, key=lambda n: raw_nodes[n][0] != "startEvent"):
        if origin in seen:
            continue
        seen.add(origin)
        on_the_way.add(origin)
        path = [(origin, iter(leaving[origin]))]
        while path:
            node_id, rest = path[-1]
            following = next(rest, None)
            if following is None:
                on_the_way.discard(node_id)
                path.pop()
            elif following in on_the_way:
                returning.add((node_id, following))
            elif following not in seen:
                seen.add(following)
                on_the_way.add(following)
                path.append((following, iter(leaving[following])))
    return returning


def _normalize_implicit_gateways(
    raw_nodes: dict[str, tuple[str, str]],
    flows: list[tuple[str, str, str | None]],
) -> list[tuple[str, str, str | None]]:
    """Turn implicit splits and merges into explicit gateways.

    Standard BPMN lets a task (or an event) have several outgoing or incoming
    flows without a gateway. The block-structured model needs the gateway, and
    the import rejected such documents outright ("Aufgabe mit zwei Eingängen").

    * **Implicit split:** several *unconditional* outgoing flows of a
      non-gateway node mean "all of them" in BPMN -- a parallelGateway is
      inserted. With conditions on them the semantics would be inclusive, which
      the checked subset does not support; those flows stay as they are and the
      validator rejects the node (K2), never guessing.
    * **Implicit merge:** several incoming flows of a non-gateway node get a
      join. Its kind follows the split all incoming paths come from
      (:class:`_MergeKinds`); without a common split it is exclusive.

    Pure restructuring of the flow list: the result goes through the same
    loop recognition, typing and ``validate()`` as any document -- a wrong
    guess is rejected (K1), never stored.

    :param raw_nodes: node id -> (BPMN tag, label); the inserted gateways are
        added at the end.
    :param flows: the sequence flows of the document (not changed).
    :returns: the flows that stay where they are, in document order, followed
        by those of the inserted splits and then of the inserted joins, each in
        the order of the nodes. Every flow is moved at most twice, so the
        effort does not depend on how many gateways are inserted.
    """

    def is_gateway(node_id: str) -> bool:
        return raw_nodes[node_id][0] in _GATEWAY_TAGS

    tried: dict[str, int] = {}
    leaving = _flows_by(flows, 0)
    parted: set[str] = set()
    added: list[tuple[str, str, str | None]] = []
    for node_id in list(raw_nodes):
        outgoing = leaving.get(node_id, [])
        if is_gateway(node_id) or len(outgoing) < 2 or any(f[2] is not None for f in outgoing):
            continue
        split = _unique_id(f"{_id_stem(node_id)}_split", raw_nodes, tried)
        raw_nodes[split] = ("parallelGateway", "")
        parted.add(node_id)
        added.append((node_id, split, None))
        added += [(split, f[1], None) for f in outgoing]
    flows = [f for f in flows if f[0] not in parted] + added

    entering = _flows_by(flows, 1)
    merges = [n for n in raw_nodes if not is_gateway(n) and len(entering.get(n, [])) > 1]
    if not merges:
        return flows
    kinds = _MergeKinds(raw_nodes, flows)
    added = []
    for node_id in merges:
        incoming = entering[node_id]
        kind = kinds.kind_for([f[0] for f in incoming])
        join = _unique_id(f"{_id_stem(node_id)}_join", raw_nodes, tried)
        raw_nodes[join] = (kind, "")
        kinds.insert_join(node_id, join)
        added += [(f[0], join, f[2]) for f in incoming]
        added.append((join, node_id, None))
    merged = set(merges)
    return [f for f in flows if f[1] not in merged] + added


#: Most steps one import takes to compare the distances of splits of different
#: kinds (:class:`_MergeKinds`), over all its merges. Ordinary processes need a
#: few hundred.
MAX_MERGE_SEARCH_STEPS = 4_000_000


class _MergeKinds:
    """Which gateway joins flows that meet without one.

    The join repeats the kind of the *nearest common split*: of the split
    gateways (several outgoing flows) every incoming path descends from, the
    one with the smallest summed distance to the sources, the smaller id among
    equals. Without a common split the join is exclusive.

    Which splits lie above a node is determined once for the whole graph.
    Where all common splits are of one kind, that kind is the answer and no
    distance is needed. Otherwise a search walks back from all sources at the
    same pace and ends as soon as no split further away can be nearer.

    All searches of one import together take at most
    ``MAX_MERGE_SEARCH_STEPS`` steps. After that the nearest split found so far
    decides or, if there is none yet, the common split that comes last along
    the flow -- in a block-structured process without loops that *is* the
    nearest one, because every path to an earlier common split leads through
    it. In any case the answer only says which gateway is inserted; whether
    the model is correct is decided by ``validate()`` alone.

    :param raw_nodes: node id -> (BPMN tag, label), after the implicit splits
        were made explicit.
    :param flows: the flows at that point.
    """

    def __init__(
        self,
        raw_nodes: Mapping[str, tuple[str, str]],
        flows: list[tuple[str, str, str | None]],
    ) -> None:
        self._raw_nodes = raw_nodes
        #: Node -> its predecessors, kept up to date with the inserted joins:
        #: they count as a step of the way like any other node.
        self._pred: dict[str, list[str]] = {node_id: [] for node_id in raw_nodes}
        outdegree = dict.fromkeys(raw_nodes, 0)
        for source, target, _ in flows:
            self._pred[target].append(source)
            outdegree[source] += 1
        # An inserted join has one outgoing flow and lies on an existing way:
        # what is a split and what lies above a node holds from here on.
        component = _flow_components(raw_nodes, flows)
        along = sorted(raw_nodes, key=component.__getitem__)
        self._splits = [
            n for n in along if raw_nodes[n][0] in _GATEWAY_TAGS and outdegree[n] > 1
        ]
        self._bit = {split: 1 << place for place, split in enumerate(self._splits)}
        self._parallel = 0
        above = [0] * len(raw_nodes)
        for split, bit in self._bit.items():
            above[component[split]] |= bit
            if raw_nodes[split][0] == "parallelGateway":
                self._parallel |= bit
        for node_id in along:
            for before in self._pred[node_id]:
                above[component[node_id]] |= above[component[before]]
        #: Node -> the splits it descends from (itself included), as bits.
        self._above = {node_id: above[number] for node_id, number in component.items()}
        #: Steps taken by the searches so far: nodes and flows looked at.
        self.steps = 0

    def insert_join(self, node_id: str, join: str) -> None:
        """Record that ``join`` now takes the incoming flows of ``node_id``."""

        self._pred[join] = self._pred[node_id]
        self._pred[node_id] = [join]

    def kind_for(self, sources: list[str]) -> str:
        """The BPMN tag of the join for flows coming from ``sources``.

        :param sources: the node each incoming flow leaves, at least two; a
            node with two flows into the same target is listed twice.
        :returns: ``parallelGateway`` or ``exclusiveGateway``.
        """

        common = self._above[sources[0]]
        for source in sources[1:]:
            common &= self._above[source]
        if not common & self._parallel:
            return "exclusiveGateway"
        if not common & ~self._parallel:
            return "parallelGateway"
        return self._raw_nodes[self._nearest(sources, common)][0]

    def _nearest(self, sources: list[str], common: int) -> str:
        """The split of ``common`` nearest to all ``sources`` together.

        Breadth-first from all sources together, one level at a time; the
        sources a node is reached from are held as bits, so the effort does not
        grow with their number. A split some source has not met within
        ``level`` steps is farther than that from it, and from every other
        source at least as far as the first common split that one met; once the
        best sum is below this, nothing can beat it.

        :param sources: the start nodes.
        :param common: the splits in question, as bits, not empty.
        :returns: the id of the split; see the class for the case that the
            steps of the import are used up.
        """

        everyone = (1 << len(sources)) - 1
        frontier: dict[str, int] = {}
        for place, source in enumerate(sources):
            frontier[source] = frontier.get(source, 0) | 1 << place
        reached = dict(frontier)
        total: dict[str, int] = {}  # split -> summed distance to the sources that met it
        waiting = everyone  # the sources that met no common split yet
        first_met = farthest_first = 0  # their distances: the sum and the largest
        best: tuple[int, str] | None = None
        level = 0
        while frontier and self.steps < MAX_MERGE_SEARCH_STEPS:
            following: dict[str, int] = {}
            for current, arrived in frontier.items():
                if self._bit.get(current, 0) & common:
                    total[current] = total.get(current, 0) + level * arrived.bit_count()
                    if reached[current] == everyone:
                        best = min(best or (total[current], current), (total[current], current))
                    if arrived & waiting:
                        first_met += level * (arrived & waiting).bit_count()
                        farthest_first = level
                        waiting &= ~arrived
                before = self._pred[current]
                self.steps += 1 + len(before)
                for node_id in before:
                    if new := arrived & ~reached.get(node_id, 0):
                        following[node_id] = following.get(node_id, 0) | new
            for node_id, arrived in following.items():
                reached[node_id] = reached.get(node_id, 0) | arrived
            frontier = following
            level += 1
            unmet = waiting.bit_count()
            closest = first_met + unmet * level + (0 if unmet else level - farthest_first)
            if best is not None and best[0] < closest:
                break
        return best[1] if best else self._splits[common.bit_length() - 1]


#: The captions ProcWorks writes into conditionExpression
#: (:func:`procworks.model.xor_condition_text`), plus the ``${ … }`` wrapper
#: other tools put around expressions.
#:
#: They are matched against text without surrounding blanks, and each reads
#: its text in time proportional to its length: ``(?<=\S)`` lets a
#: discriminator end only at a non-blank character, so a run of blanks is
#: looked at once instead of once per blank. Which captions match, and what
#: they yield, does not depend on it. The enumeration (``d in [a, b]``) is
#: read by :func:`_in_list` for the same reason.
_COND_LOWER = re.compile(r"^(?P<d>.+?)(?<=\S)\s*<\s*(?P<u>-?\d+(?:\.\d+)?)$")
_COND_BETWEEN = re.compile(
    r"^(?P<l>-?\d+(?:\.\d+)?)\s*<=\s*(?=\S)(?P<d>.+?)(?<=\S)\s*<\s*(?P<u>-?\d+(?:\.\d+)?)$"
)
_COND_UPPER = re.compile(r"^(?P<d>.+?)(?<=\S)\s*>=\s*(?P<l>-?\d+(?:\.\d+)?)$")
_COND_BOOL = re.compile(r"^(?P<d>.+?)(?<=\S)\s*==\s*(?P<b>true|false)$")
_COND_ELSE = re.compile(r"^(?P<d>.+?)(?<=\S)\s*:\s*otherwise$")
#: `` in [`` with the blanks around it, starting at the first blank of a run.
_IN_OPERATOR = re.compile(r"(?<!\s)\s+in\s+\[")

_NUM = r"-?\d+(?:\.\d+)?"
#: Numeric bounds the half-open partition cannot express. A threshold cell is
#: ``x < n`` / ``n <= x < m`` / ``x >= n`` -- the boundary value always belongs
#: to the *upper* branch. These notations put it into the lower one (``x > n``,
#: ``x <= n``, their JUEL words ``gt``/``le``), are written the other way round
#: (``n < x``, ``n >= x``, ``n > x`` …) or bound a middle cell differently
#: (``n < x < m``, ``n <= x <= m``, descending chains with ``>``). Converting
#: them could move exactly the boundary value into another branch, so the
#: import refuses them by name instead (see :func:`_refuse_unmappable_bounds`).
#: Linear in the length of the text like the captions above. A chain with
#: nothing between its operators (``1 < < 5``) counts as such a bound, too.
_COND_UNMAPPABLE = (
    re.compile(rf"^(?P<d>.+?)(?<=\S)\s*(?:>(?!=)|<=|\bgt\b|\ble\b)\s*{_NUM}$"),
    re.compile(rf"^{_NUM}\s*(?:[<>]=?|\blt\b|\bge\b)\s*(?=\S)(?P<d>.+)$"),
    re.compile(rf"^{_NUM}\s*<=?\s*(?:(?=\S).+?(?<=\S)\s*)?<=?\s*{_NUM}$"),
    re.compile(rf"^{_NUM}\s*>=?\s*(?:(?=\S).+?(?<=\S)\s*)?>=?\s*{_NUM}$"),
)
#: ``n < x < m`` / ``m > x >= n`` are (mis)read by ``_COND_LOWER`` / ``_COND_UPPER``
#: as discriminator ``"n < x"`` / ``"m > x"``; one that starts with a number
#: and ``<`` or ``>`` is such a chain.
_CHAIN_HEAD = re.compile(rf"^{_NUM}\s*[<>]")


def _unwrap_condition(text: str) -> str:
    """Strip whitespace and an optional ``${ … }`` / ``#{ … }`` wrapper."""

    text = text.strip()
    wrapped = re.match(r"^[$#]\{(.*)\}$", text, re.S)
    return wrapped.group(1).strip() if wrapped else text


def _refuse_unmappable_bounds(
    split_id: str, outgoing: list[tuple[str, str | None]], nodes: dict[str, Node]
) -> None:
    """Refuse a split whose conditions use a numeric bound the partition lacks.

    Only called for an XOR split the ProcWorks extension does **not** decide
    (with the extension the conditions are mere captions). Without this check
    such a split simply stayed without decision and the validator answered
    with the generic K7 "no branch decision" -- true, but it did not say that
    the notation was the reason, nor how to write it instead.

    :param split_id: id of the XOR split (only for the technical message).
    :param outgoing: ``(target id, condition text or None)`` per outgoing flow,
        in document order; the first offending condition is reported.
    :param nodes: the imported nodes, to name the branch's first step.
    :raises BpmnError: ``BPMN.condition-operator`` with ``params.condition``
        (the condition as written in the document, wrapper included) and
        ``params.step`` (name of the step the condition leads to).

    Edge cases: a condition the import *understands* is never refused -- even
    if a discriminator name contains ``>`` (an export of such a model stays
    importable). Comparisons against a non-number (``betrag > limit``) are
    left alone: rewriting the operator would not make them mappable, the
    generic K7 refusal is the honest answer. Nothing is converted.
    """

    for target, condition in outgoing:
        if not condition:
            continue
        parsed = _parse_condition(condition)
        if parsed is not None and not _CHAIN_HEAD.match(parsed[0]):
            continue
        inner = _unwrap_condition(condition)
        if any(p.match(inner) for p in _COND_UNMAPPABLE):
            step = (nodes[target].label or target) if target in nodes else target
            raise BpmnError(
                f"condition '{condition.strip()}' on a flow of XOR split '{split_id}' "
                "uses a bound the import cannot map; supported are 'x < n', "
                "'n <= x < m' and 'x >= n' (the boundary value belongs to the upper branch)",
                code="BPMN.condition-operator",
                params={"condition": condition.strip(), "step": step},
            )


def _in_list(text: str) -> tuple[str, str] | None:
    """Read an enumeration caption ``<discriminator> in [<values>]``.

    The discriminator ends at the first `` in [`` that leaves the
    discriminator and the values on one line each (a line break may only
    stand among the blanks around ``in``); the values are everything up to
    the closing bracket at the end of the text.

    :param text: the caption, without surrounding blanks.
    :returns: ``(discriminator, text between the brackets)``, or ``None`` for
        a caption of another form.
    """

    if not text.endswith("]"):
        return None
    first_break, last_break = text.find("\n"), text.rfind("\n")
    for found in _IN_OPERATOR.finditer(text):
        if first_break != -1 and first_break < found.start():
            return None  # the discriminator would span lines, from here on
        if last_break < found.end():
            return text[: found.start()], text[found.end() : -1]
    return None


def _parse_condition(text: str) -> tuple[str, XorDecisionKind, dict[str, object]] | None:
    """Parse one condition caption into (discriminator, kind, cell fields).

    :param text: the caption as written in the document; blanks around it and
        a ``${ … }`` / ``#{ … }`` wrapper are removed first.
    :returns: the discriminator's name, the kind of decision and the fields
        of the cell (``lower``/``upper``, ``bool_value``, ``values`` or
        ``is_else``); ``None`` for a caption in none of the known forms.
    """

    text = _unwrap_condition(text)
    if m := _COND_BETWEEN.match(text):
        return m["d"], XorDecisionKind.THRESHOLD, {"lower": float(m["l"]), "upper": float(m["u"])}
    if m := _COND_LOWER.match(text):
        return m["d"], XorDecisionKind.THRESHOLD, {"lower": None, "upper": float(m["u"])}
    if m := _COND_UPPER.match(text):
        return m["d"], XorDecisionKind.THRESHOLD, {"lower": float(m["l"]), "upper": None}
    if m := _COND_BOOL.match(text):
        return m["d"], XorDecisionKind.BOOLEAN, {"bool_value": m["b"] == "true"}
    if m := _COND_ELSE.match(text):
        return m["d"], XorDecisionKind.ENUM, {"is_else": True}
    if (listed := _in_list(text)) is not None:
        values = [v.strip().strip("'\"") for v in listed[1].split(",") if v.strip()]
        return listed[0], XorDecisionKind.ENUM, {"values": values}
    return None


_KIND_TYPE = {
    XorDecisionKind.THRESHOLD: DataType.FLOAT,
    XorDecisionKind.BOOLEAN: DataType.BOOLEAN,
    XorDecisionKind.ENUM: DataType.STRING,
}


def _decisions_from_conditions(
    nodes: dict[str, Node],
    flows: list[tuple[str, str, str | None]],
    data_elements: dict[str, DataElement],
    data_accesses: list[DataAccess],
    xor_decisions: dict[str, XorDecision],
) -> None:
    """Derive missing XOR decisions from ``conditionExpression`` texts.

    The ProcWorks extension carries the structured partition; a document
    without it (a foreign tool, or an export whose extension was stripped)
    still has the readable conditions. For every XOR split without a decision:

    1. every outgoing flow must carry a parsable condition, all over the same
       discriminator and of one kind -- otherwise nothing is derived and K7
       rejects the split as before. A numeric bound the half-open partition
       cannot express (``x > n``, ``x <= n`` and equivalent notations) is
       refused right away with ``BPMN.condition-operator``, never converted
       (:func:`_refuse_unmappable_bounds`);
    2. threshold cells must tile the number line (each lower bound equals the
       previous upper bound) -- a gap or overlap is not guessed away but
       refused by name (``BPMN.condition-gap`` / ``BPMN.condition-overlap``,
       :func:`_refuse_untiled_thresholds`);
    3. the discriminator is the data element with that name or id, or a new
       INSTANCE element of the fitting type;
    4. if **no** step writes it, the ACTIVITY directly before the split gets a
       mandatory WRITE -- the same default the XOR dialog uses. With
       any other predecessor nothing is added and D1/K7 decide.

    Mutates the passed collections; correctness is still decided solely by
    ``validate()`` afterwards. Elements are looked up by name or id and by
    whether a step writes them, not searched for each split: the effort is
    proportional to flows, elements and accesses together.
    """

    # Name or id -> the first element carrying it, in the order of the elements.
    known: dict[str, DataElement] = {}
    for listed in data_elements.values():
        known.setdefault(listed.name, listed)
        known.setdefault(listed.id, listed)
    written = {
        a.element_id
        for a in data_accesses
        if a.mode in (AccessMode.WRITE, AccessMode.READ_WRITE)
    }
    taken = {*RESERVED_IDS, *data_elements}
    tried: dict[str, int] = {}

    out: dict[str, list[tuple[str, str | None]]] = {}
    pred: dict[str, list[str]] = {}
    for s, t, c in flows:
        out.setdefault(s, []).append((t, c))
        pred.setdefault(t, []).append(s)
    for split_id, node in nodes.items():
        if node.type is not NodeType.XOR_SPLIT or split_id in xor_decisions:
            continue
        _refuse_unmappable_bounds(split_id, out.get(split_id, []), nodes)
        parsed = [(t, _parse_condition(c) if c else None) for t, c in out.get(split_id, [])]
        if not parsed or any(p is None for _, p in parsed):
            continue
        discs = {p[0] for _, p in parsed if p is not None}
        kinds = {p[1] for _, p in parsed if p is not None}
        if len(discs) != 1 or len(kinds) != 1:
            continue
        disc_name, kind = discs.pop(), kinds.pop()
        cells = [(t, p[2]) for t, p in parsed if p is not None]
        if kind is XorDecisionKind.THRESHOLD:
            _refuse_untiled_thresholds(split_id, disc_name, cells, nodes)
        branches = _branches_of(kind, cells)
        if branches is None:
            continue
        element = known.get(disc_name)
        if element is None:
            element_id = _unique_id(
                _id_stem(re.sub(r"[^A-Za-z0-9_]+", "_", disc_name).strip("_")) or "merkmal",
                taken,
                tried,
            )
            element = DataElement(
                id=element_id,
                name=disc_name,
                data_type=_KIND_TYPE[kind],
                source=DataSourceKind.INSTANCE,
            )
            data_elements[element_id] = element
            taken.add(element_id)
            known.setdefault(element.name, element)
            known.setdefault(element.id, element)
        xor_decisions[split_id] = XorDecision(
            discriminator=element.id, kind=kind, branches=branches
        )
        before = pred.get(split_id, [])
        if (
            element.id not in written
            and len(before) == 1
            and nodes[before[0]].type is NodeType.ACTIVITY
        ):
            written.add(element.id)
            data_accesses.append(
                DataAccess(
                    node_id=before[0],
                    element_id=element.id,
                    mode=AccessMode.WRITE,
                    mandatory=True,
                )
            )


def _bound_text(value: float) -> str:
    """A threshold bound for a message: ``1000`` rather than ``1000.0``."""

    return str(int(value)) if value.is_integer() else repr(value)


def _refuse_untiled_thresholds(
    split_id: str,
    discriminator: str,
    cells: list[tuple[str, dict[str, object]]],
    nodes: dict[str, Node],
) -> None:
    """Refuse threshold conditions that leave a gap or overlap between bounds.

    Every value must fall into exactly one branch. Ordered by lower bound, each
    cell must start where the previous one ends. Before this check such a
    split simply stayed without decision, and the validator answered "has no
    condition to choose a branch by" -- although every flow carried one.

    :param split_id: id of the XOR split (technical message only).
    :param discriminator: the compared attribute as written in the conditions.
    :param cells: ``(target id, {"lower", "upper"})`` per outgoing flow, as
        parsed (``None`` = unbounded).
    :param nodes: the imported nodes, to name the branch's first step.
    :raises BpmnError: ``BPMN.condition-empty`` (a branch whose lower bound is
        not below its upper bound, e.g. ``2000 <= x < 1000``; checked first,
        ``from``/``to`` are its two bounds as written), else
        ``BPMN.condition-gap`` (values no branch takes) or
        ``BPMN.condition-overlap`` (values several branches take), with
        ``params`` ``element`` (attribute), ``from``/``to`` (the affected
        range, ``""`` for unbounded) and ``step`` (the branch where the
        problem starts) -- the first problem in bound order.

    Edge cases: a bounded *last* cell (nothing above its upper bound) is left
    to the validator, which already names it (``K7.threshold-last-unbounded``).
    """

    def bound(cell: dict[str, object], key: str, unbounded: float) -> float:
        value = cell[key]
        return float(value) if isinstance(value, (int, float)) else unbounded

    def low(cell: dict[str, object]) -> float:
        return bound(cell, "lower", float("-inf"))

    def up(cell: dict[str, object]) -> float:
        return bound(cell, "upper", float("inf"))

    def text(value: float) -> str:
        return "" if value in (float("inf"), float("-inf")) else _bound_text(value)

    def step_of(target: str) -> str:
        return (nodes[target].label or target) if target in nodes else target

    # A cell no value fits (lower bound not below the upper one) is refused
    # first, for what it is: compared with its neighbours it would read as an
    # overlap or gap over a range that does not exist ("from 2000 to 1000").
    for target, cell in sorted(cells, key=lambda tc: low(tc[1])):
        if low(cell) >= up(cell):
            raise BpmnError(
                f"condition of XOR split '{split_id}' on '{discriminator}' towards "
                f"'{target}' admits no value: lower bound {text(low(cell))} is not "
                f"below upper bound {text(up(cell))}",
                code="BPMN.condition-empty",
                params={
                    "element": discriminator,
                    "from": text(low(cell)),
                    "to": text(up(cell)),
                    "step": step_of(target),
                },
            )

    previous_upper = float("-inf")
    for target, cell in sorted(cells, key=lambda tc: low(tc[1])):
        lower = low(cell)
        if lower != previous_upper:
            gap = lower > previous_upper
            start, end = (previous_upper, lower) if gap else (lower, min(previous_upper, up(cell)))
            step = step_of(target)
            raise BpmnError(
                f"conditions of XOR split '{split_id}' on '{discriminator}' "
                + ("leave a gap" if gap else "overlap")
                + f" between {text(start) or '-inf'} and {text(end) or 'inf'}",
                code="BPMN.condition-gap" if gap else "BPMN.condition-overlap",
                params={
                    "element": discriminator,
                    "from": text(start),
                    "to": text(end),
                    "step": step,
                },
            )
        previous_upper = up(cell)


def _branches_of(
    kind: XorDecisionKind, cells: list[tuple[str, dict[str, object]]]
) -> list[XorBranch] | None:
    """Order parsed cells into a partition, or ``None`` if they do not tile it."""

    if kind is XorDecisionKind.THRESHOLD:
        def lower(cell: dict[str, object]) -> float:
            value = cell["lower"]
            return float("-inf") if value is None else float(value)  # type: ignore[arg-type]

        ordered = sorted(cells, key=lambda tc: lower(tc[1]))
        previous: object = None
        for index, (_, cell) in enumerate(ordered):
            if cell["lower"] != previous:
                return None  # gap or overlap -- not guessed away
            if cell["upper"] is None and index != len(ordered) - 1:
                return None
            previous = cell["upper"]
        return [
            XorBranch(target=t, upper=c["upper"])  # type: ignore[arg-type]
            for t, c in ordered
        ]
    if kind is XorDecisionKind.BOOLEAN:
        return [XorBranch(target=t, bool_value=c["bool_value"]) for t, c in cells]  # type: ignore[arg-type]
    return [
        XorBranch(target=t, values=list(c.get("values", [])), is_else=bool(c.get("is_else")))  # type: ignore[call-overload]
        for t, c in cells
    ]


def _string_list(value: object) -> list[str]:
    """Read an optional list of strings from the extension payload ([] when absent)."""

    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _optional_float(value: object) -> float | None:
    """Read the optional process deadline from the extension payload.

    :param value: the JSON value; anything but a number counts as absent.
    :returns: the number, or ``None`` when absent.
    :raises BpmnError: ``BPMN.bad-extension`` for a whole number beyond the
        range of a float.
    """

    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return float(value)
    except OverflowError as exc:
        raise BpmnError(
            "procworks:model payload: 'deadline_seconds' is out of range",
            code="BPMN.bad-extension",
            params={"section": "deadline_seconds", "location": "deadline_seconds"},
        ) from exc


def _split_loop_back_flows(
    raw_nodes: dict[str, tuple[str, str]],
    flows: list[tuple[str, str, str | None]],
) -> tuple[list[tuple[str, str, str | None]], dict[str, str]]:
    """Recognise canonical loop-back flows and take them out (K6).

    A flow ``s -> t`` is a loop-back edge iff

    * both endpoints are ``exclusiveGateway`` elements,
    * ``s`` has in=1/out=2 (the loop end) and ``t`` has in=2/out=1 (the loop
      start), and
    * **the flow returns** (:func:`_returning_flows`): from the start event,
      ``t`` lies on the way to ``s``. This is what tells a loop apart from
      flows of the same shape that point forward: an *empty XOR branch*
      (``split -> join``), and the flow from one loop to the *next* loop. Both
      also occur inside a surrounding loop, where their ends lie on a common
      cycle -- which is therefore not the question to ask.

    Every recognised back flow is removed (the internal graph must stay
    acyclic -- the loop-back is derived, never stored); its endpoints become
    LOOP_END and LOOP_START. Nested loops just yield several disjoint
    pairs. Which end belongs to which beginning is kept with them:
    :func:`_refuse_crossed_loops` holds it against the pairs of the model.
    The structured ``LoopDecision`` is *not* reconstructed here -- it
    comes from the ProcWorks extension; a recognised loop without one fails
    K6b in the validating import (never stored undecidable).

    The graph is walked once, not once per candidate -- and only when a flow
    has the shape at all.

    :param raw_nodes: node id -> (BPMN tag, label).
    :param flows: the flows after implicit gateways were made explicit.
    :returns: ``(flows without the loop-back flows, loop end -> loop
        beginning)``; the remaining flows keep their order.
    """

    indegree, outdegree = _flow_degrees(raw_nodes, flows)

    def is_exclusive(node_id: str) -> bool:
        return raw_nodes[node_id][0] == "exclusiveGateway"

    returning: set[tuple[str, str]] | None = None

    def returns(source: str, target: str) -> bool:
        nonlocal returning
        if returning is None:
            returning = _returning_flows(raw_nodes, flows)
        return (source, target) in returning

    back_flows: dict[str, str] = {}
    beginnings: set[str] = set()
    kept: list[tuple[str, str, str | None]] = []
    for flow in flows:
        source, target, _condition = flow
        if (
            is_exclusive(source)
            and is_exclusive(target)
            and indegree[source] == 1
            and outdegree[source] == 2
            and indegree[target] == 2
            and outdegree[target] == 1
            and source not in back_flows
            and target not in beginnings
            and returns(source, target)
        ):
            back_flows[source] = target
            beginnings.add(target)
            continue  # drop the back flow -- it is derived, never stored
        kept.append(flow)
    return kept, back_flows


def _resolve_node_type(local: str, indegree: int, outdegree: int) -> NodeType:
    if local == "startEvent":
        return NodeType.START
    if local == "endEvent":
        return NodeType.END
    if local in _ACTIVITY_TAGS:
        return NodeType.ACTIVITY
    # A gateway is either a pure split (one in, many out) or a pure join.
    is_parallel = local == "parallelGateway"
    if outdegree >= 2 and indegree <= 1:
        return NodeType.AND_SPLIT if is_parallel else NodeType.XOR_SPLIT
    if indegree >= 2 and outdegree <= 1:
        return NodeType.AND_JOIN if is_parallel else NodeType.XOR_JOIN
    raise BpmnError(
        f"gateway is neither a pure split nor a pure join "
        f"(in={indegree}, out={outdegree}); only block-structured gateways are supported",
        code="BPMN.mixed-gateway",
    )
