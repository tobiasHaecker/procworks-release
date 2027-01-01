# SPDX-License-Identifier: BUSL-1.1
"""Meta-model (Pydantic) for the block-structured process schema.

It defines Node, ControlEdge and the
versioned ProcessSchema with a lifecycle state, the data-flow layer
(DataElement, DataAccess) used by the data-flow rules D1-D4, and the resource
layer (OrgModel, StaffRule, ServiceBinding) used by the resource rules Z1-Z4.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from datetime import date, datetime
from enum import StrEnum
from typing import Protocol
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, PrivateAttr


class NodeType(StrEnum):
    """Node types of the block-structured control graph."""

    START = "START"
    END = "END"
    ACTIVITY = "ACTIVITY"
    AND_SPLIT = "AND_SPLIT"
    AND_JOIN = "AND_JOIN"
    XOR_SPLIT = "XOR_SPLIT"
    XOR_JOIN = "XOR_JOIN"
    SUBPROCESS = "SUBPROCESS"
    LOOP_START = "LOOP_START"
    LOOP_END = "LOOP_END"


#: Gateway node types that open a block.
SPLIT_TYPES = frozenset({NodeType.AND_SPLIT, NodeType.XOR_SPLIT})
#: Gateway node types that close a block.
JOIN_TYPES = frozenset({NodeType.AND_JOIN, NodeType.XOR_JOIN})
#: Matching split -> join pairs (K1).
SPLIT_JOIN_PAIR = {
    NodeType.AND_SPLIT: NodeType.AND_JOIN,
    NodeType.XOR_SPLIT: NodeType.XOR_JOIN,
}
#: Loop block delimiters (K6). Deliberately NOT in SPLIT/JOIN_TYPES: for every
#: structural algorithm a loop node is an ordinary serial node (in=1/out=1) --
#: only the K6 rules and the engine's iteration reset know its special role.
#: The loop-back edge is *not stored* (derivable from the K6 pairing), so the
#: persisted control graph stays acyclic and every DAG-based analysis (D1, Z3,
#: T2, layout, reachability) remains valid: REPEAT-UNTIL runs the body at
#: least once, so "written on every path before X" holds at runtime too.
LOOP_TYPES = frozenset({NodeType.LOOP_START, NodeType.LOOP_END})


class EdgeType(StrEnum):
    """Edge types (ADEPT): normal flow and cross-branch synchronisation.

    ``CONTROL`` is the ordinary flow edge every structural rule reasons
    about. ``SYNC`` (K4) is an *ordering-only* constraint between activities
    of different AND branches: the target additionally waits until the source
    is resolved (completed **or** deselected) -- it never routes tokens, never
    counts towards node degrees, block structure, data-flow guarantees or the
    critical path (conservative), and only the engine's wait logic and the K4
    rule know it. A LOOP type stays deliberately absent: the loop-back edge
    is derived from the K6 pairing and never stored.
    """

    CONTROL = "CONTROL"
    SYNC = "SYNC"


class ValueClass(StrEnum):
    """Value-adding classification of an activity (Section 8.4.1, roadmap E3).

    A purely analytical, optional annotation used by the monitoring/leistungs
    sicht to highlight the share of non-value-adding steps. It carries no
    correctness weight (Stufe A/B unaffected).
    """

    VALUE_ADDING = "VALUE_ADDING"
    BUSINESS_NECESSARY = "BUSINESS_NECESSARY"
    NON_VALUE_ADDING = "NON_VALUE_ADDING"


class LifecycleState(StrEnum):
    """Schema lifecycle states (Section 4.1)."""

    ENTWURF = "ENTWURF"
    REVIEW = "REVIEW"
    RELEASED = "RELEASED"
    DEPRECATED = "DEPRECATED"
    ARCHIVED = "ARCHIVED"


class DataType(StrEnum):
    """Data element value types (Section 3.2)."""

    INTEGER = "INTEGER"
    FLOAT = "FLOAT"
    #: A monetary amount: a number with at most two decimal places.
    #: Carried as a JSON number like FLOAT --
    #: integrations and storage stay unchanged -- but D3 rejects a third
    #: decimal instead of letting a rounding error through, and the client
    #: always shows two places ("1.234,50").
    DECIMAL = "DECIMAL"
    STRING = "STRING"
    DATE = "DATE"
    BOOLEAN = "BOOLEAN"
    URI = "URI"


class AccessMode(StrEnum):
    """Direction of a data access between an activity and a data element."""

    READ = "READ"
    WRITE = "WRITE"
    READ_WRITE = "READ_WRITE"


class DataSourceKind(StrEnum):
    """Where a data element is stored (Section 9.1).

    ``INSTANCE`` values live in the process instance; ``EXTERNAL`` values are
    resolved through a connector against a central database/application.
    """

    INSTANCE = "INSTANCE"
    EXTERNAL = "EXTERNAL"


class ConnectorKind(StrEnum):
    """The external system a connector talks to (Section 9.2).

    ``CUSTOM`` is the open connector SPI for further systems (REST/files/...).
    """

    MS_SQL = "MS_SQL"
    MYSQL = "MYSQL"
    DYNAMICS_365 = "DYNAMICS_365"
    SAP = "SAP"
    CUSTOM = "CUSTOM"


class ExternalBinding(BaseModel):
    """Binds an EXTERNAL data element to a connector entity (Section 9.1).

    ``connector_id`` selects a registered connector, ``entity`` names the
    business object (table/entity/BAPI), and ``key_element_id`` references the
    INSTANCE data element whose value is the lookup key. The key is passed as a
    parameter at access time -- never concatenated into a query (no injection).
    """

    connector_id: str
    entity: str
    key_element_id: str


class FilterOperator(StrEnum):
    """Comparison operator of a structured SQL-select filter (rule C5).

    A closed whitelist so a filter never carries free-form SQL. Ordering
    operators only apply to ordered types (checked by C5); ``IN`` matches set
    membership; ``LIKE`` matches string patterns.
    """

    EQ = "EQ"
    NE = "NE"
    LT = "LT"
    LE = "LE"
    GT = "GT"
    GE = "GE"
    LIKE = "LIKE"
    IN = "IN"


class AggregateKind(StrEnum):
    """Aggregate applied to the projected column of a scalar select (rule C4).

    ``NONE`` projects the column itself; the others always yield exactly one row
    (which is what makes ``AGGREGATE`` a cardinality guarantee, C6). The result
    type is derived by :func:`aggregate_result_type`.
    """

    NONE = "NONE"
    COUNT = "COUNT"
    SUM = "SUM"
    MIN = "MIN"
    MAX = "MAX"
    AVG = "AVG"


class Cardinality(StrEnum):
    """How a scalar select guarantees at most one result row (rule C6).

    ``KEY_UNIQUE``: an equality filter on the declared unique column.
    ``AGGREGATE``: the projection is an aggregate (always one row).
    ``FIRST_ORDERED``: ``ORDER BY ... LIMIT 1`` over a non-empty ordering.
    """

    KEY_UNIQUE = "KEY_UNIQUE"
    AGGREGATE = "AGGREGATE"
    FIRST_ORDERED = "FIRST_ORDERED"


class QueryFilter(BaseModel):
    """A structured ``WHERE`` condition of a scalar select (rule C5).

    ``column`` is the (whitelisted) filter column, ``column_type`` its declared
    type, ``operator`` a member of the closed :class:`FilterOperator` whitelist
    and ``key_element_id`` the INSTANCE data element whose value is bound as a
    parameter at access time (never concatenated -- no injection surface).
    """

    column: str
    column_type: DataType
    operator: FilterOperator
    key_element_id: str


class OrderBy(BaseModel):
    """One ``ORDER BY`` term of a ``FIRST_ORDERED`` scalar select (rule C6)."""

    column: str
    descending: bool = False


class SqlSelectBinding(BaseModel):
    """A structured, type- and cardinality-safe scalar SQL binding.

    A ``select``-bound EXTERNAL data element resolves to a single, typed scalar
    compiled from this specification (never free-form SQL). ``column`` is the one
    projected column (or the aggregate's argument), ``column_type`` its declared
    type; the effective result type is :func:`aggregate_result_type` and must
    equal the element's type (C4). ``filters`` supply parameterized ``WHERE``
    conditions (C5); ``cardinality`` picks the guarantee that at most one row is
    returned (C6): ``KEY_UNIQUE`` requires an equality filter on ``unique_column``,
    ``AGGREGATE`` an aggregate, ``FIRST_ORDERED`` a non-empty ``order_by``.
    """

    connector_id: str
    entity: str
    column: str
    column_type: DataType
    aggregate: AggregateKind = AggregateKind.NONE
    filters: list[QueryFilter] = Field(default_factory=list)
    cardinality: Cardinality = Cardinality.KEY_UNIQUE
    order_by: list[OrderBy] = Field(default_factory=list)
    unique_column: str = ""


def aggregate_result_type(aggregate: AggregateKind, column_type: DataType) -> DataType:
    """Return the result type a projection yields under ``aggregate`` (C4).

    ``COUNT`` always yields an INTEGER, ``AVG`` always a FLOAT; ``SUM``/``MIN``/
    ``MAX`` and the non-aggregated projection keep the column's own type.
    """

    if aggregate is AggregateKind.COUNT:
        return DataType.INTEGER
    if aggregate is AggregateKind.AVG:
        return DataType.FLOAT
    return column_type


class SqlWriteBinding(BaseModel):
    """A structured, type-safe scalar SQL write-back binding (Q4).

    Symmetric to :class:`SqlSelectBinding`: when the bound EXTERNAL element is
    written by an activity, the produced scalar is post-flushed as a single,
    parameterized ``UPDATE <entity> SET <column> = :val WHERE ...``. ``column``
    is the target column, ``column_type`` its declared type (must equal the
    element's type, C7); ``filters`` locate the row (C8). To make the write
    address **exactly one** row (C9), a write always uses the KEY_UNIQUE
    guarantee: an equality filter on the declared ``unique_column`` (no
    aggregate/ordering -- an UPDATE targets the keyed row, never many).
    """

    connector_id: str
    entity: str
    column: str
    column_type: DataType
    filters: list[QueryFilter] = Field(default_factory=list)
    unique_column: str = ""


#: Access modes that read a data element.
READ_MODES = frozenset({AccessMode.READ, AccessMode.READ_WRITE})
#: Access modes that write a data element.
WRITE_MODES = frozenset({AccessMode.WRITE, AccessMode.READ_WRITE})


#: Decimal places of a DECIMAL amount.
AMOUNT_SCALE = 2


def _is_amount(value: object) -> bool:
    """A finite number with at most :data:`AMOUNT_SCALE` decimal places.

    Judged on the number's shortest decimal representation (``repr``), so
    ``499.99`` passes and ``0.1 + 0.2`` (``0.30000000000000004``) does not --
    exactly the rounding noise a monetary field must not accept silently.
    """

    import math
    from decimal import Decimal

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, float) and not math.isfinite(value):
        return False
    exponent = Decimal(repr(value)).as_tuple().exponent
    return isinstance(exponent, int) and exponent >= -AMOUNT_SCALE


#: A DATE value on the wire: exactly ``YYYY-MM-DD`` (ISO 8601 calendar date,
#: four-digit year). ``date.fromisoformat`` alone would also take the basic
#: form ``20260230``-style and week dates, so the shape is fixed first.
_DATE_SHAPE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

#: The link schemes a URI element accepts: web pages and mail addresses.
#: Everything else (``javascript:``, ``file:``, ``data:`` ...) is refused,
#: because the client renders a URI value as a clickable link.
URI_SCHEMES = frozenset({"http", "https", "mailto"})


def is_calendar_date(value: str) -> bool:
    """Whether ``value`` is a real calendar date written as ``YYYY-MM-DD``.

    Parameters:
        value: The candidate string.

    Returns:
        ``True`` for e.g. ``"2024-02-29"``; ``False`` for an impossible day
        (``"2026-02-30"``, ``"2023-02-29"``), another notation
        (``"30.02.2026"``, ``"20260228"``, a timestamp) or free text.
    """

    if _DATE_SHAPE.fullmatch(value) is None:
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def is_link(value: str) -> bool:
    """Whether ``value`` is a link with an allowed scheme (:data:`URI_SCHEMES`).

    Parameters:
        value: The candidate string.

    Returns:
        ``True`` for ``https://example.org/x`` or ``mailto:a@example.org``.
        ``False`` for free text, a value containing whitespace or control
        characters, another scheme, an ``http(s)`` link without host or a
        ``mailto:`` without address. The scheme is compared
        case-insensitively (``HTTPS://`` is a valid spelling).
    """

    if not value or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False  # e.g. an unbalanced IPv6 bracket
    scheme = parts.scheme.lower()
    if scheme not in URI_SCHEMES:
        return False
    if scheme == "mailto":
        return bool(parts.path)
    return bool(parts.hostname)


def value_matches_type(data_type: DataType, value: object) -> bool:
    """Return whether ``value`` is a valid runtime value for ``data_type``.

    A boundary type check (runtime D3) shared by the inbound data-write API and
    the external-task runtime: JSON carries no schema types, so values handed in
    from the outside are validated against the declared :class:`DataType` before
    they reach the pure engine. ``bool`` is excluded from the numeric types
    because in Python ``bool`` is a subclass of ``int``.

    A FLOAT must be finite: the API's JSON parser accepts the literals
    ``NaN`` and ``Infinity``, and every comparison with NaN is false -- such a
    value would slip past a field's min/max check and silently take the open
    last branch of a THRESHOLD decision. Integers are always finite (and are
    not converted, so arbitrarily large ones cannot overflow the check).

    STRING, DATE and URI travel as strings. A DATE must be a real calendar
    date in the one notation ``YYYY-MM-DD`` (:func:`is_calendar_date`) -- the
    date widget sends exactly that, and a free-text date only failed later in
    a database filter. A URI must be an ``http``/``https``/``mailto`` link
    (:func:`is_link`). Only *inbound* values pass through here: values stored
    before this check stay readable and are never re-validated on read.
    """

    if data_type is DataType.INTEGER:
        return isinstance(value, int) and not isinstance(value, bool)
    if data_type is DataType.FLOAT:
        if isinstance(value, float):
            return math.isfinite(value)
        return isinstance(value, int) and not isinstance(value, bool)
    if data_type is DataType.DECIMAL:
        return _is_amount(value)
    if data_type is DataType.BOOLEAN:
        return isinstance(value, bool)
    # STRING, DATE and URI are all carried as strings over the wire.
    if not isinstance(value, str):
        return False
    if data_type is DataType.DATE:
        return is_calendar_date(value)
    if data_type is DataType.URI:
        return is_link(value)
    return True


class NodeState(StrEnum):
    """Runtime node marking (NS) of a process instance (Section 4 / step 8)."""

    NOT_ACTIVATED = "NOT_ACTIVATED"
    ACTIVATED = "ACTIVATED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    SKIPPED = "SKIPPED"


class NodeDetailState(StrEnum):
    """Runtime *detail* state overlaid on the base node marking (E2).

    SELECTED/SUSPENDED/FAILED are detail states *in addition to* the
    NS marking -- so they live as an overlay, never as new ``NodeState``
    members: underneath, a suspended or failed step is simply ``RUNNING``
    (nothing propagates), and every engine invariant stays literally true.
    ``SELECTED`` needs no member here -- it is the E1 claim (``claimed_by``).
    """

    SUSPENDED = "SUSPENDED"
    FAILED = "FAILED"


class EdgeState(StrEnum):
    """Runtime edge marking (ES) of a process instance."""

    NOT_SIGNALED = "NOT_SIGNALED"
    TRUE_SIGNALED = "TRUE_SIGNALED"
    FALSE_SIGNALED = "FALSE_SIGNALED"


class InstanceState(StrEnum):
    """Lifecycle state of a running process instance."""

    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"


class Node(BaseModel):
    """A node of the control graph."""

    id: str
    type: NodeType
    label: str = ""
    #: Optional value-adding classification (Section 8.4.1, roadmap E3). Only
    #: meaningful for ACTIVITY/SUBPROCESS nodes; ``None`` means unclassified.
    value_class: ValueClass | None = None


class DataElement(BaseModel):
    """A process instance variable (Section 3.2).

    ``source`` selects the storage scope (Section 9.1): ``INSTANCE`` values
    live in the process instance, ``EXTERNAL`` values are resolved through a
    connector via ``external`` (the connector rules C1-C3 keep that binding
    consistent).
    """

    id: str
    name: str
    data_type: DataType
    source: DataSourceKind = DataSourceKind.INSTANCE
    external: ExternalBinding | None = None
    #: Alternative EXTERNAL binding: a structured, type- and cardinality-safe
    #: scalar SQL select (rules C4-C6). Mutually exclusive with ``external`` --
    #: an EXTERNAL element is either record-bound (``external``) or scalar-select-
    #: bound (``select``). ``None`` on INSTANCE elements and record-bound ones.
    select: SqlSelectBinding | None = None
    #: Alternative EXTERNAL binding: a structured scalar SQL write-back (rules
    #: C7-C9). Mutually exclusive with ``external`` and ``select``.
    write: SqlWriteBinding | None = None


class DataAccess(BaseModel):
    """A typed read/write link between an ACTIVITY and a data element.

    ``mandatory`` marks a non-optional parameter: a mandatory read must be
    supplied on every path (D1); a mandatory write guarantees a supply.
    ``param_type`` is the activity parameter type; if set it must match the
    element type (D3).
    """

    node_id: str
    element_id: str
    mode: AccessMode
    mandatory: bool = True
    param_type: DataType | None = None


class WidgetKind(StrEnum):
    """Presentation widget of an input-mask field (form designer).

    The widget only controls how a value is *entered/shown*; the value itself is
    always a typed :class:`DataElement`. ``widget_matches_type`` keeps the two
    consistent so a mask can never present a value with an incompatible control.
    """

    TEXT = "TEXT"
    TEXTAREA = "TEXTAREA"
    NUMBER = "NUMBER"
    DROPDOWN = "DROPDOWN"
    CHECKBOX = "CHECKBOX"
    DATE = "DATE"


#: Which widgets may present each data type in an input mask. A field whose
#: widget is not listed for its element's type is rejected by rule U2.
_WIDGETS_FOR_TYPE: dict[DataType, frozenset[WidgetKind]] = {
    DataType.STRING: frozenset({WidgetKind.TEXT, WidgetKind.TEXTAREA, WidgetKind.DROPDOWN}),
    DataType.URI: frozenset({WidgetKind.TEXT}),
    DataType.INTEGER: frozenset({WidgetKind.NUMBER}),
    DataType.FLOAT: frozenset({WidgetKind.NUMBER}),
    DataType.DECIMAL: frozenset({WidgetKind.NUMBER}),
    DataType.BOOLEAN: frozenset({WidgetKind.CHECKBOX}),
    DataType.DATE: frozenset({WidgetKind.DATE}),
}


def widget_matches_type(widget: WidgetKind, data_type: DataType) -> bool:
    """Return whether ``widget`` can present a value of ``data_type`` (rule U2)."""

    return widget in _WIDGETS_FOR_TYPE.get(data_type, frozenset())


class FormField(BaseModel):
    """One control of an input mask, bound to a data element.

    ``mode`` ties the field to the data flow: a ``WRITE`` field is an input that
    *sets* the element, a ``READ`` field displays a value that must have been
    *set before* on every path (D1). ``options`` carries the choices of a
    ``DROPDOWN``. There is no free position -- the mask is laid out
    automatically. ``group`` (optional) puts the field under a heading; fields
    with the same group are shown together, groups in the order of their first
    field. Purely presentational: no correctness rule reads it.
    """

    id: str
    element_id: str
    widget: WidgetKind
    label: str
    mode: AccessMode = AccessMode.WRITE
    required: bool = True
    options: list[str] = Field(default_factory=list)
    help_text: str | None = None
    group: str = ""
    #: Optional input checks. ``min_value`` /
    #: ``max_value`` bound a NUMBER field, ``pattern`` (a regular expression the
    #: whole value must match) and ``max_length`` a TEXT/TEXTAREA field. U2
    #: checks at modelling time that they fit the field; the boundary enforces
    #: them on every completion (rule U4), the client marks the field before.
    min_value: float | None = None
    max_value: float | None = None
    pattern: str | None = None
    max_length: int | None = None


class Form(BaseModel):
    """An input mask attached to an ACTIVITY (form designer).

    The mask is a plain, *ordered* list of fields; the concrete arrangement is
    derived automatically at render time. Every field is a presentation layer
    over a :class:`DataAccess`, so using a mask stays Correct by Construction
    (rules U1-U3 keep mask and data flow consistent).
    """

    node_id: str
    title: str = ""
    fields: list[FormField] = Field(default_factory=list)
    #: Number of columns the automatic layout uses (1-3). Presentational only;
    #: narrow screens always fall back to one column.
    columns: int = Field(default=1, ge=1, le=3)


class ConnectorDescriptor(BaseModel):
    """A registered data connector (Section 9.2).

    The descriptor only carries modelling metadata; credentials and endpoints
    live server-side in a secret store, never in the schema.
    """

    id: str
    name: str
    kind: ConnectorKind


# --- resource / organisation model (Z1-Z4) -------------------------------


class Role(BaseModel):
    """An organisational role (e.g. ``Sachbearbeiter``).

    ``mailbox`` is an optional shared group/distribution address for the role
    (e.g. ``sachbearbeitung@firma.de``). It is the target of a modelled e-mail
    notification in ``TO_GROUP_MAILBOX`` mode (rule group N); ``None`` means the
    role has no group mailbox. Purely master data -- addresses are never inlined
    in a process schema.
    """

    id: str
    name: str
    mailbox: str | None = None


class OrgUnit(BaseModel):
    """An organisational unit; ``parent_id`` builds the unit hierarchy.

    ``manager_id`` names the supervisor (an agent) responsible for the unit.
    ``mailbox`` is an optional shared department address (e.g. ``einkauf@firma.de``),
    the target of a ``TO_GROUP_MAILBOX`` e-mail notification (rule group N).
    """

    id: str
    name: str
    parent_id: str | None = None
    manager_id: str | None = None
    mailbox: str | None = None


class Agent(BaseModel):
    """A concrete actor that can perform interactive steps.

    ``deputy_id`` names another agent that stands in for this one: whenever
    this agent is eligible for a task, the deputy is eligible too (the
    substitution chain is followed transitively at runtime).

    ``email`` is the agent's personal mailbox, the target of a modelled e-mail
    notification in ``TO_ELIGIBLE_AGENTS`` mode (rule group N). ``None`` means no
    address is on file; the correctness rule N3 forbids modelling a per-agent
    notification for any activity that could be assigned to an address-less
    agent, so a notification can never be sent to a missing address.
    """

    id: str
    name: str
    role_ids: list[str] = Field(default_factory=list)
    org_unit_id: str | None = None
    deputy_id: str | None = None
    email: str | None = None


class OrgModel(BaseModel):
    """The organisational model a staff rule is resolved against.

    An org model can be **embedded** in a single schema (the default; ``id`` is
    ``None``) or a **shared**, standalone master-data entity reused across many
    schemas (``id``/``name`` set, stored in its own registry). A schema that
    references a shared org model via ``ProcessSchema.org_model_id`` resolves
    staff rules against that shared model, so one organisation can be modelled
    once and used in several process models.
    """

    id: str | None = None
    name: str = ""
    roles: dict[str, Role] = Field(default_factory=dict)
    org_units: dict[str, OrgUnit] = Field(default_factory=dict)
    agents: dict[str, Agent] = Field(default_factory=dict)
    #: Id and stored version a *shared* org model was read (or last saved)
    #: with; ``None``: never stored (and always for an embedded one). Like
    #: ``ProcessSchema._stored_as``: never serialised, never in the API; only
    #: the org stores read and set it, so a save refuses to overwrite a change
    #: made since the org was read (``procworks.store.stored_version``).
    _stored_as: tuple[str, int] | None = PrivateAttr(default=None)


class StaffRuleKind(StrEnum):
    """Node kinds of the structured staff-assignment rule (BZR) tree."""

    ROLE = "ROLE"
    ORG_UNIT = "ORG_UNIT"
    #: A single, explicitly named agent (``ref`` is an agent id). Lets a model
    #: pin a step to a concrete person instead of a role/unit -- the eligible
    #: set is exactly that agent (plus deputies, added at resolution time).
    AGENT = "AGENT"
    #: The agent who performed a prior node (``ref`` is that node's id). The
    #: performer is only known at runtime, so Z3 requires the node to run first.
    NODE_PERFORMING_AGENT = "NODE_PERFORMING_AGENT"
    #: A resource chosen *relative to* the performer of a prior node: the
    #: supervisor (the manager of the performer's org unit). ``ref`` is the
    #: prior node's id (same back-reference discipline as
    #: ``NODE_PERFORMING_AGENT``, enforced by Z3). Example: the supervisor of
    #: the creator of a vacation request approves it.
    NODE_PERFORMING_AGENT_SUPERVISOR = "NODE_PERFORMING_AGENT_SUPERVISOR"
    AND = "AND"
    OR = "OR"
    EXCEPT = "EXCEPT"


#: Leaf staff-rule kinds that reference a prior *node* (their performer is only
#: known at runtime, so Z3 requires the node to be guaranteed-executed before).
STAFF_NODE_REF_KINDS = frozenset(
    {
        StaffRuleKind.NODE_PERFORMING_AGENT,
        StaffRuleKind.NODE_PERFORMING_AGENT_SUPERVISOR,
    }
)
#: Leaf staff-rule kinds (reference an org element or a prior node).
STAFF_LEAF_KINDS = frozenset(
    {
        StaffRuleKind.ROLE,
        StaffRuleKind.ORG_UNIT,
        StaffRuleKind.AGENT,
        StaffRuleKind.NODE_PERFORMING_AGENT,
        StaffRuleKind.NODE_PERFORMING_AGENT_SUPERVISOR,
    }
)
#: Combinator staff-rule kinds (operate on operands).
STAFF_COMBINATOR_KINDS = frozenset(
    {StaffRuleKind.AND, StaffRuleKind.OR, StaffRuleKind.EXCEPT}
)


class StaffRule(BaseModel):
    """A structured staff-assignment rule (BZR) as an expression tree.

    Leaf kinds carry ``ref``: a role id (``ROLE``), an org-unit id (``ORG_UNIT``),
    an agent id (``AGENT``), or a prior node's id (``NODE_PERFORMING_AGENT`` and
    ``NODE_PERFORMING_AGENT_SUPERVISOR``). ``recursive`` applies to ``ORG_UNIT``
    to include sub-units (the ADEPT ``*``/``+`` modifiers). Combinator kinds
    (AND/OR/EXCEPT) carry ``operands``.
    """

    kind: StaffRuleKind
    ref: str | None = None
    recursive: bool = False
    operands: list[StaffRule] = Field(default_factory=list)


class StaffTermOrder:
    """The order in which to evaluate the operands of one staff rule.

    Whoever turns a rule into a set of agents combines the sets of its
    operands. Combined one after the other, in this order, only few sets exist
    at a time, however many operands the rule has and however they are nested:
    the result so far and the operand being evaluated, once per halving of the
    rule. The order never changes the result -- a union and an intersection do
    not depend on it, and the sides of an EXCEPT keep their roles.

    :param rule: the whole rule; it must stay unchanged and alive while the
        order is asked for its parts.
    """

    def __init__(self, rule: StaffRule) -> None:
        #: Number of terms below each combined term, by object identity.
        self._terms: dict[int, int] = {}
        self._count(rule)

    def _count(self, rule: StaffRule) -> int:
        """Count the terms of ``rule`` including itself, noting every combined one."""

        if not rule.operands:
            return 1
        count = 1 + sum(self._count(operand) for operand in rule.operands)
        self._terms[id(rule)] = count
        return count

    def operands(self, rule: StaffRule) -> list[StaffRule]:
        """The operands of an AND/OR, largest first, each simple term once.

        :param rule: a term of the rule this order was made for.
        :returns: the operands without the repetitions of a simple term (same
            kind, reference and scope): evaluated again they would add nothing.
            Combined terms are not compared. Empty without operands.
        """

        seen: set[tuple[StaffRuleKind, str | None, bool]] = set()
        distinct: list[StaffRule] = []
        for operand in rule.operands:
            if not operand.operands:
                key = (operand.kind, operand.ref, operand.recursive)
                if key in seen:
                    continue
                seen.add(key)
            distinct.append(operand)
        distinct.sort(key=lambda operand: -self._terms.get(id(operand), 1))
        return distinct

    def right_first(self, rule: StaffRule) -> bool:
        """Whether an EXCEPT evaluates its right side first (the larger one)."""

        sides = [self._terms.get(id(operand), 1) for operand in rule.operands[:2]]
        return len(sides) == 2 and sides[1] > sides[0]


#: Joining word per combinator kind for :func:`staff_rule_text`.
_STAFF_COMBINATOR_WORDS = {
    StaffRuleKind.AND: " und ",
    StaffRuleKind.OR: " oder ",
    StaffRuleKind.EXCEPT: " außer ",
}


def staff_rule_text(
    rule: StaffRule,
    schema: ProcessSchema | None = None,
    org: OrgModel | None = None,
) -> str:
    """Render a staff rule as one German line, with names instead of ids.

    Display only -- like :func:`loop_condition_text` this derives a caption from
    the structured rule and never decides anything. Used by the template
    gallery ("wer erledigt was"), by the BPMN export (lane names) and wherever a
    rule has to be readable.

    ``org`` defaults to the schema's embedded organisation; it can be passed
    separately for a rule that is not (yet) attached to a schema. An id that
    cannot be resolved stays visible as an id -- a half-known rule is still more
    useful than a blank.

    :param rule: the structured rule
    :param schema: schema whose nodes name the referenced steps
    :param org: organisation the role/unit/agent ids resolve against
    :returns: a single line, e.g. ``Vorgesetzte:r von „Antrag erfassen"``
    """

    organisation = org if org is not None else (schema.org_model if schema else None)
    roles = organisation.roles if organisation else {}
    units = organisation.org_units if organisation else {}
    agents = organisation.agents if organisation else {}
    ref = rule.ref or ""
    if rule.kind is StaffRuleKind.ROLE:
        return roles[ref].name if ref in roles else ref
    if rule.kind is StaffRuleKind.ORG_UNIT:
        name = units[ref].name if ref in units else ref
        return f"Abteilung {name}" + (" (inkl. Unterbereiche)" if rule.recursive else "")
    if rule.kind is StaffRuleKind.AGENT:
        return agents[ref].name if ref in agents else ref
    if rule.kind in STAFF_NODE_REF_KINDS:
        node = schema.nodes.get(ref) if schema is not None else None
        step = node.label if node is not None and node.label else ref
        if rule.kind is StaffRuleKind.NODE_PERFORMING_AGENT_SUPERVISOR:
            return f"Vorgesetzte:r von „{step}“"
        return f"wer „{step}“ bearbeitet hat"
    word = _STAFF_COMBINATOR_WORDS.get(rule.kind)
    if word is not None and rule.operands:
        return word.join(staff_rule_text(op, schema, organisation) for op in rule.operands)
    return rule.kind.value


# --- modelled e-mail notification (rule group N) -------------------------


class MailRecipientMode(StrEnum):
    """Who a modelled e-mail notification of an activity is addressed to."""

    #: To each concrete agent currently eligible for the task (personal mailbox,
    #: ``Agent.email``), resolved at runtime from the activity's staff rule.
    TO_ELIGIBLE_AGENTS = "TO_ELIGIBLE_AGENTS"
    #: To the shared group mailbox(es) of the role(s)/unit(s) the activity's
    #: staff rule addresses (``Role.mailbox`` / ``OrgUnit.mailbox``).
    TO_GROUP_MAILBOX = "TO_GROUP_MAILBOX"


class MailBinding(BaseModel):
    """A modelled e-mail notification attached to a single ACTIVITY node.

    Optional and opt-in: only activities that carry a binding in
    ``ProcessSchema.mail_bindings`` send a mail, and they send it once when the
    task becomes ready (the node is activated). There is deliberately no global
    "mail on every task" switch.

    ``subject``/``body`` are plain-text templates that may contain
    ``{element_id}`` placeholders; rule N4 guarantees every placeholder refers to
    an INSTANCE data element that is written before the node, so it always
    resolves at send time. ``include_deputies`` (per-agent mode only) mirrors the
    runtime staff resolution, which also lists deputies as eligible.
    """

    mode: MailRecipientMode = MailRecipientMode.TO_ELIGIBLE_AGENTS
    include_deputies: bool = True
    subject: str
    body: str = ""


#: Matches a ``{element_id}`` placeholder in a mail template. The captured name
#: is a bare data-element id (letters, digits, underscore, hyphen, dot); a literal
#: ``{{`` / ``}}`` is *not* matched, so it can escape a literal brace if ever
#: needed. Kept here so the validator (rule N4) and the runtime renderer share a
#: single definition of what a placeholder is.
_PLACEHOLDER_RE = re.compile(r"(?<!\{)\{([A-Za-z0-9_.\-]+)\}(?!\})")


def template_placeholders(template: str) -> list[str]:
    """Return the data-element ids referenced by ``{...}`` placeholders.

    Order-preserving with duplicates removed. Used by rule N4 to check every
    placeholder resolves and by the runtime renderer to substitute values.
    """

    seen: dict[str, None] = {}
    for match in _PLACEHOLDER_RE.finditer(template):
        seen.setdefault(match.group(1), None)
    return list(seen)


#: A deliberately strict, pragmatic e-mail syntax check for master-data
#: addresses (rule N1). Not a full RFC 5322 parser -- it rejects the mistakes
#: that matter (empty, embedded whitespace/newline, missing local or domain
#: part, no dot in the domain). The no-whitespace guarantee also means a stored
#: address can never smuggle a header-injecting newline into a sent mail.
_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def is_valid_email(address: str) -> bool:
    """True if ``address`` is a syntactically acceptable e-mail address (N1).

    Shared by the validator (rule N1 on embedded org models) and
    :func:`procworks.org.validate_org` (the same rule on shared org models), so
    both paths reject the same malformed addresses.
    """

    return bool(_EMAIL_RE.match(address))


# --- work-item priority (Section 3.8 / 6.2.1, roadmap E8) -----------------


class PriorityLevel(StrEnum):
    """A ranked priority level of a work item (ascending severity)."""

    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


#: Numeric rank of each priority level (higher = more urgent), used to sort a
#: worklist. Kept separate from the enum so the ordering is explicit.
PRIORITY_RANK: dict[PriorityLevel, int] = {
    PriorityLevel.LOW: 0,
    PriorityLevel.MEDIUM: 1,
    PriorityLevel.HIGH: 2,
    PriorityLevel.CRITICAL: 3,
}


class ImpactUrgency(StrEnum):
    """A three-step impact or urgency scale (ITIL-style, Section 3.8)."""

    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


#: Maps (impact, urgency) to a derived priority level, the classic
#: ``Priorit\u00e4t = Auswirkung + Dringlichkeit`` matrix (Section 3.8). The score is
#: the sum of the two 0..2 scales (0..4) bucketed into the four levels.
_IMPACT_URGENCY_SCORE: dict[ImpactUrgency, int] = {
    ImpactUrgency.LOW: 0,
    ImpactUrgency.MEDIUM: 1,
    ImpactUrgency.HIGH: 2,
}


class WorkItemPriority(BaseModel):
    """The modelled priority of an interactive step (roadmap E8).

    The effective :class:`PriorityLevel` is *derived* from impact and urgency
    (``Priorit\u00e4t = Auswirkung + Dringlichkeit``) so the two business inputs stay
    the single source of truth; the level is never stored independently.
    """

    impact: ImpactUrgency = ImpactUrgency.MEDIUM
    urgency: ImpactUrgency = ImpactUrgency.MEDIUM

    @property
    def level(self) -> PriorityLevel:
        """Derive the ranked priority from impact and urgency."""

        score = _IMPACT_URGENCY_SCORE[self.impact] + _IMPACT_URGENCY_SCORE[self.urgency]
        if score >= 4:
            return PriorityLevel.CRITICAL
        if score == 3:
            return PriorityLevel.HIGH
        if score >= 1:
            return PriorityLevel.MEDIUM
        return PriorityLevel.LOW

    @property
    def rank(self) -> int:
        """Numeric rank of the derived level (higher = more urgent)."""

        return PRIORITY_RANK[self.level]


# --- temporal perspective (Section 3.8, T1-T3, roadmap E5) ----------------

#: Upper bound of every modelled time value in seconds: 100 years of 365.25
#: days (3 155 760 000 s). Applies to ``deadline_seconds``,
#: ``max_duration_seconds``, ``target_lead_seconds`` (T1) and every escalation
#: offset ``after_seconds`` (T3). The bound exists because the due instants
#: are computed as ``datetime + timedelta``: a value such as ``1e12`` seconds
#: lies beyond the year 9999 and made the computation raise -- in the lazy
#: escalation sweep that runs before every worklist read, so one such step
#: took down the worklists of all agents. 100 years is far above any real
#: process time and keeps activation + target + the largest offset well
#: inside the representable range. The bound itself is accepted (inclusive).
MAX_TIME_SECONDS: float = 100 * 365.25 * 86400


class TimeConstraint(BaseModel):
    """An optional temporal annotation of a node (roadmap E5).

    ``max_duration_seconds`` is the maximum expected *processing* duration of the
    step (measured from the moment an agent starts working it); the schema-level
    ``deadline_seconds`` (see :class:`ProcessSchema`) bounds the whole process.
    Both feed the static time-consistency rules T1 (well-formed) and T2 (the
    critical path must fit the deadline).

    ``target_lead_seconds`` is the optional *reaction* time (SLA) measured from
    the moment the node becomes ready (ACTIVATED): the window within which the
    task should be picked up and finished. It is the natural steering value for
    the time-based worklist prioritisation (see ``worklist_priority``), because a
    task "rots" while nobody touches it. When it is not set, the prioritisation
    falls back to ``max_duration_seconds`` as the reaction time (fallback rule
    S), so a single annotated duration is enough to
    drive the automatic ordering.
    """

    max_duration_seconds: float | None = None
    target_lead_seconds: float | None = None
    #: Opt-in net-time accounting (E2 Stufe C): when ``True``, a pause
    #: (``SUSPENDED`` overlay) stops this step's due clock -- the accumulated
    #: pause time is credited to the due instant, for the worklist bands AND
    #: the escalation sweep (one shared computation). Default ``False`` keeps
    #: the deliberate anti-loophole stance:
    #: without the modeller's explicit opt-in, suspending never defers a
    #: deadline or an escalation. Purely additive -- no validator rule needed
    #: (a bool is always well-formed, T1 stays untouched).
    pause_stops_clock: bool = False


# --- escalation (T3/E9) -------------------------------------------------


class EscalationKind(StrEnum):
    """Direction of an escalation stage (ITIL).

    ``FUNCTIONAL`` (horizontal) *broadens the offer*: the stage's agent set is
    added to the task's eligible performers. ``HIERARCHICAL`` (vertical)
    *informs*: the stage's agent set is notified via the mail outbox but never
    becomes eligible -- escalation informs or widens, it never reassigns.
    """

    FUNCTIONAL = "FUNCTIONAL"
    HIERARCHICAL = "HIERARCHICAL"


class EscalationStage(BaseModel):
    """One time-triggered stage of an overdue reaction (T3/E9).

    ``after_seconds`` is the offset from the task's *due instant* (activation
    plus resolved target time -- the same shared computation the worklist
    prioritisation uses); ``0`` fires the moment the task turns overdue.
    ``rule`` names the target set in the usual BZR language; node-referencing
    kinds are rejected by T3c (an escalation targets a role/unit, never a
    relative performer).
    """

    after_seconds: float
    kind: EscalationKind
    rule: StaffRule


class EscalationPolicy(BaseModel):
    """The modelled multi-stage overdue reaction of one activity (T3).

    Stages are ordered by strictly ascending ``after_seconds`` (T3b) and fire
    at most once per activation (``ProcessInstance.escalated_stages``; a loop
    iteration reset starts a fresh, unescalated round, and so does a restart
    by the supervision -- the owner's own restart keeps the fired stages).
    """

    stages: list[EscalationStage] = Field(default_factory=list)


# --- time-based worklist criticality ------------------------------------


class TimeCriticality(StrEnum):
    """Explainable criticality band of an open work item, derived at read time
    from how much of its target time it has already consumed (never stored).

    The band mirrors :class:`PriorityLevel` in spirit: an ordered, deterministic
    label that makes the automatic worklist ordering explainable to end users
    ("this is *overdue*"). ``NONE`` is the backward-compatible band for a task
    without a target time -- it takes no part in the time ordering and is placed
    purely by its static business priority.
    """

    ON_TRACK = "ON_TRACK"
    WARNING = "WARNING"
    AT_RISK = "AT_RISK"
    OVERDUE = "OVERDUE"
    NONE = "NONE"


#: Numeric rank of each criticality band (higher = more urgent), used to sort a
#: worklist. Kept separate from the enum so the ordering is explicit; ``NONE``
#: ranks below ``ON_TRACK`` so timed tasks always outrank untimed ones.
CRITICALITY_RANK: dict[TimeCriticality, int] = {
    TimeCriticality.NONE: 0,
    TimeCriticality.ON_TRACK: 1,
    TimeCriticality.WARNING: 2,
    TimeCriticality.AT_RISK: 3,
    TimeCriticality.OVERDUE: 4,
}


# --- activity repository (templates, A1-A3) -------------------------------


class ExecutorKind(StrEnum):
    """How an activity template is executed (Section 6).

    ``MANUAL`` steps are interactive (need a staff rule); the others run
    automatically (script, internal service call, or remote web service).
    """

    MANUAL = "MANUAL"
    SCRIPT = "SCRIPT"
    SERVICE = "SERVICE"
    WEB_SERVICE = "WEB_SERVICE"


class TemplateParameter(BaseModel):
    """A typed input/output parameter of an activity template."""

    name: str
    data_type: DataType
    mandatory: bool = True


class ActivityTemplate(BaseModel):
    """A reusable activity component with a typed I/O interface (Section 6).

    Templates homogenise services "upwards" (logical procedures with typed
    parameters) and carry the executor that runs them "downwards". Binding a
    template to a node enables Plug-&-Play modelling and a data-flow check
    against the declared interface (A1-A3).
    """

    id: str
    name: str
    executor: ExecutorKind
    inputs: list[TemplateParameter] = Field(default_factory=list)
    outputs: list[TemplateParameter] = Field(default_factory=list)

    @property
    def is_automatic(self) -> bool:
        """Whether the executor runs without an interactive performer."""

        return self.executor is not ExecutorKind.MANUAL


class AutomationKind(StrEnum):
    """How an automatic ACTIVITY is driven by an external tool (roadmap E11).

    ``MANUAL_NONE`` (default) keeps the historical behaviour: the step is either
    interactive or completed through the regular API. ``EXTERNAL_TASK`` exposes
    the activated step as an external task an outside *worker* pulls (fetch-and-
    lock); ``HTTP_PUSH`` makes ProcWorks call a server-side endpoint reference.
    The integration rules I1-I4 keep the binding well-formed and secret-free.
    """

    MANUAL_NONE = "MANUAL_NONE"
    EXTERNAL_TASK = "EXTERNAL_TASK"
    HTTP_PUSH = "HTTP_PUSH"


#: Upper bound of a modelled ``retry_backoff_ms`` (I1): one day. The back-off
#: is the wait before the next attempt of a failed automatic step; a larger
#: value is no retry any more but a step that never comes back, and a value
#: like ``10**400`` could not even be turned into a point in time (it raised
#: in the failure report). A value stored before the bound is capped to it at
#: run time. The bound itself is accepted (inclusive).
MAX_RETRY_BACKOFF_MS: int = 24 * 3600 * 1000

#: Upper bound of a modelled ``request_timeout_ms`` (I1): 30 seconds. A push
#: is delivered inside the request that advanced the case (start, completion
#: -- also of an unrelated case that drives the due pushes), so its timeout is
#: how long such a request may wait for a foreign tool. A value stored before
#: the bound is capped to it at run time. The bound itself is accepted.
MAX_REQUEST_TIMEOUT_MS: int = 30_000

#: Upper bound of a modelled ``retry_max`` (I1): 100 retries. With the
#: doubling back-off (up to a day) that is weeks of retrying -- a larger
#: budget is no budget but a step that never becomes an incident. A value
#: stored before the bound is capped to it at run time
#: (``procworks.integration_runtime.retry_budget``). The bound is accepted.
MAX_RETRY_MAX: int = 100

#: Upper bound of the lock a worker asks for (``lock_ms`` of fetch-and-lock
#: and extend-lock): one day. The lock is how long a task stays with one
#: worker before it is handed out again; a longer lock is no lock but a task
#: parked out of reach (``10**13`` ms are centuries), and a value like
#: ``10**400`` could not even be turned into a point in time. A worker that
#: needs longer extends the lock. The bound itself is accepted. A worker's own
#: back-off (``retry_timeout_ms`` of a failure report) shares the bound of the
#: modelled one, :data:`MAX_RETRY_BACKOFF_MS`, and its ``retries`` the bound
#: of the modelled budget, :data:`MAX_RETRY_MAX`.
MAX_LOCK_MS: int = 24 * 3600 * 1000


class ServiceBinding(BaseModel):
    """The executing service (ActivityTemplate) bound to an ACTIVITY node.

    ``automatic`` distinguishes automated steps (no staff rule needed) from
    interactive steps (which require a staff rule for release). When
    ``template_id`` references a repository template, ``parameter_mapping``
    maps each template parameter name to a schema data-element id, and the
    binding is checked against the template interface (A1-A3).

    The integration fields (roadmap E11) drive an automatic step from the
    integration boundary. ``automation`` defaults to ``MANUAL_NONE`` so existing
    schemas are unchanged; ``EXTERNAL_TASK`` uses ``topic`` (pull),
    ``HTTP_PUSH`` uses ``endpoint_ref`` (push). They are validated by I1-I4 and
    never carry secrets (only references).
    """

    node_id: str
    name: str
    automatic: bool = False
    template_id: str | None = None
    parameter_mapping: dict[str, str] = Field(default_factory=dict)
    automation: AutomationKind = AutomationKind.MANUAL_NONE
    topic: str | None = None
    endpoint_ref: str | None = None
    retry_max: int = 5
    retry_backoff_ms: int = 2000
    request_timeout_ms: int = 30000


# --- composition: sub-processes and follow-up links (H1-H4, F1-F3) --------


class FollowUpMode(StrEnum):
    """Coupling mode of a follow-up process (Section 4.2)."""

    ASYNC = "ASYNC"
    SYNC = "SYNC"


class FollowUpTrigger(StrEnum):
    """When a follow-up process is started."""

    ON_COMPLETE = "ON_COMPLETE"
    CONDITIONAL = "CONDITIONAL"


class SubProcessBinding(BaseModel):
    """Binds a SUBPROCESS node to a pinned, RELEASED target schema (H1-H4).

    ``input_mapping`` maps a target input data-element id to a parent
    data-element id (the parent supplies the sub-process input);
    ``output_mapping`` maps a target output data-element id to a parent
    data-element id (the sub-process writes back into the parent).
    """

    node_id: str
    target_schema_id: str
    target_version: int
    input_mapping: dict[str, str] = Field(default_factory=dict)
    output_mapping: dict[str, str] = Field(default_factory=dict)


class FollowUpLink(BaseModel):
    """A lateral link to a follow-up process started after this one (F1-F3).

    ``handover_mapping`` maps a target start data-element id to a source
    data-element id of this schema. ``target_version`` ``None`` means "latest
    RELEASED".
    """

    id: str
    target_schema_id: str
    target_version: int | None = None
    trigger: FollowUpTrigger = FollowUpTrigger.ON_COMPLETE
    condition: str | None = None
    handover_mapping: dict[str, str] = Field(default_factory=dict)
    mode: FollowUpMode = FollowUpMode.ASYNC


class XorDecisionKind(StrEnum):
    """How an XOR split partitions its discriminator's value domain (K7).

    The kind is derived from the discriminator data element's type so the
    partition is always decidable: ``THRESHOLD`` for ordered numbers
    (INTEGER/FLOAT), ``BOOLEAN`` for booleans, ``ENUM`` for categorical strings.
    Each kind admits a *total* and *disjoint* partition, so exactly one branch
    is ever enabled (no deadlock, no multiple activation).
    """

    THRESHOLD = "THRESHOLD"
    BOOLEAN = "BOOLEAN"
    ENUM = "ENUM"


class XorBranch(BaseModel):
    """One cell of an XOR partition, bound to a branch body via ``target``.

    The cell shape depends on the owning :class:`XorDecision`'s ``kind``:

    - ``THRESHOLD``: the half-open interval ``[lower, upper)`` over the reals;
      ``upper`` ``None`` means ``+inf``. The lower bound is implied by the
      previous branch's ``upper`` (``-inf`` for the first) and is not stored, so
      consecutive branches tile the whole number line without gap or overlap.
    - ``BOOLEAN``: ``bool_value`` selects the ``true`` or ``false`` cell.
    - ``ENUM``: ``values`` lists the matched strings; exactly one branch sets
      ``is_else`` as the catch-all complement so every string is covered.
    """

    target: str
    upper: float | None = None
    bool_value: bool | None = None
    values: list[str] = Field(default_factory=list)
    is_else: bool = False


class XorDecision(BaseModel):
    """A total, disjoint partition of a discriminator element's domain (K7).

    The ``branches`` are ordered and, by construction, partition the
    discriminator's value domain completely and without overlap. The runtime
    therefore always finds *exactly one* enabled branch from the instance data
    (see :func:`resolve_xor_target`) -- the structural guarantee that no XOR
    split can deadlock or activate several paths at once.
    """

    discriminator: str
    kind: XorDecisionKind
    branches: list[XorBranch] = Field(default_factory=list)


def _fmt_bound(value: float) -> str:
    """Render a numeric threshold without a trailing ``.0`` for whole numbers."""

    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def discriminator_kind(data_type: DataType) -> XorDecisionKind | None:
    """Map a discriminator element's type to its XOR partition kind (K7).

    Returns ``None`` for types that cannot be partitioned decidably (DATE/URI),
    which the validator turns into a finding. The mapping is the single source
    of truth shared by the validator and the modelling operations.
    """

    return {
        DataType.INTEGER: XorDecisionKind.THRESHOLD,
        DataType.FLOAT: XorDecisionKind.THRESHOLD,
        DataType.DECIMAL: XorDecisionKind.THRESHOLD,
        DataType.BOOLEAN: XorDecisionKind.BOOLEAN,
        DataType.STRING: XorDecisionKind.ENUM,
    }.get(data_type)


class PartitionCell(Protocol):
    """Structural shape shared by every partition cell (K7 + K6).

    :class:`XorBranch` (routing to a branch body) and :class:`LoopCell`
    (classifying into repeat/exit) carry the same *cell* fields; the matching
    and partition-wellformedness logic is written once against this protocol.
    """

    @property
    def upper(self) -> float | None: ...

    @property
    def bool_value(self) -> bool | None: ...

    @property
    def values(self) -> list[str]: ...

    @property
    def is_else(self) -> bool: ...


def matching_partition_cell[CellT: PartitionCell](
    kind: XorDecisionKind, cells: Sequence[CellT], value: object
) -> CellT | None:
    """Return the cell of a total, disjoint partition that contains ``value``.

    The single matching routine behind :func:`resolve_xor_target` (K7) and
    :func:`resolve_loop_repeat` (K6). A well-formed partition always yields a
    cell; ``None`` only occurs for malformed data (e.g. a non-numeric value on
    a THRESHOLD partition), which the caller turns into a runtime error.
    """

    if kind is XorDecisionKind.THRESHOLD:
        return _matching_threshold_cell(cells, value)
    if kind is XorDecisionKind.BOOLEAN:
        return _matching_boolean_cell(cells, value)
    # ENUM
    return _matching_enum_cell(cells, value)


def _matching_threshold_cell[CellT: PartitionCell](
    cells: Sequence[CellT], value: object
) -> CellT | None:
    """Return the first THRESHOLD cell whose exclusive upper bound exceeds ``value``.

    The cells tile the number line in ascending order: each cell's implicit
    lower bound is the previous cell's ``upper``, and the last cell is open
    (``upper is None``). Scanning in order and taking the first cell with
    ``value < upper`` (or no upper bound) therefore finds the one cell that
    contains the value.

    :param cells: the partition cells, in their stored (ascending) order
    :param value: the discriminator value read from the instance data
    :returns: the containing cell; ``None`` for a non-numeric value (``bool``
        counts as non-numeric although it subclasses ``int``), for a
        non-finite one (NaN compares false with every bound and would land
        silently in the open last cell, +-inf belongs to no real interval) or
        when no cell matches (only possible for a malformed partition without
        an open last cell). The caller turns ``None`` into a runtime error.
    """

    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    for cell in cells:
        if cell.upper is None or value < cell.upper:
            return cell
    return None


def _matching_boolean_cell[CellT: PartitionCell](
    cells: Sequence[CellT], value: object
) -> CellT | None:
    """Return the BOOLEAN cell whose ``bool_value`` equals the truth of ``value``.

    The value is coerced with :func:`bool` (Python truthiness), so any value
    selects a cell of a well-formed partition.

    :param cells: the partition cells
    :param value: the discriminator value read from the instance data
    :returns: the first cell carrying the matching truth value; ``None`` only
        for a malformed partition that lacks that truth value
    """

    truth = bool(value)
    for cell in cells:
        if cell.bool_value is truth:
            return cell
    return None


def _matching_enum_cell[CellT: PartitionCell](
    cells: Sequence[CellT], value: object
) -> CellT | None:
    """Return the ENUM cell listing ``str(value)``, falling back to the else cell.

    An explicitly listed value always wins over the catch-all, wherever the
    else cell stands in the sequence; among several listing cells the first
    one wins.

    :param cells: the partition cells
    :param value: the discriminator value read from the instance data
        (compared by its string form)
    :returns: the first cell whose ``values`` contain the text, otherwise the
        last else cell, otherwise ``None`` (a partition without catch-all
        that does not list the value)
    """

    text = str(value)
    else_cell: CellT | None = None
    for cell in cells:
        if cell.is_else:
            else_cell = cell
            continue
        if text in cell.values:
            return cell
    return else_cell


def resolve_xor_target(decision: XorDecision, value: object) -> str | None:
    """Return the branch target whose cell contains ``value`` (or ``None``).

    A well-formed (K7-valid) decision always returns a target; ``None`` only
    occurs for malformed data (e.g. a non-numeric value on a THRESHOLD split),
    which the caller turns into a runtime error.
    """

    branch = matching_partition_cell(decision.kind, decision.branches, value)
    return branch.target if branch is not None else None


def xor_condition_text(
    discriminator_name: str, decision: XorDecision, index: int
) -> str:
    """Render a human-readable predicate for branch ``index`` (display only).

    The structured :class:`XorDecision` is the source of truth; this string is a
    derived caption used by the editor and the BPMN ``conditionExpression``.
    """

    lower = decision.branches[index - 1].upper if index > 0 else None
    return _partition_cell_text(
        discriminator_name, decision.kind, decision.branches[index], lower
    )


def _partition_cell_text(
    disc: str, kind: XorDecisionKind, cell: PartitionCell, lower: float | None
) -> str:
    """Formuliert das Prädikat *einer* Partitionszelle (nur Anzeige).

    Die gemeinsame Formulierung hinter :func:`xor_condition_text` (K7) und
    :func:`loop_condition_text` (K6), damit Verzweigungs- und Schleifentexte
    nicht auseinanderlaufen.

    :param disc: Anzeigename des Diskriminators.
    :param kind: Art der Partition (THRESHOLD / BOOLEAN / ENUM).
    :param cell: die Zelle (``XorBranch`` oder ``LoopCell``).
    :param lower: nur für THRESHOLD -- die implizite Untergrenze, also die
        ``upper`` der vorangehenden Zelle (``None`` für die erste Zelle).
    :returns: z. B. ``"1000 <= betrag < 5000"``, ``"ok == true"``,
        ``"status in [a, b]"`` oder ``"status: otherwise"``. Eine
        THRESHOLD-Zelle ohne beide Grenzen ergibt nur den Namen.
    """

    if kind is XorDecisionKind.THRESHOLD:
        upper = cell.upper
        if lower is None:
            return f"{disc} < {_fmt_bound(upper)}" if upper is not None else disc
        if upper is None:
            return f"{disc} >= {_fmt_bound(lower)}"
        return f"{_fmt_bound(lower)} <= {disc} < {_fmt_bound(upper)}"
    if kind is XorDecisionKind.BOOLEAN:
        return f"{disc} == true" if cell.bool_value else f"{disc} == false"
    # ENUM
    if cell.is_else:
        return f"{disc}: otherwise"
    return f"{disc} in [{', '.join(cell.values)}]"


class LoopCell(BaseModel):
    """One cell of a loop decision's partition (K6, stage S3).

    Same cell shapes as :class:`XorBranch` (THRESHOLD interval / BOOLEAN truth
    value / ENUM value set with one catch-all), but instead of routing to a
    branch body the cell classifies the discriminator value into **repeat**
    (run the body again) or **exit** (leave the loop). There is deliberately no
    ``target``: the loop-back is never an edge -- it derives from the
    LOOP_START/LOOP_END pairing.
    """

    repeat: bool
    upper: float | None = None
    bool_value: bool | None = None
    values: list[str] = Field(default_factory=list)
    is_else: bool = False


class LoopDecision(BaseModel):
    """The decidable exit condition of a REPEAT-UNTIL loop (K6).

    Keyed by the ``LOOP_END`` node id on the schema. Mirrors the K7 principle
    for XOR splits: no free-text predicate, no manual decision -- the loop is
    decided deterministically from instance data in every iteration.

    ``discriminator`` names an ``INSTANCE`` data element that K6c guarantees
    to be written on every path through the loop body (each iteration decides
    on fresh data). Two equivalent shapes (:func:`resolve_loop_repeat`):

    - **Boolean shorthand** (stage S1, ``cells`` empty): the discriminator is
      BOOLEAN; when its value at ``LOOP_END`` equals ``repeat_value`` the body
      runs again, otherwise the loop exits. ``kind`` stays ``BOOLEAN``.
    - **Partition** (stage S3, ``cells`` non-empty): ``cells`` tile the
      discriminator's domain totally and disjointly (same wellformedness as a
      K7 partition, ``kind`` derived from the element's type) and classify
      each cell into repeat or exit; at least one cell of each class exists
      (K6b), so the loop can always terminate and is never vacuous.

    ``max_iterations`` (optional, stage S3) is a deterministic hard brake: the
    body runs at most this many times per entry into the loop (a loop inside
    another one is entered anew in each round of the outer one) -- when the
    data still says "repeat" at the bound, the loop exits anyway. It also
    makes the T2 critical path loop-aware (the body is charged
    ``max_iterations`` times); without it T2 keeps its documented one-pass
    approximation. At least 2 when set (K6b) -- a bound of 1 would forbid
    every repetition and degenerate the loop.

    Existing persisted decisions carry neither ``kind`` nor ``cells`` nor
    ``max_iterations`` and keep their exact S1 semantics through the defaults
    (fully additive).
    """

    discriminator: str
    repeat_value: bool = True
    kind: XorDecisionKind = XorDecisionKind.BOOLEAN
    cells: list[LoopCell] = Field(default_factory=list)
    max_iterations: int | None = None


def loop_condition_text(discriminator_name: str, decision: LoopDecision) -> str:
    """Render a human-readable *repeat* predicate (display / BPMN caption only).

    The structured :class:`LoopDecision` is the source of truth; this string is
    a derived caption used as the ``conditionExpression`` of the exported BPMN
    loop-back flow. Mirrors :func:`xor_condition_text` per cell kind; for a
    partition the repeat cells are joined with ``or``.
    """

    disc = discriminator_name
    if not decision.cells:
        return f"{disc} == {'true' if decision.repeat_value else 'false'}"
    parts: list[str] = []
    # Die Untergrenze einer THRESHOLD-Zelle ist die ``upper`` der Vorgängerin --
    # auch einer Exit-Zelle, deshalb wird sie über *alle* Zellen mitgeführt.
    lower: float | None = None
    for cell in decision.cells:
        if cell.repeat:
            parts.append(_partition_cell_text(disc, decision.kind, cell, lower))
        lower = cell.upper
    return " or ".join(parts)


def resolve_loop_repeat(decision: LoopDecision, value: object) -> bool | None:
    """Decide repeat (True) vs. exit (False) for a loop discriminator value.

    The runtime counterpart of K6b, shared by the engine and any preview UI.
    The boolean shorthand never fails; a partition returns ``None`` only for
    malformed data (e.g. a non-numeric value on a THRESHOLD partition), which
    the engine turns into a runtime error.
    """

    if not decision.cells:
        return bool(value) == decision.repeat_value
    cell = matching_partition_cell(decision.kind, decision.cells, value)
    return cell.repeat if cell is not None else None


class ControlEdge(BaseModel):
    """A directed control edge between two nodes."""

    source: str
    target: str
    type: EdgeType = EdgeType.CONTROL
    #: Derived, human-readable branch predicate for edges leaving an XOR_SPLIT.
    #: The structured ``XorDecision`` on the schema is the source of truth; this
    #: caption is regenerated from it and is for display / BPMN export only.
    condition: str | None = None


class ProcessSchema(BaseModel):
    """A versioned, block-structured process schema."""

    id: str
    name: str
    version: int = 1
    #: Id of the schema this one was derived from as its next revision
    #: (set by :func:`procworks.operations.new_revision`). It is the lineage the
    #: migration assistant follows to find running instances of *older*
    #: versions of the same process. ``None`` for an original schema and for
    #: revisions created before the field existed (then the assistant falls back
    #: to "same name, lower version"). Pure metadata: no correctness rule reads
    #: it, and M1-M5 still decide every migration on their own.
    revision_of: str | None = None
    lifecycle_state: LifecycleState = LifecycleState.ENTWURF
    nodes: dict[str, Node] = Field(default_factory=dict)
    edges: list[ControlEdge] = Field(default_factory=list)
    #: Structured branch partition per XOR_SPLIT node id (K7). Every XOR_SPLIT
    #: carries exactly one decision; the partition is total and disjoint so the
    #: runtime always enables exactly one branch from the instance data.
    xor_decisions: dict[str, XorDecision] = Field(default_factory=dict)
    #: Structured exit condition per LOOP_END node id (K6). The loop-back edge
    #: is never stored -- it derives from the LOOP_START/LOOP_END pairing, so
    #: the persisted graph stays acyclic (see LOOP_TYPES).
    loop_decisions: dict[str, LoopDecision] = Field(default_factory=dict)
    data_elements: dict[str, DataElement] = Field(default_factory=dict)
    data_accesses: list[DataAccess] = Field(default_factory=list)
    #: Optional input mask per ACTIVITY node id (form designer). A mask is a
    #: presentation layer over ``data_accesses``; rules U1-U3 keep the two
    #: consistent so masks stay Correct by Construction (kein Read ohne Set).
    forms: dict[str, Form] = Field(default_factory=dict)
    connectors: dict[str, ConnectorDescriptor] = Field(default_factory=dict)
    org_model: OrgModel = Field(default_factory=OrgModel)
    #: When set, the schema uses a shared, standalone org model (resolved from
    #: the org registry by this id) instead of its embedded ``org_model``. The
    #: embedded field is then a hydrated, in-memory cache only -- the shared
    #: model in the registry is the single source of truth.
    org_model_id: str | None = None
    staff_rules: dict[str, StaffRule] = Field(default_factory=dict)
    service_bindings: dict[str, ServiceBinding] = Field(default_factory=dict)
    activity_templates: dict[str, ActivityTemplate] = Field(default_factory=dict)
    sub_process_bindings: dict[str, SubProcessBinding] = Field(default_factory=dict)
    follow_up_links: list[FollowUpLink] = Field(default_factory=list)
    #: Optional work-item priorities per interactive node (roadmap E8). Absent
    #: entries default to ``MEDIUM/MEDIUM`` when a worklist is rendered.
    node_priorities: dict[str, WorkItemPriority] = Field(default_factory=dict)
    #: Up to two INSTANCE data elements whose values name an instance and its
    #: tasks -- "Bestellung 4711 · Müller GmbH" instead of ``instance_14``.
    #: Presentation only: no correctness rule
    #: reads the values; U5 only checks that the elements exist.
    display_fields: list[str] = Field(default_factory=list)
    #: Optional modelled e-mail notifications per ACTIVITY node id (rule group
    #: N). Empty by default so the mail rules N1-N4 stay silent for models
    #: without notifications (fully additive). An entry means "send a mail when
    #: this task becomes ready".
    mail_bindings: dict[str, MailBinding] = Field(default_factory=dict)
    #: Optional per-node temporal annotations (roadmap E5). Empty by default so
    #: the temporal rules T1/T2 stay silent for models without time data.
    time_constraints: dict[str, TimeConstraint] = Field(default_factory=dict)
    #: Optional modelled overdue reactions per interactive ACTIVITY node id
    #: (T3/E9). Empty by default so the T3 rules stay
    #: silent for models without escalation (fully additive).
    escalation_policies: dict[str, EscalationPolicy] = Field(default_factory=dict)
    #: Optional hard deadline of the whole process in seconds (roadmap E5).
    deadline_seconds: float | None = None
    #: Marks this schema as a reusable sub-process ("sub-model"): once RELEASED
    #: it is offered in the sub-process library for binding into other schemas'
    #: SUBPROCESS nodes. Purely a catalogue flag -- it never affects validation.
    is_library_subprocess: bool = False
    #: Id and stored version this object was read (or last saved) with;
    #: ``None``: never stored. Not part of the model -- never serialised, never
    #: in the API. Only the stores read and set it, for the conditional save
    #: that refuses to overwrite a change made since the object was read
    #: (``procworks.store.stored_version``). ``model_copy`` carries it along,
    #: so the copies the operations and the engine work on keep it; a copy
    #: under a *new* id (a revision) no longer matches and counts as new.
    _stored_as: tuple[str, int] | None = PrivateAttr(default=None)

    # --- read helpers -----------------------------------------------------

    def start_node(self) -> Node:
        return next(n for n in self.nodes.values() if n.type is NodeType.START)

    def end_node(self) -> Node:
        return next(n for n in self.nodes.values() if n.type is NodeType.END)

    def outgoing(self, node_id: str) -> list[ControlEdge]:
        """Control-flow edges leaving ``node_id``.

        SYNC edges (K4) are deliberately excluded: they are ordering-only and
        invisible to every structural rule/analysis (degrees, blocks, data
        flow, layout). Only the engine's wait logic and the K4 checker read
        them, via :meth:`sync_outgoing`/:meth:`sync_incoming`.
        """

        return [
            e
            for e in self.edges
            if e.source == node_id and e.type is EdgeType.CONTROL
        ]

    def incoming(self, node_id: str) -> list[ControlEdge]:
        """Control-flow edges entering ``node_id`` (SYNC excluded, see above)."""

        return [
            e
            for e in self.edges
            if e.target == node_id and e.type is EdgeType.CONTROL
        ]

    def sync_outgoing(self, node_id: str) -> list[ControlEdge]:
        return [
            e for e in self.edges if e.source == node_id and e.type is EdgeType.SYNC
        ]

    def sync_incoming(self, node_id: str) -> list[ControlEdge]:
        return [
            e for e in self.edges if e.target == node_id and e.type is EdgeType.SYNC
        ]

    def accesses_of(self, node_id: str) -> list[DataAccess]:
        return [a for a in self.data_accesses if a.node_id == node_id]

    def writers_of(self, element_id: str) -> list[DataAccess]:
        return [
            a
            for a in self.data_accesses
            if a.element_id == element_id and a.mode in WRITE_MODES
        ]

    def readers_of(self, element_id: str) -> list[DataAccess]:
        return [
            a
            for a in self.data_accesses
            if a.element_id == element_id and a.mode in READ_MODES
        ]


def control_successors(schema: ProcessSchema) -> dict[str, list[str]]:
    """The control-flow successors of every node, as one index.

    What :meth:`ProcessSchema.outgoing` answers for one node by reading all
    edges, for all nodes in one pass -- for walks that ask at every node
    (:func:`loop_block`, :func:`block_join`, the validator). SYNC edges are
    left out for the same reason as there.

    :param schema: the schema whose edges are read. The index is a snapshot:
        it does not follow later changes of the schema.
    :returns: node id -> targets in the order of ``schema.edges``; every node
        has an entry (an empty list without successors), an edge from an
        unknown id adds one for that id.
    """

    successors: dict[str, list[str]] = {node_id: [] for node_id in schema.nodes}
    for edge in schema.edges:
        if edge.type is EdgeType.CONTROL:
            successors.setdefault(edge.source, []).append(edge.target)
    return successors


def loop_block(
    schema: ProcessSchema,
    loop_start_id: str,
    successors: dict[str, list[str]] | None = None,
) -> tuple[str, set[str]]:
    """Return ``(matching_loop_end_id, body_node_ids)`` for a LOOP_START.

    Walks forward from the loop start balancing nested loops; because loops are
    properly paired (K6a), exactly one LOOP_END closes the block. The body ids
    are the nodes strictly between start and end (both delimiters excluded).
    Shared by the validator (K6 checks), the operations (block delete/move
    guards) and the engine (iteration reset) so all three agree on what "the
    loop body" is. Raises ``ValueError`` for an unpaired loop start -- callers
    inside the validator report that as a K6a finding instead.

    ``successors`` is the schema's :func:`control_successors` when the caller
    walks several blocks of one schema and has it at hand; without it the walk
    builds the index itself.
    """

    if successors is None:
        successors = control_successors(schema)
    body: set[str] = set()
    stack: list[tuple[str, int]] = [
        (target, 0) for target in successors.get(loop_start_id, [])
    ]
    matching_end: str | None = None
    while stack:
        node_id, depth = stack.pop()
        node = schema.nodes.get(node_id)
        if node is None or node_id in body:
            continue
        if node.type is NodeType.LOOP_END and depth == 0:
            matching_end = node_id
            continue
        body.add(node_id)
        next_depth = depth
        if node.type is NodeType.LOOP_START:
            next_depth += 1
        elif node.type is NodeType.LOOP_END:
            next_depth -= 1
        for target in successors.get(node_id, []):
            stack.append((target, next_depth))
    if matching_end is None:
        raise ValueError(f"loop start '{loop_start_id}' has no matching LOOP_END")
    return matching_end, body


def block_join(
    schema: ProcessSchema,
    split_id: str,
    successors: dict[str, list[str]] | None = None,
) -> tuple[str, list[set[str]]]:
    """Return ``(matching_join_id, branch_bodies)`` for a split gateway.

    The block-structure counterpart of :func:`loop_block`: walks forward along
    **each** outgoing branch of the split, balancing nested split/join pairs, and
    determines the join that closes the block at depth 0. The branch bodies are
    the nodes strictly between split and join (both gateways excluded); an empty
    XOR branch (a direct ``split -> join`` edge) yields an empty body.

    Unlike a plain forward scan this insists that **every** branch converges on
    the *same* join -- that is precisely what distinguishes a properly nested
    block from a crossed one. Raises ``ValueError`` when the branches do not
    agree on exactly one closing join; the caller decides how to report it (the
    validator turns it into a K1 finding, the operations into a
    ``CorrectnessError``). The node type of the returned join is *not* checked
    here -- that pairing rule belongs to K1 in the validator.

    Shared by the validator (K1 nesting check) and the change operations (block
    delete/move guards) so both agree on what "the block" is.

    ``successors`` is the schema's :func:`control_successors` when the caller
    walks several blocks of one schema and has it at hand; without it the walk
    builds the index itself.
    """

    if successors is None:
        successors = control_successors(schema)
    branches: list[set[str]] = []
    closing_joins: set[str] = set()
    for first_id in successors.get(split_id, []):
        members, closing = _walk_block_branch(schema, first_id, successors)
        if len(closing) != 1:
            raise ValueError(
                f"branch of split '{split_id}' does not close on exactly one join "
                f"(found {sorted(closing) or 'none'})"
            )
        closing_joins |= closing
        branches.append(members)
    if len(closing_joins) != 1:
        raise ValueError(
            f"branches of split '{split_id}' close on different joins "
            f"({sorted(closing_joins)}) -- the block is not properly nested"
        )
    return closing_joins.pop(), branches


def _walk_block_branch(
    schema: ProcessSchema, first_id: str, successors: dict[str, list[str]]
) -> tuple[set[str], set[str]]:
    """Walk one branch of a split forward and collect its body and closing joins.

    The per-branch half of :func:`block_join`. A depth-first walk starts at the
    branch's first node with depth 0; every split passed raises the depth, every
    join passed lowers it again, so a nested block is walked through as a whole.
    A join reached at depth 0 closes the branch: it is recorded and the walk
    stops there. The join check runs *before* the visited check, so a join
    reached at depth 0 is always recorded, even when the walk already passed
    it at a deeper level on another path.

    :param schema: the schema whose control edges are walked
    :param first_id: target of the split's outgoing edge (may itself be the
        closing join, for an empty XOR branch)
    :param successors: the schema's :func:`control_successors`
    :returns: ``(members, closing)`` -- the nodes strictly inside the branch
        (closing joins excluded) and every join reached at depth 0. Edges to
        unknown node ids are ignored; :func:`block_join` decides whether
        ``closing`` holds exactly one join.
    """

    members: set[str] = set()
    closing: set[str] = set()
    stack: list[tuple[str, int]] = [(first_id, 0)]
    while stack:
        node_id, depth = stack.pop()
        node = schema.nodes.get(node_id)
        if node is None:
            continue
        if node.type in JOIN_TYPES and depth == 0:
            closing.add(node_id)
            continue
        if node_id in members:
            continue
        members.add(node_id)
        next_depth = depth
        if node.type in SPLIT_TYPES:
            next_depth += 1
        elif node.type in JOIN_TYPES:
            next_depth -= 1
        for target in successors.get(node_id, []):
            stack.append((target, next_depth))
    return members, closing


class TemplateOrigin(StrEnum):
    """Where a process template came from.

    ``BUILTIN`` templates ship with the product (blueprints for processes that
    exist in most companies); ``USER`` templates are saved by a modeller from an
    existing schema. The distinction gates deletion: built-in templates are
    provided by code and can never be removed, only user templates can.
    """

    BUILTIN = "BUILTIN"
    USER = "USER"


class ProcessTemplate(BaseModel):
    """A reusable process blueprint: a self-contained schema snapshot + metadata.

    A template is *not* a runnable schema; it is a stored, correct
    :class:`ProcessSchema` snapshot that a modeller can *instantiate* into a
    fresh, editable draft schema. Two invariants keep a template portable and
    safe to instantiate anywhere:

    * the snapshot is always ``ENTWURF`` and ``version == 1`` (a clean draft),
    * its organisation master data is **embedded** (``org_model`` populated,
      ``org_model_id is None``) so the template never depends on a shared org
      model that may or may not exist in the target installation.

    Built-in templates are provided by :mod:`procworks.templates` and are always
    available; user templates are persisted in the template store. Both are
    validated before they are ever stored (No-Bypass), so a template can never
    carry an incorrect blueprint.
    """

    id: str
    name: str
    #: Short human-readable summary shown in the template gallery.
    description: str = ""
    #: Optional grouping label (e.g. "Personal", "Einkauf", "IT") for the
    #: gallery; purely presentational, never validated.
    category: str = ""
    origin: TemplateOrigin = TemplateOrigin.USER
    #: The self-contained schema blueprint (see the class docstring for the
    #: invariants that ``operations.save_as_template`` enforces on it). Named
    #: ``blueprint`` rather than ``schema`` to avoid shadowing Pydantic's
    #: ``BaseModel.schema`` helper.
    blueprint: ProcessSchema
    #: Wall-clock creation time (user templates); ``None`` for built-ins.
    created_at: datetime | None = None


class DecisionRecord(BaseModel):
    """One XOR decision the engine took and the boundary has not audited yet.

    The engine is free of side effects, so it cannot write the audit itself;
    it notes each decision here and the API boundary turns it into a
    ``BRANCH_DECIDED`` event (see ``ProcessInstance.unaudited_decisions``).
    """

    #: The XOR_SPLIT node that decided.
    node_id: str
    #: The first node of the chosen branch (the join for an empty branch).
    target: str
    #: The discriminator value the decision was taken on (JSON value).
    value: object = None


class LoopLimitRecord(BaseModel):
    """One loop the engine left at its bound although its data said "repeat".

    Handed over like a :class:`DecisionRecord`, in the same list and for the
    same reason; the boundary turns it into a ``LOOP_LIMIT_REACHED`` event. A
    loop that repeats, or that its data releases, leaves no record. It carries
    no data value: that the value said "repeat" is what the record states.

    Its required fields differ from those of a :class:`DecisionRecord`, so a
    stored entry always reads back as the class it was written as.
    """

    #: The LOOP_END node that was left.
    node_id: str
    #: The bound that decided (``LoopDecision.max_iterations``).
    max_iterations: int
    #: The rounds the engine holds against the bound: the repetitions counted
    #: in ``ProcessInstance.loop_iterations`` plus the first round, that is the
    #: rounds since the loop was last entered. A loop inside another loop is
    #: entered anew in each round of the outer one. More than
    #: ``max_iterations`` only when the bound was lowered while the case ran
    #: (migration, ad-hoc variant).
    rounds: int


class ProcessInstance(BaseModel):
    """A running instance of a RELEASED schema (Execution Engine, step 8).

    The instance carries the ADEPT-style markings: a node marking (NS) per node
    and an edge marking (ES) per control edge. ``decisions`` records the chosen
    branch of each XOR_SPLIT; ``data_values`` holds the process variables.
    """

    id: str
    schema_id: str
    schema_version: int = 1
    state: InstanceState = InstanceState.RUNNING
    node_states: dict[str, NodeState] = Field(default_factory=dict)
    edge_states: dict[str, EdgeState] = Field(default_factory=dict)
    decisions: dict[str, str] = Field(default_factory=dict)
    #: Hand-over from the engine to the audit: every XOR decision taken and
    #: every loop left at its bound (:class:`LoopLimitRecord`) since
    #: the boundary last recorded this instance, in decision order. The
    #: boundary writes one ``BRANCH_DECIDED`` or ``LOOP_LIMIT_REACHED`` per
    #: entry and empties the list
    #: before it stores the instance, so it is normally empty when read. Kept
    #: on the stored document (not transient) because the engine also advances
    #: instances the request never held -- a parent after its sub-process, a
    #: spawned child -- and stores them itself; an advance that fails is never
    #: stored, so its decisions are never audited. Additive with a safe default.
    unaudited_decisions: list[DecisionRecord | LoopLimitRecord] = Field(
        default_factory=list
    )
    data_values: dict[str, object] = Field(default_factory=dict)
    #: Records which agent performed a (completed) node, keyed by node id.
    #: Drives runtime resolution of NodePerformingAgent staff rules and the
    #: per-agent task list.
    performed_by: dict[str, str] = Field(default_factory=dict)
    #: Composition wiring for sub-process execution (step 9 runtime). A child
    #: instance points back to the spawning parent; the parent records, per
    #: SUBPROCESS node, the id of the child instance it started.
    parent_instance_id: str | None = None
    parent_node_id: str | None = None
    child_instances: dict[str, str] = Field(default_factory=dict)
    #: Ids of the decoupled follow-up instances this instance started on
    #: completion (F3, ASYNC). Kept for traceability only.
    follow_up_instances: list[str] = Field(default_factory=list)
    #: Instance-specific ad-hoc schema variant (step 10). When set the engine
    #: runs this instance against this schema instead of the released base; the
    #: ids of executed nodes/edges stay stable so the markings remain valid.
    ad_hoc_schema: ProcessSchema | None = None
    #: Human-readable log of the applied ad-hoc deltas (R1/R2), used for
    #: traceability and the migration ad-hoc compatibility check (M5).
    ad_hoc_deltas: list[str] = Field(default_factory=list)
    #: Marks a throw-away test run started from a non-RELEASED (draft) schema by
    #: a modeller/admin. Test instances are excluded from monitoring KPIs (no
    #: audit events are recorded for them) and flagged as such in the UI.
    is_test: bool = False
    #: Wall-clock time this instance was created, used as the origin for the
    #: process-deadline slack of the time-based worklist prioritisation
    #: (see :mod:`procworks.worklist_priority`). Additive and optional:
    #: absent on instances created before the feature; the prioritisation then
    #: simply omits the process-slack factor.
    started_at: datetime | None = None
    #: Wall-clock time each node last became ready (ACTIVATED), keyed by node id.
    #: This is the runtime clock of the time-based worklist prioritisation: the
    #: reaction time of an open task is measured from here. Stamped at the API
    #: boundary (mirroring the mail-notification before/after diff) rather than
    #: inside the engine, so ``execution.py`` stays untouched. A re-activated
    #: node (loop) overwrites its stamp, so the clock restarts. Additive: absent
    #: entries fall back to the ``NONE`` criticality band (backward compatible).
    node_activated_at: dict[str, datetime] = Field(default_factory=dict)
    #: Repeat count per LOOP_END node id (K6) since the loop was last entered.
    #: The engine increments it each time a loop decision says "repeat" and
    #: resets the body, and holds it against ``LoopDecision.max_iterations``.
    #: A repeating loop removes the entries of the loops in its body: they
    #: begin anew with each of its rounds. Monitoring shows the same number.
    #: Additive with a safe default, so pre-loop instances stay valid.
    loop_iterations: dict[str, int] = Field(default_factory=dict)
    #: Work-item ownership per node id (E1, worklist state machine): the agent
    #: who claimed the activated step. At most one owner per step (W1); the
    #: entry is cleared on completion, return and the loop-iteration reset
    #: (W4). Additive with a safe default -- pre-E1 instances behave exactly
    #: as before (every step stays an open offer).
    claimed_by: dict[str, str] = Field(default_factory=dict)
    #: Wall-clock instant of the claim per node id, stamped at the API
    #: boundary (like ``node_activated_at`` -- the engine stays clock-free).
    #: Origin of the processing duration ("t_bearb from claim", rule B of the
    #: time-based worklist prioritisation) unless ``node_processing_since``
    #: names an earlier one.
    node_claimed_at: dict[str, datetime] = Field(default_factory=dict)
    #: Instant the processing duration of the current activation counts from,
    #: kept when the owner puts the step back or restarts it: the next claim
    #: -- whoever makes it -- continues that deadline instead of beginning a
    #: new one (:func:`procworks.worklist_priority.processing_origins`).
    #: Written at the API boundary on such a return/restart; dropped with the
    #: activation (completion, loop-iteration reset) and when the supervision
    #: returns or restarts the step. Additive with a safe default: without an
    #: entry the duration counts from ``node_claimed_at``.
    node_processing_since: dict[str, datetime] = Field(default_factory=dict)
    #: Fired escalation stages per node id for the *current* activation
    #: (T3/E9): the boundary sweep increments the counter as stages fire, the
    #: loop-iteration reset clears the body's entries (each round starts
    #: unescalated). Additive with a safe default.
    escalated_stages: dict[str, int] = Field(default_factory=dict)
    #: Runtime detail overlay per node id (E2): SUSPENDED (work paused) or
    #: FAILED (aborted, awaiting recovery). Absent entry = no detail. Cleared
    #: like claims on completion, return, reset and the loop-iteration reset.
    node_details: dict[str, NodeDetailState] = Field(default_factory=dict)
    #: Reason text of a FAILED detail (shown in worklists/monitoring; audit
    #: carries it too). Cleared together with the detail.
    node_detail_reason: dict[str, str] = Field(default_factory=dict)
    #: Net-time bookkeeping (E2 Stufe C, opt-in via
    #: ``TimeConstraint.pause_stops_clock``): accumulated seconds of *closed*
    #: pauses of the current activation, keyed by node id. Stamped/booked at
    #: the API boundary (the engine stays clock-free); cleared wherever claims
    #: are (completion, return, reset, loop-iteration reset) -- pause credit
    #: belongs to one activation. Additive with a safe default.
    node_paused_seconds: dict[str, float] = Field(default_factory=dict)
    #: Start instant of the *ongoing* pause per node id (present only while
    #: the node is SUSPENDED). Boundary-stamped on suspend; on resume the
    #: closed interval moves into ``node_paused_seconds``. Cleared like the
    #: detail overlay.
    node_suspended_at: dict[str, datetime] = Field(default_factory=dict)
    #: Data elements set by a data correction (``PUT …/data``) while the node
    #: was open (ACTIVATED/RUNNING), keyed by node id, sorted and unique. From
    #: the step's second run on (a repetition in a loop), a mandatory write of
    #: the step counts as supplied only when its completion brings the value
    #: or it is listed here for the step's *current* activation
    #: (:func:`procworks.validator.completion_value_findings`) -- a value left
    #: over from an earlier round does not. Recorded by
    #: :func:`procworks.execution.record_data_correction`; the node's entry is
    #: dropped on its completion and by the loop-iteration reset. Additive with
    #: a safe default (no entry: only the completion's own values count).
    data_corrected_in_activation: dict[str, list[str]] = Field(default_factory=dict)
    #: Completed activations per ACTIVITY node id: raised by one with every
    #: completion (:func:`procworks.execution.complete_activity`, every path),
    #: never lowered -- also not by the loop-iteration reset, which is the
    #: point: it tells whether the *step itself* ran before, so its current
    #: activation is a repetition
    #: (:func:`procworks.validator.is_repeated_activation`). A step on an XOR
    #: branch that a loop's first round did not take has no entry when it
    #: runs for the first time in a later round. Additive with a safe default:
    #: a case stored before the field existed counts a step as repeated only
    #: once it has a performer (``performed_by``) or completes again.
    node_completions: dict[str, int] = Field(default_factory=dict)
    #: Id and stored version this object was read (or last saved) with;
    #: ``None``: never stored. Not part of the model -- never serialised, never
    #: in the API. Only the stores read and set it, for the conditional save
    #: that refuses to overwrite a change made since the object was read
    #: (``procworks.store.stored_version``). ``model_copy`` carries it along,
    #: so the copies the operations and the engine work on keep it; a copy
    #: under a *new* id (a revision) no longer matches and counts as new.
    _stored_as: tuple[str, int] | None = PrivateAttr(default=None)


# --- integration runtime entities (roadmap E10-E13) ----------------------
# These carry no schema/correctness weight; they are persisted server-side by
# the integration boundary (the external-task runtime and the webhook outbox
# added in the later phases). They live here so the data model stays in one
# place; the validator never inspects them.


class ExternalTaskState(StrEnum):
    """Lifecycle state of an external task (roadmap E11)."""

    CREATED = "CREATED"
    LOCKED = "LOCKED"
    COMPLETED = "COMPLETED"
    INCIDENT = "INCIDENT"
    BPMN_ERROR = "BPMN_ERROR"
    #: Ended without being worked on: its step was no longer active (the case
    #: ended, the step was finished another way or removed), or it was a second
    #: open task of a step that already had one. Never handed out, pushed or
    #: completed again; ``ExternalTask.cancel_reason`` says why.
    CANCELLED = "CANCELLED"


#: States in which a task still occupies its step. A step holds at most one
#: task in these states -- the stores refuse a second one (in the database a
#: partial unique index on ``(instance_id, node_id)``), so two concurrent
#: callers can never both create the task of the same step.
OPEN_EXTERNAL_TASK_STATES = frozenset(
    {
        ExternalTaskState.CREATED,
        ExternalTaskState.LOCKED,
        ExternalTaskState.INCIDENT,
        ExternalTaskState.BPMN_ERROR,
    }
)


class ExternalTask(BaseModel):
    """An automatic activity exposed to an external worker (roadmap E11).

    Created when an automatic ``EXTERNAL_TASK`` step is activated; an outside
    worker fetches and locks it, then reports completion/failure. The
    ``instance_revision_guard`` makes the completion idempotent -- it is applied
    at most once even under at-least-once delivery (rule I5).

    A step has at most one *open* task (:data:`OPEN_EXTERNAL_TASK_STATES`) at
    a time, and every save is conditional on the version the task was read
    with (``_stored_as``): of two callers that read the same task, only the
    first can lock, complete or fail it.
    """

    id: str
    instance_id: str
    node_id: str
    topic: str
    state: ExternalTaskState = ExternalTaskState.CREATED
    worker_id: str | None = None
    lock_expires_at: float | None = None
    #: Earliest wall-clock time (epoch seconds) at which a CREATED task may be
    #: fetched again. Set by a failure with retries remaining (backoff); ``None``
    #: means immediately available.
    available_at: float | None = None
    retries_left: int = 5
    input_variables: dict[str, object] = Field(default_factory=dict)
    priority: PriorityLevel = PriorityLevel.MEDIUM
    instance_revision_guard: int = 0
    #: BPMN error code reported by the worker (state ``BPMN_ERROR``); ``None``
    #: otherwise.
    error_code: str | None = None
    #: Why a ``CANCELLED`` task ended: ``"step-ended"`` (its case ended or its
    #: step is no longer active -- found when the queue was read) or
    #: ``"duplicate"`` (a second open task of one step, closed when the
    #: database got its uniqueness rule). ``None`` for every other state.
    cancel_reason: str | None = None
    #: Id and stored version this task was read (or last saved) with, like
    #: ``ProcessInstance._stored_as``: never serialised, never in the API. The
    #: task store saves only if the stored version is still this one, so a
    #: worker can never lock (or report) a task another caller changed since.
    _stored_as: tuple[str, int] | None = PrivateAttr(default=None)


class Incident(BaseModel):
    """A captured failure of an external task after its retries are exhausted.

    Surfaced in the monitoring view and resolvable by an admin/operator; never
    blocks the pure engine, which keeps the step activated until resolved.
    """

    id: str
    external_task_id: str
    instance_id: str
    node_id: str
    message: str
    created_at: float
    resolved: bool = False


class WebhookSubscription(BaseModel):
    """A server-side subscription delivering domain events to a tool (E13).

    ``secret_ref`` references the HMAC signing secret in the server-side secret
    store; the secret itself never lives in the model (rule I4).
    """

    id: str
    url: str
    events: list[str] = Field(default_factory=list)
    secret_ref: str
    active: bool = True


class OutboxState(StrEnum):
    """Delivery lifecycle of a queued outbound webhook event (E13)."""

    PENDING = "PENDING"      # awaiting (first or retried) delivery
    DELIVERED = "DELIVERED"  # accepted by the receiver (2xx)
    FAILED = "FAILED"        # transient failure, will be retried after back-off
    DEAD = "DEAD"            # retries exhausted -> dead-letter
    #: Never to be delivered again: its subscription was deleted (the reason
    #: is in ``last_error``). Not a dead-letter -- nothing failed.
    DISCARDED = "DISCARDED"


#: Outbox states in which an entry may still be delivered. An entry in one of
#: them is *due* once ``next_attempt_at`` has passed. A dispatcher reserves a
#: due entry before delivering it by moving ``next_attempt_at`` to the end of
#: a lease (and counting the attempt), so while it delivers, the entry is not
#: due for anybody else; the outcome then leaves these states (or sets a
#: back-off). An entry still in them after its lease was abandoned and is due
#: again.
DUE_OUTBOX_STATES = frozenset({OutboxState.PENDING, OutboxState.FAILED})


class OutboxEntry(BaseModel):
    """One queued webhook delivery (transactional outbox row, E13).

    Persisted in the same step as the triggering domain event, so an event is
    never lost on a crash. A dispatcher later delivers it with a back-off retry,
    an HMAC signature and a per-target circuit breaker. ``delivery_id`` is unique
    per attempt-set so the receiver can de-duplicate (idempotent delivery).
    """

    id: str
    subscription_id: str
    event_type: str
    delivery_id: str
    url: str
    payload: dict[str, object] = Field(default_factory=dict)
    state: OutboxState = OutboxState.PENDING
    attempts: int = 0
    max_attempts: int = 5
    next_attempt_at: float = 0.0
    created_at: float = 0.0
    last_status: int | None = None
    last_error: str | None = None
    #: Secret reference for HMAC signing of a subscription-less push delivery
    #: (``HTTP_PUSH`` activity push). Subscription deliveries resolve the secret
    #: from the subscription instead; empty means "do not sign". Never the
    #: secret itself (rule I4).
    secret_ref: str = ""


class WebhookDelivery(BaseModel):
    """A single delivery attempt of an outbox entry (delivery log, E13)."""

    id: str
    outbox_id: str
    subscription_id: str
    event_type: str
    attempt: int
    at: float
    ok: bool
    status_code: int | None = None
    error: str | None = None


class MailOutboxState(StrEnum):
    """Delivery lifecycle of a queued e-mail notification (rule group N).

    Mirrors :class:`OutboxState` for the SMTP channel: an entry is ``PENDING``
    until a send attempt succeeds (``SENT``); a transient error puts it back to
    ``FAILED`` for a back-off retry; once the attempt budget is spent it becomes
    a ``DEAD`` dead-letter (never silently dropped).
    """

    PENDING = "PENDING"    # awaiting (first or retried) send
    SENT = "SENT"          # accepted by the SMTP server
    FAILED = "FAILED"      # transient failure, will be retried after back-off
    DEAD = "DEAD"          # retries exhausted -> dead-letter
    #: No mail server configured: the notification was dropped, never sent.
    #: Final (no retry), so configuring SMTP later does not flush a backlog of
    #: stale notifications -- and the outbox no longer claims "sent".
    DROPPED = "DROPPED"


#: Mail outbox states in which an entry may still be sent -- the same lease
#: rule as :data:`DUE_OUTBOX_STATES` (reserve before sending, due again only
#: after an abandoned lease).
DUE_MAIL_OUTBOX_STATES = frozenset({MailOutboxState.PENDING, MailOutboxState.FAILED})


class MailOutboxEntry(BaseModel):
    """One durably-queued modelled e-mail notification (transactional outbox, N).

    The durable counterpart of the best-effort :class:`~procworks.mail_runtime.
    MailMessage`: written to the mail outbox in the same boundary step that
    observes a task becoming ready, so a notification is never lost on a crash;
    a dispatcher later delivers it with a back-off retry and a dead-letter.

    ``dedup_key`` is the *idempotency key per activation* (instance + node +
    activation instant, see :func:`~procworks.mail_runtime.activation_dedup_key`):
    a given task activation is enqueued at most once, while a loop re-activation
    (a new activation instant) yields a fresh key and thus a fresh notification.
    The rendered ``recipients``/``subject``/``body`` are snapshotted at enqueue
    time so a later org edit cannot change an already-queued message.
    """

    id: str
    dedup_key: str
    instance_id: str
    node_id: str
    schema_id: str
    recipients: list[str] = Field(default_factory=list)
    subject: str = ""
    body: str = ""
    state: MailOutboxState = MailOutboxState.PENDING
    attempts: int = 0
    max_attempts: int = 5
    next_attempt_at: float = 0.0
    created_at: float = 0.0
    last_error: str | None = None


# --- absence / deputy substitution (operational runtime state) -----------


class AbsenceEntry(BaseModel):
    """A recorded absence (vacation / out-of-office) of an agent for a window.

    Purely **operational runtime state** -- like the activation clock stamps and
    the mail outbox it lives *outside* the correctness model: it is never part of
    a :class:`ProcessSchema`, carries no validator rule, and never changes how a
    model is validated. Its only effect is at runtime, on the *concrete* eligible
    set (:func:`procworks.assignment.eligible_agents`): while ``now`` lies within
    ``[start_at, end_at]`` the agent's deputy (``Agent.deputy_id``) is added to
    the worklist **in parallel** to the agent.

    Crucially the agent itself is **never removed** from the eligible set by an
    absence -- absence only *adds* the deputy. An absence therefore can never
    leave a task without an assignee, so an unregistered deputy cannot stall an
    instance (the safety invariant): worst case the task simply stays with the
    (absent) agent.

    ``start_at``/``end_at`` are timezone-aware instants (inclusive window);
    ``end_at >= start_at`` is checked at the API boundary. ``note`` is an optional
    free-text reason shown back to the agent.
    """

    id: str
    agent_id: str
    start_at: datetime
    end_at: datetime
    note: str = ""

