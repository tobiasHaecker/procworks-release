# SPDX-License-Identifier: BUSL-1.1
"""Correctness Validator (Stufe A, structural rules K1-K3).

The validator is called *before* committing any change operation (validate-
before-commit). It returns precise, localized findings. Operations refuse to
commit a schema that produces any finding, so a persisted schema always
satisfies the structural correctness invariant.
"""

from __future__ import annotations

import importlib
import logging
import math
import re
import sys
from collections import Counter, deque
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from fractions import Fraction
from functools import cached_property, lru_cache, reduce
from itertools import chain
from operator import and_, or_
from typing import Any, Protocol

from pydantic import BaseModel, Field

from procworks.conditions import ConditionError, referenced_names
from procworks.control_blocks import ControlBlocks
from procworks.dal import UnsafeIdentifierError, check_column_name, check_entity_name
from procworks.ids import MAX_ID_LENGTH, id_problem, parameter_name_problem, shown_id
from procworks.model import (
    JOIN_TYPES,
    LOOP_TYPES,
    MAX_REQUEST_TIMEOUT_MS,
    MAX_RETRY_BACKOFF_MS,
    MAX_RETRY_MAX,
    MAX_TIME_SECONDS,
    READ_MODES,
    SPLIT_JOIN_PAIR,
    SPLIT_TYPES,
    STAFF_COMBINATOR_KINDS,
    STAFF_LEAF_KINDS,
    STAFF_NODE_REF_KINDS,
    WRITE_MODES,
    ActivityTemplate,
    Agent,
    AggregateKind,
    AutomationKind,
    Cardinality,
    DataAccess,
    DataElement,
    DataSourceKind,
    DataType,
    EdgeType,
    EscalationKind,
    EscalationPolicy,
    ExternalBinding,
    FilterOperator,
    FollowUpLink,
    FollowUpTrigger,
    Form,
    FormField,
    LifecycleState,
    LoopDecision,
    MailBinding,
    MailRecipientMode,
    Node,
    NodeType,
    OrgModel,
    OrgUnit,
    PartitionCell,
    ProcessInstance,
    ProcessSchema,
    QueryFilter,
    ServiceBinding,
    SqlSelectBinding,
    SqlWriteBinding,
    StaffRule,
    StaffRuleKind,
    StaffTermOrder,
    SubProcessBinding,
    WidgetKind,
    XorDecision,
    XorDecisionKind,
    aggregate_result_type,
    control_successors,
    discriminator_kind,
    is_valid_email,
    template_placeholders,
    widget_matches_type,
)
from procworks.worklist_priority import target_seconds

_log = logging.getLogger(__name__)

#: Resolves a (schema id, version) reference to a schema, or ``None`` if the
#: version is ``None`` it resolves the latest known schema for that id. Used by
#: the cross-schema composition rules (H1-H4, F1-F3).
SchemaResolver = Callable[[str, "int | None"], "ProcessSchema | None"]


class ValidationFinding(BaseModel):
    """A single, localized correctness violation.

    ``message`` is the technical (English) text; it stays the stable basis for
    logs, tests and API consumers. ``code`` and ``params`` are an **additive**,
    language-neutral description of the same finding for user-facing clients:
    ``code`` names the case (``"D1.read-before-write"``), ``params`` carries the
    variable parts the client's message catalog fills into its own wording --
    step and element *names* where the check has them at hand, otherwise the
    ids the ``message`` names (the client resolves those against the model it
    shows). Language is a boundary concern -- the core stays language-neutral
    and every existing consumer keeps working.

    **Every finding carries a code**;
    ``tests/test_every_finding_has_a_code.py`` guards it, the ``fail`` helpers of the rule
    checks take ``code`` as a required keyword (:class:`_Fail`). ``message``
    stays unchanged -- never edit it to improve a display text.
    """

    rule: str
    message: str
    node_id: str | None = None
    code: str | None = None
    params: dict[str, str] = Field(default_factory=dict)


def node_name(schema: ProcessSchema, node_id: str | None) -> str:
    """Human-readable name of a node for ``ValidationFinding.params``.

    The label when there is one, otherwise a German description of the node
    type (a gateway has no label), and the raw id only as the last resort.
    """

    if node_id is None:
        return ""
    node = schema.nodes.get(node_id)
    if node is None:
        return node_id
    if node.label:
        return node.label
    return _NODE_TYPE_NAMES.get(node.type, node_id)


#: German fallbacks for unlabelled nodes (gateways, start/end).
_NODE_TYPE_NAMES: dict[NodeType, str] = {
    NodeType.START: "Start",
    NodeType.END: "Ende",
    NodeType.AND_SPLIT: "Parallel-Verzweigung",
    NodeType.AND_JOIN: "Parallel-Zusammenführung",
    NodeType.XOR_SPLIT: "Entscheidung",
    NodeType.XOR_JOIN: "Entscheidungs-Zusammenführung",
    NodeType.LOOP_START: "Schleifenanfang",
    NodeType.LOOP_END: "Schleifenende",
}


def _whole_number_text(value: int) -> str:
    """A whole number of the model as text for a finding.

    Python writes no number of more than 4300 digits (its default guard
    against slow conversions), and the model sets no limit of its own. A
    finding about such a number must not fail over writing it down.

    :param value: the number.
    :returns: its digits, or its magnitude (``-10^5000``) when it has too many.
    """

    try:
        return str(value)
    except ValueError:
        magnitude = int(math.log10(abs(value)))
        return f"{'-' if value < 0 else ''}10^{magnitude}"


class CorrectnessError(Exception):
    """Raised when an operation would produce an incorrect schema."""

    def __init__(self, findings: list[ValidationFinding]) -> None:
        self.findings = findings
        super().__init__("; ".join(f"[{f.rule}] {f.message}" for f in findings))


def validate(
    schema: ProcessSchema, resolver: SchemaResolver | None = None
) -> list[ValidationFinding]:
    """Run structural rules K1-K3/K6/K7, data-flow D1-D4, resource rules Z1-Z4,
    activity-repository rules A1-A3, the connector rules C1-C10, composition
    rules H1-H4/F1-F4, the integration rules I1-I4, the temporal rules T1-T2
    and the input-mask rules U1-U3.

    ``resolver`` enables the cross-schema composition checks (target must be
    RELEASED, type-conformant mappings, acyclic hierarchy). Without it only the
    local well-formedness of sub-process/follow-up references is checked.

    The integration rules I1-I4 are silent unless a service binding declares an
    ``automation`` other than ``MANUAL_NONE``; the temporal rules T1-T2 are
    silent unless the schema carries temporal annotations. Both groups never
    affect integration-free / time-free models.

    Returns all findings (an empty list means the schema is correct). Their
    order depends on the schema alone, so the same schema gives the same
    answer in every process: a rule goes through nodes and elements in the
    order of the schema, or sorted -- never in the order of a set.

    The answer is always findings, never an exception, for every schema the
    model accepts: a count or time without an upper limit in the model may be
    any number, and the rules compare and multiply it as such.

    An edge without a step at one end (:func:`dangling_edge_findings`) ends
    the validation with exactly these findings: every other rule walks the
    graph and takes both ends of an edge for granted, so on such a model it
    could neither be evaluated nor trusted. No other finding ends it early.
    """

    return list(iter_findings(schema, resolver))


def iter_findings(
    schema: ProcessSchema, resolver: SchemaResolver | None
) -> Iterator[ValidationFinding]:
    """The findings of :func:`validate`, one after the other.

    :func:`validate` takes them all. Every check that *refuses* asks for them
    through :func:`listed_findings` and stops when it has enough, and stopping
    ends the work as well: a rule makes a finding only when it is asked for
    the next one. So **a rule is an iterator** (``yield``), never a list it
    fills first. Exempt are the structural rules K1-K3, whose answer other
    rules share (:class:`_Structure`) and which name each node or arrow a
    fixed number of times, and helpers with a handful of findings for one
    field or binding.

    Module-public for the checks that compare or word findings themselves
    (:mod:`procworks.org`, :mod:`procworks.migration`, the API); not part of
    the package API.

    :param schema: the schema to check.
    :param resolver: as for :func:`validate`.
    :returns: the findings, in the order :func:`validate` documents.
    """

    dangling = dangling_edge_findings(schema)
    if dangling:
        yield from dangling
        return
    structure = _Structure(schema)
    yield from structure.degree_findings
    yield from structure.gateway_findings
    yield from _check_k6_loops(schema, structure)
    yield from _check_k4_sync_edges(schema, structure)
    yield from _check_k7_xor_decisions(schema, structure)
    yield from _check_k3_reachability(schema)
    yield from _check_data_flow(schema, structure)
    yield from _check_forms(schema)
    yield from _check_display_fields(schema)
    yield from _check_label_lengths(schema)
    yield from _check_connectors(schema, structure)
    yield from _check_scalar_queries(schema, structure)
    yield from _check_scalar_writes(schema, structure)
    yield from _check_sql_names(schema)
    yield from _check_resources(schema, structure)
    yield from _check_integration(schema)
    yield from _check_composition(schema, resolver, structure)
    yield from _check_temporal(schema, structure)
    yield from _check_t3_escalations(schema)
    yield from _check_mail(schema, structure)


class _Structure:
    """What several rules ask about the control flow of one schema.

    Every part is determined when a rule first asks for it, and once per
    validation, however many rules, loops, data elements or links ask. An
    object belongs to one :func:`validate` run: it does not follow changes of
    the schema. All results are for reading only.

    Requires that every edge connects two nodes (:func:`validate` ends before
    with ``K1.dangling-edge``); only :attr:`broken` answers for any schema.
    """

    def __init__(self, schema: ProcessSchema) -> None:
        self._schema = schema

    @cached_property
    def degree_findings(self) -> list[ValidationFinding]:
        """The K2 findings (:func:`_check_k2_endpoints_and_degrees`)."""

        return _check_k2_endpoints_and_degrees(self._schema)

    @cached_property
    def gateway_findings(self) -> list[ValidationFinding]:
        """The K1 findings on the gateways (:func:`_check_k1_gateways`)."""

        return _check_k1_gateways(self._schema, self)

    @cached_property
    def broken(self) -> bool:
        """Whether K1-K3 already fail (:func:`_structure_broken`)."""

        return _structure_broken(self._schema, self)

    @cached_property
    def blocks(self) -> ControlBlocks:
        """The split/join blocks, loops and parallel branches of the graph."""

        syncs = [(e.source, e.target) for e in self._schema.edges if e.type is EdgeType.SYNC]
        return ControlBlocks(self._schema, _topological_order(self._schema), syncs)

    @cached_property
    def written_before(self) -> _SureBefore:
        """What is sure to be written before each node (:func:`_must_written_before`)."""

        return _must_written_before(self._schema)


#: Most findings a refusal lists (:func:`listed_findings`). Far more than anyone
#: corrects in one go.
MAX_LISTED_FINDINGS = 1_000

#: How much text they may have together, as an average per finding. An ordinary
#: finding has some hundred characters; but a finding repeats the names it
#: speaks of, and not every name has a length limit -- without this bound a
#: thousand findings on one very long name would repeat it a thousand times.
MAX_LISTED_TEXT = 4_000


def listed_findings(
    findings: Iterable[ValidationFinding], limit: int = MAX_LISTED_FINDINGS
) -> list[ValidationFinding]:
    """The findings a refusal lists: all of them, or the first and a notice.

    The one place that decides how many findings an answer has -- for a
    creation, an edit, a value, a change of an organisation, a migration. The
    verdict needs one finding, the person correcting the first ones; so no
    more than those are taken from ``findings``. Given an iterator, the others
    are never made, and neither the memory nor the size of the answer depends
    on how often a rule is broken.

    :param findings: the findings in their order; best an iterator that makes
        them when asked.
    :param limit: the most findings to list; a report on several cases gives
        each of them less (:func:`procworks.migration.findings_per_case`).
    :returns: the findings unchanged when there are at most ``limit`` with at
        most :data:`MAX_LISTED_TEXT` characters each on average. Otherwise the
        first ones up to that, at least one, preceded by one
        ``VALIDATION.more-findings`` whose ``params.limit`` is their number --
        first, because at the end of a long list nobody would read it.

    Edge case: a list already shortened stays so. Its notice is not counted as
    a finding, and the new one names what is listed now.
    """

    listed: list[ValidationFinding] = []
    text = 0
    more = False
    for finding in findings:
        if finding.code == "VALIDATION.more-findings":
            more = True
            continue
        if len(listed) >= limit or (listed and text >= limit * MAX_LISTED_TEXT):
            more = True
            break
        listed.append(finding)
        text += len(finding.message) + sum(map(len, finding.params.values()))
    if more:
        count = str(len(listed))
        listed.insert(
            0,
            ValidationFinding(
                rule="VALIDATION",
                message=(
                    f"there are more than {count} findings; "
                    f"the first {count} are listed, the others are not"
                ),
                code="VALIDATION.more-findings",
                params={"limit": count},
            ),
        )
    return listed


def raise_if_invalid(
    schema: ProcessSchema, resolver: SchemaResolver | None = None
) -> ProcessSchema:
    """Return the schema if correct, otherwise raise CorrectnessError.

    The check of every entry that demands a model without findings: creating,
    importing, releasing a model, saving it as a template.

    :param schema: the schema to check.
    :param resolver: as for :func:`validate`.
    :returns: ``schema`` itself.
    :raises CorrectnessError: with the findings of :func:`validate` in the
        same order, the first ones if there are very many
        (:func:`listed_findings`).
    """

    findings = listed_findings(iter_findings(schema, resolver))
    if findings:
        raise CorrectnessError(findings)
    return schema


#: Display parameters that a stable key parameter replaces in
#: :func:`finding_identity`: when a finding carries the key, the display name
#: does not take part in the comparison. ``field`` is a mask field's label;
#: ``field_key`` the element it binds (a mask binds an element only once, and
#: field ids are reissued whenever the mask is saved, so the element is the
#: field's stable identity).
_DISPLAY_PARAMS_WITH_KEY: dict[str, str] = {"field": "field_key"}


def finding_identity(
    finding: ValidationFinding,
) -> tuple[str, str, str | None, tuple[tuple[str, str], ...]]:
    """Language-independent identity of a finding, for before/after comparisons.

    Two findings are "the same" when rule, code, step (``node_id``) and
    parameters agree. The English ``message`` is deliberately **not** part of
    it: it is a display text and may be reworded without the finding changing.
    Only a finding without a code (every rule check sets one; a guard test
    holds that) falls back to its message, so it can still be told apart.

    A display name is left out when the finding also names the thing by a
    stable key (:data:`_DISPLAY_PARAMS_WITH_KEY`): renaming a mask field that
    has an old finding is no new finding. The offending *value* is part of
    the parameters wherever a rule got stricter after models were stored
    (``value``, ``pattern``), so exchanging one invalid old value for another
    invalid one is a new finding.

    :param finding: the finding to identify.
    :returns: a hashable key; parameters sorted by name.
    """

    params = finding.params
    hidden = {
        display for display, key in _DISPLAY_PARAMS_WITH_KEY.items() if key in params
    }
    return (
        finding.rule,
        finding.code if finding.code is not None else finding.message,
        finding.node_id,
        tuple(sorted((k, v) for k, v in params.items() if k not in hidden)),
    )


def findings_added(
    before: list[ValidationFinding], after: list[ValidationFinding]
) -> list[ValidationFinding]:
    """The findings of ``after`` that ``before`` does not already have, complete.

    :param before: findings of the unchanged state.
    :param after: findings of the candidate state.
    :returns: :func:`iter_findings_added` as a list; empty when the candidate
        adds nothing (also when it removes findings).
    """

    return list(iter_findings_added(before, after))


def iter_findings_added(
    before: Iterable[ValidationFinding], after: Iterable[ValidationFinding]
) -> Iterator[ValidationFinding]:
    """The findings of ``after`` that ``before`` does not have, one after the other.

    Compared by :func:`finding_identity` as a **multiset**: a finding that
    occurs twice after a change but once before counts once as added. A
    finding whose parameters change (a larger old value, a renamed field it
    names) is a different finding and counts as added -- the comparison errs
    on the side of refusing.

    **Nothing old is ever missed.** ``before`` is taken to its end before the
    first finding is judged, and of its findings only the identities stay, one
    for equal ones. ``after`` is taken one by one: an old finding is dropped,
    an added one handed on, and what comes after the last one asked for is not
    made. So a change is refused for the same findings, however many old ones
    the model has.

    :param before: findings of the unchanged state; asked for only when
        ``after`` has a finding at all, so a clean candidate costs one
        validation (given as an iterator, :func:`iter_findings`).
    :param after: findings of the candidate state.
    :returns: the added findings in the order of ``after``.
    """

    remaining: Counter[tuple[object, ...]] | None = None
    for finding in after:
        if remaining is None:
            remaining = Counter(finding_identity(f) for f in before)
        key = finding_identity(finding)
        if remaining[key] > 0:
            remaining[key] -= 1
        else:
            yield finding


#: Largest model an edit may lead to: nodes (steps, gateways and events),
#: arrows (of the control flow and between parallel steps) and data elements.
#: Nodes and arrows as many as the BPMN import accepts, so a model can become
#: as large by hand as from a file; data elements two for every node.
MAX_MODEL_NODES = 5_000
MAX_MODEL_EDGES = 2 * MAX_MODEL_NODES
MAX_MODEL_ELEMENTS = 2 * MAX_MODEL_NODES


def refuse_growth(
    schema: ProcessSchema, *, nodes: int = 0, edges: int = 0, elements: int = 0
) -> None:
    """Refuse an edit that would make a model larger than a model may become.

    A limit on **growing**, deliberately no rule of :func:`validate`: every
    edit and every reading checks the whole model, so its size is kept within
    what that takes -- but a model that is larger already (stored before the
    limit existed, or by an import that added gateways) is as correct as any
    other. It stays readable, runs, can be released, revised, copied, changed
    and made smaller; only adding to what is over the limit is refused.

    Asked for every edit by :func:`raise_if_findings_added`, before the
    validation. An operation that builds as many parts as its caller names
    asks beforehand, so nothing is built in vain.

    :param schema: the model before the edit.
    :param nodes: how many nodes more it would have; 0 or less is no growth.
    :param edges: the same for its arrows of both kinds.
    :param elements: the same for its data elements.
    :raises CorrectnessError: ``OP.model-too-large`` with ``params`` ``kind``
        (``nodes``, ``edges`` or ``elements``), ``count`` (what it would come
        to) and ``limit``; the first of them, in this order.
    """

    for kind, present, added, limit in (
        ("nodes", len(schema.nodes), nodes, MAX_MODEL_NODES),
        ("edges", len(schema.edges), edges, MAX_MODEL_EDGES),
        ("elements", len(schema.data_elements), elements, MAX_MODEL_ELEMENTS),
    ):
        count = present + added
        if added > 0 and count > limit:
            raise CorrectnessError(
                [
                    ValidationFinding(
                        rule="OP",
                        message=f"the model would have {count} {kind}, at most {limit} are allowed",
                        code="OP.model-too-large",
                        params={"kind": kind, "count": str(count), "limit": str(limit)},
                    )
                ]
            )


def raise_if_findings_added(
    before: ProcessSchema,
    candidate: ProcessSchema,
    resolver: SchemaResolver | None = None,
) -> ProcessSchema:
    """Return ``candidate`` unless it has a finding ``before`` does not have.

    The commit check of an **edit**: of a draft or revision (every change
    operation), of one case's variant (ad hoc). Rules get stricter over time;
    a model stored before a rule existed carries a finding it cannot avoid (a
    time value beyond the bound, an input pattern the complexity check now
    refuses). Counting such a finding against every edit froze the model --
    not even the edit that removes it was possible when a second old value
    remained. So an edit is refused only for what it **adds**
    (:func:`iter_findings_added`), and the error names those findings, the
    first ones if there are very many (:func:`listed_findings`). Shortened is
    only that answer: every old finding is known before an added one is
    judged, so the decision never depends on how many there are. One small
    edit can add a finding for every pair of a step and a filter of a large
    model; after the last one listed no further one is made.

    An edit that makes the model larger than a model may become is refused
    before the rules are evaluated (:func:`refuse_growth`).

    One finding is never an old one that may stay: an edge without a step at
    one end (:func:`dangling_edge_findings`). While it exists no other rule
    is evaluated, so whatever else the edit adds would go unnoticed.

    Not for entries that create or publish a model: the release
    (:func:`procworks.operations.release`), saving a template and the BPMN
    import keep :func:`raise_if_invalid` -- a model is never released, nor
    captured as a template, with any finding. That keeps "released implies
    free of findings" at the release, the one gate every released model
    passes; findings tolerated here can only be old ones, so every
    released model's findings come from rules stricter than at its release.

    :param before: the model as it was before the edit (validated with the
        same ``resolver``; only when ``candidate`` has findings at all, so a
        clean result costs one validation as before).
    :param candidate: the edited model.
    :param resolver: as for :func:`validate`; the same for both sides, so the
        comparison never mistakes a composition finding the other side was
        not checked for as new.
    :returns: ``candidate`` itself.
    :raises CorrectnessError: with the added findings only; for a candidate
        with a dangling edge with those edges, whether they are new or not
        (both through :func:`listed_findings`);
        for one that grew too large with ``OP.model-too-large`` alone.

    Edge case: a finding that only appears because the edit removed another
    one (T2 is checked only once T1 is clean) is new and refuses the edit --
    the modeller then corrects both together or in another order.
    """

    refuse_growth(
        before,
        nodes=len(candidate.nodes) - len(before.nodes),
        edges=len(candidate.edges) - len(before.edges),
        elements=len(candidate.data_elements) - len(before.data_elements),
    )
    after = iter_findings(candidate, resolver)
    first = next(after, None)
    if first is None:
        return candidate
    after = chain([first], after)
    if first.code == "K1.dangling-edge":
        raise CorrectnessError(listed_findings(after))
    added = listed_findings(iter_findings_added(iter_findings(before, resolver), after))
    if added:
        raise CorrectnessError(added)
    return candidate


# --- B2: release readiness / executability (Stufe B) ---------------------


def check_executable(schema: ProcessSchema) -> list[ValidationFinding]:
    """Stufe-B check: is the schema not merely *correct* but also *runnable*?

    Deliberately **not** part of :func:`validate`. Stufe A (K/D/Z/…) holds after
    every single operation, so a half-finished draft stays editable; Stufe B is
    the additional bar a schema must clear to be **released**.
    Calling it from ``validate`` would make an incomplete draft
    unmodellable, which is exactly the "Verbotsmodell" the architecture rejects.

    Implemented rule:

    * **B2 -- Bearbeiterzuordnung.** Every *interactive* ACTIVITY carries a staff
      rule (BZR). Without one the step is activated at runtime but appears in no
      worklist (:func:`procworks.assignment.open_tasks` skips nodes without a
      rule), so the instance cannot be driven forward by the people meant to work
      it. An **automatic** step is exempt -- rule Z4 even forbids a BZR there.

    Not enforced here, on purpose:

    * **B1 -- Dienstzuordnung** as literally worded in the original rule catalogue ("every
      activity node is linked to an executable ActivityTemplate") does not match
      how the product is actually used: an interactive step with an input mask
      needs no service, and *none* of the shipped example processes or built-in
      templates binds one. Enforcing it would reject the product's own corpus.
      The original wording is the outdated part; B2 is what is enforced.
    * **B3 -- Vollständige Datenbindung** is already guaranteed by Stufe A: D1
      supplies every mandatory read access on every path, the A3 supply check
      (:func:`_check_template_inputs_supplied`) every mandatory template input
      bound via ``parameter_mapping``, and K7 makes each branch partition
      total, all checked on every commit. A separate gate would only re-assert
      what cannot be violated. A free-form binding (no ``template_id``)
      declares no interface, so there is no mandatory input to supply; its
      mapping is only checked for known elements (I3).

    Returns an empty list when the schema is releasable.
    """

    findings: list[ValidationFinding] = []
    for node in schema.nodes.values():
        if node.type is not NodeType.ACTIVITY:
            continue
        binding = schema.service_bindings.get(node.id)
        if binding is not None and binding.automatic:
            continue  # automatic step: no performer needed (and Z4 forbids one)
        if node.id in schema.staff_rules:
            continue
        findings.append(
            ValidationFinding(
                rule="B2",
                node_id=node.id,
                message=(
                    f"interactive step '{node.label or node.id}' has no staff rule "
                    f"(BZR); it would be activated but appear in nobody's worklist"
                ),
                code="B2.no-staff",
                params={"step": node_name(schema, node.id)},
            )
        )
    return findings


# --- K2: single start/end, well-formed in/out degrees --------------------


#: Widgets that take free text -- the only ones a pattern or length can bound.
_TEXT_WIDGETS = frozenset({WidgetKind.TEXT, WidgetKind.TEXTAREA})


def _check_field_constraints(node_id: str, field: FormField) -> list[ValidationFinding]:
    """U2 for the optional input checks of a mask field.

    ``min_value``/``max_value`` only on a NUMBER field, finite and not
    crossed; ``pattern`` and ``max_length`` only on TEXT/TEXTAREA, the pattern
    a valid regular expression whose structure cannot backtrack without
    bound (:func:`pattern_safety_problem`), the length at least 1. The checks
    themselves run on every completion (U4, :func:`form_value_findings`).

    A bound must be a finite number: every comparison with NaN is false, so a
    NaN bound would be stored yet never enforced, and an infinite bound is no
    bound at all. A non-finite bound is reported once
    (``U2.bounds-not-finite``) and the crossed-bounds check is skipped for it.
    """

    findings: list[ValidationFinding] = []

    def fail(message: str, *, code: str, extra: dict[str, str] | None = None) -> None:
        # ``field`` is shown, ``field_key`` (the bound element) identifies the
        # field for the before/after comparison (see finding_identity).
        findings.append(
            ValidationFinding(
                rule="U2",
                node_id=node_id,
                message=f"field '{field.id}': {message}",
                code=code,
                params={
                    "field": field.label or field.id,
                    "field_key": field.element_id,
                    **(extra or {}),
                },
            )
        )

    bounded = field.min_value is not None or field.max_value is not None
    if bounded and field.widget is not WidgetKind.NUMBER:
        fail("bounds are only allowed on a number field", code="U2.bounds-not-number")
    bounds = [b for b in (field.min_value, field.max_value) if b is not None]
    if not all(math.isfinite(b) for b in bounds):
        fail("bounds must be finite numbers", code="U2.bounds-not-finite")
    elif (
        field.min_value is not None
        and field.max_value is not None
        and field.min_value > field.max_value
    ):
        fail("min_value is greater than max_value", code="U2.bounds-order")
    textual = field.pattern is not None or field.max_length is not None
    if textual and field.widget not in _TEXT_WIDGETS:
        fail(
            "pattern/max_length are only allowed on a text field",
            code="U2.text-rule-not-text",
        )
    if field.pattern is not None:
        problem = pattern_safety_problem(field.pattern)
        if problem is not None:
            # The pattern itself is part of the finding: an old unsafe pattern
            # exchanged for another unsafe one is a new finding, not the old.
            fail(_PATTERN_PROBLEM_TEXT[problem], code=problem, extra={"pattern": field.pattern})
    if field.max_length is not None and field.max_length < 1:
        fail("max_length must be at least 1", code="U2.length-invalid")
    return findings


#: Longest mask pattern U2 accepts, in characters.
MAX_PATTERN_LENGTH = 200

#: Longest value U4 matches against a pattern, in characters. It is also the
#: value length :func:`pattern_step_bound` assumes, so the bound on the
#: matcher's work holds for every value U4 hands to ``re``. 300 characters
#: still fit every format a pattern is meant for (codes, IBANs, e-mail
#: addresses up to their maximum length of 254).
MAX_PATTERN_VALUE_LENGTH = 300

#: Most matcher steps U2 admits for one pattern against one value of
#: :data:`MAX_PATTERN_VALUE_LENGTH` characters (see :func:`pattern_step_bound`).
#: Measured on Python's ``re``, one step of the bound costs at most about
#: 9 ns even in patterns full of groups, so the worst admitted pattern stays
#: around 20 ms per value; the usual patterns need a few thousand steps, an
#: e-mail pattern about a million. Whoever raises the bound measures the worst
#: admitted pattern again (``test_mask_pattern_safety.py``).
MAX_PATTERN_STEPS = 2_000_000

#: Each capture group makes a backtracking step dearer (``re`` saves and
#: restores the group marks). The bound is scaled by ``1 + groups / 10``.
_GROUPS_PER_EXTRA_STEP = 10

#: Saturation value of the step arithmetic: anything above it is "too much".
_STEP_CAP = 10**15

_REPEAT_OPS = frozenset({"MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"})
_CHAR_OPS = frozenset({"LITERAL", "NOT_LITERAL", "ANY", "IN"})
_CATEGORY_SOURCE = {
    "CATEGORY_DIGIT": r"\d",
    "CATEGORY_NOT_DIGIT": r"\D",
    "CATEGORY_SPACE": r"\s",
    "CATEGORY_NOT_SPACE": r"\S",
    "CATEGORY_WORD": r"\w",
    "CATEGORY_NOT_WORD": r"\W",
}
#: Most characters a class is expanded to for the disjointness test.
_MAX_ENUMERATED_CHARS = 512

#: One character test of a parsed pattern: opcode name, its argument and the
#: flags in force at that place (inline ``(?i:…)`` groups change them).
_CharTest = tuple[str, Any, int]


def _saturate(steps: int) -> int:
    """Cap a step count at :data:`_STEP_CAP` (the arithmetic never needs more)."""

    return steps if steps < _STEP_CAP else _STEP_CAP


def _char_test_source(name: str, av: Any) -> str | None:
    """Rebuild a single-character test as pattern source, or ``None``.

    Used to let ``re`` itself decide which characters a test accepts, so the
    disjointness judgement can never differ from what the matcher does.
    ``None`` for a class item this function does not know (the caller then
    assumes an overlap).
    """

    if name == "LITERAL":
        return re.escape(chr(av))
    if name == "NOT_LITERAL":
        return "[^" + re.escape(chr(av)) + "]"
    if name == "ANY":
        return "."
    if name != "IN":
        return None
    negate = ""
    parts: list[str] = []
    for item_op, item_av in av:
        item = str(item_op)
        if item == "NEGATE":
            negate = "^"
        elif item == "LITERAL":
            parts.append(re.escape(chr(item_av)))
        elif item == "RANGE":
            parts.append(re.escape(chr(item_av[0])) + "-" + re.escape(chr(item_av[1])))
        elif item == "CATEGORY" and str(item_av) in _CATEGORY_SOURCE:
            parts.append(_CATEGORY_SOURCE[str(item_av)])
        else:
            return None
    return "[" + negate + "".join(parts) + "]"


def _char_test_members(name: str, av: Any) -> list[int] | None:
    """The code points a test accepts, if it is a small explicit set.

    A literal or a class made only of literals and ranges (at most
    :data:`_MAX_ENUMERATED_CHARS` characters, no negation, no ``\\d``/``\\w``)
    can be listed; anything else gives ``None``.
    """

    if name == "LITERAL":
        return [int(av)]
    if name != "IN":
        return None
    members: list[int] = []
    for item_op, item_av in av:
        item = str(item_op)
        if item == "LITERAL":
            members.append(int(item_av))
        elif item == "RANGE":
            members.extend(range(int(item_av[0]), int(item_av[1]) + 1))
        else:
            return None
        if len(members) > _MAX_ENUMERATED_CHARS:
            return None
    return members


_TEST_FLAGS = re.ASCII | re.DOTALL | re.IGNORECASE


@lru_cache(maxsize=1)
def _lowercase_preimages() -> dict[int, tuple[int, ...]]:
    """Every code point whose lowercase (as ``re`` folds it) differs from it,
    grouped by that lowercase. Built once, on first need (about 0.1 s)."""

    lower = importlib.import_module("_sre").unicode_tolower
    preimages: dict[int, list[int]] = {}
    for code in range(0x110000):
        folded = lower(code)
        if folded != code:
            preimages.setdefault(folded, []).append(code)
    return {folded: tuple(codes) for folded, codes in preimages.items()}


def _case_variants(members: list[int]) -> list[int]:
    """A superset of the characters case-insensitive ``re`` matches for
    ``members``: the members, their lowercase, the extra equivalents ``re``
    knows (``re._casefix``, e.g. ``s``/``ſ``) and every character with one
    of those as lowercase (e.g. the Kelvin sign for ``k``)."""

    lower = importlib.import_module("_sre").unicode_tolower
    extra: dict[int, tuple[int, ...]] = importlib.import_module("re._casefix")._EXTRA_CASES
    preimages = _lowercase_preimages()
    variants = set(members)
    for code in members:
        folded = {lower(code), *extra.get(lower(code), ())}
        for each in folded:
            variants.add(each)
            variants.update(preimages.get(each, ()))
    return sorted(variants)


def _char_tests_disjoint(a: _CharTest, b: _CharTest) -> bool:
    """Whether no character passes both tests -- conservatively.

    ``True`` only when proven: one side is a small explicit set and ``re``,
    compiled with the other side's flags, accepts none of its characters.
    Under case-insensitive matching the set is first widened to all case
    variants ``re`` could match (:func:`_case_variants`) and narrowed to
    those its own test really accepts, so case folding across classes (the
    Kelvin sign matches ``k``) cannot hide an overlap. A wrong ``False`` only
    makes the step bound larger, never smaller.
    """

    for listed, other in ((a, b), (b, a)):
        members = _char_test_members(listed[0], listed[1])
        source = _char_test_source(other[0], other[1])
        if members is None or source is None:
            continue
        if listed[2] & re.IGNORECASE:
            own = _char_test_source(listed[0], listed[1])
            if own is None:  # pragma: no cover - a listable test always has a source
                continue
            own_test = re.compile(own, listed[2] & _TEST_FLAGS)
            members = [c for c in _case_variants(members) if own_test.fullmatch(chr(c))]
        test = re.compile(source, other[2] & _TEST_FLAGS)
        return not any(test.fullmatch(chr(c)) for c in members)
    return False


def _first_chars(items: Any, flags: int) -> tuple[list[_CharTest] | None, bool]:
    """Which character tests can consume the first character of ``items``.

    Parameters:
        items: A parsed sequence (``re._parser`` items).
        flags: The flags in force.

    Returns:
        ``(tests, nullable)``: every test that may consume the first
        character, and whether the sequence can match without consuming one
        (then whatever follows it may consume the first character as well).
        ``tests`` is ``None`` when unknown -- the caller assumes anything.

    Edge cases:
        Anchors and lookarounds consume nothing and count as nullable; their
        own work is accounted for elsewhere.
    """

    tests: list[_CharTest] = []
    for op, av in items:
        first, nullable = _first_chars_of(str(op), av, flags)
        if first is None:
            return None, False
        tests.extend(first)
        if not nullable:
            return tests, False
    return tests, True


def _first_chars_of(name: str, av: Any, flags: int) -> tuple[list[_CharTest] | None, bool]:
    """:func:`_first_chars` for a single parsed item."""

    if name in _CHAR_OPS:
        return [(name, av, flags)], False
    if name in ("AT", "ASSERT", "ASSERT_NOT"):
        return [], True
    if name == "SUBPATTERN":
        return _first_chars(av[3], (flags | av[1]) & ~av[2])
    if name == "BRANCH":
        tests: list[_CharTest] = []
        nullable = False
        for alternative in av[1]:
            first, empty = _first_chars(alternative, flags)
            if first is None:
                return None, False
            tests.extend(first)
            nullable = nullable or empty
        return tests, nullable
    if name in _REPEAT_OPS:
        first, empty = _first_chars(av[2], flags)
        return first, empty or av[0] == 0
    if name == "ATOMIC_GROUP":
        return _first_chars(av, flags)
    return None, False


def _then(
    first: list[_CharTest] | None, nullable: bool, follow: list[_CharTest] | None
) -> list[_CharTest] | None:
    """Tests that may consume the next character: ``first``, and ``follow`` if
    the part in between may match empty (``None`` = unknown)."""

    if first is None:
        return None
    if not nullable:
        return first
    if follow is None:
        return None
    return first + follow


class _StepContext:
    """Parameters of one step-bound pass (internal).

    Attributes:
        length: Characters the pass assumes are available to consume (the
            value length, or 0 for the pass that bounds a path that cannot
            consume anything).
        dead_end: Steps a path costs from a point where it can no longer
            consume a character until it fails (the zero-length pass over the
            whole pattern); ``None`` in that pass itself, which disables the
            run refinement.
    """

    def __init__(self, length: int, dead_end: int | None) -> None:
        self.length = length
        self.dead_end = dead_end


def _sequence_steps(
    items: Any, flags: int, follow: list[_CharTest] | None, ctx: _StepContext
) -> tuple[int, int]:
    """Bound the backtracking work of a parsed sequence at one start position.

    Parameters:
        items: The parsed sequence.
        flags: The flags in force.
        follow: The character tests that may consume the character right
            after the sequence (``[]``: nothing, the value must end; ``None``:
            unknown).
        ctx: The pass parameters.

    Returns:
        ``(steps, ways)``: an upper bound on the steps a backtracking matcher
        spends in the sequence, and on the number of distinct ways (end
        position and path) it can succeed with -- each of which the matcher
        hands to whatever follows. Composition: ``steps(A B) = steps(A) +
        ways(A) * steps(B)``, ``ways(A B) = ways(A) * ways(B)``.
    """

    items = list(items)
    follows: list[list[_CharTest] | None] = []
    for index in range(len(items)):
        first, nullable = _first_chars(items[index + 1 :], flags)
        follows.append(_then(first, nullable, follow))
    steps, ways = 0, 1
    for index in range(len(items) - 1, -1, -1):
        op, av = items[index]
        item_steps, item_ways = _item_steps(str(op), av, flags, follows[index], ctx)
        steps = _saturate(item_steps + item_ways * steps)
        ways = _saturate(item_ways * ways)
    return steps, ways


def _item_steps(
    name: str, av: Any, flags: int, follow: list[_CharTest] | None, ctx: _StepContext
) -> tuple[int, int]:
    """:func:`_sequence_steps` for a single parsed item.

    Rules (``n`` = characters available):

    * a character test or an anchor: one step, one way;
    * a group: its sequence (inline flags applied);
    * alternatives: the sum of steps and ways -- unless every alternative
      must consume a first character and no two alternatives share one; then
      at most one of them gets past its first character, so the ways are
      the largest single one and the others cost only their path to that
      first character (bounded by a zero-length pass);
    * a repetition ``{lo,hi}`` of a body with ``b`` ways: at most ``k =
      min(hi, n / shortest body)`` rounds, ``ways = sum(b**i, lo <= i <= k)``,
      every partial path tries the body once more. A body that can match
      nothing still has its ``lo`` rounds carried out, whether or not
      characters are left, so ``k = min(hi, lo + n + 1)`` -- and more such
      rounds than a value has characters serve no purpose: saturated. The
      counts are computed, not run through: a repetition number costs the
      same whatever its size. A repetition of a single
      character test whose possible next characters are all outside it only
      leaves the way that ends where the run ends -- the other ways fail at
      the next consuming test (each costs at most the zero-length pass);
    * possessive repetition, atomic group, lookaround: never backtracked
      into, one way;
    * anything unknown: saturated (fail closed).
    """

    length = ctx.length
    if name in _CHAR_OPS or name == "AT":
        return 1, 1
    if name == "SUBPATTERN":
        return _sequence_steps(av[3], (flags | av[1]) & ~av[2], follow, ctx)
    if name == "BRANCH":
        alternatives = av[1]
        costs = [_sequence_steps(alt, flags, follow, ctx) for alt in alternatives]
        firsts = [_first_chars(alt, flags) for alt in alternatives]
        exclusive = all(first and not nullable for first, nullable in firsts) and all(
            _char_tests_disjoint(a, b)
            for i, (first_i, _) in enumerate(firsts)
            for first_j, _ in firsts[i + 1 :]
            for a in first_i or []
            for b in first_j or []
        )
        if exclusive and ctx.dead_end is not None:
            zero = _StepContext(0, None)
            dead = sum(_sequence_steps(alt, flags, follow, zero)[0] for alt in alternatives)
            return (
                _saturate(dead + max(steps for steps, _ in costs)),
                max(ways for _, ways in costs),
            )
        return _saturate(sum(s for s, _ in costs)), _saturate(sum(w for _, w in costs))
    if name in _REPEAT_OPS:
        low, high, body = av
        body_items = list(body)
        if high > 1:
            body_first, _ = _first_chars(body_items, flags)
            body_follow = None if body_first is None or follow is None else body_first + follow
        else:
            body_follow = follow
        body_steps, body_ways = _sequence_steps(body_items, flags, body_follow, ctx)
        shortest = body.getwidth()[0]
        if shortest:
            rounds = min(high, length // shortest)
        elif low > MAX_PATTERN_VALUE_LENGTH:
            return _STEP_CAP, _STEP_CAP
        else:
            rounds = min(high, low + length + 1)
        if body_ways == 1:
            partial, ways = rounds + 1, max(rounds + 1 - low, 0)
        else:
            partial = ways = 0
            paths = 1
            for count in range(rounds + 1):
                if paths == _STEP_CAP:
                    return _STEP_CAP, _STEP_CAP
                partial = _saturate(partial + paths)
                if count >= low:
                    ways = _saturate(ways + paths)
                paths = _saturate(paths * body_ways)
        steps = _saturate(partial * body_steps + partial)
        if name == "POSSESSIVE_REPEAT":
            return steps, 1
        single = len(body_items) == 1 and str(body_items[0][0]) in _CHAR_OPS
        if (
            single
            and ctx.dead_end is not None
            and follow is not None
            and all(
                _char_tests_disjoint((str(body_items[0][0]), body_items[0][1], flags), f)
                for f in follow
            )
        ):
            return _saturate(steps + ways * ctx.dead_end), 1
        return steps, max(ways, 1)
    if name in ("ASSERT", "ASSERT_NOT"):
        # A lookaround may read the whole value even in the zero-length pass.
        inner = _StepContext(MAX_PATTERN_VALUE_LENGTH, ctx.dead_end)
        return _sequence_steps(av[1], flags, None, inner)[0], 1
    if name == "ATOMIC_GROUP":
        return _sequence_steps(av, flags, None, ctx)[0], 1
    return _STEP_CAP, _STEP_CAP


def _has_backreference(items: Any) -> bool:
    """Whether a parsed sequence refers back to a group (``\\1``, ``(?(1)…)``)."""

    for op, av in items:
        name = str(op)
        if name in ("GROUPREF", "GROUPREF_EXISTS"):
            return True
        if name == "SUBPATTERN" and _has_backreference(av[3]):
            return True
        if name in _REPEAT_OPS and _has_backreference(av[2]):
            return True
        if name == "BRANCH" and any(_has_backreference(alt) for alt in av[1]):
            return True
        if name in ("ASSERT", "ASSERT_NOT") and _has_backreference(av[1]):
            return True
        if name == "ATOMIC_GROUP" and _has_backreference(av):
            return True
    return False


@lru_cache(maxsize=512)
def pattern_step_bound(pattern: str) -> int:
    """Upper bound on the steps ``re.fullmatch(pattern, value)`` can take.

    Holds for every value of at most :data:`MAX_PATTERN_VALUE_LENGTH`
    characters. Python's ``re`` backtracks: it tries the ways a pattern can
    match one after another, so its work is bounded by the number of partial
    paths through the pattern. The bound counts them on the tree of Python's
    own parser (``re._parser``, the module ``re.compile`` uses, judged by
    opcode *names*), composing ``steps``/``ways`` per item
    (:func:`_sequence_steps`, :func:`_item_steps`). It is exact about
    structure and conservative about characters: two character tests count
    as exclusive only when ``re`` itself proves it. Capture groups scale the
    result (:data:`_GROUPS_PER_EXTRA_STEP`).

    Parameters:
        pattern: A valid pattern without back-references.

    Returns:
        The bound, saturated at a very large number. Exponential shapes --
        ``(a+)+``, ``(a|aa)*``, but also ``(a|aa)(a|aa)…`` without any
        quantifier -- saturate; three overlapping unbounded repetitions
        (``\\d*\\d*\\d*``) give about 10**8; ``^[A-Z]{2}-\\d{4}$`` about 40.

    Raises:
        re.error: The pattern is not a regular expression.

    Edge cases:
        Cached per pattern: the check also runs on every completion that
        meets a stored pattern.
    """

    parsed = importlib.import_module("re._parser").parse(pattern)
    flags = int(parsed.state.flags)
    dead_end = sum(_sequence_steps(parsed, flags, [], _StepContext(0, None)))
    steps, ways = _sequence_steps(
        parsed, flags, [], _StepContext(MAX_PATTERN_VALUE_LENGTH, _saturate(dead_end))
    )
    groups = max(int(parsed.state.groups) - 1, 0)
    total = _saturate(steps + ways)
    return _saturate(total * (_GROUPS_PER_EXTRA_STEP + groups) // _GROUPS_PER_EXTRA_STEP)


@lru_cache(maxsize=512)
def pattern_safety_problem(pattern: str) -> str | None:
    """Why a mask pattern could make a value check run away, or ``None``.

    Python's ``re`` backtracks, so some patterns take exponential (or high
    polynomial) time on a failing value -- ``(a+)+$`` against ``"a" * 35 +
    "!"`` runs for minutes, a chain ``(a|aa)`` × 28 for seconds. Rather than
    listing dangerous shapes, U2 bounds the work itself: a pattern is admitted
    only if :func:`pattern_step_bound` stays within
    :data:`MAX_PATTERN_STEPS` for every value U4 will hand to ``re``.

    Parameters:
        pattern: The pattern as stored on the mask field.

    Returns:
        The U2 code of the first problem, in this order: ``U2.pattern-too-long``
        (more than :data:`MAX_PATTERN_LENGTH` characters),
        ``U2.pattern-invalid`` (not a regular expression, or a repetition
        number beyond what ``re`` can represent, ``a{99999999999}``, or flags
        that exclude each other, ``(?a)(?u)``),
        ``U2.pattern-backreference`` (``\\1``, ``(?(1)…)`` -- no longer a
        regular language, the bound would not hold),
        ``U2.pattern-too-complex`` (more than :data:`MAX_PATTERN_STEPS`
        steps possible, e.g. ``(a+)+``, ``(a|aa)*``, ``(a|aa)(a|aa)…``,
        ``\\d*\\d*\\d*``, or nested deeper than the parser follows). ``None``
        for a safe pattern. Every text gets one of these answers; no
        exception of ``re`` leaves this function.

    Edge cases:
        Cached per pattern. The parser folds alternatives with a common
        prefix (``(ab|ac)`` becomes ``a[bc]``), which the bound sees.
        Repetitions inside repetitions are fine when they cannot overlap,
        e.g. ``(\\.[\\w-]+)+`` (the dot is no word character).
    """

    if len(pattern) > MAX_PATTERN_LENGTH:
        return "U2.pattern-too-long"
    try:
        re.compile(pattern)
        parsed = importlib.import_module("re._parser").parse(pattern)
        if _has_backreference(parsed):
            return "U2.pattern-backreference"
        if pattern_step_bound(pattern) > MAX_PATTERN_STEPS:
            return "U2.pattern-too-complex"
    except (re.error, OverflowError, ValueError):
        return "U2.pattern-invalid"
    except RecursionError:
        return "U2.pattern-too-complex"
    return None


_PATTERN_PROBLEM_TEXT = {
    "U2.pattern-too-long": f"pattern is longer than {MAX_PATTERN_LENGTH} characters",
    "U2.pattern-invalid": "pattern is not a valid regular expression",
    "U2.pattern-backreference": "pattern uses a back-reference",
    "U2.pattern-too-complex": (
        "pattern allows too many ways to match a value (checking could take very long)"
    ),
}


def _field_value_findings(
    node_id: str, field: FormField, value: object
) -> list[ValidationFinding]:
    """U4 for one value against the input checks of one mask field.

    Parameters:
        node_id: The step that owns the mask (finding location).
        field: The mask field whose ``min_value``/``max_value``/``max_length``/
            ``pattern`` apply.
        value: The value to check. Numbers are checked against the bounds,
            strings against length and pattern; any other value passes here
            (a wrong type is D3's matter).

    Returns:
        The U4 findings (``U4.below-min``, ``U4.above-max``, ``U4.too-long``,
        ``U4.pattern``, ``U4.pattern-value-too-long``), each with
        ``params.field`` = field label. A pattern that fails
        :func:`pattern_safety_problem` (only possible for a schema stored
        before U2 refused it) is not run; the case is logged. The options of
        a dropdown are not judged here: which values they bind depends on the
        way the value enters (:func:`form_value_findings`,
        :func:`element_value_findings`).
    """

    findings: list[ValidationFinding] = []
    params = {"field": field.label or field.id}

    def fail(message: str, *, code: str, extra: dict[str, str]) -> None:
        findings.append(
            ValidationFinding(
                rule="U4",
                node_id=node_id,
                message=message,
                code=code,
                params={**params, **extra},
            )
        )

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if field.min_value is not None and value < field.min_value:
            fail(
                f"'{field.id}' is below {field.min_value}",
                code="U4.below-min",
                extra={"min": f"{field.min_value:g}"},
            )
        if field.max_value is not None and value > field.max_value:
            fail(
                f"'{field.id}' is above {field.max_value}",
                code="U4.above-max",
                extra={"max": f"{field.max_value:g}"},
            )
    if isinstance(value, str):
        if field.max_length is not None and len(value) > field.max_length:
            fail(
                f"'{field.id}' is longer than {field.max_length}",
                code="U4.too-long",
                extra={"max": str(field.max_length)},
            )
        if field.pattern is not None:
            if len(value) > MAX_PATTERN_VALUE_LENGTH:
                # Bounded work per value: never hand a longer text to the
                # backtracking matcher.
                fail(
                    f"'{field.id}' is longer than {MAX_PATTERN_VALUE_LENGTH} "
                    "characters, the most a pattern is checked against",
                    code="U4.pattern-value-too-long",
                    extra={"max": str(MAX_PATTERN_VALUE_LENGTH)},
                )
            elif pattern_safety_problem(field.pattern) is not None:
                # Stored before U2 refused such patterns: running it could
                # take minutes, so it is skipped (and logged for the modeller)
                # rather than blocking the step or the worker thread.
                _log.warning(
                    "pattern of field %s on step %s is not checked: %s",
                    field.id,
                    node_id,
                    pattern_safety_problem(field.pattern),
                )
            elif re.fullmatch(field.pattern, value) is None:
                fail(
                    f"'{field.id}' does not match the required pattern",
                    code="U4.pattern",
                    extra={},
                )
    return findings


def _lists_options(field: FormField) -> bool:
    """Whether the field binds its value to a list: a dropdown with options.

    A dropdown without options and options on another widget exist only in a
    schema stored before U2 refused them; they bind nothing.
    """

    return field.widget is WidgetKind.DROPDOWN and bool(field.options)


def _outside_options(field: FormField, value: object) -> bool:
    """Whether ``value`` is a value, but none of the options of ``field``.

    The options of a dropdown are a modelled value range -- branches, loops
    and connected systems rest on it -- so a value must be **exactly** one of
    them: case and surrounding blanks count.

    Parameters:
        field: A dropdown with options (:func:`_lists_options`).
        value: The value to judge.

    Returns:
        ``True`` for a string that is a value (:func:`has_value`) and not in
        ``field.options``. ``False`` for a listed option, for "no selection"
        (``None``, an empty or blank string -- whether a mandatory field may
        stay empty is D1's matter) and for a value of another type (D3's).
    """

    return isinstance(value, str) and has_value(value) and value not in field.options


def _option_finding(node_id: str, field: FormField, options: Iterable[str]) -> ValidationFinding:
    """The U4 finding for a value that is none of the options it may take.

    Parameters:
        node_id: The step that owns the mask (finding location).
        field: The dropdown the value was judged against (names the field).
        options: The options the value may take, in the order to show them.

    Returns:
        ``U4.not-an-option`` with ``params`` ``field`` (label) and
        ``options`` (the options, comma-separated).
    """

    return ValidationFinding(
        rule="U4",
        node_id=node_id,
        message=f"'{field.id}' is none of the options of the dropdown",
        code="U4.not-an-option",
        params={"field": field.label or field.id, "options": ", ".join(options)},
    )


def form_value_findings(
    schema: ProcessSchema,
    node_id: str,
    values: dict[str, object],
    *,
    entered: Collection[str] | None = None,
) -> list[ValidationFinding]:
    """U4: check values against the input checks of the step's own mask.

    Runs at the boundary on every completion (web, ``/v1``, external task,
    supervision alike), so a bound cannot be bypassed by calling the API
    directly. Only values that are present are checked -- whether a mandatory
    value is there at all is :func:`mandatory_write_findings`. Values of the
    wrong type are left to D3.

    Parameters:
        schema: The schema the instance runs against.
        node_id: The step being completed.
        values: The values the step ends up with -- at a completion the stored
            instance data overlaid with the submitted values, so a value set
            beforehand (``PUT …/data``) is checked as well.
        entered: The elements whose value *this activation of the step*
            supplies (submitted with the completion, or set by a data
            correction while the step was open). The options of a dropdown
            bind exactly those; ``None`` binds every value given.

    Returns:
        The U4 findings in mask field order; empty without a mask. Only
        fields that *enter* a value (``WRITE``/``READ_WRITE``) are checked: a
        display field shows a value another step wrote under its own mask.

    Edge cases:
        A dropdown's value must be one of its options
        (``U4.not-an-option``, :func:`_outside_options`) -- but only where
        the step supplies it (``entered``). A value the case merely carries
        (written by another step from its own list, or stored before the
        rule existed) is not judged again, so no running case is locked by a
        value nobody is writing; bounds, length and pattern keep judging the
        value the step ends up with, as before.
    """

    form = schema.forms.get(node_id)
    if form is None:
        return []
    findings: list[ValidationFinding] = []
    for field in form.fields:
        if field.mode not in WRITE_MODES or field.element_id not in values:
            continue
        value = values[field.element_id]
        if (
            _lists_options(field)
            and (entered is None or field.element_id in entered)
            and _outside_options(field, value)
        ):
            findings.append(_option_finding(node_id, field, field.options))
        findings += _field_value_findings(node_id, field, value)
    return findings


def element_value_findings(
    schema: ProcessSchema, values: dict[str, object]
) -> list[ValidationFinding]:
    """U4 for values set directly (``PUT …/data``): every mask of the element.

    Also asked for what a person enters in a step whose own mask has no field
    for the element (:func:`completion_value_findings`, ``by_person``).

    A direct data write belongs to no single step, so a value must satisfy the
    input checks of **every** mask field that enters its element, in any step
    of the schema. That holds for a bearer setting the data of its own step,
    for an integration and for a supervision correction alike: supervision
    overrides *who* may act, never what a value must look like.

    Parameters:
        schema: The schema the instance runs against.
        values: The values to be stored, keyed by element id.

    Returns:
        The U4 findings, in schema form order then field order, followed by
        the option findings (``U4.not-an-option``) in element order; empty
        when no mask constrains the given elements. Unknown elements and
        wrong types are not reported here (D3 runs first).

    Edge cases:
        **Options.** Several steps may enter the same element, each from its
        own list (a status every branch sets to its own outcome). No single
        list is "the" range of such an element, so a direct write must be an
        option of **at least one** dropdown that enters it; the finding names
        the first such field and lists the options of all of them. When some
        mask enters the element through a field that lists nothing (free
        text), the element is not bound to lists and any value passes here --
        the step that owns a dropdown still judges what is supplied during
        its own activation (:func:`completion_value_findings`).
    """

    findings: list[ValidationFinding] = []
    listing: dict[str, list[tuple[str, FormField]]] = {}
    free: set[str] = set()
    for node_id, form in schema.forms.items():
        for field in form.fields:
            if field.mode not in WRITE_MODES or field.element_id not in values:
                continue
            findings += _field_value_findings(node_id, field, values[field.element_id])
            if _lists_options(field):
                listing.setdefault(field.element_id, []).append((node_id, field))
            else:
                free.add(field.element_id)
    for element_id, fields in listing.items():
        if element_id in free:
            continue
        value = values[element_id]
        if all(_outside_options(field, value) for _, field in fields):
            node_id, first = fields[0]
            union = dict.fromkeys(option for _, field in fields for option in field.options)
            findings.append(_option_finding(node_id, first, union))
    return findings


def has_value(value: object) -> bool:
    """Whether a data value counts as *supplied* for a mandatory write.

    ``None`` and a string of nothing but whitespace are no value -- the web
    form treats an empty field the same way. ``False``, ``0`` and an empty
    record are values.
    """

    if value is None:
        return False
    return not (isinstance(value, str) and not value.strip())


def mandatory_write_findings(
    schema: ProcessSchema, node_id: str, values: dict[str, object]
) -> list[ValidationFinding]:
    """Runtime D1: a completed step must supply every mandatory write.

    D1 ("no read without a write") is proven at modelling time on the
    assumption that a mandatory write *does* write. Without this check a step
    could be completed without its value, and the next reader read nothing.

    Parameters:
        schema: The schema the instance runs against.
        node_id: The step being completed.
        values: The values that supply the step's writes: the submitted
            values (for an external task its resolved outputs) overlaid on
            the stored ones in the step's first activation, on those
            corrected during this activation from the step's second run on
            -- see :func:`completion_value_findings`.

    Returns:
        One ``D1.write-missing`` finding per mandatory ``WRITE``/``READ_WRITE``
        access whose element has no value (:func:`has_value`), in access order,
        with ``params`` ``element`` (name) and ``step`` (name).

    Edge cases:
        ``EXTERNAL`` elements are skipped: their value lives in the connected
        system, and D1 treats them by their substitute condition, not by an
        instance value. Optional writes never yield a finding.
    """

    findings: list[ValidationFinding] = []
    for access in schema.accesses_of(node_id):
        if access.mode not in WRITE_MODES or not access.mandatory:
            continue
        element = schema.data_elements.get(access.element_id)
        if element is None or element.source is DataSourceKind.EXTERNAL:
            continue
        if has_value(values.get(access.element_id)):
            continue
        findings.append(
            ValidationFinding(
                rule="D1",
                node_id=node_id,
                message=(
                    f"step '{node_id}' must write '{access.element_id}' "
                    "(mandatory), but no value is given or available for this activation"
                ),
                code="D1.write-missing",
                params={"element": element.name, "step": node_name(schema, node_id)},
            )
        )
    return findings


def is_repeated_activation(instance: ProcessInstance, node_id: str) -> bool:
    """Whether the current activation of ``node_id`` is a repetition of the step.

    Decided on the step itself, not on the loop around it: the activation is
    a repetition when **this step** has completed before -- in an earlier
    round of a loop (the only way a step runs twice). A step on an XOR branch
    that the first round did not take is in its *first* activation when a
    later round takes the branch, although the loop around it has repeated;
    deciding on the loop's repeat counter made such a step refuse values
    every first activation may use (start data, earlier corrections).

    Read from the case's own runtime record, in constant time:

    * ``instance.node_completions`` -- raised by every completion of the
      step (:func:`procworks.execution.complete_activity`, every path) and
      never lowered, also not by the loop-iteration reset;
    * ``instance.performed_by`` -- the performer of an earlier completion,
      kept across rounds as well. It covers cases stored before the
      completion counter existed: their steps completed by a person count as
      run before. A step such a case completed without a performer (an
      external task) counts as run before from its next completion on.

    Parameters:
        instance: The case before the completion.
        node_id: The step.

    Returns:
        ``True`` when the step completed before (its current activation is
        its second run or later); ``False`` in its first activation -- for a
        step outside any loop always, inside a loop also when earlier rounds
        took another branch.
    """

    return instance.node_completions.get(node_id, 0) >= 1 or node_id in instance.performed_by


def completion_value_findings(
    schema: ProcessSchema,
    node_id: str,
    instance: ProcessInstance,
    submitted: dict[str, object],
    *,
    by_person: bool = False,
) -> list[ValidationFinding]:
    """The value rules every completion path shares: D1 supply, then U4.

    The one call of the human completion (``/complete``, ``/v1``,
    supervision) and the external-task completion (pull and push), so no
    path can complete a step with a missing mandatory value or a value
    outside its mask.

    **What supplies a mandatory write** (D1) depends on whether the step
    ran before (:func:`is_repeated_activation`):

    * **first activation** of the step (no loop, the first round of a loop,
      or a later round that is the first to take the step's branch): every
      value the case has stored -- start data, values of earlier steps, a
      correction made before the step became ready -- plus what the
      completion brings;
    * **repeated activation** (the step's second run or later): only what
      the completion brings, or what a data correction set while *this* activation was open
      (``instance.data_corrected_in_activation``, recorded by
      :func:`procworks.execution.record_data_correction`). The value of an
      earlier round does not count: K6c lets every round decide on fresh
      data, and counting it let a loop whose completions send nothing repeat
      without end on last round's discriminator. The old values stay stored
      and readable.

    Parameters:
        schema: The schema the instance runs against.
        node_id: The step being completed.
        instance: The case before the completion.
        submitted: The values the completion brings (already checked for
            writability and type by the caller).
        by_person: Whether a personal login completes the step. A value a
            person enters for an element the step's own mask does not enter
            is judged by the masks that do (:func:`_unmasked_value_findings`),
            exactly like a direct data write. ``False`` for a machine
            identity: values of connected systems are bound by the step's
            own mask only.

    Returns:
        The ``D1.write-missing`` findings when a mandatory value is not
        supplied, otherwise the U4 findings of the step's mask over the values
        the step ends up with (stored overlaid with submitted -- a stored
        value outside the mask blocks the completion until corrected). A
        missing value is reported first and alone, because a blank value
        would otherwise also fail the pattern of its field.

    Edge cases:
        The options of a dropdown bind what *this activation* supplies: the
        submitted values and those a data correction set while the step was
        open (``U4.not-an-option``). A value the case merely carries -- from
        another step's list, or stored before the rule existed -- is not
        judged again (:func:`form_value_findings`, ``entered``).
    """

    stored = instance.data_values
    corrected = instance.data_corrected_in_activation.get(node_id, ())
    if is_repeated_activation(instance, node_id):
        supplied = {key: stored[key] for key in corrected if key in stored}
    else:
        supplied = dict(stored)
    missing = mandatory_write_findings(schema, node_id, {**supplied, **submitted})
    if missing:
        return missing
    findings = form_value_findings(
        schema, node_id, {**stored, **submitted}, entered={*corrected, *submitted}
    )
    if by_person:
        findings += _unmasked_value_findings(schema, node_id, stored, submitted)
    return findings


def _unmasked_value_findings(
    schema: ProcessSchema,
    node_id: str,
    stored: dict[str, object],
    submitted: dict[str, object],
) -> list[ValidationFinding]:
    """U4 for values a step writes without a field of its own for them.

    A step may write an element its mask does not enter (or have no mask at
    all). What a person enters there passes the same check as a direct data
    write (:func:`element_value_findings`): the modelled value range of an
    element holds for people whichever step they enter it in.

    Parameters:
        schema: The schema the instance runs against.
        node_id: The step being completed.
        stored: The values of the case before the completion.
        submitted: The values the completion brings.

    Returns:
        The findings of :func:`element_value_findings` for the values judged;
        empty when there are none.

    Edge cases:
        An element the step's own mask enters is left to that mask
        (:func:`form_value_findings`): a later step may deliberately allow
        more than an earlier one. A value equal to the stored one is carried,
        not entered -- the form shows it and sends it back -- so a value a
        connected system supplied never locks the step that passes it on.
    """

    form = schema.forms.get(node_id)
    own = {f.element_id for f in form.fields if f.mode in WRITE_MODES} if form else set()
    entered = {
        key: value
        for key, value in submitted.items()
        if key not in own and not (key in stored and stored[key] == value)
    }
    return element_value_findings(schema, entered)

def _check_k2_endpoints_and_degrees(schema: ProcessSchema) -> list[ValidationFinding]:
    """K2: exactly one START and one END, and every node has its kind's degrees.

    Parameters:
        schema: The schema to check.

    Returns:
        The endpoint-count findings (START before END), followed by one
        ``K2.degree`` finding per node whose in/out degree does not fit its
        node type, in node order.
    """

    findings = _check_k2_endpoint_counts(schema)
    control = [edge for edge in schema.edges if edge.type is EdgeType.CONTROL]
    indegree = Counter(edge.target for edge in control)
    outdegree = Counter(edge.source for edge in control)
    for node in schema.nodes.values():
        finding = _k2_degree_finding(node, indegree[node.id], outdegree[node.id])
        if finding is not None:
            findings.append(finding)
    return findings


def _check_k2_endpoint_counts(schema: ProcessSchema) -> list[ValidationFinding]:
    """K2: the schema has exactly one START and exactly one END node.

    Parameters:
        schema: The schema to check.

    Returns:
        ``K2.start-count`` and/or ``K2.end-count`` (in that order) when the
        respective count is not one; the actual count is in ``params``.
    """

    findings: list[ValidationFinding] = []
    starts = [n for n in schema.nodes.values() if n.type is NodeType.START]
    ends = [n for n in schema.nodes.values() if n.type is NodeType.END]
    if len(starts) != 1:
        findings.append(
            ValidationFinding(
                rule="K2",
                message=f"expected exactly one START, found {len(starts)}",
                code="K2.start-count",
                params={"count": str(len(starts))},
            )
        )
    if len(ends) != 1:
        findings.append(
            ValidationFinding(
                rule="K2",
                message=f"expected exactly one END, found {len(ends)}",
                code="K2.end-count",
                params={"count": str(len(ends))},
            )
        )
    return findings


def _k2_degree_finding(node: Node, ind: int, outd: int) -> ValidationFinding | None:
    """K2: the control-flow in/out degree of ``node`` fits its node type.

    Parameters:
        node: The node to check.
        ind: Number of CONTROL edges entering it (SYNC edges never count).
        outd: Number of CONTROL edges leaving it.

    Returns:
        A ``K2.degree`` finding (see :func:`_deg`) when the degrees violate
        the node type's requirement, otherwise ``None``.

    Edge cases:
        A node type without a degree requirement here yields ``None``.
    """

    if node.type is NodeType.START:
        if ind != 0 or outd != 1:
            return _deg(node.id, "START must have in=0, out=1", ind, outd)
    elif node.type is NodeType.END:
        if ind != 1 or outd != 0:
            return _deg(node.id, "END must have in=1, out=0", ind, outd)
    elif node.type is NodeType.ACTIVITY:
        if ind != 1 or outd != 1:
            return _deg(node.id, "ACTIVITY must have in=1, out=1", ind, outd)
    elif node.type is NodeType.SUBPROCESS:
        if ind != 1 or outd != 1:
            return _deg(node.id, "SUBPROCESS must have in=1, out=1", ind, outd)
    elif node.type in SPLIT_TYPES:
        if ind != 1 or outd < 2:
            msg = f"{node.type.value} must have in=1, out>=2"
            return _deg(node.id, msg, ind, outd)
    elif node.type in JOIN_TYPES:
        if ind < 2 or outd != 1:
            msg = f"{node.type.value} must have in>=2, out=1"
            return _deg(node.id, msg, ind, outd)
    elif node.type in LOOP_TYPES:
        # Loop delimiters are serial nodes on the stored (acyclic) graph;
        # the back edge is implicit in the K6 pairing, never a stored edge.
        if ind != 1 or outd != 1:
            msg = f"{node.type.value} must have in=1, out=1"
            return _deg(node.id, msg, ind, outd)
    return None


def _deg(node_id: str, msg: str, ind: int, outd: int) -> ValidationFinding:
    """K2 degree finding; ``msg`` reads ``"<KIND> must have <expected>"``.

    The params split it into the node kind and the expected degrees, so the
    client can word it ("ACTIVITY must have in=1, out=1" was shown raw).
    """

    kind, _, expected = msg.partition(" must have ")
    return ValidationFinding(
        rule="K2",
        node_id=node_id,
        message=f"{msg} (in={ind}, out={outd})",
        code="K2.degree",
        params={"node_type": kind, "expected": expected, "in": str(ind), "out": str(outd)},
    )


# --- K1: every edge connects two steps ------------------------------------


def dangling_edge_findings(schema: ProcessSchema) -> list[ValidationFinding]:
    """K1: every CONTROL edge starts and ends at a node of the model.

    The precondition of all other rules: a set of nodes and edges is a graph
    only when both ends of every edge exist. The rules that walk the graph
    (reachability, blocks, loops, must-analyses, critical path) rely on it
    and do not look it up again, so :func:`validate` asks here first and
    stops at a finding. Neither an operation nor the BPMN import produces
    such an edge; the finding describes a stored model that was damaged
    outside the application.

    SYNC edges are not covered: they are invisible to the control flow, an
    unknown end of one is reported by K4 (``K4.unknown-node``) next to the
    findings of all other rules.

    :param schema: the schema to check.
    :returns: one ``K1.dangling-edge`` per such edge, in the order of
        ``schema.edges``; empty for a model whose edges all connect two
        nodes. ``params`` name the edge (``from``, ``to``: step names, the id
        where there is no step) and what does not exist (``missing``: the
        unknown id, both separated by a comma when neither end exists).
        ``node_id`` is the end that exists, the source before the target,
        ``None`` when there is none.
    """

    findings: list[ValidationFinding] = []
    for edge in schema.edges:
        if edge.type is not EdgeType.CONTROL:
            continue
        ends = list(dict.fromkeys((edge.source, edge.target)))
        missing = [end for end in ends if end not in schema.nodes]
        if not missing:
            continue
        findings.append(
            ValidationFinding(
                rule="K1",
                node_id=next((end for end in ends if end in schema.nodes), None),
                message=(
                    f"edge '{edge.source}' -> '{edge.target}' refers to a node "
                    f"that does not exist ({', '.join(missing)})"
                ),
                code="K1.dangling-edge",
                params={
                    "from": node_name(schema, edge.source),
                    "to": node_name(schema, edge.target),
                    "missing": ", ".join(missing),
                },
            )
        )
    return findings


# --- K1: balanced, matching gateways -------------------------------------


def _check_k1_gateways(
    schema: ProcessSchema, structure: _Structure
) -> list[ValidationFinding]:
    """K1: gateways are balanced **and** form properly nested, same-type blocks.

    Two stages, because they fail differently:

    1. **Counting.** Per gateway kind the number of splits must equal the number
       of joins. Catches the coarse cases (a split with no join at all).
    2. **Pairing/nesting.** Every split must be closed by *one* join, reached at
       nesting depth 0 on **all** of its branches, of the matching type, and no
       join may close two splits. This is what makes the graph block-structured
       in the ADEPT sense -- counting alone does not: two crossed blocks
       (``s1 -> s2 -> ... -> j1 -> j2``) have perfectly balanced counts.

    Stage 2 is the guarantee the rest of the system *relies* on and therefore may
    not merely assume: the engine's join semantics (a join is skipped when an
    incoming branch was deselected) are sound only on properly nested blocks. A
    crossed block lets an XOR-deselected branch skip an AND join, which cascades
    ``SKIPPED`` to the END node -- the instance can then never complete and never
    appears in a worklist again (K5 "option to complete" and "proper completion"
    both lost). The same holds for the must-write analysis behind D1, which
    unions at an AND join and intersects elsewhere, and for the K4 branch
    relation. Stage 2 is why those assumptions hold.

    Stage 2 is skipped while stage 1 or the K2 degree rules already report
    findings -- on a graph whose degrees are broken the walk would only add
    noise on top of a diagnosis the user already has.

    What "closed by" means is defined by :func:`procworks.model.block_join`;
    :class:`~procworks.control_blocks.ControlBlocks` answers it for all splits
    at once. Rules ask for the result through ``structure`` rather than here,
    so it is determined once per validation.
    """

    findings: list[ValidationFinding] = []
    for split_type, join_type in SPLIT_JOIN_PAIR.items():
        n_splits = sum(1 for n in schema.nodes.values() if n.type is split_type)
        n_joins = sum(1 for n in schema.nodes.values() if n.type is join_type)
        if n_splits != n_joins:
            findings.append(
                ValidationFinding(
                    rule="K1",
                    message=(
                        f"unbalanced gateways: {n_splits} x {split_type.value} "
                        f"vs {n_joins} x {join_type.value}"
                    ),
                    code="K1.unbalanced",
                    params={
                        "splits": str(n_splits),
                        "joins": str(n_joins),
                        "kind": _NODE_TYPE_NAMES.get(split_type, split_type.value),
                    },
                )
            )
    if findings or structure.degree_findings:
        return findings

    claimed_by: dict[str, str] = {}
    for node in schema.nodes.values():
        if node.type not in SPLIT_TYPES:
            continue
        try:
            join_id = structure.blocks.closing_join(node.id)
        except ValueError as exc:
            findings.append(
                ValidationFinding(
                    rule="K1",
                    node_id=node.id,
                    message=str(exc),
                    code="K1.unpaired",
                    params={"step": node_name(schema, node.id)},
                )
            )
            continue
        expected = SPLIT_JOIN_PAIR[node.type]
        actual = schema.nodes[join_id].type
        if actual is not expected:
            findings.append(
                ValidationFinding(
                    rule="K1",
                    node_id=node.id,
                    message=(
                        f"{node.type.value} '{node.id}' is closed by "
                        f"{actual.value} '{join_id}', expected {expected.value}"
                    ),
                    code="K1.wrong-join",
                    params={
                        "split": node_name(schema, node.id),
                        "join": node_name(schema, join_id),
                    },
                )
            )
        if join_id in claimed_by:
            findings.append(
                ValidationFinding(
                    rule="K1",
                    node_id=join_id,
                    message=(
                        f"join '{join_id}' closes two splits "
                        f"('{claimed_by[join_id]}' and '{node.id}')"
                    ),
                    code="K1.shared-join",
                    params={"join": node_name(schema, join_id)},
                )
            )
            continue
        claimed_by[join_id] = node.id
    # No "join closes no split" check needed: the counts balance per kind and
    # every split claims a distinct join, so an unclaimed join is impossible
    # unless one of the findings above already fired.
    return findings


# --- K6: structured REPEAT-UNTIL loops ------------------------------------


def _check_k6_loops(
    schema: ProcessSchema, structure: _Structure
) -> Iterator[ValidationFinding]:
    """K6: loops are properly paired and decidable per iteration.

    Fully additive -- a schema without LOOP nodes produces no findings. The
    sub-rules:

    - K6a: LOOP_START/LOOP_END occur only as properly nested pairs.
    - K6b: every LOOP_END carries exactly one ``LoopDecision`` over an
      existing BOOLEAN INSTANCE element; no stale decisions elsewhere.
    - K6c: the discriminator is mandatorily written on **every** path through
      the loop body, so each iteration decides on fresh data (D1-analog,
      block-local must-write analysis).
    - K6d: the body is non-empty (an empty loop is meaningless).

    The former stage-S1 restriction K6e (no SUBPROCESS / automatic activity in
    the body) was lifted in stage S3: the loop reset clears the body's
    child-instance links so a repeated SUBPROCESS spawns a fresh child, and the
    external-task machinery is iteration-safe by construction (an *open* task
    keeps its step uncompleted, so no open task can ever cross a reset, while a
    COMPLETED one does not block re-materialisation).
    """

    claimed: dict[str, str] = {}
    clean = True
    for finding in _check_loops(schema, structure, claimed):
        clean = False
        yield finding
    # A crossing is only defined for loops that are sound themselves.
    if clean and not structure.gateway_findings:
        loops = [(start_id, end_id) for end_id, start_id in claimed.items()]
        yield from _check_loop_branch_nesting(schema, loops, structure)


def _check_loops(
    schema: ProcessSchema, structure: _Structure, claimed: dict[str, str]
) -> Iterator[ValidationFinding]:
    """K6a (pairing) to K6d: the loops, each on its own (see :func:`_check_k6_loops`).

    :param schema: the schema to check.
    :param structure: pairs the loops and knows what every round writes.
    :param claimed: empty; filled with LOOP_END -> LOOP_START for every pair
        found -- complete once the iterator is exhausted.
    :returns: decisions on other nodes, unequal numbers, then per LOOP_START
        its pairing and the findings of the loop, last every LOOP_END without
        a loop start.
    """

    fail = _finding_of("K6")

    starts = [n.id for n in schema.nodes.values() if n.type is NodeType.LOOP_START]
    ends = [n.id for n in schema.nodes.values() if n.type is NodeType.LOOP_END]
    if not starts and not ends and not schema.loop_decisions:
        return

    for node_id in schema.loop_decisions:
        node = schema.nodes.get(node_id)
        if node is None or node.type is not NodeType.LOOP_END:
            yield fail(
                "loop decision references a node that is not a LOOP_END",
                node_id,
                code="K6.decision-not-loop-end",
            )

    if len(starts) != len(ends):
        yield fail(
            f"unbalanced loops: {len(starts)} x LOOP_START vs {len(ends)} x LOOP_END",
            code="K6.unbalanced",
            params={"starts": str(len(starts)), "ends": str(len(ends))},
        )

    # LOOP_START -> its LOOP_END and the size of the body; None if unpaired.
    paired: dict[str, tuple[str, int] | None] = {}
    # What K6c asks of the loops: the discriminator, where there is one.
    asked: dict[str, str] = {}
    for start_id in starts:
        try:
            end_id, body_size = structure.blocks.loop(start_id)
        except ValueError:
            paired[start_id] = None
            continue
        paired[start_id] = (end_id, body_size)
        decision = schema.loop_decisions.get(end_id)
        if decision is not None and decision.discriminator in schema.data_elements:
            asked[start_id] = decision.discriminator
    written = structure.blocks.written_every_round(asked, _mandatory_writes(schema))

    for start_id, pair in paired.items():
        if pair is None:
            yield fail(
                "LOOP_START has no matching LOOP_END",
                start_id,
                code="K6.start-unpaired",
            )
            continue
        end_id, body_size = pair
        if end_id in claimed:
            yield fail(
                f"LOOP_END '{end_id}' is claimed by two loop starts "
                f"('{claimed[end_id]}' and '{start_id}')",
                end_id,
                code="K6.end-claimed-twice",
                params={
                    "node": str(end_id),
                    "other": str(claimed[end_id]),
                    "other_start": str(start_id),
                },
            )
            continue
        claimed[end_id] = start_id
        yield from _check_single_loop(
            schema, start_id, end_id, body_size, start_id in written
        )

    for end_id in ends:
        if end_id not in claimed:
            yield fail(
                "LOOP_END has no matching LOOP_START",
                end_id,
                code="K6.end-unpaired",
            )


def _check_loop_branch_nesting(
    schema: ProcessSchema, loops: list[tuple[str, str]], structure: _Structure
) -> Iterator[ValidationFinding]:
    """K6a (mutual nesting): loop blocks and split/join blocks never cross.

    K1 pairs splits with joins and K6a pairs LOOP_START with LOOP_END -- but
    each pairing only looks at its own node kinds, because for the other walk a
    node of the other kind is an ordinary serial node. So neither notices a
    loop that *straddles* a branch block: a LOOP_START inside one branch whose
    LOOP_END sits behind the join (or before the split, or the reverse). Both
    pairings succeed, yet the structure is not block-structured.

    Found on 2026-09-24 via ``POST /bpmn-import`` -- the operations never build
    this (``insert_loop`` wraps a serial position, a branch block is always
    inserted whole). The damage is the K1 kind again, only worse: when the
    instance takes the *other* branch, the loop start is skipped, the join
    still activates from the other branch, and the LOOP_END is reached with no
    iteration having run. Its decision then either fails on an unwritten
    discriminator (the instance can never complete) or says "repeat" on a stale
    value -- the reset re-skips the body, the join re-activates and the engine
    spins in ``_advance`` forever (a request that never returns).

    The check: for every paired loop and every paired split, the loop body must
    contain either both gateways of the block or neither, and every branch of
    the block must contain either both loop delimiters or neither. Runs only on
    a graph K1 and the rest of K6 already accept -- on a broken structure the
    pairings it relies on are not defined.

    Parameters:
        schema: The schema that owns the loops (names for the findings).
        loops: The paired loops as (LOOP_START, LOOP_END).
        structure: Determines the crossings (``ControlBlocks.crossings``).

    Returns:
        One ``K6.crosses-branch`` per loop and block that cross, by loop, then
        by split in the order of the nodes.
    """

    ends = dict(loops)
    return (
        ValidationFinding(
            rule="K6",
            node_id=start_id,
            message=(
                f"loop '{start_id}'..'{ends[start_id]}' crosses the block "
                f"'{split_id}'..'{join_id}' -- a loop must lie entirely "
                "inside one branch or enclose the whole block (K6a)"
            ),
            code="K6.crosses-branch",
            params={
                "loop": node_name(schema, start_id),
                "split": node_name(schema, split_id),
            },
        )
        for start_id, split_id, join_id in structure.blocks.crossings(loops)
    )


def _check_single_loop(
    schema: ProcessSchema, start_id: str, end_id: str, body_size: int, written: bool
) -> Iterator[ValidationFinding]:
    """K6b-K6d for one paired loop block (see :func:`_check_k6_loops`).

    Parameters:
        schema: The schema that owns the loop.
        start_id: The LOOP_START of the block.
        end_id: The paired LOOP_END; it carries the loop decision.
        body_size: Number of nodes strictly between the two delimiters.
        written: Whether every way through the body is sure to write the
            discriminator (K6c, ``ControlBlocks.written_every_round``).

    Returns:
        The K6 findings in check order: empty body (K6d), decision and
        discriminator (K6b; boolean shorthand or partition), iteration bound,
        then the per-iteration write of the discriminator (K6c).

    Edge cases:
        An empty body, a missing decision or a missing discriminator element
        ends the check with that single finding -- every later check depends
        on what is missing.
    """

    fail = _finding_of("K6")

    if body_size == 0:
        yield fail(
            "loop body is empty (K6d)",
            start_id,
            code="K6.empty-body",
        )
        return

    decision = schema.loop_decisions.get(end_id)
    if decision is None:
        yield fail(
            "LOOP_END has no loop decision (K6b)",
            end_id,
            code="K6.no-decision",
        )
        return
    element = schema.data_elements.get(decision.discriminator)
    if element is None:
        yield fail(
            f"loop discriminator '{decision.discriminator}' does not exist (K6b)",
            end_id,
            code="K6.discriminator-missing",
            params={"element": str(decision.discriminator)},
        )
        return
    if element.source is not DataSourceKind.INSTANCE:
        yield fail(
            f"loop discriminator '{element.name}' must be an INSTANCE element (K6b)",
            end_id,
            code="K6.discriminator-not-instance",
            params={"element": str(element.name)},
        )
    if not decision.cells:
        yield from _check_boolean_loop_decision(end_id, decision, element, fail)
    else:
        yield from _check_partitioned_loop_decision(end_id, decision, element, fail)

    if decision.max_iterations is not None and decision.max_iterations < 2:
        # A bound of 1 (or less) would forbid every repetition -- the loop
        # would be pure ballast, which K6 rejects like an empty body (K6d).
        yield fail(
            f"max_iterations must allow at least one repetition (>= 2), "
            f"got {_whole_number_text(decision.max_iterations)} (K6b)",
            end_id,
            code="K6.max-iterations",
            params={"value": _whole_number_text(decision.max_iterations)},
        )

    if not written:
        yield fail(
            f"loop discriminator '{element.name}' is not written on every path "
            f"through the loop body (K6c)",
            end_id,
            code="K6.discriminator-not-written",
            params={"element": str(element.name)},
        )


def _check_boolean_loop_decision(
    end_id: str, decision: LoopDecision, element: DataElement, fail: _Fail
) -> Iterator[ValidationFinding]:
    """K6b for a loop decision in boolean shorthand (no cells).

    Boolean shorthand (stage S1): repeat while value == repeat_value. That is
    only well-defined for a BOOLEAN discriminator and a BOOLEAN decision kind.

    Parameters:
        end_id: The LOOP_END carrying the decision (finding location).
        decision: The loop decision, known to have no cells.
        element: The existing discriminator element.
        fail: Makes the K6 findings (see :func:`_finding_of`).

    Edge cases:
        Element type and decision kind are checked independently, so both
        findings can occur together.
    """

    if element.data_type is not DataType.BOOLEAN:
        yield fail(
            f"loop discriminator '{element.name}' must be BOOLEAN "
            f"(is {element.data_type.value}; K6b)",
            end_id,
            code="K6.discriminator-not-boolean",
            params={"element": str(element.name), "type": str(element.data_type.value)},
        )
    if decision.kind is not XorDecisionKind.BOOLEAN:
        yield fail(
            "a loop decision without cells must be of kind BOOLEAN (K6b)",
            end_id,
            code="K6.cells-need-boolean",
        )


def _check_partitioned_loop_decision(
    end_id: str, decision: LoopDecision, element: DataElement, fail: _Fail
) -> Iterator[ValidationFinding]:
    """K6b for a loop decision given as a repeat/exit partition (with cells).

    Partitioned decision (stage S3): the cells must tile the domain like
    a K7 partition and classify it into at least one repeat and one exit
    cell -- otherwise the loop could never terminate (all repeat) or
    never repeat (all exit), both of which K6 rejects by construction.

    Parameters:
        end_id: The LOOP_END carrying the decision (finding location).
        decision: The loop decision, known to have at least one cell.
        element: The existing discriminator element.
        fail: Makes the K6 findings (see :func:`_finding_of`).

    Edge cases:
        The partition shape is checked through :func:`_check_partition`, so
        its findings carry K7 codes but the K6 rule of ``fail``. An unusable
        discriminator type suppresses only the kind comparison.
    """

    expected_kind = discriminator_kind(element.data_type)
    if expected_kind is None:
        yield fail(
            f"data type {element.data_type.value} cannot be used as a "
            "loop discriminator (K6b)",
            end_id,
            code="K6.discriminator-type",
            params={
                "type": str(element.data_type.value),
                "element": str(decision.discriminator),
            },
        )
    elif expected_kind is not decision.kind:
        yield fail(
            f"loop decision kind {decision.kind.value} does not match "
            f"discriminator type {element.data_type.value} (K6b)",
            end_id,
            code="K6.kind-mismatch",
            params={
                "kind": str(decision.kind.value),
                "type": str(element.data_type.value),
                "element": str(decision.discriminator),
            },
        )
    yield from _check_partition(end_id, decision.kind, decision.cells, fail, noun="loop")
    if all(cell.repeat for cell in decision.cells):
        yield fail(
            "a loop partition needs at least one exit cell (K6b)",
            end_id,
            code="K6.no-exit-cell",
        )
    if all(not cell.repeat for cell in decision.cells):
        yield fail(
            "a loop partition needs at least one repeat cell (K6b)",
            end_id,
            code="K6.no-repeat-cell",
        )


# --- K4: cross-branch synchronisation edges --------------------------------


def _check_k4_sync_edges(
    schema: ProcessSchema, structure: _Structure
) -> Iterator[ValidationFinding]:
    """K4: sync edges only between activities of different AND branches.

    Fully additive -- a schema without SYNC edges produces no findings. A
    SYNC edge is an *ordering-only* wait (its target additionally waits until
    the source is completed or deselected); it never routes tokens, so the
    structural rules ignore it entirely (``incoming``/``outgoing`` are
    control-only). Checked here:

    - endpoints exist and are interactive ACTIVITY nodes,
    - source and target lie in **different branches of the same AND block**
      (the ADEPT constraint MR5 -- synchronising within one branch is plain
      control flow, across XOR branches it could dead-wait on a deselected
      path; the AND restriction plus the engine's completed-or-skipped
      resolution make a deadlock impossible),
    - the combined CONTROL+SYNC graph stays acyclic (two opposing sync edges
      would otherwise wait on each other forever).
    """

    fail = _finding_of("K4")

    syncs = [e for e in schema.edges if e.type is EdgeType.SYNC]
    if not syncs:
        return

    for edge in syncs:
        source = schema.nodes.get(edge.source)
        target = schema.nodes.get(edge.target)
        if source is None or target is None:
            yield fail(
                "sync edge references an unknown node",
                edge.source,
                code="K4.unknown-node",
            )
            continue
        if source.type is not NodeType.ACTIVITY or target.type is not NodeType.ACTIVITY:
            yield fail(
                "a sync edge connects only ACTIVITY nodes (K4)",
                edge.source,
                code="K4.not-activity",
            )
            continue
        if not structure.blocks.in_parallel_branches(edge.source, edge.target):
            yield fail(
                "sync edge must connect activities of different branches of "
                "the same AND block (K4)",
                edge.source,
                code="K4.not-parallel",
            )

    if _cycle_with_sync(schema):
        yield fail(
            "sync edges must not create a cycle with the control flow (K4)",
            code="K4.cycle",
        )


def _cycle_with_sync(schema: ProcessSchema) -> bool:
    """True when CONTROL+SYNC together contain a cycle (Kahn over both)."""

    indegree = {nid: 0 for nid in schema.nodes}
    succ: dict[str, list[str]] = {nid: [] for nid in schema.nodes}
    for edge in schema.edges:
        if edge.source in indegree and edge.target in indegree:
            succ[edge.source].append(edge.target)
            indegree[edge.target] += 1
    queue: deque[str] = deque(nid for nid, deg in indegree.items() if deg == 0)
    visited = 0
    while queue:
        current = queue.popleft()
        visited += 1
        for nxt in succ[current]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    return visited != len(schema.nodes)


# --- K7: complete, overlap-free XOR branch partitions ---------------------


def _check_k7_xor_decisions(
    schema: ProcessSchema, structure: _Structure
) -> Iterator[ValidationFinding]:
    """Every XOR_SPLIT carries a total, disjoint, decidable branch partition.

    This is the constructive guarantee that an exclusive split can never
    deadlock (the partition is *total*: some branch always matches) nor activate
    several paths at once (it is *disjoint*: at most one branch matches). The
    partition is expressed over a typed discriminator element whose value is
    guaranteed to be set before the split is reached, so the property is decided
    at modelling time and preserved under every evolution step.
    """

    fail = _finding_of("K7")

    # A dict as an ordered set: findings follow the order of the nodes.
    splits = {n.id: None for n in schema.nodes.values() if n.type is NodeType.XOR_SPLIT}

    # Stale decisions for nodes that are not (or no longer) XOR splits.
    for node_id in schema.xor_decisions:
        if node_id not in splits:
            yield fail(
                "branch decision references a node that is not an XOR split",
                node_id,
                code="K7.decision-not-split",
            )

    # A branch predicate may only ever sit on an edge leaving an XOR split.
    for edge in schema.edges:
        if edge.condition is not None and edge.source not in splits:
            yield fail(
                "only edges leaving an XOR split may carry a branch condition",
                edge.source,
                code="K7.condition-not-on-split",
            )

    for split_id in splits:
        yield from _check_xor_split(schema, split_id, structure.written_before, fail)


def _check_xor_split(
    schema: ProcessSchema,
    split_id: str,
    written_before: _SureBefore,
    fail: _Fail,
) -> Iterator[ValidationFinding]:
    """K7 for one XOR split: decision present, branches, discriminator, partition.

    Parameters:
        schema: The schema that owns the split.
        split_id: The XOR_SPLIT node to check.
        written_before: Must-written analysis (:func:`_must_written_before`).
        fail: Makes the K7 findings (see :func:`_finding_of`).

    Edge cases:
        Without a decision only ``K7.no-decision`` is reported. With a missing
        discriminator element the branch-shape findings are still reported,
        but discriminator and partition checks are skipped -- their meaning
        depends on the element's type.
    """

    decision = schema.xor_decisions.get(split_id)
    if decision is None:
        yield fail(
            "XOR split has no branch decision",
            split_id,
            code="K7.no-decision",
        )
        return

    yield from _check_xor_branches(schema, split_id, decision, fail)

    element = schema.data_elements.get(decision.discriminator)
    if element is None:
        yield fail(
            "discriminator data element does not exist",
            split_id,
            code="K7.discriminator-missing",
            # The element id lets a client name what the split still
            # depends on -- after a rejected deletion it is still in the
            # unchanged model the user looks at.
            params={"element": str(decision.discriminator)},
        )
        return
    yield from _check_xor_discriminator(split_id, decision, element, written_before, fail)

    yield from _check_partition(split_id, decision.kind, decision.branches, fail)


def _check_xor_branches(
    schema: ProcessSchema, split_id: str, decision: XorDecision, fail: _Fail
) -> Iterator[ValidationFinding]:
    """K7: the decision's branches match the split's outgoing edges.

    Parameters:
        schema: The schema that owns the split.
        split_id: The XOR_SPLIT node (finding location).
        decision: Its branch decision.
        fail: Makes the K7 findings (see :func:`_finding_of`).

    Edge cases:
        Branch targets are compared as sorted multisets, so the order of the
        branches does not matter but a duplicated target does.
    """

    out_targets = sorted(e.target for e in schema.outgoing(split_id))
    branch_targets = sorted(b.target for b in decision.branches)
    if branch_targets != out_targets:
        yield fail(
            "branch targets do not match the split's outgoing edges",
            split_id,
            code="K7.targets-mismatch",
        )
    if len(decision.branches) < 2:
        yield fail(
            "an XOR split needs at least two branches",
            split_id,
            code="K7.too-few-branches",
        )

    # An *empty* branch is a direct split -> join edge (its body was deleted
    # but its partition cell is kept). At most one is allowed: the runtime
    # keys edges by source+target, so two empty branches would collide on the
    # same split -> join edge. This also guarantees at least one non-empty
    # branch survives (a split with >= 2 branches can be at most all-but-one
    # empty). Enforced here as the No-Bypass backstop for every path (edit,
    # BPMN import, ad-hoc, migration).
    empty_branches = [
        b
        for b in decision.branches
        if (target := schema.nodes.get(b.target)) is not None
        and target.type is NodeType.XOR_JOIN
    ]
    if len(empty_branches) > 1:
        yield fail(
            "an XOR split may carry at most one empty branch",
            split_id,
            code="K7.two-empty-branches",
        )


def _check_xor_discriminator(
    split_id: str,
    decision: XorDecision,
    element: DataElement,
    written_before: _SureBefore,
    fail: _Fail,
) -> Iterator[ValidationFinding]:
    """K7: the discriminator is a typed INSTANCE element, set before the split.

    Parameters:
        split_id: The XOR_SPLIT node (finding location).
        decision: Its branch decision.
        element: The existing discriminator element of ``decision``.
        written_before: Must-written analysis (:func:`_must_written_before`).
        fail: Makes the K7 findings (see :func:`_finding_of`).

    Edge cases:
        All three aspects (source, type/kind, prior write) are checked
        independently; an unusable data type suppresses only the kind
        comparison, which would be meaningless for it.
    """

    if element.source is not DataSourceKind.INSTANCE:
        yield fail(
            "discriminator must be an instance data element",
            split_id,
            code="K7.discriminator-not-instance",
            params={"element": str(decision.discriminator)},
        )
    expected_kind = discriminator_kind(element.data_type)
    if expected_kind is None:
        yield fail(
            f"data type {element.data_type.value} cannot be used as an XOR discriminator",
            split_id,
            code="K7.discriminator-type",
            params={
                "type": str(element.data_type.value),
                "element": str(decision.discriminator),
            },
        )
    elif expected_kind is not decision.kind:
        yield fail(
            f"decision kind {decision.kind.value} does not match "
            f"discriminator type {element.data_type.value}",
            split_id,
            code="K7.kind-mismatch",
            params={
                "kind": str(decision.kind.value),
                "type": str(element.data_type.value),
                "element": str(decision.discriminator),
            },
        )
    if not written_before.holds(split_id, decision.discriminator):
        yield fail(
            "discriminator may be unset when the split is reached "
            "(no guaranteed prior write)",
            split_id,
            code="K7.discriminator-unset",
        )


class _Fail(Protocol):
    """The ``fail`` helper of a rule check: every finding carries a ``code``.

    It only makes the finding; the check hands it on (``yield fail(...)``), so
    nothing is collected and stopping after enough findings ends the check.

    ``code`` is keyword-only and required, so mypy rejects a finding without
    one -- the client words every finding from its catalogue.
    """

    def __call__(
        self,
        message: str,
        node_id: str | None = None,
        *,
        code: str,
        params: dict[str, str] | None = None,
    ) -> ValidationFinding: ...


def _finding_of(rule: str) -> _Fail:
    """Baut den ``fail``-Helfer einer Regelprüfung: Er erzeugt ihre Befunde.

    K4, K6 (samt :func:`_check_single_loop`), K7 und T3 unterscheiden sich
    darin nur in ``rule``.

    Parameter:
        rule: Regelgruppe, die jeder erzeugte Befund trägt (``"K6"`` …).

    Rückgabe:
        Eine Funktion mit der Signatur von :class:`_Fail` -- ``code`` ist
        keyword-only und Pflicht, fehlende ``params`` werden zu ``{}``. Sie
        **sammelt nicht**: Wer sie ruft, reicht den Befund mit ``yield`` weiter.
    """

    def fail(
        message: str,
        node_id: str | None = None,
        *,
        code: str,
        params: dict[str, str] | None = None,
    ) -> ValidationFinding:
        return ValidationFinding(
            rule=rule, node_id=node_id, message=message, code=code, params=params or {}
        )

    return fail


def _check_partition(
    node_id: str,
    kind: XorDecisionKind,
    cells: Sequence[PartitionCell],
    fail: _Fail,
    *,
    noun: str = "split",
) -> Iterator[ValidationFinding]:
    """Check that ``cells`` tile the discriminator's domain (total + disjoint).

    Shared partition wellformedness for XOR branches (K7) and loop repeat/exit
    cells (K6b) -- both carry the same cell shape (:class:`PartitionCell`).
    ``noun`` only flavours the finding texts ("split" vs. "loop").
    """

    if kind is XorDecisionKind.THRESHOLD:
        yield from _check_threshold_cells(node_id, cells, fail)
    elif kind is XorDecisionKind.BOOLEAN:
        yield from _check_boolean_cells(node_id, cells, fail, noun=noun)
    else:  # ENUM
        yield from _check_enum_cells(node_id, cells, fail, noun=noun)


def _check_threshold_cells(
    node_id: str, cells: Sequence[PartitionCell], fail: _Fail
) -> Iterator[ValidationFinding]:
    """THRESHOLD partition: ascending upper bounds, only the last one unbounded.

    Cells are read as consecutive half-open ranges ``[previous upper, upper)``
    (``upper`` is exclusive, as in :func:`procworks.model.matching_partition_cell`).
    The first cell has no previous upper and starts at -inf; the last cell
    has ``upper is None`` and runs to +inf. The unbounded last cell makes the
    tiling total, strictly ascending bounds make it disjoint.

    Parameters:
        node_id: The split or LOOP_END carrying the decision (finding location).
        cells: The partition cells in their stored order.
        fail: Makes the findings (see :func:`_finding_of`).

    Edge cases:
        An unbounded cell before the last one is reported and does not take
        part in the ascending check; the comparison continues with the last
        *bounded* cell seen. An empty cell list produces no finding here.
        A bound must be a finite number: NaN compares false with everything
        (the cell would never match, the ascending check would never fire),
        and an infinite bound makes a cell empty or unreachable. Such a bound
        is reported once (``K7.threshold-not-finite``) and, like an unbounded
        cell, skipped by the ascending check; on the last cell the
        "must be unbounded" finding is reported as well.
    """

    last = len(cells) - 1
    prev: float | None = None
    for i, cell in enumerate(cells):
        if cell.upper is not None and not math.isfinite(cell.upper):
            yield fail(
                "threshold bounds must be finite numbers",
                node_id,
                code="K7.threshold-not-finite",
            )
            if i != last:
                continue
        if i == last:
            if cell.upper is not None:
                yield fail(
                    "the last threshold branch must be unbounded (+inf)",
                    node_id,
                    code="K7.threshold-last-unbounded",
                )
        elif cell.upper is None:
            yield fail(
                "only the last threshold branch may be unbounded",
                node_id,
                code="K7.threshold-only-last-unbounded",
            )
        else:
            if prev is not None and cell.upper <= prev:
                yield fail(
                    "threshold bounds must be strictly ascending",
                    node_id,
                    code="K7.threshold-ascending",
                )
            prev = cell.upper


def _check_boolean_cells(
    node_id: str, cells: Sequence[PartitionCell], fail: _Fail, *, noun: str
) -> Iterator[ValidationFinding]:
    """BOOLEAN partition: exactly two cells, covering ``True`` and ``False``.

    Parameters:
        node_id: The split or LOOP_END carrying the decision (finding location).
        cells: The partition cells.
        fail: Makes the findings (see :func:`_finding_of`).
        noun: ``"split"`` or ``"loop"``; only flavours the finding text.

    Edge cases:
        Both checks run independently: two cells with the same truth value
        pass the count but fail the coverage check.
    """

    if len(cells) != 2:
        yield fail(
            f"a boolean {noun} must have exactly two branches",
            node_id,
            code="K7.boolean-two-branches",
            params={"noun": str(noun)},
        )
    truths = {c.bool_value for c in cells}
    if truths != {True, False}:
        yield fail(
            "boolean branches must cover both true and false exactly once",
            node_id,
            code="K7.boolean-cover",
        )


def _check_enum_cells(
    node_id: str, cells: Sequence[PartitionCell], fail: _Fail, *, noun: str
) -> Iterator[ValidationFinding]:
    """ENUM partition: one catch-all cell, the others list disjoint values.

    The catch-all (otherwise) cell makes the partition total; values listed
    by at most one cell make it disjoint.

    Parameters:
        node_id: The split or LOOP_END carrying the decision (finding location).
        cells: The partition cells in their stored order.
        fail: Makes the findings (see :func:`_finding_of`).
        noun: ``"split"`` or ``"loop"``; only flavours the finding text.

    Edge cases:
        A value repeated within one cell is reported as a duplicate as well.
        A catch-all cell's values are reported but not entered into the
        duplicate check.
    """

    else_count = sum(1 for c in cells if c.is_else)
    if else_count != 1:
        yield fail(
            f"an enum {noun} must have exactly one catch-all (otherwise) branch",
            node_id,
            code="K7.enum-one-otherwise",
            params={"noun": str(noun)},
        )
    seen: set[str] = set()
    for cell in cells:
        if cell.is_else:
            if cell.values:
                yield fail(
                    "the catch-all branch must not list values",
                    node_id,
                    code="K7.otherwise-values",
                )
            continue
        if not cell.values:
            yield fail(
                "each enum branch must list at least one value",
                node_id,
                code="K7.enum-empty-branch",
            )
        for value in cell.values:
            if value in seen:
                yield fail(
                    f"enum value {value!r} is matched by more than one branch",
                    node_id,
                    code="K7.enum-duplicate",
                    params={"value": str(value)},
                )
            seen.add(value)


# --- K3: reachability (no isolated nodes, no dead ends) -------------------


def _check_k3_reachability(schema: ProcessSchema) -> list[ValidationFinding]:
    findings: list[ValidationFinding] = []
    if not schema.nodes:
        return findings

    starts = [n for n in schema.nodes.values() if n.type is NodeType.START]
    ends = [n for n in schema.nodes.values() if n.type is NodeType.END]
    if len(starts) != 1 or len(ends) != 1:
        # Endpoint cardinality already reported by K2; skip to avoid noise.
        return findings

    forward = _bfs({s.id for s in starts}, _succ_map(schema))
    backward = _bfs({e.id for e in ends}, _pred_map(schema))

    for node in schema.nodes.values():
        if node.id not in forward:
            findings.append(
                ValidationFinding(
                    rule="K3",
                    node_id=node.id,
                    message="node not reachable from START",
                    code="K3.unreachable",
                    params={"step": node_name(schema, node.id)},
                )
            )
        if node.id not in backward:
            findings.append(
                ValidationFinding(
                    rule="K3",
                    node_id=node.id,
                    message="node cannot reach END (dead end)",
                    code="K3.dead-end",
                    params={"step": node_name(schema, node.id)},
                )
            )
    return findings


def _succ_map(schema: ProcessSchema) -> dict[str, list[str]]:
    # Control flow only: SYNC edges (K4) are ordering-only and must never
    # influence reachability, blocks or the must-analyses (conservative).
    return control_successors(schema)


def _pred_map(schema: ProcessSchema) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {nid: [] for nid in schema.nodes}
    for e in schema.edges:
        if e.type is EdgeType.CONTROL:
            out.setdefault(e.target, []).append(e.source)
    return out


def _bfs(starts: set[str], adjacency: dict[str, list[str]]) -> set[str]:
    seen: set[str] = set(starts)
    queue: deque[str] = deque(starts)
    while queue:
        current = queue.popleft()
        for nxt in adjacency.get(current, []):
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return seen


# --- D1-D4: data-flow correctness ----------------------------------------


def _check_data_flow(
    schema: ProcessSchema, structure: _Structure
) -> Iterator[ValidationFinding]:
    """Run data-flow rules D4 (well-formedness), D3 (types), D2 and D1."""

    clean = True
    for finding in chain(_check_d4_wellformed(schema), _check_d3_types(schema)):
        clean = False
        yield finding
    # D1/D2 rely on a well-formed control graph; skip if the structure or the
    # data accesses are already broken to avoid noisy follow-up errors.
    if not clean or structure.broken:
        return
    yield from _check_d2_concurrent_writes(schema)
    yield from _check_d1_supply(schema, structure)


def _structure_broken(schema: ProcessSchema, structure: _Structure | None = None) -> bool:
    """True if structural rules already fail (then D1/D2 are not meaningful).

    :param schema: the schema to judge, also one with an edge into nowhere.
    :param structure: the findings of the running validation. A rule asks
        ``structure.broken``, which keeps the answer; without it the rules are
        evaluated here.
    """

    structure = structure or _Structure(schema)
    return bool(
        dangling_edge_findings(schema)
        or structure.degree_findings
        or structure.gateway_findings
        or _check_k3_reachability(schema)
    )


def _check_d4_wellformed(schema: ProcessSchema) -> Iterator[ValidationFinding]:
    """D4: data accesses only on ACTIVITY nodes and to existing elements."""

    for access in schema.data_accesses:
        node = schema.nodes.get(access.node_id)
        if node is None:
            yield ValidationFinding(
                rule="D4",
                node_id=access.node_id,
                message=f"data access references unknown node '{access.node_id}'",
                code="D4.unknown-node",
                params={"node": str(access.node_id)},
            )
        elif node.type is not NodeType.ACTIVITY:
            yield ValidationFinding(
                rule="D4",
                node_id=access.node_id,
                message=f"only ACTIVITY nodes may access data, not {node.type.value}",
                code="D4.not-activity",
                params={"node_type": str(node.type.value)},
            )
        if access.element_id not in schema.data_elements:
            yield ValidationFinding(
                rule="D4",
                node_id=access.node_id,
                message=f"data access references unknown element '{access.element_id}'",
                code="D4.unknown-element",
                params={"element": str(access.element_id)},
            )


def _check_d3_types(schema: ProcessSchema) -> Iterator[ValidationFinding]:
    """D3: declared parameter type must match the data element type."""

    for access in schema.data_accesses:
        element = schema.data_elements.get(access.element_id)
        if element is None or access.param_type is None:
            continue
        if access.param_type != element.data_type:
            yield ValidationFinding(
                rule="D3",
                node_id=access.node_id,
                message=f"parameter type {access.param_type.value} does not match "
                    f"element '{element.name}' type {element.data_type.value}",
                code="D3.param-type",
                params={
                    "param_type": str(access.param_type.value),
                    "element": str(element.name),
                    "type": str(element.data_type.value),
                },
            )


def _connector_supplied(element: DataElement) -> bool:
    """Is this element's value produced by a connector rather than by the process?

    An EXTERNAL element bound for **reading** -- record-bound (``external``,
    C1-C3) or scalar-select-bound (``select``, C4-C6) -- is resolved by the DAL
    when the reading node runs (:meth:`procworks.dal.DataAccessLayer.read`).
    There is no process step that writes it, so demanding a prior mandatory
    write (D1) would make such an element **impossible** to read as a mandatory
    input. Its supply guarantee is carried instead by the connector rules: the
    lookup key / filter sources must be must-written before every reader
    (C2 and C5 -- "das Schlüssel-Datenelement muss vorher gesetzt
    sein").

    A ``write``-bound element (C7-C9) is the opposite case: the *process*
    produces the value and it is flushed outward, so a mandatory read of it does
    require a prior write and is deliberately **not** exempted here.
    """

    return element.source is DataSourceKind.EXTERNAL and (
        element.external is not None or element.select is not None
    )


def _check_d1_supply(
    schema: ProcessSchema, structure: _Structure
) -> Iterator[ValidationFinding]:
    """D1: every mandatory read is supplied by a mandatory write on all paths."""

    written_before = structure.written_before
    for access in schema.data_accesses:
        if access.mode not in READ_MODES or not access.mandatory:
            continue
        element = schema.data_elements.get(access.element_id)
        if element is None:
            continue
        if _connector_supplied(element):
            continue  # supplied by the connector; key coverage is C2/C5
        if not written_before.holds(access.node_id, access.element_id):
            yield ValidationFinding(
                rule="D1",
                node_id=access.node_id,
                message=(
                    f"mandatory input '{element.name}' may be read before it is "
                    f"written on some execution path"
                ),
                code="D1.read-before-write",
                params={
                    "step": node_name(schema, access.node_id),
                    "element": element.name,
                },
            )


def _subprocess_output_writes(schema: ProcessSchema) -> dict[str, set[str]]:
    """Parent elements each SUBPROCESS node writes back via its output mapping.

    At runtime :func:`execution._join_subprocess` copies the child's mapped
    outputs into these parent elements, so they behave like a mandatory write of
    the sub-process node in the parent's data-flow analysis. Only mappings whose
    parent element actually exists are counted (H2 reports unknown ones).
    """

    writes: dict[str, set[str]] = {}
    for node_id, binding in schema.sub_process_bindings.items():
        node = schema.nodes.get(node_id)
        if node is None or node.type is not NodeType.SUBPROCESS:
            continue
        for parent_eid in binding.output_mapping.values():
            if parent_eid in schema.data_elements:
                writes.setdefault(node_id, set()).add(parent_eid)
    return writes


def _must_written_before(schema: ProcessSchema) -> _SureBefore:
    """For each node, the elements guaranteed written on all paths before it.

    Forward must-analysis over the (acyclic) control graph: at an AND_JOIN all
    branches run, so contributions are unioned; at an XOR_JOIN only one branch
    runs, so contributions are intersected.
    """

    mandatory_writes = _mandatory_writes(schema)
    # A SUBPROCESS writes its mapped outputs back into the parent when it joins
    # (Datenübergabe), so those parent elements are guaranteed available once the
    # sub-process node completes -- exactly like a mandatory write.
    for node_id, produced in _subprocess_output_writes(schema).items():
        mandatory_writes.setdefault(node_id, set()).update(produced)
    return _must_hold_before(schema, mandatory_writes)


def _mandatory_writes(schema: ProcessSchema) -> dict[str, set[str]]:
    """Die Datenelemente, die jeder Knoten per Pflicht-Schreibzugriff setzt.

    Gemeinsame Grundlage der Must-Analysen D1 (:func:`_must_written_before`)
    und K6c (``ControlBlocks.written_every_round``). Gezählt wird nur ein Zugriff mit
    Schreibmodus (``WRITE_MODES``) **und** ``mandatory`` -- ein optionaler
    Schreibzugriff garantiert keinen Wert.

    Parameter:
        schema: Das zu prüfende Schema.

    Rückgabe:
        Knoten-ID -> Menge der Element-IDs. Knoten ohne Pflicht-Schreibzugriff
        fehlen (Aufrufer lesen per ``.get(node_id, set())``). Jeder Aufruf
        liefert ein frisches Dict, der Aufrufer darf es erweitern.
    """

    writes: dict[str, set[str]] = {}
    for access in schema.data_accesses:
        if access.mode in WRITE_MODES and access.mandatory:
            writes.setdefault(access.node_id, set()).add(access.element_id)
    return writes


class _SureBefore:
    """What is sure before each node of a schema, as one number per node.

    The result of a must-analysis (:func:`_must_hold_before`). Asked is only
    whether one thing -- an element written, a step executed -- is sure before
    one node (:meth:`holds`). In a long process nearly everything is sure
    before nearly every node, so the sets are kept as whole numbers: bit *i*
    stands for the *i*-th thing any node produces, and nodes between which
    nothing is added share one number. A set of ids per node takes several
    hundred times the memory.
    """

    __slots__ = ("_before", "_bits")

    def __init__(self, bits: dict[str, int], before: dict[str, int]) -> None:
        """Take over the finished analysis; both dicts are kept, not copied.

        :param bits: thing -> the number of its bit; what no node produces is
            missing.
        :param before: node id -> the things sure before it, as bits.
        """

        self._bits = bits
        self._before = before

    def holds(self, node_id: str, thing: str) -> bool:
        """Whether ``thing`` is sure before ``node_id`` runs, on every path.

        :param node_id: any id; before one that is no node nothing is sure.
        :param thing: the id asked about; one that no node produces is
            never sure.
        """

        bit = self._bits.get(thing)
        return bit is not None and bool(self._before.get(node_id, 0) >> bit & 1)


def _meet_at(schema: ProcessSchema, node_id: str, contributions: list[int]) -> int:
    """Verknüpft die Beiträge der Vorgänger eines Knotens (Must-Analyse).

    Die eine Join-Semantik aller Vorwärts-Must-Analysen (D1, K6c, Z3): An einem
    AND_JOIN laufen alle Zweige, die Beiträge werden **vereinigt**; an jedem
    anderen Knoten (XOR_JOIN oder seriell mit genau einem Vorgänger) wird
    **geschnitten**, weil nur garantiert ist, was auf jedem Weg gilt.

    Parameter:
        schema: Das Schema, dem ``node_id`` angehört.
        node_id: Der Knoten, an dem die Beiträge zusammenlaufen.
        contributions: Je Vorgänger die Menge, die nach ihm garantiert gilt,
            als Bitmenge (:class:`_SureBefore`).

    Rückgabe:
        Die Bitmenge; ohne Beiträge (Startknoten bzw. Blockanfang) leer.
        Der Knotentyp wird nur bei vorhandenen Beiträgen nachgeschlagen.
    """

    if not contributions:
        return 0
    united = schema.nodes[node_id].type is NodeType.AND_JOIN
    return reduce(or_ if united else and_, contributions)


def _must_hold_before(
    schema: ProcessSchema, produced: dict[str, set[str]]
) -> _SureBefore:
    """Globale Vorwärts-Must-Analyse über den (azyklischen) Kontrollfluss.

    Gemeinsamer Kern von :func:`_must_written_before` (erzeugt werden
    geschriebene Elemente) und :func:`_must_executed_before` (erzeugt wird der
    Knoten selbst). Läuft in topologischer Reihenfolge, verknüpft an jedem
    Knoten die Beiträge seiner CONTROL-Vorgänger über :func:`_meet_at` und
    ergänzt danach, was der Knoten selbst erzeugt.

    Parameter:
        schema: Das zu analysierende Schema.
        produced: Knoten-ID -> was der Knoten erzeugt; fehlende Knoten
            erzeugen nichts.

    Rückgabe:
        Für jeden Knoten des Schemas, was auf **allen** Wegen vor ihm
        garantiert gilt, als Bitmenge (:class:`_SureBefore`): In einem langen
        Prozess gilt vor fast jedem Knoten fast alles, eine Menge von
        Kennungen je Knoten bräuchte ein Vielfaches des Modells an Speicher.
        Knoten, die die topologische Sortierung nicht erreicht (Zyklus auf
        kaputtem Graphen), behalten die leere Menge.
        Hat eine Kante kein Ende im Modell (:func:`dangling_edge_findings`),
        gilt überall die leere Menge: Hinter einer solchen Kante läuft kein
        Vorgang weiter, also ist dort nichts zugesichert. ``validate`` endet
        für das eigene Modell vorher; die Zusage gilt für Aufrufer ohne diese
        Prüfung (Zielmodell eines Teilprozesses,
        :func:`performer_reference_candidates`).
    """

    if dangling_edge_findings(schema):
        return _SureBefore({}, {})
    pred = _pred_map(schema)
    bits: dict[str, int] = {}
    before: dict[str, int] = {}
    holds_after: dict[str, int] = {}
    for node_id in _topological_order(schema):
        contributions = [holds_after.get(p, 0) for p in pred.get(node_id, [])]
        guaranteed = (
            contributions[0]
            if len(contributions) == 1
            else _meet_at(schema, node_id, contributions)
        )
        before[node_id] = guaranteed
        added = 0
        for thing in produced.get(node_id, ()):
            added |= 1 << bits.setdefault(thing, len(bits))
        # Nothing new: the same number goes on, not an equal copy of it.
        holds_after[node_id] = guaranteed | added if added & ~guaranteed else guaranteed
    return _SureBefore(bits, before)


def _check_d2_concurrent_writes(schema: ProcessSchema) -> Iterator[ValidationFinding]:
    """D2: no two mandatory writes to the same element on parallel AND branches.

    Two writers are concurrent when neither can run before the other and the
    innermost split both descend from is an AND split -- below an XOR split
    only one of them ever runs.

    :returns: one ``D2.parallel-writes`` per element and pair of writers, by
        element (order of its first writer), then by the writers' ids. The
        list ends after :data:`MAX_PARALLEL_WRITE_FINDINGS`: every further
        pair repeats the same statement, and the verdict -- findings or none
        -- is the same.
    """

    writers: dict[str, list[str]] = {}
    for access in schema.data_accesses:
        if access.mode in WRITE_MODES and access.mandatory:
            writers.setdefault(access.element_id, []).append(access.node_id)
    # Sub-process output write-backs count as mandatory writes too (D2 must see
    # them so two parallel sub-processes cannot race on the same parent element).
    for node_id, produced in _subprocess_output_writes(schema).items():
        for element_id in sorted(produced):
            writers.setdefault(element_id, []).append(node_id)

    if all(len(set(nodes)) < 2 for nodes in writers.values()):
        return  # no element with two writers: nothing to compare
    order = _ControlOrder(schema)
    pairs = 0
    for element_id, nodes in writers.items():
        unique = sorted(set(nodes))
        element = schema.data_elements.get(element_id)
        name = element.name if element else element_id
        later = order.mask(unique)
        for a in unique:
            later &= ~order.mask([a])  # each pair once, a before b by id
            if not later:
                break
            for b in sorted(order.concurrent_with(a, later)):
                yield ValidationFinding(
                    rule="D2",
                    node_id=a,
                    message=(
                        f"concurrent writes to data element '{name}' on "
                        f"parallel AND branches ({a}, {b})"
                    ),
                    code="D2.parallel-writes",
                    params={
                        "element": name,
                        "a": node_name(schema, a),
                        "b": node_name(schema, b),
                    },
                )
                pairs += 1
                if pairs >= MAX_PARALLEL_WRITE_FINDINGS:
                    return


#: Most D2 findings one validation reports (:func:`_check_d2_concurrent_writes`).
#: Far more than anyone reads: twenty steps writing one element side by side
#: are 190 pairs already.
MAX_PARALLEL_WRITE_FINDINGS = 1_000


class _ControlOrder:
    """Which nodes run before which, over a structurally sound control graph.

    Holds the transitive order of the graph as one whole number per node, used
    as a set: bit *i* stands for the node at position *i* of the topological
    order. That keeps "which of these many nodes ..." a single operation and
    the whole relation small, where one set of ids per node grows with the
    square of the model.

    Only meaningful where K1-K3 hold (``_Structure.broken`` is ``False``):
    the graph is then acyclic and its blocks are properly nested.
    """

    def __init__(self, schema: ProcessSchema) -> None:
        """Compute the relation in one pass forwards and one backwards."""

        self._nodes = _topological_order(schema)
        self._position = {nid: i for i, nid in enumerate(self._nodes)}
        self._ancestors = self._closure(self._nodes, _pred_map(schema))
        self._descendants = self._closure(
            list(reversed(self._nodes)), control_successors(schema)
        )
        types = [schema.nodes[nid].type for nid in self._nodes]
        self._splits = sum(1 << i for i, t in enumerate(types) if t in SPLIT_TYPES)
        self._and_splits = sum(
            1 << i for i, t in enumerate(types) if t is NodeType.AND_SPLIT
        )

    def _closure(self, order: list[str], direct: dict[str, list[str]]) -> dict[str, int]:
        """Everything a node reaches over ``direct``, as a mask per node.

        :param order: the nodes such that every neighbour in ``direct``
            precedes the node.
        """

        reached: dict[str, int] = {}
        for node_id in order:
            mask = 0
            for neighbour in direct.get(node_id, []):
                mask |= reached.get(neighbour, 0) | (1 << self._position[neighbour])
            reached[node_id] = mask
        return reached

    def mask(self, node_ids: Iterable[str]) -> int:
        """The set of ``node_ids`` as a mask; ids that are no node are left out."""

        mask = 0
        for node_id in node_ids:
            position = self._position.get(node_id)
            if position is not None:
                mask |= 1 << position
        return mask

    def concurrent_with(self, node_id: str, candidates: int) -> list[str]:
        """The candidates that can run at the same time as ``node_id``.

        A candidate that is ordered before or after ``node_id`` is none. For
        the others the innermost split decides that both descend from: of all
        splits before ``node_id``, the last one (in topological order) that
        also reaches the candidate. Walking these splits from the last to the
        first settles all candidates below one split at once.

        :param node_id: a node of the graph.
        :param candidates: mask of the nodes to compare with.
        :returns: the ids of those whose innermost common split is an AND
            split; empty when ``node_id`` is no node of the graph.
        """

        if node_id not in self._position:
            return []
        before = self._ancestors[node_id]
        open_ = candidates & ~before & ~self._descendants[node_id]
        splits = before & self._splits
        concurrent = 0
        while open_ and splits:
            position = splits.bit_length() - 1
            splits ^= 1 << position
            shared = open_ & self._descendants[self._nodes[position]]
            if shared and self._and_splits >> position & 1:
                concurrent |= shared
            open_ &= ~shared
        found: list[str] = []
        while concurrent:
            position = concurrent.bit_length() - 1
            concurrent ^= 1 << position
            found.append(self._nodes[position])
        return found


def _topological_order(schema: ProcessSchema) -> list[str]:
    succ = _succ_map(schema)
    indegree = {nid: 0 for nid in schema.nodes}
    for edge in schema.edges:
        if edge.type is not EdgeType.CONTROL:
            continue  # SYNC is ordering-only (K4), not part of the structure
        indegree[edge.target] = indegree.get(edge.target, 0) + 1
    queue: deque[str] = deque(nid for nid, deg in indegree.items() if deg == 0)
    order: list[str] = []
    while queue:
        node_id = queue.popleft()
        order.append(node_id)
        for nxt in succ.get(node_id, []):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    return order


def performer_reference_candidates(schema: ProcessSchema, node_id: str) -> list[str]:
    """ACTIVITY nodes a staff rule on ``node_id`` may reference.

    Exactly the nodes Z3 accepts: guaranteed to have run on every path before
    ``node_id`` (:func:`_must_executed_before`). The web dialog offered every
    step, including those of another XOR branch, and only the click brought
    the Z3 rejection. Read-only; Z3 stays the rule that decides.
    """

    before = _must_executed_before(schema)
    return sorted(
        nid
        for nid, node in schema.nodes.items()
        if node.type is NodeType.ACTIVITY and before.holds(node_id, nid)
    )


def _must_executed_before(schema: ProcessSchema) -> _SureBefore:
    """For each node, the nodes guaranteed to have executed on all prior paths.

    Same must-analysis as the data flow (AND_JOIN unions branches, XOR_JOIN
    intersects them), but tracking node execution instead of data writes. Used
    by Z3 to validate NodePerformingAgent back-references.
    """

    return _must_hold_before(schema, {nid: {nid} for nid in schema.nodes})


# --- U1-U3: input-mask (form designer) well-formedness -------------------


#: Longest name/label any input may set. Long enough for every real
#: caption, short enough to keep dialogs, lanes and worklists readable.
MAX_LABEL_LENGTH = 200


def clean_label(value: str, *, what: str) -> str:
    """Trim a name/label and reject an empty or overlong one.

    Empty labels, labels of only blanks and 5000-character labels are refused.
    Every operation that sets a name calls this, so
    the rule holds for web, API and scripts alike; ``what`` names the kind of
    object for the client's wording (``OP_KIND_NAMES``). The *length* bound is
    additionally part of ``validate()`` (U6), so the BPMN import honours it
    too; emptiness is not -- foreign BPMN and stored models may carry unnamed
    steps, and every later operation on them would fail.
    """

    text = value.strip()
    if not text:
        raise CorrectnessError(
            [
                ValidationFinding(
                    rule="OP",
                    message=f"{what} needs a non-empty name",
                    code="OP.label-empty",
                    params={"kind": what},
                )
            ]
        )
    if len(text) > MAX_LABEL_LENGTH:
        raise CorrectnessError(
            [
                ValidationFinding(
                    rule="OP",
                    message=f"{what} name is longer than {MAX_LABEL_LENGTH} characters",
                    code="OP.label-too-long",
                    params={"kind": what, "max": str(MAX_LABEL_LENGTH)},
                )
            ]
        )
    return text


def chosen_id(given: str | None, *, what: str, fresh: Callable[[], str]) -> str:
    """The id of a new object: the one the caller chose, or a fresh one.

    Every operation that creates an object under an id the caller may choose
    calls this, so the profile of :func:`procworks.ids.id_problem` holds for
    API, web and scripts alike. Only the id of the *new* object is judged:
    objects already in the model keep theirs.

    :param given: the chosen id; ``None`` or empty means "none chosen".
    :param what: the kind of object, for the client's wording
        (``OP_KIND_NAMES``).
    :param fresh: allocates an id when none was chosen (:mod:`procworks.ids`).
    :returns: the id to use.
    :raises CorrectnessError: ``OP.bad-id`` (``params``: ``kind``, ``id`` --
        shortened --, ``problem`` as ``id_problem`` names it, ``max``).
    """

    if not given:
        return fresh()
    problem = id_problem(given)
    if problem is None:
        return given
    raise _bad_id(
        given,
        what,
        problem,
        "letters, digits, '_', '-' and '.' are allowed, at most "
        f"{MAX_ID_LENGTH} characters",
    )


def check_parameter_names(names: Iterable[str]) -> None:
    """Refuse a name no new service parameter can have.

    Asked by every operation that creates one: a parameter of a new service
    template, a key of a mapping without template. Stored parameters are not
    judged and stay usable.

    :param names: the names of the new parameters.
    :raises CorrectnessError: ``OP.bad-id`` with ``kind``
        ``template_parameter`` for the first one with a problem
        (:func:`procworks.ids.parameter_name_problem`).
    """

    for name in names:
        problem = parameter_name_problem(name)
        if problem is not None:
            raise _bad_id(
                name, "template_parameter", problem, f"at most {MAX_ID_LENGTH} characters"
            )


def _bad_id(given: str, what: str, problem: str, allowed: str) -> CorrectnessError:
    """The refusal ``OP.bad-id`` of an id or parameter name chosen by the caller.

    :param given: the refused value; the refusal shows a shortened form.
    :param what: the kind of object (``OP_KIND_NAMES`` in the client).
    :param problem: ``empty``, ``length``, ``reserved`` or ``characters``.
    :param allowed: what the technical message names as allowed.
    """

    return CorrectnessError(
        [
            ValidationFinding(
                rule="OP",
                message=(
                    f"{what} id {shown_id(given)!r} is not usable ({problem}): {allowed}"
                ),
                code="OP.bad-id",
                params={
                    "kind": what,
                    "id": shown_id(given),
                    "problem": problem,
                    "max": str(MAX_ID_LENGTH),
                },
            )
        ]
    )


def _check_label_lengths(schema: ProcessSchema) -> Iterator[ValidationFinding]:
    """U6: no node label or data element name exceeds ``MAX_LABEL_LENGTH``.

    Part of ``validate()`` so that also the BPMN import -- which builds nodes
    without the operations -- cannot store a 5000-character caption.
    """

    for node in schema.nodes.values():
        if node.label and len(node.label) > MAX_LABEL_LENGTH:
            yield ValidationFinding(
                rule="U6",
                node_id=node.id,
                message=f"label of '{node.id}' is longer than {MAX_LABEL_LENGTH}",
                code="U6.label-too-long",
                params={"max": str(MAX_LABEL_LENGTH)},
            )
    for element in schema.data_elements.values():
        if len(element.name) > MAX_LABEL_LENGTH:
            yield ValidationFinding(
                rule="U6",
                message=f"name of data element '{element.id}' is too long",
                code="U6.label-too-long",
                params={"max": str(MAX_LABEL_LENGTH)},
            )


#: How many data elements may name an instance -- more no longer fits
#: a worklist row.
MAX_DISPLAY_FIELDS = 2


def _check_display_fields(schema: ProcessSchema) -> Iterator[ValidationFinding]:
    """U5: the elements that name an instance exist and are INSTANCE data.

    Presentation only: the check keeps the list meaningful, no rule
    depends on the values. EXTERNAL elements are excluded because their value
    is fetched per step and is not part of the instance data a worklist shows.
    """

    if len(schema.display_fields) > MAX_DISPLAY_FIELDS:
        yield ValidationFinding(
            rule="U5",
            message=f"at most {MAX_DISPLAY_FIELDS} display fields are allowed",
            code="U5.too-many",
            params={"max": str(MAX_DISPLAY_FIELDS)},
        )
    for element_id in schema.display_fields:
        element = schema.data_elements.get(element_id)
        if element is None:
            yield ValidationFinding(
                rule="U5",
                message=f"display field '{element_id}' is no data element",
                code="U5.unknown-element",
                params={"element": element_id},
            )
        elif element.source is not DataSourceKind.INSTANCE:
            yield ValidationFinding(
                rule="U5",
                message=f"display field '{element_id}' must be an INSTANCE element",
                code="U5.not-instance",
                params={"element": element.name},
            )


def _check_forms(schema: ProcessSchema) -> Iterator[ValidationFinding]:
    """Input-mask rules U1-U3 (additive; silent for models without masks).

    A form is a presentation layer over ``data_accesses``: every field mirrors a
    read/write link. These rules keep mask and data flow consistent so that the
    Correct-by-Construction guarantee -- in particular D1 (no read without a
    write on every path) -- also holds for masks. U-rules never fire unless a
    schema carries at least one mask.
    """

    if not schema.forms:
        return

    for node_id, form in schema.forms.items():
        yield from _check_form(schema, node_id, form)


def _check_form(schema: ProcessSchema, node_id: str, form: Form) -> Iterator[ValidationFinding]:
    """U1-U3 for the input mask of one node.

    Parameters:
        schema: The schema that owns the mask.
        node_id: The node the mask is attached to (finding location).
        form: The input mask.

    Returns:
        The carrier-node findings (U1) first, then per field -- in field
        order -- its uniqueness/label findings (U2) followed by the findings
        of :func:`_check_form_field_binding`.

    Edge cases:
        A mask on an unknown node yields only ``U1.unknown-node``: without the
        node there are no data accesses the fields could be matched against.
        A mask on a non-ACTIVITY node is reported but its fields are still
        checked, so all problems surface at once.
    """

    node = schema.nodes.get(node_id)
    if node is None:
        yield ValidationFinding(
            rule="U1",
            node_id=node_id,
            message=f"input mask references unknown node '{node_id}'",
            code="U1.unknown-node",
            params={"node": str(node_id)},
        )
        return
    if node.type is not NodeType.ACTIVITY:
        yield ValidationFinding(
            rule="U1",
            node_id=node_id,
            message="input masks are only allowed on ACTIVITY nodes",
            code="U1.not-activity",
        )

    accesses = schema.accesses_of(node_id)
    seen_field_ids: set[str] = set()
    seen_elements: set[str] = set()
    for field in form.fields:
        if field.id in seen_field_ids:
            yield ValidationFinding(
                rule="U2",
                node_id=node_id,
                message=f"duplicate field id '{field.id}' in input mask",
                code="U2.duplicate-field",
                params={"field": str(field.id)},
            )
        seen_field_ids.add(field.id)
        if field.element_id in seen_elements:
            yield ValidationFinding(
                rule="U2",
                node_id=node_id,
                message=f"element '{field.element_id}' is bound by more than one "
                    "field in the same mask",
                code="U2.element-twice",
                params={"element": str(field.element_id)},
            )
        seen_elements.add(field.element_id)
        if not field.label.strip():
            yield ValidationFinding(
                rule="U2",
                node_id=node_id,
                message=f"field '{field.id}' has an empty label",
                code="U2.empty-label",
                params={"field": str(field.id)},
            )

        yield from _check_form_field_binding(schema, node_id, field, accesses)


def _check_form_field_binding(
    schema: ProcessSchema, node_id: str, field: FormField, accesses: list[DataAccess]
) -> Iterator[ValidationFinding]:
    """U1-U3 for how one mask field binds its data element.

    Parameters:
        schema: The schema that owns the element.
        node_id: The node carrying the mask (finding location).
        field: The mask field to check.
        accesses: The data accesses of ``node_id`` (``schema.accesses_of``).

    Returns:
        In order: unknown element (U1), widget/type mismatch and option
        problems (U2), the field's input-check findings (U2, see
        :func:`_check_field_constraints`), then the access coupling (U3).

    Edge cases:
        An unknown element yields only ``U1.unknown-element``: widget, input
        checks and accesses all depend on the element's type and identity.
    """

    element = schema.data_elements.get(field.element_id)
    if element is None:
        yield ValidationFinding(
            rule="U1",
            node_id=node_id,
            message=f"field '{field.id}' references unknown data element "
                f"'{field.element_id}'",
            code="U1.unknown-element",
            params={"field": str(field.id), "element": str(field.element_id)},
        )
        return

    if not widget_matches_type(field.widget, element.data_type):
        yield ValidationFinding(
            rule="U2",
            node_id=node_id,
            message=f"widget '{field.widget}' cannot present element "
                f"'{field.element_id}' of type '{element.data_type}'",
            code="U2.widget-type",
            params={
                "widget": str(field.widget),
                "element": str(field.element_id),
                "type": str(element.data_type),
            },
        )

    yield from _check_form_field_options(node_id, field)

    # U2: input checks fit the field -- bounds on a number,
    # pattern/length on text, bounds in order, pattern compiles.
    yield from _check_field_constraints(node_id, field)

    yield from _check_form_field_access(node_id, field, accesses)


def _check_form_field_options(node_id: str, field: FormField) -> list[ValidationFinding]:
    """U2: only a dropdown carries options, and a dropdown carries usable ones.

    Parameters:
        node_id: The node carrying the mask (finding location).
        field: The mask field to check.

    Returns:
        At most one finding: a dropdown with fewer than two options or a
        blank option (``U2.dropdown-options``), a dropdown with duplicate
        options after trimming (``U2.duplicate-options``), or options on a
        non-dropdown widget (``U2.options-not-dropdown``).
    """

    if field.widget is WidgetKind.DROPDOWN:
        options = [o.strip() for o in field.options]
        if len(field.options) < 2 or any(not o for o in options):
            return [
                ValidationFinding(
                    rule="U2",
                    node_id=node_id,
                    message=f"dropdown field '{field.id}' needs at least two "
                        "non-empty options",
                    code="U2.dropdown-options",
                    params={"field": str(field.id)},
                )
            ]
        if len(set(options)) != len(options):
            return [
                ValidationFinding(
                    rule="U2",
                    node_id=node_id,
                    message=f"dropdown field '{field.id}' has duplicate options",
                    code="U2.duplicate-options",
                    params={"field": str(field.id)},
                )
            ]
        return []
    if field.options:
        return [
            ValidationFinding(
                rule="U2",
                node_id=node_id,
                message=f"field '{field.id}' carries options but its widget is "
                    f"not a dropdown",
                code="U2.options-not-dropdown",
                params={"field": str(field.id)},
            )
        ]
    return []


def _check_form_field_access(
    node_id: str, field: FormField, accesses: list[DataAccess]
) -> list[ValidationFinding]:
    """U3: the field must be backed by a matching data access of its node.

    This is the bridge that lets D1 govern "no read without a prior write":
    the mask itself never reads or writes, its node's data accesses do.

    Parameters:
        node_id: The node carrying the mask (finding location).
        field: The mask field to check.
        accesses: The data accesses of ``node_id``.

    Returns:
        ``U3.input-no-write`` when an input field lacks a write access, then
        ``U3.display-no-read`` when a display field lacks a read access. A
        field whose mode is both reading and writing can produce both.
    """

    findings: list[ValidationFinding] = []
    modes = {a.mode for a in accesses if a.element_id == field.element_id}
    if field.mode in WRITE_MODES and not any(m in WRITE_MODES for m in modes):
        findings.append(
            ValidationFinding(
                rule="U3",
                node_id=node_id,
                message=f"input field '{field.id}' has no write access for element "
                    f"'{field.element_id}'",
                code="U3.input-no-write",
                params={"field": str(field.id), "element": str(field.element_id)},
            )
        )
    if field.mode in READ_MODES and not any(m in READ_MODES for m in modes):
        findings.append(
            ValidationFinding(
                rule="U3",
                node_id=node_id,
                message=f"display field '{field.id}' has no read access for element "
                    f"'{field.element_id}'",
                code="U3.display-no-read",
                params={"field": str(field.id), "element": str(field.element_id)},
            )
        )
    return findings


# --- C1-C3: external data connectors -------------------------------------


def _check_connectors(
    schema: ProcessSchema, structure: _Structure
) -> Iterator[ValidationFinding]:
    """Connector rules C1-C3 for EXTERNAL data elements (Section 9).

    C1: an EXTERNAL element carries an ``external`` binding to a registered
        connector (and an INSTANCE element carries none).
    C2: the binding's key references an existing INSTANCE data element (the
        process supplies the lookup key; it is not itself external) and is not
        the element itself.
    C3: the bound entity name is non-empty.
    """

    for element in schema.data_elements.values():
        yield from _check_connector_element(schema, element, structure)


def _check_connector_element(
    schema: ProcessSchema, element: DataElement, structure: _Structure
) -> Iterator[ValidationFinding]:
    """C1-C3 for one data element: decide which binding rules apply, then check.

    Parameters:
        schema: The schema that owns ``element``.
        element: The data element to check.
        structure: What K1-K3 and D1 determined for the schema.

    Returns:
        At most one C1 finding about the binding *kind* (INSTANCE with a
        binding, several binding kinds, EXTERNAL without a binding), or the
        findings of :func:`_check_record_binding` for a record-bound element.

    Edge cases:
        Scalar-bound EXTERNAL elements (``select``/``write``) yield nothing
        here -- C4-C6 and C7-C9 check them. A malformed combination of binding
        kinds stops the check, because the record rules would judge a binding
        whose role is unclear.
    """

    bindings = [
        b for b in (element.external, element.select, element.write) if b is not None
    ]
    if element.source is DataSourceKind.INSTANCE:
        if bindings:
            yield ValidationFinding(
                rule="C1",
                message=f"INSTANCE element '{element.id}' must not carry an "
                    f"external binding",
                code="C1.instance-with-binding",
                params={"element": str(element.id)},
            )
            return
        return
    if len(bindings) > 1:
        yield ValidationFinding(
            rule="C1",
            message=f"element '{element.id}' must carry exactly one external "
                f"binding kind (record, scalar-select or scalar-write)",
            code="C1.binding-kinds",
            params={"element": str(element.id)},
        )
        return
    if element.select is not None or element.write is not None:
        # Scalar-bound EXTERNAL element: the record rules C1-C3 do not apply;
        # well-formedness/typing is checked by C4-C6 (select) / C7-C9 (write).
        return
    binding = element.external
    if binding is None:
        yield ValidationFinding(
            rule="C1",
            message=f"EXTERNAL element '{element.id}' is missing its external binding",
            code="C1.binding-missing",
            params={"element": str(element.id)},
        )
        return
    yield from _check_record_binding(schema, element, binding, structure)


def _check_record_binding(
    schema: ProcessSchema,
    element: DataElement,
    binding: ExternalBinding,
    structure: _Structure,
) -> Iterator[ValidationFinding]:
    """C1-C3 for the record binding of one EXTERNAL element.

    Parameters:
        schema: The schema that owns ``element`` (connectors, key element).
        element: The EXTERNAL, record-bound data element.
        binding: Its ``external`` binding.
        structure: What K1-K3 and D1 determined for the schema.

    Returns:
        In order: unknown connector (C1), empty entity (C3), then the lookup
        key checks (C2) -- self-reference, unknown key, non-INSTANCE key, or,
        for a sound key, the findings of :func:`_check_key_supplied_before_readers`.

    Edge cases:
        A self-referencing key ends the check: there is no separate key
        element whose kind or supply could be judged.
    """

    if binding.connector_id not in schema.connectors:
        yield ValidationFinding(
            rule="C1",
            message=f"element '{element.id}' references unknown connector "
                f"'{binding.connector_id}'",
            code="C1.unknown-connector",
            params={"element": str(element.id), "connector": str(binding.connector_id)},
        )
    if not binding.entity.strip():
        yield ValidationFinding(
            rule="C3",
            message=f"element '{element.id}' has an empty connector entity",
            code="C3.empty-entity",
            params={"element": str(element.id)},
        )
    if binding.key_element_id == element.id:
        yield ValidationFinding(
            rule="C2",
            message=f"element '{element.id}' uses itself as its lookup key",
            code="C2.self-key",
            params={"element": str(element.id)},
        )
        return
    key_element = schema.data_elements.get(binding.key_element_id)
    if key_element is None:
        yield ValidationFinding(
            rule="C2",
            message=f"element '{element.id}' uses unknown key element "
                f"'{binding.key_element_id}'",
            code="C2.unknown-key",
            params={"element": str(element.id), "key": str(binding.key_element_id)},
        )
    elif key_element.source is not DataSourceKind.INSTANCE:
        yield ValidationFinding(
            rule="C2",
            message=f"key element '{binding.key_element_id}' of '{element.id}' must be "
                f"an INSTANCE element",
            code="C2.key-not-instance",
            params={"key": str(binding.key_element_id), "element": str(element.id)},
        )
    else:
        yield from _check_key_supplied_before_readers(
            schema, element.id, binding.key_element_id, structure
        )


def _check_key_supplied_before_readers(
    schema: ProcessSchema, element_id: str, key_element_id: str, structure: _Structure
) -> Iterator[ValidationFinding]:
    """C2 (D1 coupling): the lookup key is set before anything reads the element.

    The record-bound counterpart of the coupling C5 already performs for
    scalar-select filters. Because a connector-supplied element is exempt from
    the D1 write requirement (:func:`_connector_supplied`), *this* is what keeps
    the supply guarantee intact: when the DAL resolves the element it reads the
    key from the instance values, so the key must be must-written on every path
    to every reading node -- otherwise the lookup would run with a missing key
    and fail at runtime instead of at modelling time.

    Skipped on a structurally broken schema, where the must-analysis is not
    meaningful (same guard as D1/D2).
    """

    readers = [
        a.node_id
        for a in schema.data_accesses
        if a.element_id == element_id and a.mode in READ_MODES
    ]
    if not readers or structure.broken:
        return
    written_before = structure.written_before
    for node_id in sorted(set(readers)):
        if not written_before.holds(node_id, key_element_id):
            key = schema.data_elements.get(key_element_id)
            yield ValidationFinding(
                rule="C2",
                node_id=node_id,
                message=f"lookup key '{key.name if key else key_element_id}' of external "
                    f"element '{element_id}' is not guaranteed to be set on every "
                    f"path to this reader",
                code="C2.key-not-set",
                params={
                    "key": str(key.name if key else key_element_id),
                    "element": str(element_id),
                },
            )


# --- C4-C6: structured scalar SQL-select bindings ------------------------

#: Filter operators that require an orderable type (numeric or date).
_ORDER_OPERATORS = frozenset(
    {FilterOperator.LT, FilterOperator.LE, FilterOperator.GT, FilterOperator.GE}
)
#: Data types that support ordering comparisons.
_ORDERABLE_TYPES = frozenset(
    {DataType.INTEGER, DataType.FLOAT, DataType.DECIMAL, DataType.DATE}
)


def _operator_matches_type(operator: FilterOperator, data_type: DataType) -> bool:
    """Whether a filter ``operator`` is valid for a column of ``data_type`` (C5)."""

    if operator is FilterOperator.LIKE:
        return data_type is DataType.STRING
    if operator in _ORDER_OPERATORS:
        return data_type in _ORDERABLE_TYPES
    return True  # EQ / NE / IN apply to any type


def _check_query_cardinality(
    element_id: str, binding: SqlSelectBinding
) -> list[ValidationFinding]:
    """C6: the select must structurally guarantee at most one result row."""

    findings: list[ValidationFinding] = []
    if binding.cardinality is Cardinality.KEY_UNIQUE:
        if not binding.unique_column.strip():
            findings.append(
                ValidationFinding(
                    rule="C6",
                    message=f"element '{element_id}' uses KEY_UNIQUE but declares no "
                        f"unique column",
                    code="C6.no-unique-column",
                    params={"element": str(element_id)},
                )
            )
        elif not any(
            f.operator is FilterOperator.EQ and f.column == binding.unique_column
            for f in binding.filters
        ):
            findings.append(
                ValidationFinding(
                    rule="C6",
                    message=f"element '{element_id}' uses KEY_UNIQUE but has no equality "
                        f"filter on unique column '{binding.unique_column}'",
                    code="C6.no-unique-filter",
                    params={"element": str(element_id), "column": str(binding.unique_column)},
                )
            )
    elif binding.cardinality is Cardinality.AGGREGATE:
        if binding.aggregate is AggregateKind.NONE:
            findings.append(
                ValidationFinding(
                    rule="C6",
                    message=f"element '{element_id}' uses AGGREGATE cardinality but "
                        f"projects a plain column",
                    code="C6.aggregate-plain-column",
                    params={"element": str(element_id)},
                )
            )
    elif not binding.order_by:  # FIRST_ORDERED
        findings.append(
            ValidationFinding(
                rule="C6",
                message=f"element '{element_id}' uses FIRST_ORDERED but has an empty "
                    f"ORDER BY",
                code="C6.empty-order",
                params={"element": str(element_id)},
            )
        )
    return findings


def _check_scalar_queries(
    schema: ProcessSchema, structure: _Structure
) -> Iterator[ValidationFinding]:
    """Structured scalar SQL-select rules C4-C6.

    Silent unless a data element carries a ``select`` binding, so it never
    affects models without scalar SQL bindings (fully additive).

    C4: the select projection's result type (derived via
        :func:`aggregate_result_type`) matches the element's declared type -- the
        result *fits* the data element it fills.
    C5: connector/entity/column are well-formed; every filter references an
        existing INSTANCE source element of matching type with a type-compatible
        operator; and each filter source is guaranteed written on every path
        before any node that reads the element (D1 coupling, like the K7
        discriminator).
    C6: the select structurally yields at most one row (see
        :func:`_check_query_cardinality`).
    """

    if not any(el.select is not None for el in schema.data_elements.values()):
        return

    written_before = structure.written_before
    for element in schema.data_elements.values():
        binding = element.select
        if binding is None or element.source is not DataSourceKind.EXTERNAL:
            # INSTANCE elements carrying a select are already reported by C1.
            continue

        # C4: the projection result type must match the element type.
        result_type = aggregate_result_type(binding.aggregate, binding.column_type)
        if result_type is not element.data_type:
            yield ValidationFinding(
                rule="C4",
                message=f"element '{element.id}' is {element.data_type.value} but its "
                    f"select projection yields {result_type.value}",
                code="C4.type-mismatch",
                params={
                    "element": str(element.id),
                    "type": str(element.data_type.value),
                    "result_type": str(result_type.value),
                },
            )

        # C5: connector / entity / column well-formedness.
        yield from _check_select_target(schema, element.id, binding)

        # C5: filters -- source existence/type, operator compatibility, D1 coupling.
        reading_nodes = [
            access.node_id
            for access in schema.data_accesses
            if access.element_id == element.id and access.mode in READ_MODES
        ]
        for item in binding.filters:
            yield from _check_select_filter(
                schema, element.id, item, reading_nodes, written_before
            )

        # C6: cardinality guarantee.
        yield from _check_query_cardinality(element.id, binding)


def _check_select_target(
    schema: ProcessSchema, element_id: str, binding: SqlSelectBinding
) -> list[ValidationFinding]:
    """C5 (target part): connector, entity and column of a select are well-formed.

    Parameters:
        schema: The schema whose registered connectors are consulted.
        element_id: The EXTERNAL element carrying ``binding``.
        binding: The scalar select binding.

    Returns:
        Findings for an unknown connector, an empty entity and an empty
        projection column -- in that order, each independent of the others.
    """

    findings: list[ValidationFinding] = []
    if binding.connector_id not in schema.connectors:
        findings.append(
            ValidationFinding(
                rule="C5",
                message=f"element '{element_id}' references unknown connector "
                    f"'{binding.connector_id}'",
                code="C5.unknown-connector",
                params={"element": str(element_id), "connector": str(binding.connector_id)},
            )
        )
    if not binding.entity.strip():
        findings.append(
            ValidationFinding(
                rule="C5",
                message=f"element '{element_id}' has an empty select entity",
                code="C5.empty-entity",
                params={"element": str(element_id)},
            )
        )
    if not binding.column.strip():
        findings.append(
            ValidationFinding(
                rule="C5",
                message=f"element '{element_id}' has an empty projection column",
                code="C5.empty-column",
                params={"element": str(element_id)},
            )
        )
    return findings


def _check_select_filter(
    schema: ProcessSchema,
    element_id: str,
    item: QueryFilter,
    reading_nodes: list[str],
    written_before: _SureBefore,
) -> Iterator[ValidationFinding]:
    """C5 (filter part) for one filter of a scalar select binding.

    Parameters:
        schema: The schema that owns the element and the filter source.
        element_id: The EXTERNAL element carrying the select binding.
        item: The filter to check.
        reading_nodes: Nodes that read the element, i.e. trigger the select
            (one entry per read access, duplicates possible).
        written_before: Must-written analysis (:func:`_must_written_before`).

    Returns:
        In order: an operator/column-type mismatch, then problems with the
        filter source (unknown, not INSTANCE, type mismatch), then one
        ``C5.source-unset`` finding per reading node the source may still be
        unset at (D1 coupling).

    Edge cases:
        An unknown or non-INSTANCE source stops the check of this filter: its
        type and supply cannot be judged meaningfully, so the D1 coupling is
        skipped for it (as it always was).
    """

    if not _operator_matches_type(item.operator, item.column_type):
        yield ValidationFinding(
            rule="C5",
            message=f"element '{element_id}' uses operator {item.operator.value} "
                f"on a {item.column_type.value} filter column",
            code="C5.operator-type",
            params={
                "element": str(element_id),
                "operator": str(item.operator.value),
                "column_type": str(item.column_type.value),
            },
        )
    source = schema.data_elements.get(item.key_element_id)
    if source is None:
        yield ValidationFinding(
            rule="C5",
            message=f"element '{element_id}' uses unknown filter source "
                f"'{item.key_element_id}'",
            code="C5.unknown-source",
            params={"element": str(element_id), "source": str(item.key_element_id)},
        )
        return
    if source.source is not DataSourceKind.INSTANCE:
        yield ValidationFinding(
            rule="C5",
            message=f"filter source '{item.key_element_id}' of '{element_id}' "
                f"must be an INSTANCE element",
            code="C5.source-not-instance",
            params={"source": str(item.key_element_id), "element": str(element_id)},
        )
        return
    if source.data_type is not item.column_type:
        yield ValidationFinding(
            rule="C5",
            message=f"filter column type {item.column_type.value} of "
                f"'{element_id}' does not match source "
                f"'{item.key_element_id}' ({source.data_type.value})",
            code="C5.source-type",
            params={
                "column_type": str(item.column_type.value),
                "element": str(element_id),
                "source": str(item.key_element_id),
                "source_type": str(source.data_type.value),
            },
        )
    for node_id in reading_nodes:
        if not written_before.holds(node_id, item.key_element_id):
            yield ValidationFinding(
                rule="C5",
                node_id=node_id,
                message=f"filter source '{item.key_element_id}' of "
                    f"'{element_id}' may be read before it is written on "
                    f"some execution path",
                code="C5.source-unset",
                params={"source": str(item.key_element_id), "element": str(element_id)},
            )


# --- C7-C9: structured scalar SQL write-back bindings --------------------


def _check_scalar_writes(
    schema: ProcessSchema, structure: _Structure
) -> Iterator[ValidationFinding]:
    """Structured scalar SQL write-back rules C7-C9 (Q4).

    Silent unless a data element carries a ``write`` binding (fully additive).

    C7: the target column's declared type matches the element's type -- the
        written scalar *fits* the column it updates.
    C8: connector/entity/column are well-formed; every filter references an
        existing INSTANCE source element of matching type with a type-compatible
        operator; and each filter source is guaranteed written on every path
        before any node that writes the element (D1 coupling).
    C9: the write targets exactly one row -- a declared ``unique_column`` with an
        equality filter on it (an UPDATE never fans out to many rows).
    """

    if not any(el.write is not None for el in schema.data_elements.values()):
        return

    written_before = structure.written_before
    for element in schema.data_elements.values():
        binding = element.write
        if binding is None or element.source is not DataSourceKind.EXTERNAL:
            continue

        # C7: the target column type must match the element type.
        if binding.column_type is not element.data_type:
            yield ValidationFinding(
                rule="C7",
                message=f"element '{element.id}' is {element.data_type.value} but its "
                    f"write target column is {binding.column_type.value}",
                code="C7.type-mismatch",
                params={
                    "element": str(element.id),
                    "type": str(element.data_type.value),
                    "column_type": str(binding.column_type.value),
                },
            )

        # C8: connector / entity / column well-formedness.
        yield from _check_write_target(schema, element.id, binding)

        # C8: filters -- source existence/type, operator compatibility, D1 coupling.
        writing_nodes = [
            access.node_id
            for access in schema.data_accesses
            if access.element_id == element.id and access.mode in WRITE_MODES
        ]
        for item in binding.filters:
            yield from _check_write_filter(
                schema, element.id, item, writing_nodes, written_before
            )

        # C9: single-row write guarantee.
        yield from _check_write_single_row(element.id, binding)


def _check_write_target(
    schema: ProcessSchema, element_id: str, binding: SqlWriteBinding
) -> list[ValidationFinding]:
    """C8 (target part): connector, entity and column of a write are well-formed.

    Parameters:
        schema: The schema whose registered connectors are consulted.
        element_id: The EXTERNAL element carrying ``binding``.
        binding: The scalar write-back binding.

    Returns:
        Findings for an unknown connector, an empty entity and an empty target
        column -- in that order, each independent of the others.
    """

    findings: list[ValidationFinding] = []
    if binding.connector_id not in schema.connectors:
        findings.append(
            ValidationFinding(
                rule="C8",
                message=f"element '{element_id}' references unknown connector "
                    f"'{binding.connector_id}'",
                code="C8.unknown-connector",
                params={"element": str(element_id), "connector": str(binding.connector_id)},
            )
        )
    if not binding.entity.strip():
        findings.append(
            ValidationFinding(
                rule="C8",
                message=f"element '{element_id}' has an empty write entity",
                code="C8.empty-entity",
                params={"element": str(element_id)},
            )
        )
    if not binding.column.strip():
        findings.append(
            ValidationFinding(
                rule="C8",
                message=f"element '{element_id}' has an empty target column",
                code="C8.empty-column",
                params={"element": str(element_id)},
            )
        )
    return findings


def _check_write_filter(
    schema: ProcessSchema,
    element_id: str,
    item: QueryFilter,
    writing_nodes: list[str],
    written_before: _SureBefore,
) -> Iterator[ValidationFinding]:
    """C8 (filter part) for one filter of a scalar write-back binding.

    Parameters:
        schema: The schema that owns the element and the filter source.
        element_id: The EXTERNAL element carrying the write binding.
        item: The filter to check.
        writing_nodes: Nodes that write the element, i.e. trigger the UPDATE
            (one entry per write access, duplicates possible).
        written_before: Must-written analysis (:func:`_must_written_before`).

    Returns:
        In order: an operator/column-type mismatch, then problems with the
        filter source (unknown, not INSTANCE, type mismatch), then one
        ``C8.source-unset`` finding per writing node the source may still be
        unset at (D1 coupling).

    Edge cases:
        An unknown or non-INSTANCE source stops the check of this filter: its
        type and supply cannot be judged meaningfully, so the D1 coupling is
        skipped for it (as it always was).
    """

    if not _operator_matches_type(item.operator, item.column_type):
        yield ValidationFinding(
            rule="C8",
            message=f"element '{element_id}' uses operator {item.operator.value} "
                f"on a {item.column_type.value} filter column",
            code="C8.operator-type",
            params={
                "element": str(element_id),
                "operator": str(item.operator.value),
                "column_type": str(item.column_type.value),
            },
        )
    source = schema.data_elements.get(item.key_element_id)
    if source is None:
        yield ValidationFinding(
            rule="C8",
            message=f"element '{element_id}' uses unknown filter source "
                f"'{item.key_element_id}'",
            code="C8.unknown-source",
            params={"element": str(element_id), "source": str(item.key_element_id)},
        )
        return
    if source.source is not DataSourceKind.INSTANCE:
        yield ValidationFinding(
            rule="C8",
            message=f"filter source '{item.key_element_id}' of '{element_id}' "
                f"must be an INSTANCE element",
            code="C8.source-not-instance",
            params={"source": str(item.key_element_id), "element": str(element_id)},
        )
        return
    if source.data_type is not item.column_type:
        yield ValidationFinding(
            rule="C8",
            message=f"filter column type {item.column_type.value} of "
                f"'{element_id}' does not match source "
                f"'{item.key_element_id}' ({source.data_type.value})",
            code="C8.source-type",
            params={
                "column_type": str(item.column_type.value),
                "element": str(element_id),
                "source": str(item.key_element_id),
                "source_type": str(source.data_type.value),
            },
        )
    for node_id in writing_nodes:
        if not written_before.holds(node_id, item.key_element_id):
            yield ValidationFinding(
                rule="C8",
                node_id=node_id,
                message=f"filter source '{item.key_element_id}' of "
                    f"'{element_id}' may be used before it is written on "
                    f"some execution path",
                code="C8.source-unset",
                params={"source": str(item.key_element_id), "element": str(element_id)},
            )


def _check_write_single_row(
    element_id: str, binding: SqlWriteBinding
) -> list[ValidationFinding]:
    """C9: a scalar write-back structurally targets exactly one row.

    Parameters:
        element_id: The EXTERNAL element carrying ``binding``.
        binding: The scalar write-back binding.

    Returns:
        ``C9.no-unique-column`` when no unique column is declared, otherwise
        ``C9.no-unique-filter`` when no equality filter pins that column;
        empty when the UPDATE can hit at most one row.
    """

    if not binding.unique_column.strip():
        return [
            ValidationFinding(
                rule="C9",
                message=f"write of '{element_id}' declares no unique column -- an "
                    f"UPDATE must target exactly one row",
                code="C9.no-unique-column",
                params={"element": str(element_id)},
            )
        ]
    if not any(
        f.operator is FilterOperator.EQ and f.column == binding.unique_column
        for f in binding.filters
    ):
        return [
            ValidationFinding(
                rule="C9",
                message=f"write of '{element_id}' has no equality filter on unique "
                    f"column '{binding.unique_column}'",
                code="C9.no-unique-filter",
                params={"element": str(element_id), "column": str(binding.unique_column)},
            )
        ]
    return []


# --- C10: usable table and column names of every binding -----------------


def _binding_names(element: DataElement) -> list[tuple[str, bool]]:
    """Every table and column name the bindings of ``element`` hand to SQL.

    Parameters:
        element: Any data element; an element without a binding yields nothing.

    Returns:
        ``(name, is_entity)`` pairs in a stable order -- per binding the table
        first, then projection, unique column, filter and ordering columns.
        Blank names are left out: C3/C5/C8 report an empty table or column
        with their own codes, a second finding would only repeat it.

    Edge cases:
        All three binding kinds are inspected even when an element carries
        more than one (C1 reports that combination separately); a name that
        occurs twice in one element is listed once.
    """

    names: list[tuple[str, bool]] = []
    if element.external is not None:
        names.append((element.external.entity, True))
    if element.select is not None:
        sel = element.select
        names.append((sel.entity, True))
        names += [(c, False) for c in (sel.column, sel.unique_column)]
        names += [(f.column, False) for f in sel.filters]
        names += [(o.column, False) for o in sel.order_by]
    if element.write is not None:
        wr = element.write
        names.append((wr.entity, True))
        names += [(c, False) for c in (wr.column, wr.unique_column)]
        names += [(f.column, False) for f in wr.filters]
    unique: list[tuple[str, bool]] = []
    for item in names:
        if item[0].strip() and item not in unique:
            unique.append(item)
    return unique


def _check_sql_names(schema: ProcessSchema) -> Iterator[ValidationFinding]:
    """C10: every bound table and column name can be used safely at run time.

    The external access compiles each binding into a statement whose table
    and column names cannot travel as bind parameters. The data access layer
    therefore refuses, before every statement, a name that is no plain
    (optionally schema-qualified) identifier, and never touches a database
    system catalogue (``sqlite_master``, ``pg_catalog.*``, SQLite's
    ``dbstat`` ...): :func:`procworks.dal.check_entity_name` and
    :func:`~procworks.dal.check_column_name`. This rule applies the very same
    check to the model, so such a binding is refused whichever way it enters
    a schema -- a bind operation, the BPMN import (which maps the bindings of
    a document as they are), an ad-hoc change or a migration. Without it an
    imported model passed validation, could be released, and every case then
    failed when the step's data was fetched.

    Silent for schemas without bindings (fully additive).

    Parameters:
        schema: The schema whose data elements are inspected.

    Returns:
        One finding per refused name, ``code`` ``C10.unsafe-name`` (not a plain
        identifier: quotes, ``;``, comment markers, blanks, three-part names) or
        ``C10.system-entity`` (a system catalogue), ``params`` ``element`` and
        the offending ``name``.

    Edge cases:
        Empty names are left to C3/C5/C8. A stored draft that holds such a
        binding cannot be changed or released until the binding is replaced
        or removed -- by design: it could never run.
    """

    for element in schema.data_elements.values():
        for name, is_entity in _binding_names(element):
            try:
                if is_entity:
                    check_entity_name(name)
                else:
                    check_column_name(name)
            except UnsafeIdentifierError as err:
                params = {"element": str(element.id), "name": name}
                if err.code == "DAL.system-entity":
                    yield ValidationFinding(
                        rule="C10",
                        message=f"element '{element.id}': {err}",
                        code="C10.system-entity",
                        params=params,
                    )
                else:
                    yield ValidationFinding(
                        rule="C10",
                        message=f"element '{element.id}': {err}",
                        code="C10.unsafe-name",
                        params=params,
                    )


# --- Z1-Z4: resource / staff-assignment correctness ----------------------


def _check_resources(
    schema: ProcessSchema, structure: _Structure
) -> Iterator[ValidationFinding]:
    """Run resource rules Z1 (well-formed), Z4 (service), the activity
    repository rules A1-A3, and (if well-formed) Z2 and Z3.

    References the organisation makes within itself (:func:`_check_org_references`)
    are reported beside the others and hold back no check: Z2 reads a role or
    department that does not exist as one nobody belongs to.

    The A3 supply check (:func:`_check_template_inputs_supplied`) needs only an
    intact control graph, not well-formed staff rules: it runs whenever the
    structure holds (it checks that itself, and only when a template is bound)
    and its findings come last.
    """

    wellformed = True
    for finding in chain(
        _check_z1_wellformed(schema),
        _check_org_master_data(schema),
        _check_z4_service(schema),
        _check_activity_repository(schema),
    ):
        wellformed = False
        yield finding
    # Z2/Z3 evaluate the rule and the control graph; only run them when the
    # rules are well-formed (Z1) and the structure is intact.
    if wellformed and not structure.broken:
        yield from _check_z2_resolvable(schema)
        yield from _check_z3_backrefs(schema)
    yield from _check_org_references(schema.org_model)
    # The A3 supply check walks the control graph like D1 but does not depend
    # on the staff rules, so a Z1 finding must not hide it.
    yield from _check_template_inputs_supplied(schema, structure)


def _check_org_master_data(schema: ProcessSchema) -> Iterator[ValidationFinding]:
    """Z1: referential integrity of org master data (managers and deputies).

    A unit's ``manager_id`` and an agent's ``deputy_id`` must reference an
    existing agent; an agent cannot be its own deputy. Deputy chains may form
    cycles in principle -- runtime resolution follows them with a visited
    guard, so cycles are tolerated rather than rejected here. Roles,
    departments and the hierarchy: :func:`_check_org_references`.
    """

    org = schema.org_model
    for unit in org.org_units.values():
        if unit.manager_id is not None and unit.manager_id not in org.agents:
            yield ValidationFinding(
                rule="Z1",
                message=f"org unit '{unit.id}' has unknown manager '{unit.manager_id}'",
                code="Z1.unknown-manager",
                params={"unit": str(unit.id), "manager": str(unit.manager_id)},
            )
    for agent in org.agents.values():
        if agent.deputy_id is None:
            continue
        if agent.deputy_id == agent.id:
            yield ValidationFinding(
                rule="Z1",
                message=f"agent '{agent.id}' cannot be its own deputy",
                code="Z1.own-deputy",
                params={"agent": str(agent.id)},
            )
        elif agent.deputy_id not in org.agents:
            yield ValidationFinding(
                rule="Z1",
                message=f"agent '{agent.id}' has unknown deputy '{agent.deputy_id}'",
                code="Z1.unknown-deputy",
                params={"agent": str(agent.id), "deputy": str(agent.deputy_id)},
            )


def _check_org_references(org: OrgModel) -> Iterator[ValidationFinding]:
    """Z1: persons and departments refer to roles and departments that exist.

    What every operation on an organisation guarantees, for the one input that
    brings a whole organisation at once (the import), too. The same rules as
    for a shared organisation (:func:`procworks.org.validate_org`).
    """

    for agent in org.agents.values():
        yield from agent_reference_findings(org, agent)
    for unit in org.org_units.values():
        yield from parent_reference_findings(org, unit)
    yield from hierarchy_findings(org)


def agent_reference_findings(org: OrgModel, agent: Agent) -> Iterator[ValidationFinding]:
    """Z1: the roles and the department of a person exist.

    :returns: ``Z1.agent-unknown-role`` per unknown role in the order of the
        person's roles, then ``Z1.agent-unknown-unit``.
    """

    for role_id in agent.role_ids:
        if role_id not in org.roles:
            yield ValidationFinding(
                rule="Z1",
                message=f"agent '{agent.id}' references unknown role '{role_id}'",
                code="Z1.agent-unknown-role",
                params={"agent": str(agent.id), "role": str(role_id)},
            )
    if agent.org_unit_id is not None and agent.org_unit_id not in org.org_units:
        yield ValidationFinding(
            rule="Z1",
            message=f"agent '{agent.id}' references unknown org unit '{agent.org_unit_id}'",
            code="Z1.agent-unknown-unit",
            params={"agent": str(agent.id), "unit_ref": str(agent.org_unit_id)},
        )


def parent_reference_findings(org: OrgModel, unit: OrgUnit) -> Iterator[ValidationFinding]:
    """Z1: the department above ``unit`` exists (``Z1.unknown-parent``)."""

    if unit.parent_id is None or unit.parent_id in org.org_units:
        return
    yield ValidationFinding(
        rule="Z1",
        message=f"org unit '{unit.id}' has unknown parent '{unit.parent_id}'",
        code="Z1.unknown-parent",
        params={"unit": str(unit.id), "parent": str(unit.parent_id)},
    )


def hierarchy_findings(org: OrgModel) -> Iterator[ValidationFinding]:
    """Z1: no department is above itself (``Z1.unit-cycle``).

    One finding per department from which the way up runs into a circle, in
    their order, naming the first department met twice. Every department is
    passed once, however deep the hierarchy is.
    """

    #: Department -> where its way up first repeats; ``None``: it ends.
    repeats: dict[str, str | None] = {}
    for start in org.org_units:
        way: list[str] = []
        place: dict[str, int] = {}
        current: str | None = start
        while current is not None and current not in repeats and current not in place:
            place[current] = len(way)
            way.append(current)
            unit = org.org_units.get(current)
            current = unit.parent_id if unit is not None else None
        if current in place:  # a new circle: each one on it comes back to itself
            for member in way[place[current]:]:
                repeats[member] = member
            way = way[:place[current]]
        met = repeats.get(current) if current is not None else None
        for member in way:
            repeats[member] = met
        found = repeats[start]
        if found is not None:
            yield ValidationFinding(
                rule="Z1",
                message=f"org unit hierarchy contains a cycle at '{found}'",
                code="Z1.unit-cycle",
                params={"unit": str(found)},
            )


def _check_z1_wellformed(schema: ProcessSchema) -> Iterator[ValidationFinding]:
    """Z1: staff rules are well-formed and reference existing elements."""

    for node_id, rule in schema.staff_rules.items():
        node = schema.nodes.get(node_id)
        if node is None:
            yield ValidationFinding(
                rule="Z1",
                node_id=node_id,
                message=f"staff rule on unknown node '{node_id}'",
                code="Z1.unknown-node",
                params={"node": str(node_id)},
            )
        elif node.type is not NodeType.ACTIVITY:
            yield ValidationFinding(
                rule="Z1",
                node_id=node_id,
                message=f"staff rules are only allowed on ACTIVITY nodes, "
                    f"not {node.type.value}",
                code="Z1.not-activity",
                params={"node_type": str(node.type.value)},
            )
        yield from _check_staff_rule_node(schema, node_id, rule)


def _check_staff_rule_node(
    schema: ProcessSchema, node_id: str, rule: StaffRule
) -> Iterator[ValidationFinding]:
    if rule.kind in STAFF_LEAF_KINDS:
        if rule.operands:
            yield ValidationFinding(
                rule="Z1",
                node_id=node_id,
                message=f"{rule.kind.value} term must have no operands",
                code="Z1.no-operands-allowed",
                params={"rule_kind": str(rule.kind.value)},
            )
        if rule.ref is None:
            yield ValidationFinding(
                rule="Z1",
                node_id=node_id,
                message=f"{rule.kind.value} term requires a reference",
                code="Z1.reference-missing",
                params={"rule_kind": str(rule.kind.value)},
            )
        else:
            yield from _check_staff_ref(schema, node_id, rule)
    elif rule.kind in STAFF_COMBINATOR_KINDS:
        min_operands = 2 if rule.kind is StaffRuleKind.EXCEPT else 1
        if rule.kind is StaffRuleKind.EXCEPT and len(rule.operands) != 2:
            yield ValidationFinding(
                rule="Z1",
                node_id=node_id,
                message="EXCEPT requires exactly two operands",
                code="Z1.except-two",
            )
        elif len(rule.operands) < min_operands:
            yield ValidationFinding(
                rule="Z1",
                node_id=node_id,
                message=f"{rule.kind.value} requires at least {min_operands} operand(s)",
                code="Z1.too-few-operands",
                params={"rule_kind": str(rule.kind.value), "count": str(min_operands)},
            )
        for operand in rule.operands:
            yield from _check_staff_rule_node(schema, node_id, operand)


def _check_staff_ref(
    schema: ProcessSchema, node_id: str, rule: StaffRule
) -> list[ValidationFinding]:
    org = schema.org_model
    ref = rule.ref
    if rule.kind is StaffRuleKind.ROLE and ref not in org.roles:
        return [
            ValidationFinding(
                rule="Z1",
                node_id=node_id,
                message=f"unknown role '{ref}'",
                code="Z1.unknown-role",
                params={"ref": str(ref)},
            )
        ]
    if rule.kind is StaffRuleKind.ORG_UNIT and ref not in org.org_units:
        return [
            ValidationFinding(
                rule="Z1",
                node_id=node_id,
                message=f"unknown org unit '{ref}'",
                code="Z1.unknown-unit",
                params={"ref": str(ref)},
            )
        ]
    if rule.kind is StaffRuleKind.AGENT and ref not in org.agents:
        return [
            ValidationFinding(
                rule="Z1",
                node_id=node_id,
                message=f"unknown agent '{ref}'",
                code="Z1.unknown-agent",
                params={"ref": str(ref)},
            )
        ]
    if rule.kind in STAFF_NODE_REF_KINDS and ref not in schema.nodes:
        return [
            ValidationFinding(
                rule="Z1",
                node_id=node_id,
                message=f"{rule.kind.value} references unknown node '{ref}'",
                code="Z1.unknown-node-ref",
                params={"rule_kind": str(rule.kind.value), "ref": str(ref)},
            )
        ]
    return []


def _check_z4_service(schema: ProcessSchema) -> Iterator[ValidationFinding]:
    """Z4: service bindings are well-formed; automatic steps carry no staff rule."""

    for node_id, binding in schema.service_bindings.items():
        node = schema.nodes.get(node_id)
        if node is None or node.type is not NodeType.ACTIVITY:
            yield ValidationFinding(
                rule="Z4",
                node_id=node_id,
                message="service binding is only allowed on ACTIVITY nodes",
                code="Z4.not-activity",
            )
            continue
        if binding.automatic and node_id in schema.staff_rules:
            yield ValidationFinding(
                rule="Z4",
                node_id=node_id,
                message="automatic step must not carry a staff rule (BZR)",
                code="Z4.automatic-with-staff",
                params={"step": node_name(schema, node_id)},
            )


def _check_activity_repository(schema: ProcessSchema) -> Iterator[ValidationFinding]:
    """Activity Repository rules A1-A3 for template-bound services.

    A1: a referenced template must exist in the repository.
    A2: the binding's ``automatic`` flag must match the template's executor.
    A3: the template interface must be bound type-conformantly -- every
        mandatory parameter is mapped, mapped names belong to the template, and
        each mapped data element exists with a matching type.
    Free-form bindings (no ``template_id``) are left untouched. That a bound
    mandatory input also *has a value* when the step runs is checked by
    :func:`_check_template_inputs_supplied` (needs an intact control graph).
    """

    for node_id, binding in schema.service_bindings.items():
        if binding.template_id is None:
            continue
        template = schema.activity_templates.get(binding.template_id)
        if template is None:
            yield ValidationFinding(
                rule="A1",
                node_id=node_id,
                message=f"service binding references unknown template '{binding.template_id}'",
                code="A1.unknown-template",
                params={"template": str(binding.template_id)},
            )
            continue
        if binding.automatic != template.is_automatic:
            yield ValidationFinding(
                rule="A2",
                node_id=node_id,
                message=f"binding 'automatic' ({binding.automatic}) does not match the "
                    f"{template.executor.value} executor of template '{template.id}'",
                code="A2.executor-mismatch",
                params={
                    "automatic": str(binding.automatic),
                    "executor": str(template.executor.value),
                    "template": str(template.id),
                },
            )
        yield from _check_template_interface(schema, node_id, binding, template)


def _driven_by_integration(binding: ServiceBinding) -> bool:
    """Does the integration runtime hand this step to an outside system?

    Mirrors ``IntegrationRuntime._materialise``, which keys on ``automation``
    (not on ``automatic``) and skips an external task without ``topic`` and a
    push without ``endpoint_ref`` -- such a step is completed by hand instead
    (for an automatic step only as a supervision act), and that completion
    stores its writes in the case data. Deliberately plain truthiness, not
    I1's ``strip()``: ``_materialise`` creates a task even on a blank topic.
    A driven step gets its inputs from ``parameter_mapping`` and reports its
    outputs through ``_resolve_outputs``.
    Whoever changes that routing changes this predicate with it.

    :param binding: the step's service binding.
    :returns: ``True`` for ``EXTERNAL_TASK`` with a topic or ``HTTP_PUSH`` with
        an endpoint reference.
    """

    if binding.automation is AutomationKind.EXTERNAL_TASK:
        return bool(binding.topic)
    if binding.automation is AutomationKind.HTTP_PUSH:
        return bool(binding.endpoint_ref)
    return False


def _case_data_writes_before(schema: ProcessSchema) -> _SureBefore:
    """For each node, the elements guaranteed in the *case data* before it.

    Like :func:`_must_written_before` (D1), but without the writes that never
    reach the case data: a step driven by the integration runtime
    (:func:`_driven_by_integration`) writes an EXTERNAL element only to its
    connector (``integration_runtime._resolve_outputs``). Every other write,
    and every sub-process output, is stored in the case data.

    :param schema: the schema to check (intact control graph).
    :returns: the elements guaranteed set before each node.
    """

    writes = _mandatory_writes(schema)
    for node_id, produced in writes.items():
        binding = schema.service_bindings.get(node_id)
        if binding is not None and _driven_by_integration(binding):
            produced -= {
                eid
                for eid in produced
                if (element := schema.data_elements.get(eid)) is not None
                and element.source is DataSourceKind.EXTERNAL
            }
    for node_id, produced in _subprocess_output_writes(schema).items():
        writes.setdefault(node_id, set()).update(produced)
    return _must_hold_before(schema, writes)


def _check_template_inputs_supplied(
    schema: ProcessSchema, structure: _Structure
) -> Iterator[ValidationFinding]:
    """A3 supply: every bound mandatory template input has a value before its step.

    The data-flow rule D1 only sees a step's *data accesses*. A template
    binding feeds the service through ``parameter_mapping`` instead: the
    integration runtime hands the mapped element values to the connected
    system and silently leaves out an element that has no value yet
    (``integration_runtime._resolve_inputs``). A mandatory input bound to an
    element that no earlier step writes therefore passed A3 (bound, type fits)
    and D1, the model could be released, and the system received nothing at
    runtime. This check closes the gap with the must-analysis of D1: the
    mapped element must be written on **every** path *before* the step
    (:func:`_must_written_before`; a write of the step itself does not count,
    an AND join unions, an XOR join intersects, a sub-process output counts).

    **No connector exemption, unlike D1:** the runtime fills a template input
    only from the stored case data. A connector-read element is fetched for a
    step's own read accesses and handed over under its element id, never under
    the parameter name. Exempting it would leave exactly this gap open.
    **Which writes supply** (:func:`_case_data_writes_before`): those that end
    up in the case data. An interactive completion, an automatic step completed
    through the regular completion path and a sub-process output all store
    their values there, whatever the element's source. Only an externally
    driven step (external task or push) writes an EXTERNAL element solely to
    its connector -- that write supplies nothing.

    Checked are only **mandatory inputs** of an existing template on a step
    that belongs to a system: an ``automatic`` binding **or** one the
    integration runtime drives (:func:`_driven_by_integration`; the runtime
    keys on ``automation`` with topic/endpoint, not on ``automatic``, so a
    stored I2 mismatch must not hide the inputs). Any other interactive
    binding -- without automation, or with one the runtime does not drive (no
    topic/endpoint) -- is a person's task, and its mapping is never handed to
    a system (a mismatch with the template's executor is A2's business).
    Optional inputs may stay empty and outputs are written *by* the service.
    An unknown template is A1, an
    unbound input ``A3.param-unbound`` and an unknown element
    ``A3.unknown-element``; none of them is reported twice here. Free-form
    bindings (no ``template_id``) declare no interface and stay untouched.
    Like D1 it needs an intact control graph: on a broken one it reports
    nothing. The structure check is asked only when a template is bound, so
    models without one pay nothing.

    :param schema: the schema to check.
    :param structure: tells whether K1-K3 fail, determined only when asked.
    :returns: one ``A3.input-unsupplied`` finding per unsupplied input, on the
        bound step (``node_id``), with ``params`` ``param`` (template
        parameter name) and ``element`` (data-element **id**, as the other A3
        findings carry it). No display names: :func:`finding_identity`
        compares params, and a renamed step or element would otherwise turn
        a stored old finding into a "new" one and block unrelated edits.
    """

    bound = [
        (node_id, binding, schema.activity_templates[binding.template_id])
        for node_id, binding in schema.service_bindings.items()
        if binding.template_id is not None
        and binding.template_id in schema.activity_templates
        and (binding.automatic or _driven_by_integration(binding))
        and node_id in schema.nodes
    ]
    if not bound or structure.broken:
        return
    written_before = _case_data_writes_before(schema)
    for node_id, binding, template in bound:
        for param in template.inputs:
            element_id = binding.parameter_mapping.get(param.name)
            if not param.mandatory or element_id is None:
                continue
            element = schema.data_elements.get(element_id)
            if element is None:
                continue  # A3.unknown-element
            if written_before.holds(node_id, element_id):
                continue
            yield ValidationFinding(
                rule="A3",
                node_id=node_id,
                message=(
                    f"mandatory input '{param.name}' is bound to '{element.name}', "
                    "which may have no value yet when the step runs"
                ),
                code="A3.input-unsupplied",
                params={"param": str(param.name), "element": element_id},
            )


def _check_template_interface(
    schema: ProcessSchema,
    node_id: str,
    binding: ServiceBinding,
    template: ActivityTemplate,
) -> Iterator[ValidationFinding]:
    """A3: the parameter mapping conforms to the template interface."""

    parameters = {p.name: p for p in [*template.inputs, *template.outputs]}
    for param in parameters.values():
        if param.mandatory and param.name not in binding.parameter_mapping:
            yield ValidationFinding(
                rule="A3",
                node_id=node_id,
                message=f"mandatory parameter '{param.name}' is not bound",
                code="A3.param-unbound",
                params={"param": str(param.name)},
            )
    for param_name, element_id in binding.parameter_mapping.items():
        mapped_param = parameters.get(param_name)
        if mapped_param is None:
            yield ValidationFinding(
                rule="A3",
                node_id=node_id,
                message=f"template '{template.id}' has no parameter '{param_name}'",
                code="A3.unknown-param",
                params={"template": str(template.id), "param": str(param_name)},
            )
            continue
        element = schema.data_elements.get(element_id)
        if element is None:
            yield ValidationFinding(
                rule="A3",
                node_id=node_id,
                message=f"parameter '{param_name}' is bound to unknown element '{element_id}'",
                code="A3.unknown-element",
                params={"param": str(param_name), "element": str(element_id)},
            )
        elif element.data_type is not mapped_param.data_type:
            yield ValidationFinding(
                rule="A3",
                node_id=node_id,
                message=(
                    f"parameter '{param_name}' ({mapped_param.data_type.value}) "
                    f"does not match element '{element_id}' ({element.data_type.value})"
                ),
                code="A3.type-mismatch",
                params={
                    "param": str(param_name),
                    "param_type": str(mapped_param.data_type.value),
                    "element": str(element_id),
                    "type": str(element.data_type.value),
                },
            )


# --- I1-I4: integration bindings (automatic, tool-driven services) -------


def _check_integration(schema: ProcessSchema) -> Iterator[ValidationFinding]:
    """Integration rules I1-I4 for automatic, tool-driven service bindings.

    Silent unless a service binding sets ``automation`` to something other than
    ``MANUAL_NONE`` -- a model without integration bindings produces no
    findings, so the group is fully additive (like the temporal group).

    * I1: the binding is well-formed -- ``EXTERNAL_TASK`` needs a non-empty
      topic, ``HTTP_PUSH`` a non-empty endpoint reference; ``retry_backoff_ms``
      is at most :data:`~procworks.model.MAX_RETRY_BACKOFF_MS` (one day,
      ``I1.backoff-too-large``) and ``request_timeout_ms`` at most
      :data:`~procworks.model.MAX_REQUEST_TIMEOUT_MS` (30 s,
      ``I1.timeout-too-large``) and ``retry_max`` at most
      :data:`~procworks.model.MAX_RETRY_MAX` (100, ``I1.retries-too-large``);
      ``params.max`` names the bound.
    * I2: automation is consistent -- an automated binding is marked
      ``automatic`` and carries exactly one execution pattern (topic XOR
      endpoint). The "no interactive staff rule" half is covered by Z4.
    * I3: every parameter-mapping target references an existing data element
      (the deeper written-before/type guarantees stay with D1/D3/A3).
    * I4: the model carries no inline secrets -- topic/endpoint_ref are bare
      references, never a credential-bearing URL.
    """

    for node_id, binding in schema.service_bindings.items():
        if binding.automation is AutomationKind.MANUAL_NONE:
            continue
        yield from _check_integration_binding(schema, node_id, binding)


def _check_integration_binding(
    schema: ProcessSchema, node_id: str, binding: ServiceBinding
) -> Iterator[ValidationFinding]:
    kind = binding.automation

    # I1 + I2: the right execution pattern is present and is the only one.
    if kind is AutomationKind.EXTERNAL_TASK:
        if not (binding.topic or "").strip():
            yield ValidationFinding(
                rule="I1",
                node_id=node_id,
                message="EXTERNAL_TASK binding requires a non-empty topic",
                code="I1.no-topic",
            )
        if binding.endpoint_ref is not None:
            yield ValidationFinding(
                rule="I2",
                node_id=node_id,
                message="EXTERNAL_TASK binding must not set an endpoint_ref",
                code="I2.topic-with-endpoint",
            )
    elif kind is AutomationKind.HTTP_PUSH:
        if not (binding.endpoint_ref or "").strip():
            yield ValidationFinding(
                rule="I1",
                node_id=node_id,
                message="HTTP_PUSH binding requires a non-empty endpoint_ref",
                code="I1.no-endpoint",
            )
        if binding.topic is not None:
            yield ValidationFinding(
                rule="I2",
                node_id=node_id,
                message="HTTP_PUSH binding must not set a topic",
                code="I2.endpoint-with-topic",
            )

    # I1: the robustness values are not negative. The API refuses a negative
    # value at its boundary, but the BPMN import and a library caller do not
    # pass that boundary -- so the rule lives here, for every way in. The
    # runtime counts a stored negative value as 0 (or the default timeout),
    # which makes an old finding of this kind runtime-safe.
    for setting, value in (
        ("retry_max", binding.retry_max),
        ("retry_backoff_ms", binding.retry_backoff_ms),
        ("request_timeout_ms", binding.request_timeout_ms),
    ):
        if value < 0:
            yield ValidationFinding(
                rule="I1",
                node_id=node_id,
                message=f"{setting} must not be negative",
                code="I1.negative",
                params={"setting": setting, "value": _whole_number_text(value)},
            )

    # I1: the robustness values are bounded. The back-off becomes a point in
    # time (a huge one could not), the push timeout is how long the request
    # that drives the push may wait for a foreign tool. Compared as integers,
    # so even 10**400 cannot overflow here. ``value`` names the stored value,
    # so exchanging one too large old value for another is a new finding.
    if binding.retry_backoff_ms > MAX_RETRY_BACKOFF_MS:
        yield ValidationFinding(
            rule="I1",
            node_id=node_id,
            message=f"retry_backoff_ms must be <= {MAX_RETRY_BACKOFF_MS} (one day)",
            code="I1.backoff-too-large",
            params={
                "max": str(MAX_RETRY_BACKOFF_MS),
                "value": _whole_number_text(binding.retry_backoff_ms),
            },
        )
    if binding.request_timeout_ms > MAX_REQUEST_TIMEOUT_MS:
        yield ValidationFinding(
            rule="I1",
            node_id=node_id,
            message=f"request_timeout_ms must be <= {MAX_REQUEST_TIMEOUT_MS} (30 seconds)",
            code="I1.timeout-too-large",
            params={
                "max": str(MAX_REQUEST_TIMEOUT_MS),
                "value": _whole_number_text(binding.request_timeout_ms),
            },
        )
    if binding.retry_max > MAX_RETRY_MAX:
        yield ValidationFinding(
            rule="I1",
            node_id=node_id,
            message=f"retry_max must be <= {MAX_RETRY_MAX}",
            code="I1.retries-too-large",
            params={"max": str(MAX_RETRY_MAX), "value": _whole_number_text(binding.retry_max)},
        )

    # I2: an automated binding is also flagged automatic (never interactive).
    if not binding.automatic:
        yield ValidationFinding(
            rule="I2",
            node_id=node_id,
            message="automated binding must be marked automatic",
            code="I2.automated-not-automatic",
        )

    # I3: parameter-mapping targets must reference existing data elements.
    for param, element_id in binding.parameter_mapping.items():
        if element_id not in schema.data_elements:
            yield ValidationFinding(
                rule="I3",
                node_id=node_id,
                message=f"parameter '{param}' maps to unknown data element "
                    f"'{element_id}'",
                code="I3.unknown-element",
                params={"param": str(param), "element": str(element_id)},
            )

    # I4: no inline secrets -- topic/endpoint_ref are bare references.
    yield from _check_no_inline_secret(node_id, "topic", binding.topic)
    yield from _check_no_inline_secret(
        node_id, "endpoint_ref", binding.endpoint_ref
    )


def _check_no_inline_secret(
    node_id: str, field: str, value: str | None
) -> list[ValidationFinding]:
    """I4: a reference field must not embed a URL scheme or credentials."""

    if value is None:
        return []
    if "://" in value or "@" in value:
        return [
            ValidationFinding(
                rule="I4",
                node_id=node_id,
                message=f"{field} must be a bare reference without an inline URL or "
                    f"credentials",
                code="I4.inline-reference",
                params={"field_name": str(field)},
            )
        ]
    return []


def _check_t3_escalations(schema: ProcessSchema) -> Iterator[ValidationFinding]:
    """T3: every modelled overdue reaction is well-formed and decidable.

    Fully additive -- a schema without escalation policies produces no
    findings:

    - T3a: the policy sits on an existing, *interactive* ACTIVITY with a
      resolvable target time (otherwise the due instant -- and thus every
      stage's trigger -- would be undefined).
    - T3b: at least one stage; offsets >= 0 and strictly ascending.
    - T3c: every stage rule is structurally well-formed (Z1-checked), free of
      node-referencing kinds (an escalation targets a role/unit, never a
      relative performer) and resolves to at least one possible agent
      (Z2-analog over the design-time over-approximation).
    """

    for node_id, policy in schema.escalation_policies.items():
        yield from _check_escalation_policy(schema, node_id, policy)


def _check_escalation_policy(
    schema: ProcessSchema, node_id: str, policy: EscalationPolicy
) -> Iterator[ValidationFinding]:
    """T3a-T3c for the escalation policy of one node.

    Parameters:
        schema: The schema that owns the policy.
        node_id: The node the policy is attached to (finding location).
        policy: The escalation policy to check.

    Returns:
        The T3 findings in check order: carrier node (T3a), then per stage its
        offset (T3b) followed by its target rule (Z1 findings, T3c).

    Edge cases:
        A policy on a missing or non-ACTIVITY node yields only
        ``T3.not-activity`` -- without an activity there is no due instant, so
        the remaining checks would only add noise. The stage checks stay
        interleaved per stage (offset, then target) so the finding order is
        stable for the client. A non-finite offset (NaN, +-inf) yields only
        ``T3.offset-not-finite`` for that stage -- no sign or ascending finding
        -- and does not become the reference for the next stage's ascending
        check; its target rule is still checked. An offset above
        ``MAX_TIME_SECONDS`` (100 years, the bound itself is accepted) yields
        ``T3.offset-too-large``; it still serves as the ascending reference.
    """

    fail = _finding_of("T3")

    node = schema.nodes.get(node_id)
    if node is None or node.type is not NodeType.ACTIVITY:
        yield fail(
            "escalation policy must sit on an ACTIVITY node (T3a)",
            node_id,
            code="T3.not-activity",
        )
        return
    binding = schema.service_bindings.get(node_id)
    if binding is not None and binding.automatic:
        yield fail(
            "an automatic activity cannot carry an escalation policy "
            "(incidents/retries cover machines; T3a)",
            node_id,
            code="T3.automatic",
        )
    if target_seconds(schema.time_constraints.get(node_id)) is None:
        yield fail(
            "escalation requires a resolvable target time on the node "
            "(target_lead_seconds or max_duration_seconds; T3a)",
            node_id,
            code="T3.no-target-time",
        )
    if not policy.stages:
        yield fail(
            "escalation policy needs at least one stage (T3b)",
            node_id,
            code="T3.no-stages",
        )
    previous: float | None = None
    for stage in policy.stages:
        # NaN compares false with everything (it would pass both checks below
        # and the sweep would never fire), an infinite offset never arrives.
        if not math.isfinite(stage.after_seconds):
            yield fail(
                "stage offset must be a finite number of seconds (T3b)",
                node_id,
                code="T3.offset-not-finite",
            )
            yield from _check_escalation_target(schema, node_id, stage.rule)
            continue
        if stage.after_seconds < 0:
            yield fail(
                "stage offset must be >= 0 seconds (T3b)",
                node_id,
                code="T3.negative-offset",
            )
        elif stage.after_seconds > MAX_TIME_SECONDS:
            # Same bound as T1: due instant + offset is computed as a
            # datetime and must stay representable.
            yield fail(
                f"stage offset must be <= {MAX_TIME_SECONDS:g} seconds "
                "(100 years; T3b)",
                node_id,
                code="T3.offset-too-large",
            )
        if previous is not None and stage.after_seconds <= previous:
            yield fail(
                "stage offsets must be strictly ascending (T3b)",
                node_id,
                code="T3.offsets-ascending",
            )
        previous = stage.after_seconds
        yield from _check_escalation_target(schema, node_id, stage.rule)


def _check_escalation_target(
    schema: ProcessSchema, node_id: str, rule: StaffRule
) -> Iterator[ValidationFinding]:
    """T3c for one escalation stage target: well-formed, no node refs, not empty.

    Parameters:
        schema: The schema whose org model resolves the rule.
        node_id: The node carrying the escalation policy (finding location).
        rule: The stage's target staff rule.

    Returns:
        The Z1 well-formedness findings of the rule, followed by at most one
        T3 finding: ``T3.node-ref-target`` or ``T3.nobody``.

    Edge cases:
        A rule with a node-referencing kind is not checked for emptiness: an
        escalation targets a role or unit, never a relative performer, so its
        agent set is meaningless here. ``_possible_agents`` returning ``None``
        (no static bound) does not count as empty -- emptiness must be proven.
    """

    yield from _check_staff_rule_node(schema, node_id, rule)
    fail = _finding_of("T3")
    if _contains_node_ref(rule):
        yield fail(
            "escalation targets must not use node-referencing staff "
            "rule kinds (T3c)",
            node_id,
            code="T3.node-ref-target",
        )
        return
    possible = _possible_agents(schema.org_model, rule)
    if possible is not None and not possible:
        yield fail(
            "escalation target cannot resolve to any agent in the "
            "org model (T3c)",
            node_id,
            code="T3.nobody",
        )


def _contains_node_ref(rule: StaffRule) -> bool:
    """True when a rule tree uses a node-referencing kind (forbidden in T3c)."""

    if rule.kind in STAFF_NODE_REF_KINDS:
        return True
    return any(_contains_node_ref(op) for op in rule.operands)


def _check_z2_resolvable(schema: ProcessSchema) -> Iterator[ValidationFinding]:
    """Z2: each staff rule can potentially resolve to at least one agent."""

    for node_id, rule in schema.staff_rules.items():
        possible = _possible_agents(schema.org_model, rule)
        if possible is not None and not possible:
            yield ValidationFinding(
                rule="Z2",
                node_id=node_id,
                message="staff rule cannot resolve to any agent in the org model",
                code="Z2.nobody",
                params={"step": node_name(schema, node_id)},
            )


def _possible_agents(org: OrgModel, rule: StaffRule) -> set[str] | None:
    """Over-approximation of the agents a rule could resolve to (for Z2).

    Returns ``None`` for the unbounded 'universe' (a NodePerformingAgent is
    bound to some agent at runtime, so it is always potentially non-empty,
    even against an empty org model). A concrete empty set means the rule is
    definitely unsatisfiable.

    EXCEPT: removing agents cannot add any, so the left operand's bound is
    always safe. It used to be the *whole* answer -- and an over-approximation
    can never prove emptiness, so ``EXCEPT(ROLE x, ROLE x)`` passed Z2, was
    released, and its step stood in nobody's worklist. When the right operand depends on the org
    model only, its runtime set is known exactly (:func:`_exact_agents`), and ``left − right`` is
    still a sound upper bound: nothing in that exact set can ever survive the subtraction. With a
    runtime leaf on the right (a performer reference) the removed set is unknown, and the bound
    stays at the left operand.

    An incomplete EXCEPT without any operand resolves to nobody at runtime, so
    its bound is the empty set, as for an OR without operands. Z1 reports what
    is missing; the callers besides Z2 ask without waiting for Z1, so every
    rule gets an answer here, however incomplete.

    Callers besides Z2 (N3 recipients, T3 stage targets, the licensing
    guard's ``_required_agent_ids``) only gain from the tighter bound -- it is
    still an over-approximation.

    The operands are combined one after the other
    (:class:`~procworks.model.StaffTermOrder`): the memory needed grows with
    the number of agents, not with operands times agents.

    :param org: the organisation the rule resolves against.
    :param rule: the rule, complete or not.
    :returns: a new set the caller may change, or ``None`` for the universe.
    """

    return _agent_bound(org, rule, StaffTermOrder(rule))


def _agent_bound(org: OrgModel, rule: StaffRule, order: StaffTermOrder) -> set[str] | None:
    """:func:`_possible_agents` for one term of a rule.

    :param org: the organisation the rule resolves against.
    :param rule: the term.
    :param order: the evaluation order of the whole rule.
    :returns: a new set, or ``None`` for the universe (also for an AND without
        operands: nothing restricts it).
    """

    if rule.kind is StaffRuleKind.ROLE:
        return {a.id for a in org.agents.values() if rule.ref in a.role_ids}
    if rule.kind is StaffRuleKind.ORG_UNIT:
        units = {rule.ref} | _descendant_units(org, rule.ref, rule.recursive)
        return {a.id for a in org.agents.values() if a.org_unit_id in units}
    if rule.kind is StaffRuleKind.AGENT:
        # A single named agent: the bound is exactly that agent (empty if the
        # agent is unknown, which also makes Z2 flag it as unsatisfiable).
        return {rule.ref} if rule.ref in org.agents else set()
    if rule.kind is StaffRuleKind.NODE_PERFORMING_AGENT:
        return None  # universe: resolved at runtime
    if rule.kind is StaffRuleKind.NODE_PERFORMING_AGENT_SUPERVISOR:
        # The resolved supervisor is always the manager of *some* org unit, so
        # the set of all org-unit managers is a safe (bounded) over-approximation.
        # An empty bound (no unit has a manager) means the rule can never resolve
        # -> Z2 rejects it; a bounded set also lets N3 check every recipient.
        return {
            u.manager_id for u in org.org_units.values() if u.manager_id is not None
        }
    if rule.kind is StaffRuleKind.AND:
        narrowed: set[str] | None = None  # the universe
        for operand in order.operands(rule):
            bound = _agent_bound(org, operand, order)
            if bound is not None:
                narrowed = bound if narrowed is None else narrowed & bound
        return narrowed
    if rule.kind is StaffRuleKind.OR:
        joined: set[str] = set()
        for operand in order.operands(rule):
            bound = _agent_bound(org, operand, order)
            if bound is None:
                return None  # union with the universe is the universe
            joined |= bound
        return joined
    # EXCEPT: upper bound is the left operand minus whatever the right operand
    # removes for certain (only known when the right side is exact).
    if not rule.operands:
        return set()
    if len(rule.operands) < 2:
        return _agent_bound(org, rule.operands[0], order)
    if order.right_first(rule):
        removed = _exact_agents(org, rule.operands[1], order)
        left = _agent_bound(org, rule.operands[0], order)
    else:
        left = _agent_bound(org, rule.operands[0], order)
        removed = _exact_agents(org, rule.operands[1], order)
    if left is None or removed is None:
        return left
    return left - removed


def _exact_agents(
    org: OrgModel, rule: StaffRule, order: StaffTermOrder
) -> set[str] | None:
    """The exact agent set a rule resolves to, if the org model alone decides it.

    ROLE, ORG_UNIT and AGENT, and any AND/OR/EXCEPT built only from them,
    resolve at runtime exactly as here (same formulas as
    ``assignment._resolve``, including its handling of operand-less
    combinations). As soon as a runtime leaf is involved
    (``NODE_PERFORMING_AGENT[_SUPERVISOR]``) the result depends on who performed
    an earlier step, and the answer is ``None`` -- "not statically known".

    Deputies and FUNCTIONAL escalation stages only ever *add* agents at runtime
    and are deliberately not part of this set; Z2 asks whether the rule itself
    can find anyone.

    :param org: the organisation the rule resolves against.
    :param rule: the term.
    :param order: the evaluation order of the whole rule; the operands are
        combined one after the other as in :func:`_agent_bound`.
    :returns: a new set, or ``None`` if a runtime leaf is involved -- also one
        that cannot change the set (a third operand of an EXCEPT).
    """

    if rule.kind in STAFF_NODE_REF_KINDS:
        return None
    if rule.kind in STAFF_LEAF_KINDS:
        return _agent_bound(org, rule, order)  # exact for the remaining leaf kinds
    if rule.kind is StaffRuleKind.EXCEPT:
        # Right side first when it is the larger one, see StaffTermOrder.
        places = sorted(range(len(rule.operands)), reverse=order.right_first(rule))
        sides: dict[int, set[str]] = {}
        for place in places:
            exact = _exact_agents(org, rule.operands[place], order)
            if exact is None:
                return None
            if place < 2:
                sides[place] = exact
        return sides.get(0, set()) - sides.get(1, set())
    result: set[str] | None = None
    for operand in order.operands(rule):
        exact = _exact_agents(org, operand, order)
        if exact is None:
            return None
        if result is None:
            result = exact
        elif rule.kind is StaffRuleKind.AND:
            result &= exact
        else:
            result |= exact
    return set() if result is None else result


def _descendant_units(org: OrgModel, unit_id: str | None, recursive: bool) -> set[str]:
    """The units below ``unit_id`` in the organisation's hierarchy.

    :param org: the organisation.
    :param unit_id: the unit to start from; itself part of the result only
        when the hierarchy contains a cycle through it.
    :param recursive: whether the rule covers the units below at all.
    :returns: the ids on every level below; empty without ``recursive`` or
        without a unit.
    """

    if not recursive or unit_id is None:
        return set()
    children: dict[str, list[str]] = {}
    for uid, unit in org.org_units.items():
        if unit.parent_id is not None:
            children.setdefault(unit.parent_id, []).append(uid)
    descendants: set[str] = set()
    frontier = [unit_id]
    while frontier:
        for uid in children.get(frontier.pop(), []):
            if uid not in descendants:
                descendants.add(uid)
                frontier.append(uid)
    return descendants


def _check_z3_backrefs(schema: ProcessSchema) -> Iterator[ValidationFinding]:
    """Z3: NodePerformingAgent refs must be guaranteed-executed before the node."""

    references = {
        node_id: refs
        for node_id, rule in schema.staff_rules.items()
        if (refs := _node_refs(rule))
    }
    if not references:
        return
    before = _must_executed_before(schema)
    for node_id, refs in references.items():
        for ref in sorted(refs):
            if not before.holds(node_id, ref):
                yield ValidationFinding(
                    rule="Z3",
                    node_id=node_id,
                    message=(
                        f"NodePerformingAgent('{ref}') is not guaranteed to run "
                        f"before this node on all paths"
                    ),
                    code="Z3.reference-not-before",
                    params={
                        "step": node_name(schema, node_id),
                        "ref": node_name(schema, ref),
                    },
                )


def _node_refs(rule: StaffRule) -> set[str]:
    if rule.kind in STAFF_NODE_REF_KINDS and rule.ref is not None:
        return {rule.ref}
    refs: set[str] = set()
    for operand in rule.operands:
        refs |= _node_refs(operand)
    return refs


# --- N1-N4: modelled e-mail notification ---------------------------------


def _check_mail(
    schema: ProcessSchema, structure: _Structure
) -> Iterator[ValidationFinding]:
    """Rule group N -- correctness of modelled e-mail notifications.

    Silent unless the org model carries addresses or a node carries a
    ``MailBinding`` (fully additive, like the temporal group). Enforces:

    * N1 -- every address in the org master data is well-formed;
    * N2 -- a mail binding sits on an ACTIVITY that carries a staff rule (BZR);
    * N3 -- for the binding's mode, *every* address that could ever be needed
      exists (per-agent: every possibly-eligible agent incl. deputies has an
      ``email``; group: every addressed role/unit has a ``mailbox``);
    * N4 -- every ``{element_id}`` placeholder in subject/body refers to an
      INSTANCE data element guaranteed written before the node.

    N3 is the correctness heart of the feature: because it runs before every
    commit -- and the API re-runs the whole validator for every schema that
    references a shared org model on each org edit -- a notification can never
    reach a state in which a possible recipient has no address.
    """

    yield from org_address_findings(schema.org_model)
    if not schema.mail_bindings:
        return
    # ``_must_written_before`` needs an intact control graph (like D1/D2); when
    # the structure is broken we still check placeholder existence/scope (N4) but
    # skip the "guaranteed written" part until the structure is fixed.
    before = None if structure.broken else structure.written_before
    for node_id, binding in schema.mail_bindings.items():
        yield from _check_mail_binding(schema, node_id, binding, before)


def org_address_findings(org: OrgModel) -> Iterator[ValidationFinding]:
    """N1: every address set in the org master data is syntactically valid.

    Checks agent e-mail addresses, then role mailboxes, then unit mailboxes,
    each in insertion order; ``None`` means "no address" and is never a
    finding. Shared with :func:`procworks.org.validate_org`, so a shared org
    model and a schema's own org data reject the same addresses with the same
    codes.

    Module-public (no leading underscore) because :mod:`procworks.org` uses
    it across the module boundary: renaming or changing it is an interface
    change between the two core modules. It is deliberately not part of the
    package API in ``procworks/__init__.py``.

    :param org: the org model whose addresses are checked.
    :returns: one ``N1`` finding per malformed address; empty when all are
        well-formed or none is set.
    """

    for agent in org.agents.values():
        if agent.email is not None and not is_valid_email(agent.email):
            yield ValidationFinding(
                rule="N1",
                message=f"agent '{agent.id}' has a malformed e-mail address",
                code="N1.agent-mail",
                params={"agent": str(agent.id)},
            )
    for role in org.roles.values():
        if role.mailbox is not None and not is_valid_email(role.mailbox):
            yield ValidationFinding(
                rule="N1",
                message=f"role '{role.id}' has a malformed group mailbox",
                code="N1.role-mail",
                params={"role": str(role.id)},
            )
    for unit in org.org_units.values():
        if unit.mailbox is not None and not is_valid_email(unit.mailbox):
            yield ValidationFinding(
                rule="N1",
                message=f"org unit '{unit.id}' has a malformed mailbox",
                code="N1.unit-mail",
                params={"unit": str(unit.id)},
            )


def _check_mail_binding(
    schema: ProcessSchema,
    node_id: str,
    binding: MailBinding,
    before: _SureBefore | None,
) -> Iterator[ValidationFinding]:
    """N2-N4 for a single mail binding."""

    # N2: the binding must sit on an ACTIVITY that has a staff rule -- only an
    # interactive step has an assignee to notify.
    node = schema.nodes.get(node_id)
    if node is None:
        yield ValidationFinding(
            rule="N2",
            node_id=node_id,
            message="mail binding on unknown node",
            code="N2.unknown-node",
        )
        return
    if node.type is not NodeType.ACTIVITY:
        yield ValidationFinding(
            rule="N2",
            node_id=node_id,
            message="mail notifications are only allowed on ACTIVITY nodes",
            code="N2.not-activity",
        )
        return
    rule = schema.staff_rules.get(node_id)
    if rule is None:
        yield ValidationFinding(
            rule="N2",
            node_id=node_id,
            message="mail notification requires a staff rule (BZR) on the node -- "
                "there is no assignee to address",
            code="N2.no-staff-rule",
        )
        return
    policy = schema.escalation_policies.get(node_id)
    functional_rules = [
        stage.rule
        for stage in (policy.stages if policy is not None else [])
        if stage.kind is EscalationKind.FUNCTIONAL
    ]
    yield from _check_n3_addresses(
        schema.org_model, node_id, binding, rule, extra_rules=functional_rules
    )
    yield from _check_n4_template(schema, node_id, binding, before)


def _check_n3_addresses(
    org: OrgModel,
    node_id: str,
    binding: MailBinding,
    rule: StaffRule,
    *,
    extra_rules: Sequence[StaffRule] = (),
) -> Iterator[ValidationFinding]:
    """N3: every address the binding could ever need is present in the org.

    ``extra_rules`` are additional *possible performer* sets beyond the staff
    rule -- today the FUNCTIONAL escalation stage targets (T3/E9): any stage
    may fire, so its agents are possible recipients of the task notification
    and must be addressable too.
    """

    if binding.mode is MailRecipientMode.TO_ELIGIBLE_AGENTS:
        yield from _check_n3_eligible_agents(org, node_id, binding, rule, extra_rules)
        return
    # TO_GROUP_MAILBOX: every addressed role/unit must carry a mailbox.
    yield from _check_n3_group_mailboxes(org, node_id, rule)


def _check_n3_eligible_agents(
    org: OrgModel,
    node_id: str,
    binding: MailBinding,
    rule: StaffRule,
    extra_rules: Sequence[StaffRule],
) -> Iterator[ValidationFinding]:
    """N3 for the per-agent mode: every possible recipient has an e-mail address.

    Parameters:
        org: The org model holding the agents and their addresses.
        node_id: The node that carries the mail binding (finding location).
        binding: The mail binding; ``include_deputies`` widens the recipients
            by the absence deputies of every possible performer.
        rule: The node's staff rule.
        extra_rules: Further possible performer sets (see
            :func:`_check_n3_addresses`).

    Returns:
        A single ``N3.not-static`` finding when the recipient set has no static
        bound; otherwise one ``N3.no-address`` finding per recipient without a
        usable address, sorted by agent id. Empty when everybody is reachable.
    """

    possible = _possible_recipients(org, rule, extra_rules)
    if possible is None:
        # The rule depends on a prior node's performer (universe); the
        # recipient set is not statically bounded, so we cannot guarantee
        # every recipient has an address. CbC therefore forbids per-agent
        # notification here (the group-mailbox mode stays available).
        yield ValidationFinding(
            rule="N3",
            node_id=node_id,
            message="recipient set is not statically determinable (the staff "
                "rule depends on a prior node's performer); a per-agent mail "
                "notification cannot be modelled here -- use a group mailbox",
            code="N3.not-static",
        )
        return
    recipients = _with_deputies(org, possible) if binding.include_deputies else possible
    for agent_id in sorted(recipients):
        agent = org.agents.get(agent_id)
        if agent is None or not (agent.email or "").strip():
            who = agent.name if agent is not None else agent_id
            yield ValidationFinding(
                rule="N3",
                node_id=node_id,
                message=f"possible assignee '{who}' has no e-mail address",
                code="N3.no-address",
                params={"agent": str(who)},
            )


def _possible_recipients(
    org: OrgModel, rule: StaffRule, extra_rules: Sequence[StaffRule]
) -> set[str] | None:
    """Over-approximate the agents a per-agent task notification may reach.

    Parameters:
        org: The org model the rules are evaluated against.
        rule: The node's staff rule.
        extra_rules: Further possible performer sets (e.g. FUNCTIONAL
            escalation stage targets).

    Returns:
        The union of :func:`_possible_agents` over ``rule`` and every extra
        rule, or ``None`` when ``rule`` itself has no static bound.

    Edge cases:
        An unbounded *extra* rule does not make the result unbounded; it is
        left out of the union and only the bounded sets are combined. This
        mirrors the long-standing N3 behaviour exactly -- changing it would
        change which models pass N3.
    """

    possible = _possible_agents(org, rule)
    for extra in extra_rules:
        extra_possible = _possible_agents(org, extra)
        if possible is not None and extra_possible is not None:
            possible = set(possible) | extra_possible
    return possible


def _check_n3_group_mailboxes(
    org: OrgModel, node_id: str, rule: StaffRule
) -> Iterator[ValidationFinding]:
    """N3 for the group-mailbox mode: every addressed role/unit has a mailbox.

    Parameters:
        org: The org model holding roles, units and their mailboxes.
        node_id: The node that carries the mail binding (finding location).
        rule: The node's staff rule; its ROLE/ORG_UNIT leaves are the groups.

    Returns:
        ``N3.no-group`` when the rule addresses no group at all, then one
        finding per group without a mailbox (in :func:`_group_refs` order),
        then ``N3.performer-no-mailbox`` when the rule also names a prior
        node's performer -- a single person has no group mailbox.
    """

    groups = _group_refs(rule)
    if not groups:
        yield ValidationFinding(
            rule="N3",
            node_id=node_id,
            message="staff rule addresses no role or org unit, so there is no group "
                "mailbox to notify",
            code="N3.no-group",
        )
    for kind, ref in groups:
        if kind is StaffRuleKind.ROLE:
            role = org.roles.get(ref)
            if role is None or not (role.mailbox or "").strip():
                yield ValidationFinding(
                    rule="N3",
                    node_id=node_id,
                    message=f"role '{ref}' has no group mailbox",
                    code="N3.role-no-mailbox",
                    params={"ref": str(ref)},
                )
        else:
            unit = org.org_units.get(ref)
            if unit is None or not (unit.mailbox or "").strip():
                yield ValidationFinding(
                    rule="N3",
                    node_id=node_id,
                    message=f"org unit '{ref}' has no mailbox",
                    code="N3.unit-no-mailbox",
                    params={"ref": str(ref)},
                )
    if _node_refs(rule):
        yield ValidationFinding(
            rule="N3",
            node_id=node_id,
            message="staff rule includes a prior-node performer, which has no group "
                "mailbox; use the per-agent mode for it",
            code="N3.performer-no-mailbox",
        )


def _check_n4_template(
    schema: ProcessSchema,
    node_id: str,
    binding: MailBinding,
    before: _SureBefore | None,
) -> Iterator[ValidationFinding]:
    """N4: every template placeholder resolves to an available INSTANCE element."""

    for field, text in (("subject", binding.subject), ("body", binding.body)):
        for ref in template_placeholders(text):
            element = schema.data_elements.get(ref)
            if element is None:
                yield ValidationFinding(
                    rule="N4",
                    node_id=node_id,
                    message=f"{field} placeholder '{{{ref}}}' refers to unknown data "
                        f"element '{ref}'",
                    code="N4.unknown-element",
                    params={"field_name": str(field), "ref": str(ref)},
                )
                continue
            if element.source is not DataSourceKind.INSTANCE:
                yield ValidationFinding(
                    rule="N4",
                    node_id=node_id,
                    message=f"{field} placeholder '{{{ref}}}' refers to a non-INSTANCE data "
                        f"element that is not available in the mail text",
                    code="N4.not-instance",
                    params={"field_name": str(field), "ref": str(ref)},
                )
                continue
            if before is not None and not before.holds(node_id, ref):
                yield ValidationFinding(
                    rule="N4",
                    node_id=node_id,
                    message=f"{field} placeholder '{{{ref}}}' is not guaranteed to be set "
                        f"when this task becomes ready",
                    code="N4.not-set",
                    params={"field_name": str(field), "ref": str(ref)},
                )


def _with_deputies(org: OrgModel, base: set[str]) -> set[str]:
    """Extend an agent set by deputies, following the chain transitively (N3).

    Mirrors the runtime resolution in :mod:`procworks.assignment`: whenever an
    agent is eligible, so is its deputy. Kept local so the validator stays
    self-contained (like ``_descendant_units``).
    """

    result = set(base)
    frontier = list(base)
    while frontier:
        agent = org.agents.get(frontier.pop())
        if agent is None or agent.deputy_id is None:
            continue
        if agent.deputy_id not in result:
            result.add(agent.deputy_id)
            frontier.append(agent.deputy_id)
    return result


def _group_refs(
    rule: StaffRule, *, positive: bool = True
) -> list[tuple[StaffRuleKind, str]]:
    """Collect the (kind, ref) of every role/unit the rule *positively* addresses.

    Group-mailbox notification targets named groups. An ``EXCEPT`` right operand
    subtracts agents, so those groups are *not* notified -- they are skipped.
    Duplicates are removed while preserving order.
    """

    refs: list[tuple[StaffRuleKind, str]] = []
    if rule.kind in (StaffRuleKind.ROLE, StaffRuleKind.ORG_UNIT) and rule.ref is not None:
        if positive:
            refs.append((rule.kind, rule.ref))
    elif rule.kind is StaffRuleKind.EXCEPT:
        if rule.operands:
            refs += _group_refs(rule.operands[0], positive=positive)
        for operand in rule.operands[1:]:
            refs += _group_refs(operand, positive=False)
    else:  # AND / OR
        for operand in rule.operands:
            refs += _group_refs(operand, positive=positive)
    seen: dict[tuple[StaffRuleKind, str], None] = {}
    for item in refs:
        seen.setdefault(item, None)
    return list(seen)


# --- H1-H4 / F1-F3: composition (sub- and follow-up processes) -----------


def _check_composition(
    schema: ProcessSchema, resolver: SchemaResolver | None, structure: _Structure
) -> Iterator[ValidationFinding]:
    """Run the cross-schema composition rules H1-H4 (sub-processes) and
    F1-F3 (follow-up processes)."""

    yield from _check_subprocesses(schema, resolver, structure)
    yield from _check_follow_ups(schema, resolver, structure)


def _check_subprocesses(
    schema: ProcessSchema, resolver: SchemaResolver | None, structure: _Structure
) -> Iterator[ValidationFinding]:
    # Computed once for all bindings; ``None`` on a structurally broken schema,
    # where the must-analysis carries no meaning (same guard as D1/D2).
    written_before = (
        None
        if not schema.sub_process_bindings or structure.broken
        else structure.written_before
    )

    # Every SUBPROCESS node must carry a binding, and every binding must point
    # at an existing SUBPROCESS node.
    for node in schema.nodes.values():
        if node.type is NodeType.SUBPROCESS and node.id not in schema.sub_process_bindings:
            yield ValidationFinding(
                rule="H1",
                node_id=node.id,
                message="SUBPROCESS node has no sub-process binding",
                code="H1.no-binding",
            )
    for node_id, binding in schema.sub_process_bindings.items():
        bound_node = schema.nodes.get(node_id)
        if bound_node is None or bound_node.type is not NodeType.SUBPROCESS:
            yield ValidationFinding(
                rule="H1",
                node_id=node_id,
                message="sub-process binding does not reference a SUBPROCESS node",
                code="H1.not-subprocess",
            )
            continue
        # H2 (local part): mapped parent elements must exist.
        for parent_eid in (*binding.input_mapping.values(), *binding.output_mapping.values()):
            if parent_eid not in schema.data_elements:
                yield ValidationFinding(
                    rule="H2",
                    node_id=node_id,
                    message=f"mapping references unknown parent data element '{parent_eid}'",
                    code="H2.unknown-parent-element",
                    params={"parent_element": str(parent_eid)},
                )
        # H2 (local part): a mapped INPUT is copied into the child when it
        # starts, so the parent element must already hold a value there. This
        # lives in the *resolver-free* part on purpose: it needs only parent-side
        # information, and an operation that runs without a resolver (delete_node
        # removing the writer, for instance) must not be able to break it behind
        # the composition rules' back.
        yield from _check_subprocess_inputs_supplied(schema, node_id, binding, written_before)
        if resolver is None:
            continue
        yield from _check_subprocess_target(schema, node_id, binding, resolver)

    if resolver is not None and _has_subprocess_cycle(schema, resolver):
        yield ValidationFinding(
            rule="H3",
            message="sub-process hierarchy is cyclic (a process cannot contain itself)",
            code="H3.cycle",
        )


def _check_subprocess_target(
    schema: ProcessSchema,
    node_id: str,
    binding: SubProcessBinding,
    resolver: SchemaResolver,
) -> Iterator[ValidationFinding]:
    target = resolver(binding.target_schema_id, binding.target_version)
    if target is None:
        yield ValidationFinding(
            rule="H1",
            node_id=node_id,
            message=f"sub-process target '{binding.target_schema_id}' "
                f"v{_whole_number_text(binding.target_version)} not found",
            code="H1.target-missing",
            params={
                "target": str(binding.target_schema_id),
                "version": _whole_number_text(binding.target_version),
            },
        )
        return
    if target.lifecycle_state is not LifecycleState.RELEASED:
        yield ValidationFinding(
            rule="H1",
            node_id=node_id,
            message=f"sub-process target '{binding.target_schema_id}' is "
                f"{target.lifecycle_state.value}, must be RELEASED",
            code="H1.target-not-released",
            params={
                "target": str(binding.target_schema_id),
                "state": str(target.lifecycle_state.value),
            },
        )
    # H2 (type conformance): each mapped target element must exist and match.
    mappings = (
        ("input", binding.input_mapping),
        ("output", binding.output_mapping),
    )
    for kind, mapping in mappings:
        for target_eid, parent_eid in mapping.items():
            target_el = target.data_elements.get(target_eid)
            parent_el = schema.data_elements.get(parent_eid)
            if target_el is None:
                yield ValidationFinding(
                    rule="H2",
                    node_id=node_id,
                    message=f"{kind} maps unknown target element '{target_eid}'",
                    code="H2.unknown-target-element",
                    params={"direction": str(kind), "target_element": str(target_eid)},
                )
                continue
            if parent_el is not None and target_el.data_type is not parent_el.data_type:
                yield ValidationFinding(
                    rule="H2",
                    node_id=node_id,
                    message=f"{kind} type mismatch: target '{target_eid}' is "
                        f"{target_el.data_type.value}, parent '{parent_eid}' is "
                        f"{parent_el.data_type.value}",
                    code="H2.type-mismatch",
                    params={
                        "direction": str(kind),
                        "target_element": str(target_eid),
                        "target_type": str(target_el.data_type.value),
                        "parent_element": str(parent_eid),
                        "parent_type": str(parent_el.data_type.value),
                    },
                )
    # H2 (data-passing soundness): a mapped OUTPUT is written back into the
    # parent and may be read downstream, so the child must guarantee to produce
    # it on every path. Otherwise the whole model would not be runnable.
    if binding.output_mapping:
        # A child with an edge into nowhere guarantees nothing: no case of it
        # is sure to reach its END (which may be the very node that is gone).
        guaranteed: set[str] = set()
        if not dangling_edge_findings(target):
            written, end_id = _must_written_before(target), target.end_node().id
            guaranteed = {eid for eid in binding.output_mapping if written.holds(end_id, eid)}
        for target_eid, parent_eid in binding.output_mapping.items():
            if target_eid in target.data_elements and target_eid not in guaranteed:
                yield ValidationFinding(
                    rule="H2",
                    node_id=node_id,
                    message=f"output '{target_eid}' is not written on every path of "
                        f"sub-process '{binding.target_schema_id}', so parent "
                        f"element '{parent_eid}' would be undefined",
                    code="H2.output-not-written",
                    params={
                        "target_element": str(target_eid),
                        "target": str(binding.target_schema_id),
                        "parent_element": str(parent_eid),
                    },
                )


def _check_subprocess_inputs_supplied(
    schema: ProcessSchema,
    node_id: str,
    binding: SubProcessBinding,
    written_before: _SureBefore | None,
) -> Iterator[ValidationFinding]:
    """H2 (parent side): every mapped input holds a value when the child starts.

    The mirror image of the output guarantee: the child must produce each mapped
    output on every path, and the parent must supply each mapped input before
    the call. Without this the child begins with a missing input and the failure
    surfaces at runtime inside a *different* schema than the one carrying the
    modelling mistake (H2 -- "Jeder Pflicht-Input des Sub-Prozesses
    ist aus einem geschriebenen Datenelement des Hauptprozesses versorgt").

    Needs only parent-side information, so it deliberately runs **without** a
    resolver: an operation that validates resolver-free (``delete_node``
    removing the writing step, say) must not be able to break it unnoticed.
    """

    if written_before is None or not binding.input_mapping:
        return
    for target_eid, parent_eid in sorted(binding.input_mapping.items()):
        parent_el = schema.data_elements.get(parent_eid)
        if parent_el is None or written_before.holds(node_id, parent_eid):
            continue  # unknown element is reported by the local existence check
        if _connector_supplied(parent_el):
            continue  # resolved by the connector, not by a process write
        yield ValidationFinding(
            rule="H2",
            node_id=node_id,
            message=f"input '{target_eid}' is mapped from parent element "
                f"'{parent_el.name}', which is not guaranteed to be written "
                f"on every path to this sub-process",
            code="H2.input-not-written",
            params={"target_element": str(target_eid), "parent_element": str(parent_el.name)},
        )


def _has_subprocess_cycle(schema: ProcessSchema, resolver: SchemaResolver) -> bool:
    """True if the transitive sub-process call graph leads back to ``schema``."""

    visited: set[tuple[str, int | None]] = set()

    def visit(target_id: str, version: int | None) -> bool:
        if target_id == schema.id:
            return True
        if (target_id, version) in visited:
            return False
        visited.add((target_id, version))
        target = resolver(target_id, version)
        if target is None:
            return False
        for binding in target.sub_process_bindings.values():
            if visit(binding.target_schema_id, binding.target_version):
                return True
        return False

    return any(
        visit(b.target_schema_id, b.target_version)
        for b in schema.sub_process_bindings.values()
    )


def _check_follow_up_condition(
    schema: ProcessSchema, link_id: str, condition: str | None, structure: _Structure
) -> Iterator[ValidationFinding]:
    """F4: a CONDITIONAL follow-up's predicate is parseable and only reads
    existing data elements.

    :param schema: the model whose data elements the condition may read.
    :param link_id: id of the follow-up link, named in every finding.
    :param condition: the condition as written; ``None`` or blank is the
        finding ``F4.no-condition``.
    :param structure: what K1-K3 and D1 determined for the model.
    :returns: the findings, empty when the condition is in order. A condition
        the evaluator refuses is one ``F4.invalid-condition`` whose ``params``
        carry the technical ``error``, the evaluator's stable ``reason``
        (``syntax``, ``too-long``, ``too-deep``) and, where a limit was
        exceeded, that ``limit`` -- so a client words length and nesting
        itself instead of showing the technical text.
    """

    if condition is None or not condition.strip():
        yield ValidationFinding(
            rule="F4",
            message=f"conditional follow-up '{link_id}' has no condition",
            code="F4.no-condition",
            params={"link": str(link_id)},
        )
        return
    try:
        names = referenced_names(condition)
    except ConditionError as exc:
        params = {"link": str(link_id), "error": str(exc), "reason": exc.reason}
        if exc.limit is not None:
            params["limit"] = str(exc.limit)
        yield ValidationFinding(
            rule="F4",
            message=f"follow-up '{link_id}' has an invalid condition: {exc}",
            code="F4.invalid-condition",
            params=params,
        )
        return
    unknown = False
    for name in sorted(names):
        if name not in schema.data_elements:
            unknown = True
            yield ValidationFinding(
                rule="F4",
                message=f"follow-up '{link_id}' condition references unknown data "
                    f"element '{name}'",
                code="F4.unknown-element",
                params={"link": str(link_id), "element": str(name)},
            )
    if unknown or structure.broken:
        return

    # F4 (evaluability): the predicate runs when the instance *finishes*, so
    # every element it reads must be written on **every** path to END. An
    # unwritten one makes the evaluator raise -- and because that happens while
    # completing the final activity, the instance can then never be completed at
    # all (the same dead end K1 produced, reached by a different route). This is
    # the coupling that makes "die Auswertung beim Instanzabschluss ist
    # garantiert definiert" (F4) actually true.
    end_id = schema.end_node().id
    for name in sorted(names):
        element = schema.data_elements[name]
        if structure.written_before.holds(end_id, name) or _connector_supplied(element):
            continue
        yield ValidationFinding(
            rule="F4",
            message=f"follow-up '{link_id}' condition reads '{element.name}', which "
                f"is not written on every path to the end of the process",
            code="F4.condition-not-written",
            params={"link": str(link_id), "element": str(element.name)},
        )


def _check_follow_ups(
    schema: ProcessSchema, resolver: SchemaResolver | None, structure: _Structure
) -> Iterator[ValidationFinding]:
    """Follow-up rules F1, F2 and F4 for every follow-up link of ``schema``.

    Parameters:
        schema: The schema whose ``follow_up_links`` are checked.
        resolver: Looks up the follow-up target schema. ``None`` means no
            cross-schema context is available (e.g. a plain edit operation).
        structure: What K1-K3 and D1 determined for ``schema``.

    Returns:
        The findings of all links, link by link in ``follow_up_links`` order;
        within a link the local checks come first, then the target checks.

    Edge cases:
        Without a resolver only the local part runs (F2 source existence, F4);
        the target-dependent part (F1, F2 type conformance) needs the foreign
        schema and is therefore skipped -- it is never weakened to a guess.
    """

    for link in schema.follow_up_links:
        yield from _check_follow_up_local(schema, link, structure)
        if resolver is None:
            continue
        yield from _check_follow_up_target(schema, link, resolver)


def _check_follow_up_local(
    schema: ProcessSchema, link: FollowUpLink, structure: _Structure
) -> Iterator[ValidationFinding]:
    """The resolver-independent follow-up checks of one link (F2 local, F4).

    Kept apart from :func:`_check_follow_up_target` because these checks must
    run on *every* validation, including the resolver-less ones of ordinary
    edit operations -- they must never end up behind the resolver gate.

    Parameters:
        schema: The schema that owns ``link``.
        link: The follow-up link to check.
        structure: What K1-K3 and D1 determined for ``schema``.

    Returns:
        F2 findings for every mapped source element that does not exist (in
        mapping order), followed by the F4 findings of a CONDITIONAL trigger,
        or -- for an ON_COMPLETE trigger -- ``F4.condition-ignored`` (params
        ``link`` and ``target``) when the link carries a non-blank condition
        the runtime would never read. One finding per such link.
        Empty when the link is locally sound.
    """

    # F2 (local part): mapped source elements must exist.
    for source_eid in link.handover_mapping.values():
        if source_eid not in schema.data_elements:
            yield ValidationFinding(
                rule="F2",
                message=f"follow-up '{link.id}' handover references unknown source "
                    f"element '{source_eid}'",
                code="F2.unknown-source",
                params={"link": str(link.id), "source_element": str(source_eid)},
            )
    # F4: a CONDITIONAL trigger needs a well-formed condition that only
    # reads existing data elements (so it can be evaluated deterministically
    # against an instance's data values at runtime).
    if link.trigger is FollowUpTrigger.CONDITIONAL:
        yield from _check_follow_up_condition(
            schema, link.id, link.condition, structure
        )
    # F4 (the other way round): an ON_COMPLETE link always starts, the runtime
    # never reads its condition. A condition there was neither checked nor
    # evaluated -- a meaningless expression a reader takes for a rule. An
    # empty one (blank text) is no expression and stays allowed.
    # ``params`` name the link and its target schema id, so a model with
    # several such links shows which one is meant (the client words the
    # target by name). Both are stable for a link -- no display name, which
    # could be renamed and would make an old finding look new.
    elif link.condition is not None and link.condition.strip():
        yield ValidationFinding(
            rule="F4",
            message=f"follow-up '{link.id}' starts on every completion; its "
                "condition is never evaluated (use the trigger CONDITIONAL)",
            code="F4.condition-ignored",
            params={"link": str(link.id), "target": str(link.target_schema_id)},
        )


def _check_follow_up_target(
    schema: ProcessSchema, link: FollowUpLink, resolver: SchemaResolver
) -> Iterator[ValidationFinding]:
    """The target-dependent follow-up checks of one link (F1, F2 types).

    Parameters:
        schema: The schema that owns ``link`` (supplies the source elements).
        link: The follow-up link to check.
        resolver: Resolves the link's target schema reference.

    Returns:
        F1 findings about the target's existence and lifecycle state, followed
        by the F2 type-conformance findings of the handover mapping.

    Edge cases:
        An unresolvable target yields only ``F1.no-released-version``: without
        a target there are no target elements to compare against. A target
        that exists but is not RELEASED is reported *and* still type-checked,
        so the modeller sees every problem of the link at once.
    """

    target = resolver(link.target_schema_id, link.target_version)
    if target is None:
        yield ValidationFinding(
            rule="F1",
            message=f"follow-up target '{link.target_schema_id}' has no "
                f"matching released version",
            code="F1.no-released-version",
            params={"target": str(link.target_schema_id)},
        )
        return
    if target.lifecycle_state is not LifecycleState.RELEASED:
        yield ValidationFinding(
            rule="F1",
            message=f"follow-up target '{link.target_schema_id}' is "
                f"{target.lifecycle_state.value}, must be RELEASED",
            code="F1.not-released",
            params={
                "target": str(link.target_schema_id),
                "state": str(target.lifecycle_state.value),
            },
        )
    yield from _check_follow_up_handover_types(schema, link, target)


def _check_follow_up_handover_types(
    schema: ProcessSchema, link: FollowUpLink, target: ProcessSchema
) -> Iterator[ValidationFinding]:
    """F2 (type conformance): each mapped target start element must match.

    Parameters:
        schema: The source schema (owner of ``link``).
        link: The follow-up link whose ``handover_mapping`` is checked.
        target: The resolved follow-up target schema.

    Returns:
        One finding per mapping entry whose target element is unknown or whose
        type differs from the source element's, in mapping order.

    Edge cases:
        An unknown *source* element is not reported here -- the local F2 part
        (:func:`_check_follow_up_local`) already did, so it is skipped silently
        instead of being reported twice.
    """

    for target_eid, source_eid in link.handover_mapping.items():
        target_el = target.data_elements.get(target_eid)
        source_el = schema.data_elements.get(source_eid)
        if target_el is None:
            yield ValidationFinding(
                rule="F2",
                message=f"follow-up '{link.id}' handover maps unknown target "
                    f"element '{target_eid}'",
                code="F2.unknown-target",
                params={"link": str(link.id), "target_element": str(target_eid)},
            )
            continue
        if source_el is not None and target_el.data_type is not source_el.data_type:
            yield ValidationFinding(
                rule="F2",
                message=f"follow-up '{link.id}' type mismatch: target "
                    f"'{target_eid}' is {target_el.data_type.value}, source "
                    f"'{source_eid}' is {source_el.data_type.value}",
                code="F2.type-mismatch",
                params={
                    "link": str(link.id),
                    "target_element": str(target_eid),
                    "target_type": str(target_el.data_type.value),
                    "source_element": str(source_eid),
                    "source_type": str(source_el.data_type.value),
                },
            )


# --- T1-T2: temporal perspective (roadmap E5, additive) ------------------


def _check_temporal(
    schema: ProcessSchema, structure: _Structure
) -> Iterator[ValidationFinding]:
    """Static time-consistency rules T1 (well-formed) and T2 (critical path).

    These rules only fire when the schema carries temporal annotations
    (``time_constraints`` and/or ``deadline_seconds``); a model without time
    data produces no findings, so the check is fully additive.

    * T1: every annotated duration and the deadline are finite, non-negative
      and refer to an existing node. A non-finite value (NaN compares false
      with everything, so it would pass the sign check and poison the T2 sum)
      is reported once with its own code instead of the sign finding.
      Every value is also bounded above by ``MAX_TIME_SECONDS`` (100 years,
      inclusive; ``T1.*-too-large``): the runtime computes due instants as
      ``datetime + timedelta``, and a larger value is not representable.
    * T2: the critical path (longest accumulated duration from START to END)
      must not exceed the schema deadline, however often a loop may repeat.
      Parallel/alternative branches are treated by their longest branch
      (worst case), so the bound is sound.
    """

    if not schema.time_constraints and schema.deadline_seconds is None:
        return

    clean = True
    for finding in _check_time_annotations(schema):
        clean = False
        yield finding

    # T2: the critical path must fit the deadline (only when a deadline exists
    # and the annotations so far are well-formed).
    if schema.deadline_seconds is not None and clean:
        critical = _critical_path_seconds(schema, structure)
        if critical is not None and critical > schema.deadline_seconds:
            # A path no float can hold is named by the largest one: the client
            # shows this value as a number.
            critical = min(critical, sys.float_info.max)
            yield ValidationFinding(
                rule="T2",
                message=(
                    f"critical path of {critical:g}s exceeds the deadline of "
                    f"{schema.deadline_seconds:g}s"
                ),
                code="T2.deadline",
                params={
                    "critical": f"{critical:g}",
                    "deadline": f"{schema.deadline_seconds:g}",
                },
            )


def _check_time_annotations(schema: ProcessSchema) -> Iterator[ValidationFinding]:
    """T1: the deadline and every annotated time are usable (see :func:`_check_temporal`).

    :param schema: the schema to check.
    :returns: the findings on the deadline, then per annotated node those on
        its duration and its target time, in the order of the schema.
    """

    if schema.deadline_seconds is not None and not math.isfinite(schema.deadline_seconds):
        yield ValidationFinding(
            rule="T1",
            message=f"deadline_seconds must be a finite number, got {schema.deadline_seconds}",
            code="T1.deadline-not-finite",
            params={"value": str(schema.deadline_seconds)},
        )
    elif schema.deadline_seconds is not None and schema.deadline_seconds < 0:
        yield ValidationFinding(
            rule="T1",
            message=f"deadline_seconds must be >= 0, got {schema.deadline_seconds}",
            code="T1.negative-deadline",
            params={"value": str(schema.deadline_seconds)},
        )
    elif schema.deadline_seconds is not None and schema.deadline_seconds > MAX_TIME_SECONDS:
        yield ValidationFinding(
            rule="T1",
            message=f"deadline_seconds must be <= {MAX_TIME_SECONDS:g} (100 years), "
                f"got {schema.deadline_seconds}",
            code="T1.deadline-too-large",
            params={"value": str(schema.deadline_seconds)},
        )
    for node_id, constraint in schema.time_constraints.items():
        if node_id not in schema.nodes:
            yield ValidationFinding(
                rule="T1",
                message=f"time constraint references unknown node '{node_id}'",
                node_id=node_id,
                code="T1.unknown-node",
                params={"node": str(node_id)},
            )
            continue
        duration = constraint.max_duration_seconds
        if duration is not None and not math.isfinite(duration):
            yield ValidationFinding(
                rule="T1",
                message=f"max_duration_seconds of '{node_id}' must be a finite number, "
                    f"got {duration}",
                node_id=node_id,
                code="T1.duration-not-finite",
                params={"node": str(node_id), "value": str(duration)},
            )
        elif duration is not None and duration < 0:
            yield ValidationFinding(
                rule="T1",
                message=f"max_duration_seconds of '{node_id}' must be >= 0, "
                    f"got {duration}",
                node_id=node_id,
                code="T1.negative-duration",
                params={"node": str(node_id), "value": str(duration)},
            )
        elif duration is not None and duration > MAX_TIME_SECONDS:
            yield ValidationFinding(
                rule="T1",
                message=f"max_duration_seconds of '{node_id}' must be <= "
                    f"{MAX_TIME_SECONDS:g} (100 years), got {duration}",
                node_id=node_id,
                code="T1.duration-too-large",
                params={"node": str(node_id), "value": str(duration)},
            )
        lead = constraint.target_lead_seconds
        if lead is not None and not math.isfinite(lead):
            yield ValidationFinding(
                rule="T1",
                message=f"target_lead_seconds of '{node_id}' must be a finite number, "
                    f"got {lead}",
                node_id=node_id,
                code="T1.lead-not-finite",
                params={"node": str(node_id), "value": str(lead)},
            )
        elif lead is not None and lead < 0:
            yield ValidationFinding(
                rule="T1",
                message=f"target_lead_seconds of '{node_id}' must be >= 0, "
                    f"got {lead}",
                node_id=node_id,
                code="T1.negative-lead",
                params={"node": str(node_id), "value": str(lead)},
            )
        elif lead is not None and lead > MAX_TIME_SECONDS:
            yield ValidationFinding(
                rule="T1",
                message=f"target_lead_seconds of '{node_id}' must be <= "
                    f"{MAX_TIME_SECONDS:g} (100 years), got {lead}",
                node_id=node_id,
                code="T1.lead-too-large",
                params={"node": str(node_id), "value": str(lead)},
            )


def _critical_path_seconds(
    schema: ProcessSchema, structure: _Structure
) -> float | None:
    """Longest accumulated max-duration from START to END, or ``None``.

    Returns ``None`` if the control graph is not a well-formed DAG (e.g. during
    incremental construction); the structural rules cover those cases instead.

    Loop-aware (stage S3): a loop whose decision carries ``max_iterations``
    charges its body ``max_iterations`` times -- the extra passes are folded
    into the LOOP_END's duration (:func:`_loop_time_extras`), so the plain
    one-pass DAG walk below stays correct. A loop without the bound keeps the
    documented one-pass approximation (a deadline over such a loop is a
    promise for the run without repetition).
    """

    nodes = schema.nodes
    if not nodes:
        return None
    indegree: dict[str, int] = {nid: 0 for nid in nodes}
    succ: dict[str, list[str]] = {nid: [] for nid in nodes}
    for edge in schema.edges:
        # T2 stays a control-flow bound: SYNC waits (K4) are deliberately not
        # charged (conservative approximation, documented).
        if edge.type is not EdgeType.CONTROL:
            continue
        if edge.source in nodes and edge.target in nodes:
            succ[edge.source].append(edge.target)
            indegree[edge.target] += 1

    extras = _loop_time_extras(schema, structure)
    complete: dict[str, float] = {}
    queue: deque[str] = deque(nid for nid, deg in indegree.items() if deg == 0)
    visited = 0
    while queue:
        current = queue.popleft()
        visited += 1
        complete[current] = complete.get(current, 0.0) + _node_duration(
            schema, current, extras
        )
        for target in succ[current]:
            complete[target] = max(complete.get(target, 0.0), complete[current])
            indegree[target] -= 1
            if indegree[target] == 0:
                queue.append(target)
    if visited != len(nodes):  # a cycle -> not a DAG, leave to structural rules
        return None
    return max(complete.values(), default=0.0)


def _loop_time_extras(
    schema: ProcessSchema, structure: _Structure
) -> dict[str, float]:
    """Extra seconds charged to each LOOP_END for its bounded repetitions (T2).

    For every loop whose decision carries ``max_iterations`` = m, the longest
    internal path through the block (LOOP_START to LOOP_END) is charged
    ``(m - 1)`` additional times onto the LOOP_END. Blocks are processed
    innermost-first (smaller bodies first), so a nested bounded loop's extra
    is already part of the enclosing block's internal path and multiplies
    correctly. Loops without the bound contribute nothing (one-pass
    approximation preserved). The bound has no upper limit in the model, so
    the product is taken by :func:`_repeated_seconds`, which never fails.
    """

    blocks: list[tuple[int, str, str, int]] = []
    for nid, node in schema.nodes.items():
        if node.type is not NodeType.LOOP_START:
            continue
        try:
            end_id, body_size = structure.blocks.loop(nid)
        except ValueError:
            continue  # unpaired start -> K6a reports it, no time charge
        decision = schema.loop_decisions.get(end_id)
        if decision is None or decision.max_iterations is None:
            continue
        if decision.max_iterations < 2:
            continue  # ill-formed bound -> K6b reports it, no time charge
        blocks.append((body_size, nid, end_id, decision.max_iterations))

    extras: dict[str, float] = {}
    durations = {
        nid: _node_duration(schema, nid, extras) for nid in schema.time_constraints
    }
    for _, start_id, end_id, rounds in sorted(blocks, key=lambda b: b[0]):
        once = structure.blocks.longest_through(start_id, durations)
        extras[end_id] = extras.get(end_id, 0.0) + _repeated_seconds(rounds - 1, once)
        durations[end_id] = _node_duration(schema, end_id, extras)
    return extras


def _repeated_seconds(times: int, seconds: float) -> float:
    """``times * seconds``, whatever the size of ``times``.

    The one product of a modelled count and a modelled time. A whole number
    has no upper limit in the model, a float does, and Python refuses to
    multiply the two when the number does not fit -- even by 0 seconds. Such a
    product is taken exactly instead.

    :param times: how often the time is spent, at least 0.
    :param seconds: the time, never negative.
    :returns: the product; ``inf`` when no float can hold it. That is above
        every deadline, which is all T2 asks.
    """

    try:
        return times * seconds
    except OverflowError:  # ``times`` alone is beyond the range of a float
        pass
    try:
        return float(times * Fraction(seconds))
    except OverflowError:  # and so is the product, or ``seconds`` is ``inf``
        return math.inf


def _node_duration(
    schema: ProcessSchema, node_id: str, extras: dict[str, float]
) -> float:
    """Anrechenbare Dauer eines Knotens für T2 (Sekunden).

    Die Soll-Dauer ``max_duration_seconds`` seiner Zeitannotation (0, wenn es
    keine gibt) plus der Zuschlag aus ``extras`` für begrenzte Wiederholungen
    (nur LOOP_END-Knoten tragen einen, :func:`_loop_time_extras`). Gemeinsam
    genutzt von :func:`_critical_path_seconds` und :func:`_loop_time_extras`.

    Parameter:
        schema: Das Schema mit den Zeitannotationen.
        node_id: Der Knoten, dessen Dauer gesucht ist.
        extras: Bisher berechnete Schleifenzuschläge. :func:`_loop_time_extras`
            reicht hier sein **noch wachsendes** Dict herein -- so zählt eine
            innere, schon verrechnete Schleife im Pfad der äußeren mit.

    Rückgabe:
        Die Dauer in Sekunden, nie negativ bei wohlgeformten Annotationen (T1).
    """

    constraint = schema.time_constraints.get(node_id)
    base = 0.0
    if constraint is not None and constraint.max_duration_seconds is not None:
        base = constraint.max_duration_seconds
    return base + extras.get(node_id, 0.0)
