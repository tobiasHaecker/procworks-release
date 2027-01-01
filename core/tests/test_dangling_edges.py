# SPDX-License-Identifier: BUSL-1.1
"""Every edge of a model connects two steps that exist -- the validator says so.

All rules that walk the graph (reachability, blocks, loops, must-analyses,
critical path) take both ends of an edge for granted. So the validator states
it itself, before any of them:

* an edge to or from a step that does not exist is always the finding
  ``K1.dangling-edge``, with the edge and the missing end by name;
* ``validate`` then ends with exactly these findings -- it never raises and
  never calls such a model correct, whatever else it contains;
* such a finding is never tolerated as an old one: the model stays readable,
  but no operation, ad-hoc change, revision, template, release, test instance
  or migration builds on it.

No operation and no import creates such an edge; it stands for a stored model
that was damaged outside the application.
"""

from __future__ import annotations

import itertools
import random
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from planted import plant
from staffing import staffed
from web_vm import needs_node, run_app_js

import procworks.api as api_module
from procworks import (
    CorrectnessError,
    ProcessInstance,
    ProcessSchema,
    ProcessTemplate,
    StaffRule,
    StaffRuleKind,
    TemplateOrigin,
    ValidationFinding,
    adhoc_delete_node,
    adhoc_insert_activity,
    adhoc_rename_activity,
    check_executable,
    check_migration,
    create_empty_schema,
    delete_node,
    demo,
    demo_o2c,
    insert_subprocess,
    instantiate,
    instantiate_template,
    move_node,
    new_revision,
    parallel_insert,
    raise_if_findings_added,
    release,
    remove_sync_edge,
    rename_node,
    save_as_template,
    serial_insert,
    set_deadline,
    validate,
)
from procworks.audit import InMemoryAuditLog, conformance
from procworks.metrics import model_report
from procworks.migration import draft_test_findings
from procworks.model import (
    AccessMode,
    ControlEdge,
    DataAccess,
    DataElement,
    DataType,
    EdgeType,
    LifecycleState,
    Node,
    NodeType,
)
from procworks.simulation import simulate
from procworks.store import (
    InMemoryInstanceStore,
    InMemoryOrgStore,
    InMemorySchemaStore,
    make_resolver,
)
from procworks.templates import builtin_templates
from procworks.validator import (
    SchemaResolver,
    _structure_broken,
    dangling_edge_findings,
    performer_reference_candidates,
)
from procworks.worklist_priority import remaining_critical_path_seconds

client = TestClient(api_module.app)
_ids = (f"dangling-{n}" for n in itertools.count(1))

#: The id the damaged models name although no step carries it.
_GONE = "weg"


def _model(
    nodes: dict[str, NodeType], edges: list[tuple[str, str]], writers: tuple[str, ...] = ()
) -> ProcessSchema:
    """A model as it lies in a store, built past the operations on purpose.

    ``writers`` are the steps that must write the one data element.
    """

    schema = ProcessSchema(
        id=next(_ids),
        name="Bestand",
        nodes={key: Node(id=key, type=kind, label=key.upper()) for key, kind in nodes.items()},
        edges=[ControlEdge(source=source, target=target) for source, target in edges],
    )
    schema.data_elements["d"] = DataElement(id="d", name="Wert", data_type=DataType.STRING)
    schema.data_accesses = [
        DataAccess(node_id=step, element_id="d", mode=AccessMode.WRITE) for step in writers
    ]
    return schema


def _chain_with_a_missing_step() -> ProcessSchema:
    """``start -> a -> (weg) -> b -> end``: the step between A and B is gone."""

    return _model(
        {"start": NodeType.START, "a": NodeType.ACTIVITY, "b": NodeType.ACTIVITY,
         "end": NodeType.END},
        [("start", "a"), ("a", _GONE), (_GONE, "b"), ("b", "end")],
    )


def _block_with_an_extra_edge(*writers: str) -> ProcessSchema:
    """A sound AND block, one more edge from nowhere into its join."""

    return _model(
        {"start": NodeType.START, "s": NodeType.AND_SPLIT, "a": NodeType.ACTIVITY,
         "b": NodeType.ACTIVITY, "j": NodeType.AND_JOIN, "c": NodeType.ACTIVITY,
         "end": NodeType.END},
        [("start", "s"), ("s", "a"), ("s", "b"), ("a", "j"), ("b", "j"), ("j", "c"),
         ("c", "end"), (_GONE, "j")],
        writers,
    )


def _rows(findings: list[ValidationFinding]) -> list[tuple[str | None, str | None, dict[str, str]]]:
    return [(f.code, f.node_id, f.params) for f in findings]


def _codes(findings: list[ValidationFinding]) -> set[str | None]:
    return {f.code for f in findings}


# --- the finding ----------------------------------------------------------------


def test_a_chain_whose_step_is_gone_names_both_edges() -> None:
    findings = validate(_chain_with_a_missing_step())

    assert _rows(findings) == [
        ("K1.dangling-edge", "a", {"from": "A", "to": _GONE, "missing": _GONE}),
        ("K1.dangling-edge", "b", {"from": _GONE, "to": "B", "missing": _GONE}),
    ]
    assert {f.rule for f in findings} == {"K1"}
    assert _structure_broken(_chain_with_a_missing_step())  # degrees and blocks look sound


@pytest.mark.parametrize("writers", [(), ("a",), ("a", "c"), ("a", "b")])
def test_an_edge_from_nowhere_into_a_join_is_the_only_finding(writers: tuple[str, ...]) -> None:
    """Whoever writes what in the block: the result is this one finding, not
    an exception and not a statement about a graph that is none."""

    findings = validate(_block_with_an_extra_edge(*writers))

    assert _rows(findings) == [
        ("K1.dangling-edge", "j", {"from": _GONE, "to": "J", "missing": _GONE})
    ]


def test_an_edge_without_any_end_names_both_ids_and_no_step() -> None:
    schema = _block_with_an_extra_edge()
    schema.edges[-1] = ControlEdge(source=_GONE, target="fort")
    schema.edges.append(ControlEdge(source=_GONE, target=_GONE))

    assert _rows(validate(schema)) == [
        ("K1.dangling-edge", None, {"from": _GONE, "to": "fort", "missing": "weg, fort"}),
        ("K1.dangling-edge", None, {"from": _GONE, "to": _GONE, "missing": _GONE}),
    ]


def test_an_intact_model_has_no_such_finding() -> None:
    """The same block without the extra edge: correct as before, and parallel
    writers are still what the data-flow rule reports."""

    sound = _block_with_an_extra_edge("a", "c")
    sound.edges.pop()
    assert dangling_edge_findings(sound) == [] and validate(sound) == []

    racing = _block_with_an_extra_edge("a", "b")
    racing.edges.pop()
    assert _codes(validate(racing)) == {"D2.parallel-writes"}


@pytest.mark.parametrize(("source", "target"), [("a", _GONE), (_GONE, "b"), (_GONE, "fort")])
def test_a_waiting_relation_into_nowhere_stays_one_finding_of_its_own_rule(
    source: str, target: str
) -> None:
    """A SYNC edge is no part of the control flow: K4 reports its unknown end,
    once, and all other rules are evaluated as usual."""

    schema = _block_with_an_extra_edge("a", "b")
    schema.edges[-1] = ControlEdge(source=source, target=target, type=EdgeType.SYNC)

    assert [f.code for f in validate(schema)] == ["K4.unknown-node", "D2.parallel-writes"]


def test_a_waiting_relation_into_nowhere_can_be_removed() -> None:
    schema = _block_with_an_extra_edge("a")
    schema.edges[-1] = ControlEdge(source="a", target=_GONE, type=EdgeType.SYNC)

    assert validate(remove_sync_edge(schema, "a", _GONE)) == []


# --- never an exception, never correct: every shape of damage ---------------------


def _shipped() -> tuple[list[ProcessSchema], InMemorySchemaStore]:
    """Both demo data sets and all built-in templates, with their schema store."""

    store, instances = InMemorySchemaStore(), InMemoryInstanceStore()
    orgs, log = InMemoryOrgStore(), InMemoryAuditLog()
    demo.load_demo(schema_store=store, instance_store=instances, org_store=orgs, audit_log=log)
    demo_o2c.load_o2c(schema_store=store, instance_store=instances, org_store=orgs, audit_log=log)
    models = [schema for sid in store.list_ids() if (schema := store.get(sid)) is not None]
    return [*models, *(template.blueprint for template in builtin_templates())], store


def _damaged(rng: random.Random, schema: ProcessSchema) -> ProcessSchema:
    """``schema`` with one to three edges into nowhere, in one of six ways."""

    broken = schema.model_copy(deep=True)
    for _ in range(rng.randint(1, 3)):
        steps = list(broken.nodes)
        control = [i for i, e in enumerate(broken.edges) if e.type is EdgeType.CONTROL]
        way = rng.randrange(6)
        if way == 0 and len(steps) > 1:
            linked = [e.source for e in broken.edges if e.type is EdgeType.CONTROL]
            broken.nodes.pop(rng.choice(linked), None)
        elif way in (1, 2):
            index = rng.choice(control)
            end = {"source": _GONE} if way == 1 else {"target": _GONE}
            broken.edges[index] = broken.edges[index].model_copy(update=end)
        elif way == 3:
            broken.edges.append(ControlEdge(source=rng.choice(steps), target=_GONE))
        elif way == 4:
            broken.edges.append(ControlEdge(source=_GONE, target=rng.choice(steps)))
        else:
            broken.edges.append(ControlEdge(source=_GONE, target="fort"))
    if rng.random() < 0.3:
        ends = [*broken.nodes, _GONE]
        broken.edges.append(
            ControlEdge(source=rng.choice(ends), target=rng.choice(ends), type=EdgeType.SYNC)
        )
    return broken


def _with_every_step_writing(schema: ProcessSchema) -> ProcessSchema:
    """``schema`` with one element that every ACTIVITY must write -- so the
    analyses that compare writers have something to do."""

    busy = schema.model_copy(deep=True)
    busy.data_elements["alle"] = DataElement(id="alle", name="Alle", data_type=DataType.STRING)
    busy.data_accesses += [
        DataAccess(node_id=node.id, element_id="alle", mode=AccessMode.WRITE)
        for node in busy.nodes.values()
        if node.type is NodeType.ACTIVITY
    ]
    return busy


def _damaged_models(count: int) -> tuple[list[tuple[ProcessSchema, ProcessSchema]], SchemaResolver]:
    """``count`` pairs (model, damaged copy) of shipped models and small
    blocks, the same in every run, and the resolver of the shipped models."""

    shipped, store = _shipped()
    small = [_block_with_an_extra_edge(*w) for w in ((), ("a", "c"), ("a", "b"))]
    for model in small:
        model.edges.pop()
    bases = [*shipped, *small, *(_with_every_step_writing(m) for m in [*shipped, *small])]
    rng = random.Random(20261230)
    pairs = [(base, _damaged(rng, base)) for base in (rng.choice(bases) for _ in range(count))]
    return pairs, make_resolver(store)


def test_validate_reports_every_damaged_model_and_never_raises() -> None:
    pairs, resolver = _damaged_models(600)
    for _, broken in pairs:
        for findings in (validate(broken), validate(broken, resolver)):
            assert findings and _codes(findings) == {"K1.dangling-edge"}
            assert len(findings) == len(
                [e for e in broken.edges if e.type is EdgeType.CONTROL
                 and not {e.source, e.target} <= broken.nodes.keys()]
            )


def test_what_reads_a_model_beside_the_validator_copes_with_a_damaged_one() -> None:
    """Release readiness, choice of a performer reference, figures, simulation,
    remaining path, conformance, start of a test instance and migration: none
    raises, none promises something for a graph with an edge into nowhere."""

    pairs, resolver = _damaged_models(120)
    for base, broken in pairs:
        draft = broken.model_copy(update={"lifecycle_state": LifecycleState.ENTWURF})
        released = broken.model_copy(update={"lifecycle_state": LifecycleState.RELEASED})
        check_executable(broken)
        model_report(broken)
        conformance(broken, [])
        for step in broken.nodes:
            assert performer_reference_candidates(broken, step) == []
            remaining_critical_path_seconds(broken, step)
        assert {f.params["finding"] for f in draft_test_findings(draft, resolver)} == {
            "K1.dangling-edge"
        }
        if any(node.type is NodeType.START for node in broken.nodes.values()):
            simulate(broken, {})
        case = instantiate(base, allow_unreleased=True)
        moved = check_migration(case, base, released.model_copy(update={"id": "ziel"}),
                                resolver=resolver)
        assert _codes(moved) == {"M1.incorrect"}


# --- a sub-process whose model is damaged -----------------------------------------


@pytest.mark.parametrize("gone", ["b", "end"])
def test_a_damaged_sub_process_guarantees_no_output(gone: str) -> None:
    """The parent relies on the child to deliver a mapped output. A child with
    an edge into nowhere delivers nothing for certain -- also when it is the
    END itself that is missing."""

    child = _model(
        {"start": NodeType.START, "a": NodeType.ACTIVITY, "b": NodeType.ACTIVITY,
         "end": NodeType.END},
        [("start", "a"), ("a", "b"), ("b", "end")],
        ("a",),
    ).model_copy(update={"lifecycle_state": LifecycleState.RELEASED})
    parent = create_empty_schema("Haupt", schema_id=next(_ids))
    parent.data_elements["d"] = DataElement(id="d", name="Wert", data_type=DataType.STRING)

    def bound(target: ProcessSchema) -> ProcessSchema:
        return insert_subprocess(parent, "start", target.id, target.version, label="Teil",
                                 output_mapping={"d": "d"}, resolver=lambda *_: target)

    assert validate(bound(child), lambda *_: child) == []
    broken = child.model_copy(deep=True)
    del broken.nodes[gone]
    with pytest.raises(CorrectnessError) as exc:
        bound(broken)
    assert _codes(exc.value.findings) == {"H2.output-not-written"}


# --- never an old finding that may stay -------------------------------------------


def _staffed_past_the_check(schema: ProcessSchema) -> ProcessSchema:
    """``schema`` with a performer on both steps, so that nothing but the
    damaged edges is left to refuse. Taken from an intact twin."""

    twin = create_empty_schema("Zwilling", schema_id=next(_ids))
    twin = staffed(serial_insert(twin, "A", "start"))
    rule = next(iter(twin.staff_rules.values()))
    return schema.model_copy(
        update={"org_model": twin.org_model, "staff_rules": {"a": rule, "b": rule}}
    )


def _edits(schema: ProcessSchema) -> dict[str, Callable[[], object]]:
    """One call per way to change or publish the damaged chain."""

    released = schema.model_copy(update={"lifecycle_state": LifecycleState.RELEASED})
    case: ProcessInstance = instantiate(released)
    template = ProcessTemplate(id="t", name="T", origin=TemplateOrigin.USER, blueprint=schema)
    rule = StaffRule(kind=StaffRuleKind.AGENT, ref="a-test")
    return {
        "rename": lambda: rename_node(schema, "a", "neu"),
        "insert before the gap": lambda: serial_insert(schema, "X", "a"),
        "insert elsewhere": lambda: parallel_insert(schema, ["X", "Y"], "b"),
        "move": lambda: move_node(schema, "b", "start"),
        "delete": lambda: delete_node(schema, "a"),
        "annotate": lambda: set_deadline(schema, 60.0),
        "release": lambda: release(schema),
        "revision": lambda: new_revision(released),
        "save as template": lambda: save_as_template(schema, name="T"),
        "use a template": lambda: instantiate_template(template, name="Aus Vorlage"),
        "ad hoc insert": lambda: adhoc_insert_activity(case, released, "b", "X", staff_rule=rule),
        "ad hoc delete": lambda: adhoc_delete_node(case, released, "b"),
        "ad hoc rename": lambda: adhoc_rename_activity(case, released, "b", "neu"),
        "the commit check itself": lambda: raise_if_findings_added(schema, schema),
    }


@pytest.mark.parametrize("edit", list(_edits(_chain_with_a_missing_step())))
def test_no_edit_tolerates_an_edge_into_nowhere(edit: str) -> None:
    """Old findings of other rules may stay during an edit; this one never
    does, although it was there before."""

    with pytest.raises(CorrectnessError) as exc:
        _edits(_staffed_past_the_check(_chain_with_a_missing_step()))[edit]()
    assert _codes(exc.value.findings) == {"K1.dangling-edge"}


def test_every_shape_of_damage_is_refused_by_the_operations_that_follow_edges() -> None:
    """Moving and deleting read the neighbours of a step: they refuse before."""

    pairs, _ = _damaged_models(150)
    for _, broken in pairs:
        draft = broken.model_copy(update={"lifecycle_state": LifecycleState.ENTWURF})
        steps = list(draft.nodes)
        for step in steps:
            for edit in (partial(delete_node, draft, step),
                         partial(move_node, draft, step, steps[0])):
                with pytest.raises(CorrectnessError) as exc:
                    edit()
                assert _codes(exc.value.findings) == {"K1.dangling-edge"}


# --- over the API ------------------------------------------------------------------


def _planted(schema: ProcessSchema) -> str:
    plant(api_module._store, schema)
    return schema.id


def test_a_damaged_model_stays_readable_and_is_named_as_such() -> None:
    sid = _planted(_staffed_past_the_check(_chain_with_a_missing_step()))

    assert client.get(f"/schemas/{sid}").json()["id"] == sid
    assert sid in client.get("/schemas").json()
    report = client.get(f"/schemas/{sid}/validation")
    assert report.status_code == 200
    assert report.json()["correct"] is False
    assert {f["code"] for f in report.json()["findings"]} == {"K1.dangling-edge"}
    assert client.get(f"/schemas/{sid}/metrics").status_code == 200
    candidates = client.get(f"/schemas/{sid}/nodes/b/performer-candidates")
    assert (candidates.status_code, candidates.json()) == (200, [])


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("PATCH", "/nodes/a", {"label": "Neu"}),
        ("POST", "/serial-insert", {"label": "X", "after_node_id": "b"}),
        ("POST", "/nodes/b/move", {"after_node_id": "start"}),
        ("DELETE", "/nodes/a", None),
        ("POST", "/release", None),
    ],
)
def test_every_change_over_the_api_is_refused_with_the_reason(
    method: str, path: str, body: dict[str, str] | None
) -> None:
    sid = _planted(_staffed_past_the_check(_chain_with_a_missing_step()))
    before = client.get(f"/schemas/{sid}").json()

    refused = client.request(method, f"/schemas/{sid}{path}", json=body)

    assert refused.status_code == 422, refused.text
    assert {f["code"] for f in refused.json()["detail"]["findings"]} == {"K1.dangling-edge"}
    assert client.get(f"/schemas/{sid}").json() == before


def test_a_damaged_model_does_not_block_the_shared_organisation() -> None:
    """Changing an organisation does not touch the model, so its damage is no
    reason to refuse the change for everybody else who uses it."""

    org_id = next(_ids)
    assert client.post("/org-models", json={"name": "Amt", "org_model_id": org_id}).is_success
    _planted(_chain_with_a_missing_step().model_copy(update={"org_model_id": org_id}))

    added = client.post(f"/org-models/{org_id}/roles", json={"name": "Neu", "role_id": "neu"})

    assert added.status_code == 200, added.text


# --- in plain German ----------------------------------------------------------------


@needs_node
def test_the_client_says_what_is_wrong_and_what_to_do(tmp_path: Path) -> None:
    finding = validate(_chain_with_a_missing_step())[0].model_dump_json()
    shown = run_app_js(
        f"return findingText({finding}, {{ withHint: true }});", tmp_path
    )

    assert "Das Modell ist beschädigt" in shown
    assert "von „A“ nach „weg“" in shown  # which connection
    assert "den es nicht gibt" in shown
    assert "neu anlegen oder importieren" in shown and "Datensicherung" in shown
    assert "does not exist" not in shown
