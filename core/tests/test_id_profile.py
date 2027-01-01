# SPDX-License-Identifier: BUSL-1.1
"""An id that comes from outside fits one profile; a stored one stays usable.

An id is a key in the store, a part of an address and a key in the client.
Pinned here:

* **The profile** (:func:`procworks.ids.id_problem`): letters and digits of any
  script, ``_``, ``-``, ``.``; bounded length; not only dots; no name every
  JavaScript object already has. The ids BPMN tools write all fit.
* **Every entrance that creates an object under a chosen id** refuses another
  one with ``OP.bad-id`` -- the BPMN import with ``BPMN.bad-id`` -- and stores
  nothing.
* **No rule of the model check**: a stored model with another id has no new
  finding and can be read, edited, released, run and deleted.
* **An export can be imported again**, for every delivered example.
"""

from __future__ import annotations

import json
import unicodedata
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from web_vm import needs_node, run_app_js

import procworks.api as api_module
from procworks import (
    AccessMode,
    ActivityTemplate,
    CorrectnessError,
    DataType,
    ExecutorKind,
    LifecycleState,
    NodeType,
    StaffRule,
    StaffRuleKind,
    TemplateParameter,
    add_agent,
    add_data_element,
    add_role,
    assign_service,
    assign_staff_rule,
    connect_data,
    create_empty_schema,
    export_bpmn,
    import_bpmn,
    parallel_insert,
    release,
    serial_insert,
    validate,
)
from procworks.audit import InMemoryAuditLog
from procworks.bpmn import BPMN_NS, PROCWORKS_NS, BpmnError
from procworks.demo import load_demo
from procworks.demo_o2c import load_o2c
from procworks.ids import MAX_ID_LENGTH, RESERVED_IDS, id_problem
from procworks.model import ProcessSchema
from procworks.operations import new_schema_id
from procworks.store import (
    InMemoryInstanceStore,
    InMemoryOrgStore,
    InMemorySchemaStore,
    hydrate_org,
    make_org_resolver,
)
from procworks.templates import builtin_templates

client = TestClient(api_module.app)

#: Ids as BPMN tools and the generator of this project write them.
TOOL_IDS = [
    "Activity_0abc12x", "Process_1", "Gateway_1h8xk2f", "StartEvent_1", "_6-53",
    "sid-0F3A2B1C-7D4E-4F5A-9B6C-1D2E3F4A5B6C", "id_2f1c.3", "schema_12", "act_3_split_2",
    "Prüfung_Übergabe", unicodedata.normalize("NFD", "Prüfung"), "承認_1", "x", "7",
    "constructors", "Constructor", "_proto_", "a..b", ".a",
]
UNUSABLE = {
    "": "empty",
    "a b": "characters", " a": "characters", "a\n": "characters", "a\x00b": "characters",
    "a/b": "characters", "..\\a": "characters", "../admin/reset": "characters",
    "a?b": "characters", "a#b": "characters", "a%2Fb": "characters", "a&b": "characters",
    "<b>": "characters", "a'b": "characters", 'a"b': "characters", "a:b": "characters",
    "a;b": "characters", "a\u200bb": "characters", "a\u202eb": "characters",
    "a\U0001f600": "characters",
    ".": "characters", "..": "characters", "....": "characters",
    "x" * (MAX_ID_LENGTH + 1): "length",
    **dict.fromkeys(RESERVED_IDS, "reserved"),
}
#: One id per kind of problem, for the entrances.
SAMPLES = [("a/b", "characters"), ("..", "characters"), ("__proto__", "reserved"),
           ("x" * 256, "length")]


@pytest.mark.parametrize("value", TOOL_IDS)
def test_ids_of_modelling_tools_and_of_the_generator_fit(value: str) -> None:
    assert id_problem(value) is None


def test_the_longest_id_fits() -> None:
    assert id_problem("x" * MAX_ID_LENGTH) is None


@pytest.mark.parametrize(("value", "problem"), UNUSABLE.items())
def test_everything_else_is_named_with_its_problem(value: str, problem: str) -> None:
    assert id_problem(value) == problem


# --- the entrances of the API ------------------------------------------------------


def _draft() -> str:
    return client.post("/schemas", json={"name": "Kennungen"}).json()["id"]


def _released() -> str:
    schema = _runnable(new_schema_id())
    api_module._store.put(schema)
    return schema.id


#: Entrance -> (path, body without the id, field of the id, kind in the refusal).
#: ``{draft}``/``{released}``/``{org}`` are filled per test.
ENTRANCES = {
    "data element": ("/schemas/{draft}/data-elements", {"name": "n", "data_type": "STRING"},
                     "element_id", "data_element"),
    "connector": ("/schemas/{draft}/connectors", {"name": "n", "kind": "CUSTOM"},
                  "connector_id", "connector"),
    "service template": ("/schemas/{draft}/activity-templates", {"name": "n", "executor": "MANUAL"},
                         "template_id", "activity_template"),
    "role": ("/schemas/{draft}/roles", {"name": "n"}, "role_id", "role"),
    "department": ("/schemas/{draft}/org-units", {"name": "n"}, "org_unit_id", "org_unit"),
    "person": ("/schemas/{draft}/agents", {"name": "n"}, "agent_id", "agent"),
    "revision": ("/schemas/{released}/revision", {}, "new_schema_id", "schema"),
    "shared organisation": ("/org-models", {"name": "n"}, "org_model_id", "org_model"),
    "role of a shared organisation": ("/org-models/{org}/roles", {"name": "n"}, "role_id", "role"),
    "department of a shared organisation": ("/org-models/{org}/org-units", {"name": "n"},
                                            "org_unit_id", "org_unit"),
    "person of a shared organisation": ("/org-models/{org}/agents", {"name": "n"},
                                        "agent_id", "agent"),
}


def _post(entrance: str, chosen: str | None) -> tuple[int, object]:
    path, body, field, _ = ENTRANCES[entrance]
    if "{org}" in path:
        path = path.format(org=client.post("/org-models", json={"name": "O"}).json()["id"])
    elif "{released}" in path:
        path = path.format(released=_released())
    else:
        path = path.format(draft=_draft())
    resp = client.post(path, json={**body, field: chosen})
    return resp.status_code, resp.json()


@pytest.mark.parametrize("entrance", ENTRANCES)
@pytest.mark.parametrize(("chosen", "problem"), SAMPLES)
def test_a_new_object_never_gets_an_unusable_id(entrance: str, chosen: str, problem: str) -> None:
    before = (api_module._store.list_ids(), api_module._org_store.list_ids())

    status, answer = _post(entrance, chosen)

    assert status == 422, answer
    (finding,) = answer["detail"]["findings"]  # type: ignore[index]
    assert (finding["code"], finding["params"]["kind"]) == ("OP.bad-id", ENTRANCES[entrance][3])
    assert finding["params"]["problem"] == problem
    assert len(finding["params"]["id"]) <= 80 and finding["params"]["max"] == "255"
    after = (api_module._store.list_ids(), api_module._org_store.list_ids())
    assert chosen not in {*after[0], *after[1]} and len(after[0]) - len(before[0]) <= 1


@pytest.mark.parametrize("entrance", ENTRANCES)
@pytest.mark.parametrize("chosen", ["Sachbearbeitung-Süd_1.2", None, ""])
def test_a_usable_id_or_none_is_accepted(entrance: str, chosen: str | None) -> None:
    unique = f"{chosen}.{entrance.replace(' ', '_')}" if chosen else chosen

    status, answer = _post(entrance, unique)

    assert status in (200, 201), answer
    if unique:
        assert unique in json.dumps(answer, ensure_ascii=False)


def test_a_shared_organisation_without_a_name_is_refused_with_its_reason() -> None:
    resp = client.post("/org-models", json={"name": "  "})

    assert resp.status_code == 422
    assert resp.json()["detail"]["findings"][0]["code"] == "OP.label-empty"


# --- the BPMN import -----------------------------------------------------------------


def _document(
    process: str = "P1", step: str = "A", extension: dict[str, object] | None = None
) -> str:
    from xml.sax.saxutils import quoteattr

    model = (
        f'<extensionElements><pw:model xmlns:pw="{PROCWORKS_NS}">'
        f"<![CDATA[{json.dumps(extension)}]]></pw:model></extensionElements>"
        if extension else ""
    )
    return (
        f'<definitions xmlns="{BPMN_NS}"><process id={quoteattr(process)}>{model}'
        f'<startEvent id="s"/><task id={quoteattr(step)} name="Schritt"/><endEvent id="e"/>'
        f'<sequenceFlow id="f/1" sourceRef="s" targetRef={quoteattr(step)}/>'
        f'<sequenceFlow id="f 2" sourceRef={quoteattr(step)} targetRef="e"/>'
        "</process></definitions>"
    )


def _refusal(xml: str, **kwargs: str) -> tuple[str, dict[str, str]]:
    with pytest.raises(BpmnError) as err:
        import_bpmn(xml, **kwargs)
    return err.value.code, err.value.params


@pytest.mark.parametrize(("value", "problem"), SAMPLES)
def test_the_import_refuses_the_id_of_the_process_and_of_a_step(value: str, problem: str) -> None:
    for kind, xml in (("process", _document(process=value)), ("node", _document(step=value))):
        code, params = _refusal(xml)
        assert (code, params["kind"], params["problem"]) == ("BPMN.bad-id", kind, problem)


def test_an_explicit_id_is_judged_in_place_of_the_one_in_the_document() -> None:
    assert import_bpmn(_document(process="a/b"), schema_id="neu").id == "neu"
    code, params = _refusal(_document(), schema_id="a/b")
    assert (code, params["kind"]) == ("BPMN.bad-id", "schema")


def test_the_ids_of_flows_are_not_taken_over_and_not_judged() -> None:
    """The document above names its flows ``f/1`` and ``f 2``."""

    assert import_bpmn(_document()).id == "P1"


_ELEMENT = {"name": "n", "data_type": "STRING"}


def _mask(field_id: str, *, step: str = "A") -> dict[str, object]:
    """A mask of the step ``A`` with one field of this id."""

    return {
        "data_elements": [{"id": "wert", **_ELEMENT}],
        "data_accesses": [{"node_id": "A", "element_id": "wert", "mode": "WRITE"}],
        "forms": {"A": {"node_id": step, "fields": [
            {"id": field_id, "element_id": "wert", "widget": "TEXT", "label": "Wert"}]}},
    }


_EXTENSIONS: dict[str, tuple[dict[str, object], str]] = {
    "data element": ({"data_elements": [{"id": "a/b", **_ELEMENT}]}, "data_element"),
    "connector key": ({"connectors": {"a/b": {"id": "c", "name": "n", "kind": "CUSTOM"}}},
                      "connector"),
    "connector id": ({"connectors": {"c": {"id": "a/b", "name": "n", "kind": "CUSTOM"}}},
                     "connector"),
    "service template": ({"activity_templates": {
        "a/b": {"id": "a/b", "name": "n", "executor": "MANUAL"}}}, "activity_template"),
    "role": ({"org_model": {"roles": {"a/b": {"id": "a/b", "name": "n"}}}}, "role"),
    "department": ({"org_model": {"org_units": {"a/b": {"id": "a/b", "name": "n"}}}}, "org_unit"),
    "person": ({"org_model": {"agents": {"a/b": {"id": "a/b", "name": "n"}}}}, "agent"),
    "setting of a step": ({"node_priorities": {"a/b": {}}}, "node"),
    "mask field": (_mask("a/b"), "form_field"),
}


@pytest.mark.parametrize("name", _EXTENSIONS)
def test_the_import_refuses_an_unusable_id_in_the_extension(name: str) -> None:
    extension, kind = _EXTENSIONS[name]

    code, params = _refusal(_document(extension=extension))

    assert (code, params["kind"], params["id"]) == ("BPMN.bad-id", kind, "a/b")


@pytest.mark.parametrize(("value", "problem"), [*SAMPLES, ("", "empty")])
def test_the_import_refuses_a_mask_field_with_an_unusable_id(value: str, problem: str) -> None:
    code, params = _refusal(_document(extension=_mask(value)))
    assert (code, params["kind"], params["problem"]) == ("BPMN.bad-id", "form_field", problem)

    assert import_bpmn(_document(extension=_mask("field_1"))).forms["A"].fields[0].id == "field_1"


def _named(name: str) -> dict[str, dict[str, object]]:
    """The two places of the extension where a service parameter gets its name."""

    parameter = {"name": name, "data_type": "STRING", "mandatory": False}
    return {
        "template": {"activity_templates": {
            "t": {"id": "t", "name": "n", "executor": "MANUAL", "outputs": [parameter]}}},
        "mapping": {
            "data_elements": [{"id": "wert", **_ELEMENT}],
            "data_accesses": [{"node_id": "A", "element_id": "wert", "mode": "WRITE"}],
            "service_bindings": {
                "A": {"node_id": "A", "name": "n", "parameter_mapping": {name: "wert"}}},
        },
    }


#: Names no parameter can have, with their problem. Blanks and punctuation are fine.
PARAMETER_NAMES = [("__proto__", "reserved"), ("x" * 256, "length"), ("", "empty"), ("  ", "empty")]


@pytest.mark.parametrize(("name", "problem"), PARAMETER_NAMES)
def test_a_service_parameter_needs_a_usable_name_in_the_import(name: str, problem: str) -> None:
    for extension in _named(name).values():
        code, params = _refusal(_document(extension=extension))
        assert (code, params["kind"], params["problem"]) == (
            "BPMN.bad-id", "template_parameter", problem,
        )  # fmt: skip


@pytest.mark.parametrize(("name", "problem"), PARAMETER_NAMES)
def test_a_service_parameter_needs_a_usable_name_in_the_api(name: str, problem: str) -> None:
    draft = f"/schemas/{_draft()}"
    client.post(f"{draft}/data-elements", json={**_ELEMENT, "element_id": "wert"})
    step = client.post(f"{draft}/serial-insert", json={"label": "S", "after_node_id": "start"})
    node = next(n["id"] for n in step.json()["nodes"].values() if n["label"] == "S")
    parameter = {"name": name, "data_type": "STRING"}
    for path, body in (
        ("activity-templates", {"name": "n", "executor": "MANUAL", "inputs": [parameter]}),
        ("activity-templates", {"name": "n", "executor": "MANUAL", "outputs": [parameter]}),
        ("service", {"node_id": node, "name": "n", "parameter_mapping": {name: "wert"}}),
    ):
        resp = client.post(f"{draft}/{path}", json=body)
        assert resp.status_code == 422, resp.text
        (finding,) = resp.json()["detail"]["findings"]
        assert finding["code"] == "OP.bad-id"
        assert (finding["params"]["kind"], finding["params"]["problem"]) == (
            "template_parameter", problem,
        )  # fmt: skip
    after = client.get(draft).json()
    assert (after["activity_templates"], after["service_bindings"]) == ({}, {})


def test_a_parameter_name_is_free_text_otherwise() -> None:
    name = "Betrag netto (€) / Zeile"
    for extension in _named(name).values():
        assert name in import_bpmn(_document(extension=extension)).model_dump_json()
    draft = f"/schemas/{_draft()}"
    resp = client.post(f"{draft}/activity-templates", json={
        "name": "n", "executor": "MANUAL", "inputs": [{"name": name, "data_type": "STRING"}]})
    assert resp.status_code == 200, resp.text


def test_a_stored_template_with_another_parameter_name_stays_usable() -> None:
    """The mapping *refers* to the parameter; only a new one is judged."""

    draft = serial_insert(create_empty_schema("Bestand"), "S", after_node_id="start")
    node = next(n.id for n in draft.nodes.values() if n.type is NodeType.ACTIVITY)
    draft = add_data_element(draft, "Wert", DataType.STRING, element_id="wert")
    draft = connect_data(draft, node, "wert", AccessMode.WRITE)
    draft.activity_templates["t"] = ActivityTemplate(
        id="t", name="n", executor=ExecutorKind.MANUAL,
        outputs=[TemplateParameter(name="__proto__", data_type=DataType.STRING)],
    )  # fmt: skip
    bound = assign_service(
        draft, node, "n", template_id="t", parameter_mapping={"__proto__": "wert"}
    )
    assert bound.service_bindings[node].parameter_mapping == {"__proto__": "wert"}


_FILED = {
    "connector": {"connectors": {"a": {"id": "b", "name": "n", "kind": "CUSTOM"}}},
    "activity_template": {"activity_templates": {
        "a": {"id": "b", "name": "n", "executor": "MANUAL"}}},
    "role": {"org_model": {"roles": {"a": {"id": "b", "name": "n"}}}},
    "org_unit": {"org_model": {"org_units": {"a": {"id": "b", "name": "n"}}}},
    "agent": {"org_model": {"agents": {"a": {"id": "b", "name": "n"}}}},
    "node": _mask("f", step="b"),
}


@pytest.mark.parametrize("kind", _FILED)
def test_an_object_is_filed_under_the_id_it_carries(kind: str) -> None:
    code, params = _refusal(_document(extension=_FILED[kind]))

    assert (code, params["kind"], params["id"], params["problem"]) == (
        "BPMN.bad-id", kind, "b", "mismatch",
    )  # fmt: skip


@pytest.mark.parametrize("org_id", ["org_city", "__proto__", "x" * 256])
def test_the_imported_organisation_is_the_models_own_and_has_no_id(org_id: str) -> None:
    organisation = {"id": org_id, "name": "Stadt", "roles": {"r": {"id": "r", "name": "R"}}}

    model = import_bpmn(_document(extension={"org_model": organisation}))

    assert (model.org_model.id, model.org_model_id) == (None, None)
    assert (model.org_model.name, set(model.org_model.roles)) == ("Stadt", {"r"})


def test_the_api_answers_the_import_with_the_code_and_stores_nothing() -> None:
    before = api_module._store.list_ids()

    resp = client.post("/bpmn-import", json={"xml": _document(process="../admin/reset")})

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert (detail["code"], detail["params"]["id"]) == ("BPMN.bad-id", "../admin/reset")
    assert api_module._store.list_ids() == before


def test_ids_the_import_derives_fit_as_well() -> None:
    """A gateway inserted next to a step with the longest id, and an element
    named after a reserved word: the model can be exported and imported again."""

    step = "x" * MAX_ID_LENGTH
    xml = (
        f'<definitions xmlns="{BPMN_NS}"><process id="P"><startEvent id="s"/>'
        f'<task id="{step}"/><task id="b"/><task id="c"/><task id="d"/><endEvent id="e"/>'
        f'<sequenceFlow sourceRef="s" targetRef="{step}"/>'
        f'<sequenceFlow sourceRef="{step}" targetRef="b"/>'
        f'<sequenceFlow sourceRef="{step}" targetRef="c"/>'
        '<sequenceFlow sourceRef="b" targetRef="d"/><sequenceFlow sourceRef="c" targetRef="d"/>'
        '<sequenceFlow sourceRef="d" targetRef="e"/></process></definitions>'
    )
    model = import_bpmn(xml)
    assert NodeType.AND_SPLIT in {n.type for n in model.nodes.values()}
    assert all(id_problem(node_id) is None for node_id in model.nodes)
    assert set(import_bpmn(export_bpmn(model)).nodes) == set(model.nodes)

    def flow(source: str, target: str, condition: str = "") -> str:
        inner = f"<conditionExpression>{condition}</conditionExpression>" if condition else ""
        return f'<sequenceFlow sourceRef="{source}" targetRef="{target}">{inner}</sequenceFlow>'

    xml = (
        f'<definitions xmlns="{BPMN_NS}"><process id="P"><startEvent id="s"/><task id="a"/>'
        '<exclusiveGateway id="g"/><task id="b"/><task id="c"/><exclusiveGateway id="j"/>'
        '<endEvent id="e"/>' + flow("s", "a") + flow("a", "g")
        + flow("g", "b", "constructor &lt; 10") + flow("g", "c", "constructor &gt;= 10")
        + flow("b", "j") + flow("c", "j") + flow("j", "e") + "</process></definitions>"
    )
    model = import_bpmn(xml)
    (element,) = model.data_elements.values()
    assert element.name == "constructor" and id_problem(element.id) is None
    assert import_bpmn(export_bpmn(model)).data_elements == model.data_elements


# --- exports of the delivered models ---------------------------------------------------


def _delivered() -> list[ProcessSchema]:
    """The two demo data sets and the template library, as an export sees them
    (with the shared organisation filled in)."""

    store, orgs = InMemorySchemaStore(), InMemoryOrgStore()
    for load in (load_demo, load_o2c):
        load(schema_store=store, instance_store=InMemoryInstanceStore(), org_store=orgs,
             audit_log=InMemoryAuditLog())
    models = [store.get(schema_id) for schema_id in store.list_ids()]
    resolver = make_org_resolver(orgs)
    return [hydrate_org(m, resolver) for m in models if m is not None] + [
        t.blueprint for t in builtin_templates()
    ]


def test_every_delivered_model_can_be_exported_and_imported_again() -> None:
    """Models with a sub-process step stay out of the import for another,
    documented reason -- never because of an id."""

    imported = 0
    for model in _delivered():
        try:
            again = import_bpmn(export_bpmn(model))
        except BpmnError as exc:
            assert exc.code == "BPMN.unsupported", (model.id, exc.code, exc.params)
            assert any(n.type is NodeType.SUBPROCESS for n in model.nodes.values())
            continue
        imported += 1
        assert (again.id, set(again.nodes)) == (model.id, set(model.nodes))
        assert set(again.data_elements) == set(model.data_elements)
    assert imported > 10


# --- stored objects keep the id they have -------------------------------------------------


def _runnable(schema_id: str, *, step_id: str = "act_1", role: str = "sb", agent: str = "ada",
              element: str = "betrag") -> ProcessSchema:
    """A released one-step model, built with these ids as an earlier version
    accepted them (put in place directly, past the operations)."""

    draft = serial_insert(create_empty_schema("Bestand"), "Prüfen", after_node_id="start")
    made = next(n.id for n in draft.nodes.values() if n.type is NodeType.ACTIVITY)
    draft = add_role(draft, "SB", role_id="the-role")
    draft = add_agent(draft, "Ada", role_ids=["the-role"], agent_id="the-agent")
    draft = add_data_element(draft, "Betrag", DataType.INTEGER, element_id="the-element")
    draft = assign_staff_rule(draft, made, StaffRule(kind=StaffRuleKind.ROLE, ref="the-role"))
    text = release(draft).model_dump_json()
    renamed = {draft.id: schema_id, made: step_id, "the-role": role, "the-agent": agent,
               "the-element": element}
    for old, new in renamed.items():
        text = text.replace(json.dumps(old), json.dumps(new))
    return ProcessSchema.model_validate_json(text)


@pytest.mark.parametrize(
    ("schema_id", "part"),
    [("Bestand alt", "a b"), ("constructor", "__proto__"), ("bestand:1", "<b>")],
)
def test_a_stored_model_with_another_id_stays_usable(schema_id: str, part: str) -> None:
    stored = _runnable(schema_id, step_id=part, role=part, agent=f"{part}2", element=part)
    assert validate(stored) == []
    api_module._store.put(stored)
    path = f"/schemas/{schema_id}"

    assert client.get(path).json()["id"] == schema_id
    assert client.get(f"{path}/validation").json()["findings"] == []
    started = client.post(f"{path}/instances")
    assert started.status_code == 201, started.text
    done = client.post(
        f"/instances/{started.json()['id']}/complete",
        json={"node_id": part, "agent_id": f"{part}2", "outputs": {}},
    )
    assert done.status_code == 200, done.text
    assert done.json()["state"] == "COMPLETED"

    draft = client.post(f"{path}/revision", json={})
    assert draft.status_code == 200, draft.text
    revised = f"/schemas/{draft.json()['id']}"
    renamed = client.patch(f"{revised}/data-elements/{part}", json={"name": "Summe"})
    assert renamed.status_code == 200, renamed.text
    assert client.post(f"{revised}/roles", json={"name": "Leitung"}).status_code == 200
    removed = client.delete(f"{revised}/data-elements/{part}")
    assert removed.status_code == 200, removed.text
    assert part not in removed.json()["data_elements"]
    released = client.post(f"{revised}/release")
    assert released.status_code == 200, released.text
    dropped = client.post(f"{revised}/revision", json={}).json()["id"]
    dropped_step = client.delete(f"/schemas/{dropped}/nodes/{part}")
    assert dropped_step.status_code == 200, dropped_step.text
    assert part not in dropped_step.json()["nodes"]


def test_the_operations_judge_only_the_new_id() -> None:
    model = _runnable("a b", step_id="c d").model_copy(
        update={"lifecycle_state": LifecycleState.ENTWURF}
    )
    assert "c d" in serial_insert(model, "Neu", after_node_id="c d").nodes
    assert "c d" in parallel_insert(model, ["Eins", "Zwei"], after_node_id="c d").nodes
    with pytest.raises(CorrectnessError) as err:
        add_role(model, "Neu", role_id="e f")
    assert [f.code for f in err.value.findings] == ["OP.bad-id"]


# --- the client ------------------------------------------------------------------------


@needs_node
def test_the_refusal_names_the_id_and_what_is_allowed(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const say = (code, params) =>
  findingText({ code, message: "raw", params: { max: "255", ...params } }, { withHint: true });
return {
  op: say("OP.bad-id", { kind: "connector", id: "a b", problem: "characters" }),
  long: say("OP.bad-id", { kind: "role", id: "xxx…", problem: "length" }),
  file: say("BPMN.bad-id", { kind: "node", id: "a/b", problem: "characters" }),
  word: say("BPMN.bad-id", { kind: "process", id: "constructor", problem: "reserved" }),
  field: say("BPMN.bad-id", { kind: "form_field", id: "", problem: "empty" }),
  other: say("BPMN.bad-id", { kind: "role", id: "b", problem: "mismatch" }),
  parameter: say("OP.bad-id", { kind: "template_parameter", id: "", problem: "empty" }),
};
""",
        tmp_path,
    )
    text = {key: json.dumps(value, ensure_ascii=False) for key, value in res.items()}
    assert "Der Connector kann die Kennung „a b“ nicht bekommen" in text["op"]
    assert "Buchstaben, Ziffern, „_“, „-“ und „.“" in text["op"]
    assert "höchstens 255 Zeichen" in text["long"]
    assert "„a/b“ (ID eines Schritts" in text["file"] and "Modellierwerkzeug" in text["file"]
    assert "fest vergeben" in text["word"] and "ID des Prozesses" in text["word"]
    assert "Feld einer Aufgabenmaske" in text["field"]
    assert "unter einer anderen Kennung" in text["other"]
    assert "Parameter eines Dienstes" in text["parameter"] and "Erlaubt" not in text["parameter"]
    assert "raw" not in "".join(text.values())


@needs_node
def test_the_drawing_does_not_depend_on_how_a_step_or_department_is_called(tmp_path: Path) -> None:
    """The same model with ordinary ids and with names every object has gives
    the same positions, in both layouts, and the same department tree."""

    res = run_app_js(
        r"""
// As the API answers: JSON text, so "__proto__" is an ordinary own key.
const keyed = (entries) => `{${entries.map((e) => `"${e.id}": ${JSON.stringify(e)}`).join(",")}}`;
const TYPES = ["START", "AND_SPLIT", "ACTIVITY", "ACTIVITY", "AND_JOIN", "END"];
const EDGES = [[0, 1], [1, 2], [1, 3], [2, 4], [3, 4], [4, 5]];
const model = (ids) => ({
  nodes: JSON.parse(keyed(ids.map((id, i) => ({ id, label: "S" + i, type: TYPES[i] })))),
  edges: EDGES.map(([s, t]) => ({ source: ids[s], target: ids[t], type: "CONTROL" })),
  data_elements: {}, data_accesses: [], staff_rules: Object.create(null),
});
const plain = ["n0", "n1", "n2", "n3", "n4", "n5"];
const names = ["valueOf", "constructor", "__proto__", "toString", "hasOwnProperty",
  "isPrototypeOf"];
const spots = (layout, ids) => {
  const { pos } = layout(model(ids));
  return ids.map((id) => pos[id]);
};
const units = (ids) => {
  const list = ids.map((id, i) => ({ id, name: "U" + i, parent_id: i ? ids[i - 1] : null }));
  return textOf(orgUnitPanel({ agents: {}, org_units: JSON.parse(keyed(list)) }, false));
};
return {
  spine: [spots(layoutSchemaSpine, plain), spots(layoutSchemaSpine, names)],
  stacked: [spots(layoutSchemaStacked, plain), spots(layoutSchemaStacked, names)],
  loops: loopPairsOf(model(names)).length,
  units: [units(plain), units(names)],
};
""",
        tmp_path,
    )
    for layout in ("spine", "stacked"):
        ordinary, reserved = res[layout]
        assert ordinary == reserved and all(ordinary), layout
    assert res["loops"] == 0
    assert res["units"][0] == res["units"][1]
    assert "U5" in res["units"][0]
