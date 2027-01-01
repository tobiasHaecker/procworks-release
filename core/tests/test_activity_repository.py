# SPDX-License-Identifier: BUSL-1.1
"""Activity Repository correctness tests (rules A1-A3, Section 6).

A template carries a typed I/O interface and an executor. Binding a template to
an ACTIVITY node must reference an existing template (A1), keep the binding's
``automatic`` flag consistent with the executor (A2), and bind the interface
type-conformantly (A3). Free-form bindings without a template stay valid.
"""

from __future__ import annotations

import pytest
from staffing import staffed

from procworks import (
    AccessMode,
    ActivityTemplate,
    ConnectorKind,
    DataType,
    ExecutorKind,
    ProcessSchema,
    ServiceBinding,
    TemplateParameter,
    add_activity_template,
    add_data_element,
    assign_service,
    bind_external_data,
    bind_sql_write,
    connect_data,
    create_empty_schema,
    delete_node,
    register_connector,
    release,
    rename_node,
    serial_insert,
    unassign_service,
    validate,
)
from procworks.model import AutomationKind, DataSourceKind, FilterOperator, QueryFilter
from procworks.validator import CorrectnessError


def _activity_id(schema: ProcessSchema, label: str) -> str:
    return next(n.id for n in schema.nodes.values() if n.label == label)


def _schema_with_activity() -> tuple[ProcessSchema, str]:
    schema = create_empty_schema("Repo", schema_id="repo")
    schema = serial_insert(schema, "Erfassen", after_node_id="start")
    return schema, _activity_id(schema, "Erfassen")


def test_add_activity_template_stores_template() -> None:
    schema, _ = _schema_with_activity()
    schema = add_activity_template(
        schema, "Antrag erfassen", ExecutorKind.MANUAL, template_id="t1"
    )
    assert "t1" in schema.activity_templates
    assert schema.activity_templates["t1"].is_automatic is False


def test_assign_manual_template_is_interactive() -> None:
    schema, act = _schema_with_activity()
    schema = add_activity_template(
        schema, "Erfassen", ExecutorKind.MANUAL, template_id="t1"
    )
    schema = assign_service(schema, act, "Erfassen", template_id="t1")
    # MANUAL templates are interactive: automatic is derived as False.
    assert schema.service_bindings[act].automatic is False
    assert validate(schema) == []


def test_assign_service_template_is_automatic() -> None:
    schema, act = _schema_with_activity()
    schema = add_activity_template(
        schema, "Berechnen", ExecutorKind.SERVICE, template_id="t1"
    )
    schema = assign_service(schema, act, "Berechnen", template_id="t1")
    # SERVICE templates run automatically: automatic is derived as True.
    assert schema.service_bindings[act].automatic is True
    assert validate(schema) == []


def test_assign_unknown_template_rejected_by_operation() -> None:
    schema, act = _schema_with_activity()
    with pytest.raises(CorrectnessError, match=r"\[OP\]"):
        assign_service(schema, act, "X", template_id="ghost")


def test_unknown_template_is_a1() -> None:
    schema, act = _schema_with_activity()
    # Build a binding that references a missing template directly.
    schema.service_bindings[act] = ServiceBinding(
        node_id=act, name="X", template_id="ghost"
    )
    findings = validate(schema)
    assert any(f.rule == "A1" for f in findings)


def test_automatic_mismatch_is_a2() -> None:
    schema, act = _schema_with_activity()
    schema.activity_templates["t1"] = ActivityTemplate(
        id="t1", name="Erfassen", executor=ExecutorKind.MANUAL
    )
    # MANUAL template but binding claims automatic -> A2.
    schema.service_bindings[act] = ServiceBinding(
        node_id=act, name="Erfassen", automatic=True, template_id="t1"
    )
    findings = validate(schema)
    assert any(f.rule == "A2" for f in findings)


def test_conformant_interface_ok() -> None:
    schema, act = _schema_with_activity()
    schema = add_data_element(schema, "betrag", DataType.FLOAT, element_id="betrag")
    # The bound input must be supplied before the step (see the supply tests).
    schema = connect_data(schema, act, "betrag", AccessMode.WRITE)
    schema = serial_insert(schema, "Pruefen", after_node_id=act)
    act = _activity_id(schema, "Pruefen")
    schema = add_activity_template(
        schema,
        "Pruefen",
        ExecutorKind.SERVICE,
        inputs=[TemplateParameter(name="wert", data_type=DataType.FLOAT)],
        template_id="t1",
    )
    schema = assign_service(
        schema, act, "Pruefen", template_id="t1", parameter_mapping={"wert": "betrag"}
    )
    assert validate(schema) == []


def test_mandatory_parameter_not_bound_is_a3() -> None:
    schema, act = _schema_with_activity()
    schema = add_activity_template(
        schema,
        "Pruefen",
        ExecutorKind.SERVICE,
        inputs=[TemplateParameter(name="wert", data_type=DataType.FLOAT)],
        template_id="t1",
    )
    with pytest.raises(CorrectnessError) as exc:
        assign_service(schema, act, "Pruefen", template_id="t1")
    assert any(f.rule == "A3" for f in exc.value.findings)


def test_parameter_type_mismatch_is_a3() -> None:
    schema, act = _schema_with_activity()
    schema = add_data_element(schema, "name", DataType.STRING, element_id="name")
    schema = add_activity_template(
        schema,
        "Pruefen",
        ExecutorKind.SERVICE,
        inputs=[TemplateParameter(name="wert", data_type=DataType.FLOAT)],
        template_id="t1",
    )
    with pytest.raises(CorrectnessError) as exc:
        assign_service(
            schema, act, "Pruefen", template_id="t1", parameter_mapping={"wert": "name"}
        )
    assert any(f.rule == "A3" for f in exc.value.findings)


def test_unknown_parameter_name_is_a3() -> None:
    schema, act = _schema_with_activity()
    schema = add_data_element(schema, "betrag", DataType.FLOAT, element_id="betrag")
    schema = add_activity_template(
        schema, "Pruefen", ExecutorKind.SERVICE, template_id="t1"
    )
    with pytest.raises(CorrectnessError) as exc:
        assign_service(
            schema, act, "Pruefen", template_id="t1", parameter_mapping={"x": "betrag"}
        )
    assert any(f.rule == "A3" for f in exc.value.findings)


def test_free_form_binding_without_template_stays_valid() -> None:
    schema, act = _schema_with_activity()
    schema = assign_service(schema, act, "Freie Bindung", automatic=True)
    assert schema.service_bindings[act].template_id is None
    assert validate(schema) == []


def test_unassign_service_removes_binding() -> None:
    """A service can be removed again; the draft stays correct (inverse of
    assign_service -- B1 'every step has a service' is only enforced at
    release, so a service-less draft node is well-formed)."""
    schema, act = _schema_with_activity()
    schema = assign_service(schema, act, "Freie Bindung")
    assert act in schema.service_bindings

    schema = unassign_service(schema, act)
    assert act not in schema.service_bindings
    assert validate(schema) == []


def test_unassign_service_without_binding_raises() -> None:
    schema, act = _schema_with_activity()
    with pytest.raises(CorrectnessError) as exc:
        unassign_service(schema, act)
    assert any(f.rule == "OP" for f in exc.value.findings)


def test_unassign_service_rejected_on_released_schema() -> None:
    """A released schema is immutable: removing a service is rejected (R0) and
    the binding stays -- a live process keeps its executor."""
    schema, act = _schema_with_activity()
    schema = assign_service(schema, act, "Freie Bindung")
    schema = release(staffed(schema))
    with pytest.raises(CorrectnessError) as exc:
        unassign_service(schema, act)
    assert any(f.rule == "R0" for f in exc.value.findings)
    assert act in schema.service_bindings


# --- A3 supply: a bound mandatory input has a value before the step runs ---


def _writer_and_service(
    *, write: bool = True, param_mandatory: bool = True, bind: bool = True
) -> tuple[ProcessSchema, str, str]:
    """``start -> Erfassen -> Pruefen -> end`` with a template on "Pruefen".

    "Erfassen" writes ``betrag`` (mandatory) unless ``write`` is false; the
    SERVICE template "t1" of "Pruefen" has the input ``wert`` (mandatory unless
    ``param_mandatory`` is false), mapped to ``betrag`` -- unless ``bind`` is
    false, then the template exists but is not bound yet.

    :returns: the schema, the id of "Erfassen" and the id of "Pruefen".
    """

    schema, writer = _schema_with_activity()
    schema = add_data_element(schema, "betrag", DataType.FLOAT, element_id="betrag")
    if write:
        schema = connect_data(schema, writer, "betrag", AccessMode.WRITE)
    schema = serial_insert(schema, "Pruefen", after_node_id=writer)
    service = _activity_id(schema, "Pruefen")
    schema = add_activity_template(
        schema,
        "Pruefen",
        ExecutorKind.SERVICE,
        inputs=[
            TemplateParameter(
                name="wert", data_type=DataType.FLOAT, mandatory=param_mandatory
            )
        ],
        template_id="t1",
    )
    if bind:
        schema = assign_service(
            schema, service, "Pruefen", template_id="t1", parameter_mapping={"wert": "betrag"}
        )
    return schema, writer, service


def _unsupplied(findings: list) -> list:
    return [f for f in findings if f.code == "A3.input-unsupplied"]


def test_bound_input_written_before_the_step_is_supplied() -> None:
    schema, _, _ = _writer_and_service()
    assert validate(schema) == []


def test_bound_input_never_written_is_rejected_with_its_reason() -> None:
    """The gap this rule closes: nothing writes the element a mandatory input
    is bound to, so the connected system would get no value at runtime. Before
    the fix the binding passed A3 (bound, type fits) and D1 (no data access)."""

    schema, _, service = _writer_and_service(write=False, bind=False)
    with pytest.raises(CorrectnessError) as exc:
        assign_service(
            schema, service, "Pruefen", template_id="t1", parameter_mapping={"wert": "betrag"}
        )
    hits = _unsupplied(exc.value.findings)
    assert len(hits) == 1
    assert hits[0].rule == "A3"
    assert hits[0].node_id == service
    # Ids, not display names: renaming must not turn an old finding into a new one.
    assert hits[0].params == {"param": "wert", "element": "betrag"}


def test_deleting_the_only_writer_of_a_bound_input_is_rejected() -> None:
    """No D1 finding is involved (the step has no data access); the refusal
    comes from the supply check alone."""

    schema, writer, service = _writer_and_service()
    with pytest.raises(CorrectnessError) as exc:
        delete_node(schema, writer)
    assert [f.code for f in exc.value.findings] == ["A3.input-unsupplied"]
    assert exc.value.findings[0].node_id == service


def test_a_write_by_the_step_itself_does_not_supply_its_input() -> None:
    """Edge case: the value is produced *by* the step, so it cannot be its input."""

    schema, _, service = _writer_and_service(write=False, bind=False)
    schema = connect_data(schema, service, "betrag", AccessMode.WRITE)
    schema.service_bindings[service] = ServiceBinding(
        node_id=service,
        name="Pruefen",
        automatic=True,
        template_id="t1",
        parameter_mapping={"wert": "betrag"},
    )
    assert [f.code for f in validate(schema)] == ["A3.input-unsupplied"]


def test_optional_input_needs_no_prior_write() -> None:
    schema, _, service = _writer_and_service(write=False, param_mandatory=False)
    assert validate(schema) == []
    assert schema.service_bindings[service].parameter_mapping == {"wert": "betrag"}


def test_output_parameter_needs_no_prior_write() -> None:
    """An output is written *by* the service -- the supply rule is for inputs."""

    schema, act = _schema_with_activity()
    schema = add_data_element(schema, "ergebnis", DataType.FLOAT, element_id="ergebnis")
    schema = add_activity_template(
        schema,
        "Berechnen",
        ExecutorKind.SERVICE,
        outputs=[TemplateParameter(name="summe", data_type=DataType.FLOAT)],
        template_id="t1",
    )
    schema = assign_service(
        schema, act, "Berechnen", template_id="t1", parameter_mapping={"summe": "ergebnis"}
    )
    assert validate(schema) == []


def test_stored_model_with_the_gap_stays_editable_but_cannot_be_released() -> None:
    """Repair path: a model stored before the rule existed carries the finding
    as an old one. Unrelated edits go on; the release demands zero findings."""

    schema, _, service = _writer_and_service()
    # Simulate the stored old state: the element is no longer written anywhere.
    schema.data_accesses = []
    assert [f.code for f in validate(schema)] == ["A3.input-unsupplied"]

    edited = serial_insert(schema, "Notiz", after_node_id="start")
    assert [f.code for f in validate(edited)] == ["A3.input-unsupplied"]
    # Renaming the step that carries the old finding is no new finding either.
    edited = rename_node(edited, service, "Pruefen Betrag")
    assert [f.code for f in validate(edited)] == ["A3.input-unsupplied"]

    with pytest.raises(CorrectnessError) as exc:
        release(staffed(edited))
    assert "A3.input-unsupplied" in [f.code for f in exc.value.findings]
    assert service in edited.service_bindings


def test_connector_element_does_not_supply_a_template_input() -> None:
    """Unlike D1, a connector-read element is no substitute here: the runtime
    hands a template input only from the stored case data, and connector values
    reach the worker under the element id, never under the parameter name."""

    schema, writer, service = _writer_and_service(write=False, bind=False)
    schema = add_data_element(schema, "kunden_nr", DataType.INTEGER, element_id="kunden_nr")
    schema = connect_data(schema, writer, "kunden_nr", AccessMode.WRITE)
    schema = add_data_element(schema, "kunde", DataType.FLOAT, element_id="kunde")
    schema = register_connector(schema, "ERP", ConnectorKind.MS_SQL, connector_id="erp")
    schema = bind_external_data(
        schema, "kunde", connector_id="erp", entity="kunden", key_element_id="kunden_nr"
    )
    with pytest.raises(CorrectnessError) as exc:
        assign_service(
            schema, service, "Pruefen", template_id="t1", parameter_mapping={"wert": "kunde"}
        )
    hits = _unsupplied(exc.value.findings)
    assert [h.params for h in hits] == [{"param": "wert", "element": "kunde"}]


def test_manual_template_input_needs_no_prior_write() -> None:
    """A MANUAL template is performed by a person; its mapping is never handed
    to a system, so there is nothing to supply."""

    schema, act = _schema_with_activity()
    schema = add_data_element(schema, "betrag", DataType.FLOAT, element_id="betrag")
    schema = add_activity_template(
        schema,
        "Freigabe",
        ExecutorKind.MANUAL,
        inputs=[TemplateParameter(name="wert", data_type=DataType.FLOAT)],
        template_id="t1",
    )
    schema = assign_service(
        schema, act, "Freigabe", template_id="t1", parameter_mapping={"wert": "betrag"}
    )
    assert validate(schema) == []


def _external_betrag(
    writer_automation: AutomationKind | None, *, writer_automatic: bool = True
) -> ProcessSchema:
    """``_writer_and_service`` with ``betrag`` turned EXTERNAL.

    ``writer_automation`` None leaves "Erfassen" interactive (no binding);
    otherwise "Erfassen" gets that automation, ``automatic`` as given (the
    runtime routes by ``automation`` with topic/endpoint, not by ``automatic``).
    """

    schema, writer, _ = _writer_and_service()
    # A valid scalar write-back: its filter key is set by a step before.
    schema = serial_insert(schema, "Anlegen", after_node_id="start")
    schema = add_data_element(schema, "kunden_nr", DataType.INTEGER, element_id="kunden_nr")
    schema = connect_data(schema, _activity_id(schema, "Anlegen"), "kunden_nr", AccessMode.WRITE)
    schema = register_connector(schema, "ERP", ConnectorKind.MS_SQL, connector_id="erp")
    schema = bind_sql_write(
        schema,
        "betrag",
        connector_id="erp",
        entity="Kunde",
        column="betrag",
        column_type=DataType.FLOAT,
        filters=[
            QueryFilter(
                column="kd_id",
                column_type=DataType.INTEGER,
                operator=FilterOperator.EQ,
                key_element_id="kunden_nr",
            )
        ],
        unique_column="kd_id",
    )
    schema = schema.model_copy(deep=True)
    assert schema.data_elements["betrag"].source is DataSourceKind.EXTERNAL
    if writer_automation is not None:
        schema.service_bindings[writer] = ServiceBinding(
            node_id=writer,
            name="Erfassen",
            automatic=writer_automatic,
            automation=writer_automation,
            topic="erfassen" if writer_automation is AutomationKind.EXTERNAL_TASK else None,
            endpoint_ref="erp-erfassen"
            if writer_automation is AutomationKind.HTTP_PUSH
            else None,
        )
    return schema


@pytest.mark.parametrize(
    "automation", [AutomationKind.EXTERNAL_TASK, AutomationKind.HTTP_PUSH]
)
def test_external_element_written_by_an_externally_driven_step_does_not_supply(
    automation: AutomationKind,
) -> None:
    """Such a step writes an EXTERNAL element only to its connector, never into
    the case data the runtime fills template inputs from."""

    findings = validate(_external_betrag(automation))
    # The fixture is valid apart from the gap under test.
    assert [f.code for f in findings] == ["A3.input-unsupplied"]
    assert findings[0].params == {"param": "wert", "element": "betrag"}


@pytest.mark.parametrize(
    "automation", [AutomationKind.EXTERNAL_TASK, AutomationKind.HTTP_PUSH]
)
def test_external_write_by_an_integration_step_not_flagged_automatic_does_not_supply(
    automation: AutomationKind,
) -> None:
    """Edge case: the runtime hands a step to a worker by ``automation`` with
    topic/endpoint, not by ``automatic`` -- so a stored ``automatic=False``
    does not make its write reach the case data."""

    schema = _external_betrag(automation, writer_automatic=False)
    hits = _unsupplied(validate(schema))
    assert [h.params for h in hits] == [{"param": "wert", "element": "betrag"}]


def test_external_write_by_an_external_task_without_topic_supplies() -> None:
    """Edge case: without a topic the runtime creates no task; the step is
    completed through the regular path, which stores its writes in the case data."""

    schema = _external_betrag(AutomationKind.EXTERNAL_TASK)
    writer = _activity_id(schema, "Erfassen")
    schema.service_bindings[writer].topic = None
    assert _unsupplied(validate(schema)) == []


def test_external_write_by_an_external_task_with_blank_topic_does_not_supply() -> None:
    """Edge case pinned to the runtime: it creates a task even on a blank topic
    (I1 reports that separately), so the write still goes only to the connector."""

    schema = _external_betrag(AutomationKind.EXTERNAL_TASK)
    writer = _activity_id(schema, "Erfassen")
    schema.service_bindings[writer].topic = "  "
    hits = _unsupplied(validate(schema))
    assert [h.params for h in hits] == [{"param": "wert", "element": "betrag"}]


@pytest.mark.parametrize(
    "automation", [AutomationKind.EXTERNAL_TASK, AutomationKind.HTTP_PUSH]
)
def test_integration_step_not_flagged_automatic_is_still_checked(
    automation: AutomationKind,
) -> None:
    """The runtime would hand this step's mapping to a worker; a stored I2
    mismatch must not hide that the input has no value."""

    schema, _, service = _writer_and_service(write=False, bind=False)
    schema = schema.model_copy(deep=True)
    schema.service_bindings[service] = ServiceBinding(
        node_id=service,
        name="Pruefen",
        automatic=False,
        automation=automation,
        topic="pruefen" if automation is AutomationKind.EXTERNAL_TASK else None,
        endpoint_ref="pruefen" if automation is AutomationKind.HTTP_PUSH else None,
        template_id="t1",
        parameter_mapping={"wert": "betrag"},
    )
    hits = _unsupplied(validate(schema))
    assert [(h.node_id, h.params) for h in hits] == [
        (service, {"param": "wert", "element": "betrag"})
    ]


@pytest.mark.parametrize("automation", [None, AutomationKind.MANUAL_NONE])
def test_external_element_written_into_the_case_data_supplies(
    automation: AutomationKind | None,
) -> None:
    """Edge case: an interactive completion, or an automatic step completed
    through the regular completion path, stores the value in the case data --
    so the write does supply the input."""

    assert _unsupplied(validate(_external_betrag(automation))) == []


def test_automatic_binding_of_a_manual_template_is_still_checked() -> None:
    """A stored A2 mismatch (automatic step, MANUAL template) is handed to a
    system all the same; its inputs must not escape the supply check."""

    schema, act = _schema_with_activity()
    schema = add_data_element(schema, "betrag", DataType.FLOAT, element_id="betrag")
    schema.activity_templates["t1"] = ActivityTemplate(
        id="t1",
        name="Freigabe",
        executor=ExecutorKind.MANUAL,
        inputs=[TemplateParameter(name="wert", data_type=DataType.FLOAT)],
    )
    schema.service_bindings[act] = ServiceBinding(
        node_id=act,
        name="Freigabe",
        automatic=True,
        template_id="t1",
        parameter_mapping={"wert": "betrag"},
    )
    codes = [f.code for f in validate(schema)]
    assert codes == ["A2.executor-mismatch", "A3.input-unsupplied"]


def test_interactive_binding_of_an_automatic_template_is_not_checked() -> None:
    """The runtime goes by the binding: ``automatic=False`` is a person's task,
    the mapping is never handed to a system (A2 reports the mismatch)."""

    schema, act = _schema_with_activity()
    schema = add_data_element(schema, "betrag", DataType.FLOAT, element_id="betrag")
    schema.activity_templates["t1"] = ActivityTemplate(
        id="t1",
        name="Pruefen",
        executor=ExecutorKind.SERVICE,
        inputs=[TemplateParameter(name="wert", data_type=DataType.FLOAT)],
    )
    schema.service_bindings[act] = ServiceBinding(
        node_id=act,
        name="Pruefen",
        automatic=False,
        template_id="t1",
        parameter_mapping={"wert": "betrag"},
    )
    assert [f.code for f in validate(schema)] == ["A2.executor-mismatch"]
