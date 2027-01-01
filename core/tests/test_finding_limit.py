# SPDX-License-Identifier: BUSL-1.1
"""A refusal lists a limited number of findings, reading a model lists all.

Some rules look at pairs: a loop and a block, a step and a parameter of its
template, a filter and a reading step, a step and a possible recipient. Every
pair may be a finding, so their number can grow with the square of the model.
A check that refuses ends after a fixed number and says so. For an edit only
what it *adds* counts and is limited: the findings the model had before are
all known, however many they are. ``validate`` is never shortened.

The requests that answer with findings: ``test_finding_limit_requests.py``.
"""

from __future__ import annotations

import ast
import itertools
import tracemalloc
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from web_vm import needs_node, run_app_js

from procworks import CorrectnessError, ProcessSchema, api, validate, validator
from procworks.bpmn import import_bpmn
from procworks.model import LifecycleState
from procworks.operations import release, set_display_fields, snapshot_for_template
from procworks.store import InMemorySchemaStore
from procworks.validator import (
    MAX_LISTED_FINDINGS,
    ValidationFinding,
    findings_added,
    listed_findings,
    raise_if_findings_added,
    raise_if_invalid,
)

MORE = "VALIDATION.more-findings"


def _model(types: dict[str, str], way: list[tuple[str, str]], **more: Any) -> ProcessSchema:
    types = {"s": "START", **types, "e": "END"}
    return ProcessSchema.model_validate(
        {
            "id": "m",
            "name": "m",
            "nodes": {n: {"id": n, "type": kind} for n, kind in types.items()},
            "edges": [{"source": a, "target": b} for a, b in way],
            **more,
        }
    )


def _steps(count: int, **more: Any) -> ProcessSchema:
    ids = [f"a{i}" for i in range(count)]
    return _model(
        dict.fromkeys(ids, "ACTIVITY"), list(itertools.pairwise(["s", *ids, "e"])), **more
    )


def _element(name: str, **more: Any) -> dict[str, Any]:
    return {name: {"id": name, "name": name, "data_type": "STRING", **more}}


def _loops_across_blocks(k: int) -> ProcessSchema:
    """``k`` loops begin before ``k`` blocks and end inside all of them."""

    starts, splits = [f"l{i}" for i in range(k)], [f"g{i}" for i in range(k)]
    ends, joins = [f"z{i}" for i in reversed(range(k))], [f"j{i}" for i in reversed(range(k))]
    types = {
        **dict.fromkeys(starts, "LOOP_START"),
        "w": "ACTIVITY",
        **dict.fromkeys(splits, "AND_SPLIT"),
        **dict.fromkeys(ends, "LOOP_END"),
        **dict.fromkeys(joins, "AND_JOIN"),
    }
    line = ["s", *starts, "w", *splits, *ends, *joins, "e"]
    return _model(
        types,
        [*itertools.pairwise(line), *((f"g{i}", f"j{i}") for i in range(k))],
        data_elements={"b": {"id": "b", "name": "b", "data_type": "BOOLEAN"}},
        data_accesses=[{"node_id": "w", "element_id": "b", "mode": "WRITE"}],
        loop_decisions={end: {"discriminator": "b"} for end in ends},
    )


def _bound(k: int, binding: str, mode: str) -> ProcessSchema:
    """``k`` steps use one external element whose ``k`` filters read an empty one."""

    filters = [
        {"column": "id", "column_type": "STRING", "operator": "EQ", "key_element_id": "key"}
    ] * k
    source = {"connector_id": "c", "entity": "t", "column": "x", "column_type": "STRING"}
    external = {**source, "filters": filters, "unique_column": "id"}
    return _steps(
        k,
        connectors={"c": {"id": "c", "name": "c", "kind": "MS_SQL"}},
        data_elements=_element("key") | _element("x", source="EXTERNAL", **{binding: external}),
        data_accesses=[{"node_id": f"a{i}", "element_id": "x", "mode": mode} for i in range(k)],
    )


def _filters_of_a_read_element(k: int) -> ProcessSchema:
    return _bound(k, "select", "READ")


def _filters_of_a_written_element(k: int) -> ProcessSchema:
    return _bound(k, "write", "WRITE")


def _template(k: int, mapping: dict[str, str]) -> ProcessSchema:
    inputs = [{"name": f"p{i}", "data_type": "STRING"} for i in range(k)]
    service = {"name": "t", "automatic": True, "template_id": "t", "parameter_mapping": mapping}
    return _steps(
        k,
        data_elements=_element("never"),
        activity_templates={"t": {"id": "t", "name": "t", "executor": "SERVICE", "inputs": inputs}},
        service_bindings={f"a{i}": {"node_id": f"a{i}", **service} for i in range(k)},
    )


def _template_parameters_unbound(k: int) -> ProcessSchema:
    return _template(k, {})


def _template_parameters_without_value(k: int) -> ProcessSchema:
    return _template(k, {f"p{i}": "never" for i in range(k)})


def _recipients_without_address(k: int) -> ProcessSchema:
    agents = {f"p{i}": {"id": f"p{i}", "name": f"p{i}", "role_ids": ["r"]} for i in range(k)}
    return _steps(
        k,
        org_model={"roles": {"r": {"id": "r", "name": "r"}}, "agents": agents},
        staff_rules={f"a{i}": {"kind": "ROLE", "ref": "r"} for i in range(k)},
        mail_bindings={f"a{i}": {"subject": "x"} for i in range(k)},
    )


PAIRS: list[tuple[Callable[[int], ProcessSchema], str]] = [
    (_loops_across_blocks, "K6.crosses-branch"),
    (_filters_of_a_read_element, "C5.source-unset"),
    (_filters_of_a_written_element, "C8.source-unset"),
    (_template_parameters_unbound, "A3.param-unbound"),
    (_template_parameters_without_value, "A3.input-unsupplied"),
    (_recipients_without_address, "N3.no-address"),
]


@pytest.mark.parametrize(("form", "code"), PAIRS)
def test_the_refusal_lists_the_first_findings_and_says_that_there_are_more(
    form: Callable[[int], ProcessSchema], code: str
) -> None:
    schema = form(40)
    complete = validate(schema)
    assert sum(f.code == code for f in complete) == 1_600

    with pytest.raises(CorrectnessError) as refused:
        raise_if_invalid(schema)

    notice, *listed = refused.value.findings
    assert (notice.code, notice.params) == (MORE, {"limit": str(MAX_LISTED_FINDINGS)})
    assert listed == complete[:MAX_LISTED_FINDINGS]


@pytest.mark.parametrize(("form", "code"), PAIRS)
def test_the_findings_not_listed_are_not_made(
    form: Callable[[int], ProcessSchema], code: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    schema = form(100)  # 10,000 pairs
    made = 0

    def counted(**parts: Any) -> ValidationFinding:
        nonlocal made
        made += 1
        return ValidationFinding(**parts)

    monkeypatch.setattr(validator, "ValidationFinding", counted)
    with pytest.raises(CorrectnessError, match=rf"more than {MAX_LISTED_FINDINGS} findings"):
        raise_if_invalid(schema)

    # What one step, filter or loop still brings along is no more than the model.
    assert made <= MAX_LISTED_FINDINGS + 200


def test_loops_across_blocks_are_not_collected_before_the_first_is_named() -> None:
    """The pairs come one by one: twice the loops and blocks, about twice the memory."""

    def peak(k: int) -> int:
        schema = _loops_across_blocks(k)
        tracemalloc.start()
        try:
            with pytest.raises(CorrectnessError, match="more than"):
                raise_if_invalid(schema)
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    assert peak(400) < 2.6 * peak(200)


@pytest.mark.parametrize(("steps", "shortened"), [(1, False), (1_000, False), (1_001, True)])
def test_the_limit_itself_is_still_a_complete_list(steps: int, shortened: bool) -> None:
    """One unknown element per step: as many findings as steps."""

    accesses = [{"node_id": f"a{i}", "element_id": "no", "mode": "READ"} for i in range(steps)]
    schema = _steps(steps, data_accesses=accesses)

    with pytest.raises(CorrectnessError) as refused:
        raise_if_invalid(schema)

    codes = [f.code for f in refused.value.findings]
    assert codes == [MORE] * shortened + ["D4.unknown-element"] * min(steps, 1_000)


def test_many_findings_on_one_long_name_do_not_repeat_it_a_thousand_times() -> None:
    """Not every name has a length limit; every finding repeats the names it needs."""

    name = "n" * 1_000_000
    schema = _steps(
        500,
        data_elements={"x": {"id": "x", "name": name, "data_type": "STRING"}},
        data_accesses=[{"node_id": f"a{i}", "element_id": "x", "mode": "READ"} for i in range(500)],
    )
    before = _steps(500)

    for check in (raise_if_invalid, lambda s: raise_if_findings_added(before, s)):
        with pytest.raises(CorrectnessError) as refused:
            check(schema)
        notice, *listed = refused.value.findings
        assert notice.code == MORE
        assert notice.params == {"limit": str(len(listed))}
        assert 1 <= len(listed) <= 4
        assert listed == validate(schema)[: len(listed)]


def test_a_single_finding_is_listed_whatever_its_length() -> None:
    long = ValidationFinding(rule="X", message="m" * 9_000_000)
    assert listed_findings([long]) == [long]


def test_ordinary_long_texts_stay_complete() -> None:
    """The bound on the text is an average: a few long findings among short ones pass."""

    findings = [ValidationFinding(rule="X", message="m" * n) for n in [100_000] * 10 + [300] * 990]
    assert listed_findings(findings) == findings


def test_a_shortened_list_keeps_one_notice_and_can_be_shortened_further() -> None:
    findings = [ValidationFinding(rule="X", message=str(n)) for n in range(1_500)]

    once = listed_findings(findings)
    assert once[1:] == findings[:1_000]
    assert listed_findings(once) == once

    notice, *listed = listed_findings(once, 3)
    assert (notice.code, notice.params) == (MORE, {"limit": "3"})
    assert listed == findings[:3]
    # Fewer than asked for, but the list handed over was not complete already.
    assert listed_findings(once[:3], 5)[0].params == {"limit": "2"}


# --- an edit: what it adds is limited, what the model had never ------------


@pytest.mark.parametrize(("form", "code"), PAIRS)
def test_an_edit_lists_the_first_added_findings_and_makes_no_others(
    form: Callable[[int], ProcessSchema], code: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    before, candidate = _steps(100), form(100)  # 10,000 pairs
    complete = validate(candidate)
    made = 0

    def counted(**parts: Any) -> ValidationFinding:
        nonlocal made
        made += 1
        return ValidationFinding(**parts)

    monkeypatch.setattr(validator, "ValidationFinding", counted)
    with pytest.raises(CorrectnessError) as refused:
        raise_if_findings_added(before, candidate)

    notice, *listed = refused.value.findings
    assert (notice.code, notice.params) == (MORE, {"limit": "1000"})
    assert listed == complete[:1_000]
    assert {f.code for f in listed} == {code}
    assert made <= 1_000 + 200


def _unknown_reads(first: int, count: int) -> list[dict[str, Any]]:
    """``count`` steps from ``first`` on read an element that does not exist."""

    return [
        {"node_id": f"a{i}", "element_id": "no", "mode": "READ"}
        for i in range(first, first + count)
    ]


@pytest.mark.parametrize("old", [0, 1, 1_500])
@pytest.mark.parametrize("added", [0, 1, 999, 1_000, 1_001, 1_500])
def test_old_findings_neither_count_nor_hide_an_added_one(old: int, added: int) -> None:
    """Old and new in turn: the added ones of the whole model are found, only they."""

    reads = _unknown_reads(0, old + added)
    kept = [r for i, r in enumerate(reads) if i % 2 == 0][:old]
    kept += [r for r in reads if r not in kept][: old - len(kept)]
    before, candidate = _steps(3_000, data_accesses=kept), _steps(3_000, data_accesses=reads)
    expected = findings_added(validate(before), validate(candidate))
    assert len(expected) == added

    if not added:
        assert raise_if_findings_added(before, candidate) is candidate
        return
    with pytest.raises(CorrectnessError) as refused:
        raise_if_findings_added(before, candidate)
    findings = refused.value.findings
    if added > 1_000:
        assert findings.pop(0).params == {"limit": "1000"}
    assert findings == expected[:1_000]


def test_a_candidate_with_very_many_dangling_edges_is_refused_with_the_first() -> None:
    way = [(f"a{i}", f"gone{i}") for i in range(1_200)]
    candidate = _model(dict.fromkeys((f"a{i}" for i in range(1_200)), "ACTIVITY"), way)
    with pytest.raises(CorrectnessError) as refused:
        raise_if_findings_added(_steps(1_200), candidate)
    codes = [f.code for f in refused.value.findings]
    assert codes == [MORE] + ["K1.dangling-edge"] * 1_000


# --- where the list stays complete -----------------------------------------


def test_a_stored_model_with_more_findings_stays_editable_and_repairable() -> None:
    stored = _loops_across_blocks(40)

    edited = set_display_fields(stored, ["b"])
    assert len(validate(edited)) == 1_600

    # One finding more: refused for that one, the old ones are not named.
    with pytest.raises(CorrectnessError) as refused:
        set_display_fields(stored, ["no"])
    assert [f.code for f in refused.value.findings] == ["U5.unknown-element"]

    # One loop fewer: the others keep their findings, none is new.
    repaired = stored.model_copy(deep=True)
    for gone, before, after in (("l0", "s", "l1"), ("z0", "z1", "j39")):
        repaired.edges = [e for e in repaired.edges if gone not in (e.source, e.target)]
        repaired.edges.append(type(stored.edges[0])(source=before, target=after))
        del repaired.nodes[gone]
    del repaired.loop_decisions["z0"]
    assert raise_if_findings_added(stored, repaired) is repaired
    assert len(validate(repaired)) == 39 * 40


def _loops_with_a_stale_decision() -> ProcessSchema:
    schema = _loops_across_blocks(2)
    schema.loop_decisions["w"] = schema.loop_decisions["z0"]
    return schema


def _loops_of_unequal_number() -> ProcessSchema:
    schema = _loops_across_blocks(2)
    schema.nodes["w"].type = type(schema.nodes["w"].type).LOOP_START
    return schema


@pytest.mark.parametrize(
    ("schema", "reported", "waits"),
    [
        (_loops_with_a_stale_decision(), "K6.decision-not-loop-end", "K6.crosses-branch"),
        (_loops_of_unequal_number(), "K6.unbalanced", "K6.crosses-branch"),
        (
            _steps(
                2,
                data_elements=_element("x"),
                data_accesses=[
                    {"node_id": "a0", "element_id": "x", "mode": "READ"},
                    {"node_id": "a1", "element_id": "no", "mode": "READ"},
                ],
            ),
            "D4.unknown-element",
            "D1.read-before-write",
        ),
        (
            _steps(
                2,
                deadline_seconds=1.0,
                time_constraints={
                    "a0": {"max_duration_seconds": 5.0},
                    "a1": {"max_duration_seconds": -1.0},
                },
            ),
            "T1.negative-duration",
            "T2.deadline",
        ),
    ],
)
def test_a_rule_that_builds_on_another_waits_until_that_one_is_clean(
    schema: ProcessSchema, reported: str, waits: str
) -> None:
    """Without a collected list each such rule needs a mark of its own."""

    codes = {f.code for f in validate(schema)}
    assert reported in codes
    assert waits not in codes


# --- how the rules are written ------------------------------------------------


_VALIDATOR = ast.parse(Path(validator.__file__).read_text(encoding="utf-8"))
_RULES = {f.name: f for f in _VALIDATOR.body if isinstance(f, ast.FunctionDef)}
_MADE_ONE_BY_ONE = {
    name
    for name, f in _RULES.items()
    if f.returns is not None and ast.unparse(f.returns) == "Iterator[ValidationFinding]"
}


def test_every_rule_makes_its_findings_one_by_one() -> None:
    """A rule that fills a list first makes them all, however few are listed.

    Lists are only: the structural rules whose answer others share (each node
    or arrow named a fixed number of times), what looks at one field, binding
    or completion, and the functions that are asked for a complete list.
    """

    lists = {
        name
        for name, f in _RULES.items()
        if f.returns is not None and ast.unparse(f.returns) == "list[ValidationFinding]"
    }
    assert lists == {
        "validate", "listed_findings", "findings_added", "check_executable",
        "dangling_edge_findings", "_check_k1_gateways", "_check_k2_endpoint_counts",
        "_check_k2_endpoints_and_degrees", "_check_k3_reachability",
        "_check_field_constraints", "_check_form_field_access", "_check_form_field_options",
        "_check_no_inline_secret", "_check_query_cardinality", "_check_select_target",
        "_check_staff_ref", "_check_write_single_row", "_check_write_target",
        "_field_value_findings", "_unmasked_value_findings", "completion_value_findings",
        "element_value_findings", "form_value_findings", "mandatory_write_findings",
    }
    assert len(_MADE_ONE_BY_ONE) > 50


def test_no_finding_is_made_and_dropped() -> None:
    """``fail(...)`` and a rule only *return*; without ``yield`` a rule would be silent."""

    dropped = []
    for name, rule in _RULES.items():
        inner = {f.name for f in ast.walk(rule) if isinstance(f, ast.FunctionDef) and f is not rule}
        for node in ast.walk(rule):
            if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
                continue
            called = ast.unparse(node.value.func)
            if called in _MADE_ONE_BY_ONE or (called == "fail" and "fail" not in inner):
                dropped.append(f"{name}: {called} in line {node.lineno}")
    assert dropped == []


# --- the entries that demand a model without findings -----------------------


def _document(schema: ProcessSchema, k: int) -> str:
    tags = {"START": "startEvent", "END": "endEvent", "ACTIVITY": "task"}
    tags |= {"AND_SPLIT": "parallelGateway", "AND_JOIN": "parallelGateway"}
    nodes = "".join(
        f'<{tags.get(n.type.value, "exclusiveGateway")} id="{n.id}"/>'
        for n in schema.nodes.values()
    )
    flows = [(e.source, e.target) for e in schema.edges] + [(f"z{i}", f"l{i}") for i in range(k)]
    lines = "".join(f'<sequenceFlow sourceRef="{a}" targetRef="{b}"/>' for a, b in flows)
    decisions = ",".join(f'"z{i}":{{"discriminator":"b"}}' for i in range(k))
    model = (
        '{"data_elements":[{"id":"b","name":"b","data_type":"BOOLEAN"}],'
        '"data_accesses":[{"node_id":"w","element_id":"b","mode":"WRITE"}],'
        f'"loop_decisions":{{{decisions}}}}}'
    )
    return (
        '<definitions xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL"><process id="p">'
        f"<extensionElements><model>{model}</model></extensionElements>"
        f"{nodes}{lines}</process></definitions>"
    )


def _import(schema: ProcessSchema) -> object:
    return import_bpmn(_document(schema, 40))


@pytest.mark.parametrize(
    "entry", [_import, release, lambda schema: snapshot_for_template(schema, snapshot_id="t")]
)
def test_import_release_and_template_end_with_the_limited_list(
    entry: Callable[[ProcessSchema], object],
) -> None:
    with pytest.raises(CorrectnessError) as refused:
        entry(_loops_across_blocks(40))

    codes = [f.code for f in refused.value.findings]
    assert codes == [MORE] + ["K6.crosses-branch"] * MAX_LISTED_FINDINGS


def test_the_api_answers_an_import_and_a_release_with_the_limited_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api, "_store", InMemorySchemaStore())
    client = TestClient(api.app)
    imported = client.post(
        "/bpmn-import", json={"xml": _document(_loops_across_blocks(40), 40)}
    )
    stored = _loops_across_blocks(40).model_copy(
        update={"id": "many_findings", "lifecycle_state": LifecycleState.ENTWURF}
    )
    api._store.put(stored)
    released = client.post("/schemas/many_findings/release")
    report = client.get("/schemas/many_findings/validation").json()

    for answer in (imported, released):
        assert answer.status_code == 422
        findings = answer.json()["detail"]["findings"]
        assert len(findings) == MAX_LISTED_FINDINGS + 1
        assert findings[0]["code"] == MORE
    # Reading the state of a model still shows everything.
    assert len(report["findings"]) == 1_600


@needs_node
def test_the_client_says_first_that_the_list_is_not_complete(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const more = { rule: "VALIDATION", code: "VALIDATION.more-findings", params: { limit: "1000" } };
const other = { rule: "K6", code: "K6.crosses-branch", params: { loop: "l", split: "g" } };
return describeError({ status: 422, detail: { findings: [more, other] } });
""",
        tmp_path,
    )
    first, second = res["lines"]
    assert "mehr als 1000 Fehler" in first and "die ersten 1000" in first
    assert "beheben" in first and "erneut" in first
    assert "überkreuzt" in second


@needs_node
def test_the_notice_reads_well_for_one_listed_finding(tmp_path: Path) -> None:
    """A report on very many cases names one finding for each."""

    res = run_app_js(
        r"""
const more = { rule: "VALIDATION", code: "VALIDATION.more-findings", params: { limit: "1" } };
return { text: findingText(more) };
""",
        tmp_path,
    )
    assert res["text"] == "Es gibt mehr als einen Fehler; hier steht der erste."
