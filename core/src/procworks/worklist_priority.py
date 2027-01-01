# SPDX-License-Identifier: BUSL-1.1
"""Time-based, automatic worklist prioritisation (read-only view logic).

This module turns the *target times* modelled on activities into the runtime
ordering of every agent's todo list: a task that is about to blow its target
time rises to the top, an overdue task sits above everything else. It is
deliberately a **boundary /
view** concern, exactly like ``metrics.py`` and ``assignment.py``:

* it holds **no state** and **persists nothing** -- the criticality of a task
  is *derived* at read time from the schema target times, the instance
  activation clock and the current wall-clock, just like ``WorkItemPriority``
  derives its level and never stores it;
* it changes **no** correctness rule -- ``validator.py`` and ``execution.py``
  are untouched. Correctness by Construction stays intact (leitplanke L2).

The logic is pure and clock-injected (``TimeContext.now``), so it is fully
deterministic and testable with a fake clock, without the API (step Z0).

Consistency note (a design alternative that was rejected): an early draft
proposed deriving the node activation time from the audit log (variant P1). The audit log
has **no** node-activation event (only ``INSTANCE_CREATED`` /
``ACTIVITY_STARTED`` / ``ACTIVITY_COMPLETED``), so that derivation would require
replaying the engine's activation semantics (walking back through gateways and
loops) outside the engine -- fragile and a duplication of core logic. The
robust, precise mechanism is therefore the explicit
``ProcessInstance.node_activated_at`` clock stamped at the API boundary; this
module only *reads* it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from procworks.model import (
    CRITICALITY_RANK,
    EdgeType,
    ProcessInstance,
    ProcessSchema,
    TimeConstraint,
    TimeCriticality,
)

#: Consumption-ratio thresholds of the criticality bands (Section 5.1). Kept as
#: named constants so the bands stay explainable and can later be made
#: configurable per process/priority class without touching the formula.
WARNING_THRESHOLD = 0.5
AT_RISK_THRESHOLD = 0.8

_log = logging.getLogger(__name__)


def shifted(moment: datetime, seconds: float, what: str) -> datetime | None:
    """``moment + seconds`` as a datetime, or ``None`` when not representable.

    The one guarded place where a modelled time value becomes an instant (due
    time, process deadline, escalation stage). The validator bounds every such
    value to ``MAX_TIME_SECONDS`` (T1/T3), but a schema stored before that
    bound existed can still carry ``1e12`` or ``1e300`` seconds -- beyond the
    year 9999, so ``timedelta``/``datetime`` raise ``OverflowError``. That
    used to surface as a 500 on every worklist read (the escalation sweep runs
    before each of them), for all agents.

    Parameters:
        moment: The clock origin (activation, claim, instance start, due time).
        seconds: The offset to add; any float, also non-finite.
        what: Short label for the log line (e.g. ``"due time of n_3"``).

    Returns:
        The shifted instant, or ``None`` if it cannot be represented (overflow,
        NaN). Callers treat ``None`` as "no due date" -- the task then simply
        takes no part in the time ordering or the escalation, which is the
        honest statement about a target time of millennia. The case is logged
        as a warning so the operator can find and fix the schema.
    """

    try:
        return moment + timedelta(seconds=seconds)
    except (OverflowError, ValueError):
        _log.warning(
            "time value of %s is not representable (%r s); treated as no due date",
            what,
            seconds,
        )
        return None


def target_seconds(constraint: TimeConstraint | None) -> float | None:
    """Resolve the reaction target time of a node (fallback rule S).

    Returns ``target_lead_seconds`` when set (the SLA reaction time measured from
    activation), otherwise ``max_duration_seconds`` as a pragmatic fallback so a
    single annotated duration already drives the automatic ordering. Returns
    ``None`` when neither is set -- the task then takes no part in the time
    ordering.
    """

    if constraint is None:
        return None
    if constraint.target_lead_seconds is not None:
        return constraint.target_lead_seconds
    return constraint.max_duration_seconds


def pause_credit_seconds(
    constraint: TimeConstraint | None,
    paused_seconds: float | None,
    suspended_at: datetime | None,
    now: datetime,
) -> float:
    """Resolve the due-clock credit earned by pauses (net time, E2 Stufe C).

    Returns ``0.0`` unless the modeller opted in via
    ``TimeConstraint.pause_stops_clock`` -- the default keeps the deliberate
    anti-loophole stance: suspending never
    defers a deadline. With the opt-in, the credit is the sum of all *closed*
    pauses of the current activation plus the ongoing pause (if the step is
    suspended right now), so the elapsed clock freezes for the duration of
    every pause. Fed by the boundary-stamped
    ``ProcessInstance.node_paused_seconds`` / ``node_suspended_at``.
    """

    if constraint is None or not constraint.pause_stops_clock:
        return 0.0
    credit = max(0.0, paused_seconds or 0.0)
    if suspended_at is not None:
        credit += max(0.0, (now - suspended_at).total_seconds())
    return credit


def processing_origins(instance: ProcessInstance) -> dict[str, datetime]:
    """From when the processing duration of each claimed step counts.

    The ``claimed_at`` input of :func:`effective_clock`, read in this one
    place for the worklist bands and the escalation sweep. A step has one
    processing deadline per activation: it counts from the claim -- or, when
    the owner had put the step back or restarted it before, from the instant
    kept then (``ProcessInstance.node_processing_since``). Returning a task
    and claiming it again therefore leaves its due instant where it was.

    :param instance: the case (read only).
    :returns: node id -> origin, for claimed steps with a claim stamp only.
        A step nobody holds has no entry, also if an instant is kept for it:
        an open offer is measured from its activation.
    """

    kept = instance.node_processing_since
    return {
        node_id: kept.get(node_id, claimed_at)
        for node_id, claimed_at in instance.node_claimed_at.items()
    }


def effective_clock(
    constraint: TimeConstraint | None,
    activated_at: datetime | None,
    claimed_at: datetime | None,
    pause_credit: float = 0.0,
) -> tuple[float | None, datetime | None]:
    """Resolve the effective (target seconds, clock origin) of an open task.

    The ONE shared due-time computation behind the worklist bands and the
    escalation sweep (T3/E9), so both always agree on when a task is overdue:

    * **Rule B**: once the task is
      **claimed** and carries a modelled processing duration
      (``max_duration_seconds``), the clock is t_bearb -- the duration
      measured from the claim instant (``claimed_at``; callers obtain it from
      :func:`processing_origins`, which keeps the deadline of the activation
      over a return or restart by the owner).
    * Otherwise the reaction clock applies unchanged: ``target_lead_seconds``
      (fallback rule S: ``max_duration_seconds``) measured from activation.

    ``pause_credit`` (net time, E2 Stufe C) shifts the returned origin forward
    by the credited pause seconds -- callers obtain it from
    :func:`pause_credit_seconds`, so a step whose constraint opted in via
    ``pause_stops_clock`` is due later by exactly its pause time. The default
    ``0.0`` keeps the historical behaviour.

    Returns ``(None, None)``-ish parts when no statement is possible (no
    constraint, no stamp, or a pause credit that pushes the origin beyond the
    representable range) -- callers fall back to the NONE band / no sweep.
    """

    if constraint is None:
        return None, None
    origin: datetime | None
    if claimed_at is not None and constraint.max_duration_seconds is not None:
        origin = claimed_at
        target: float | None = constraint.max_duration_seconds
    else:
        origin = activated_at
        target = target_seconds(constraint)
    if origin is not None and pause_credit > 0:
        origin = shifted(origin, pause_credit, "pause credit")
    return target, origin


def criticality_from_ratio(ratio: float) -> TimeCriticality:
    """Map a consumption ratio ``rho`` to its criticality band (Section 5.1).

    ``rho < 0.5`` -> ON_TRACK, ``0.5 <= rho < 0.8`` -> WARNING,
    ``0.8 <= rho < 1.0`` -> AT_RISK, ``rho >= 1.0`` -> OVERDUE.
    """

    if ratio >= 1.0:
        return TimeCriticality.OVERDUE
    if ratio >= AT_RISK_THRESHOLD:
        return TimeCriticality.AT_RISK
    if ratio >= WARNING_THRESHOLD:
        return TimeCriticality.WARNING
    return TimeCriticality.ON_TRACK


def _bump(band: TimeCriticality) -> TimeCriticality:
    """Raise a band by one step (WARNING -> AT_RISK -> OVERDUE), capped at
    OVERDUE; ``NONE`` is never bumped (no time statement)."""

    order = [
        TimeCriticality.ON_TRACK,
        TimeCriticality.WARNING,
        TimeCriticality.AT_RISK,
        TimeCriticality.OVERDUE,
    ]
    if band not in order:
        return band
    return order[min(order.index(band) + 1, len(order) - 1)]


def remaining_critical_path_seconds(
    schema: ProcessSchema, node_id: str
) -> float | None:
    """Longest accumulated target duration from ``node_id`` to any END node.

    A *forward* dynamic program (this node's own duration plus the longest path
    ahead of it), the mirror image of the validator's start->node critical path
    ``validator._critical_path_seconds``. It is used for the process-deadline
    slack (Section 5.2): how much target work still lies between an open task and
    the end of the process. Returns ``None`` if the control graph is not a
    well-formed DAG (e.g. during incremental construction) -- the slack factor is
    then simply omitted.

    The two DPs are intentionally kept separate: the validator's version runs
    forward from START (completion time), this one runs backward from a node
    (remaining work), so reusing the validator function verbatim -- as the
    early draft assumed -- is not possible.
    """

    nodes = schema.nodes
    if node_id not in nodes:
        return None

    succ: dict[str, list[str]] = {nid: [] for nid in nodes}
    outdegree: dict[str, int] = {nid: 0 for nid in nodes}
    for edge in schema.edges:
        if edge.type is not EdgeType.CONTROL:
            continue  # SYNC (K4) is ordering-only, not remaining work
        if edge.source in nodes and edge.target in nodes:
            succ[edge.source].append(edge.target)
            outdegree[edge.source] += 1

    def duration(nid: str) -> float:
        constraint = schema.time_constraints.get(nid)
        if constraint is None or constraint.max_duration_seconds is None:
            return 0.0
        return constraint.max_duration_seconds

    # Reverse topological longest path: process nodes once all successors are
    # done. ``longest[n]`` = duration(n) + max longest over successors.
    remaining_out = dict(outdegree)
    longest: dict[str, float] = {}
    pred: dict[str, list[str]] = {nid: [] for nid in nodes}
    for src, targets in succ.items():
        for tgt in targets:
            pred[tgt].append(src)

    queue = [nid for nid, deg in outdegree.items() if deg == 0]
    visited = 0
    while queue:
        current = queue.pop()
        visited += 1
        best_ahead = max((longest[t] for t in succ[current]), default=0.0)
        longest[current] = duration(current) + best_ahead
        for p in pred[current]:
            remaining_out[p] -= 1
            if remaining_out[p] == 0:
                queue.append(p)
    if visited != len(nodes):  # a cycle -> not a DAG, leave the factor out
        return None
    return longest.get(node_id)


@dataclass
class TimeContext:
    """The runtime clock inputs for prioritising one instance's worklist.

    Injected rather than read from a global clock so the whole logic is
    deterministic and testable with a fake ``now`` (step Z0).
    """

    #: Current wall-clock time (the "reading time").
    now: datetime
    #: Per-node activation time (``ProcessInstance.node_activated_at``).
    activated_at: dict[str, datetime] = field(default_factory=dict)
    #: Instance creation time, origin of the process-deadline slack; optional.
    started_at: datetime | None = None
    #: Whole-process deadline in seconds (``ProcessSchema.deadline_seconds``).
    deadline_seconds: float | None = None
    #: Per-node origin of the processing duration (:func:`processing_origins`:
    #: the claim time, or the earlier one kept for the activation). Feeds
    #: rule B: once claimed, a node
    #: with a modelled processing duration is measured from its claim.
    claimed_at: dict[str, datetime] = field(default_factory=dict)
    #: Accumulated closed pause seconds per node
    #: (``ProcessInstance.node_paused_seconds``, net time E2 Stufe C). Only
    #: consumed when the node's constraint opted in via ``pause_stops_clock``.
    paused_seconds: dict[str, float] = field(default_factory=dict)
    #: Start of the ongoing pause per node
    #: (``ProcessInstance.node_suspended_at``); present while suspended.
    suspended_at: dict[str, datetime] = field(default_factory=dict)


@dataclass(frozen=True)
class TimeAssessment:
    """The derived time view of a single open task (never persisted)."""

    #: Resolved reaction target time in seconds (fallback rule S), or ``None``.
    target_seconds: float | None
    #: Seconds elapsed since the node became ready, or ``None`` without a clock.
    elapsed_seconds: float | None
    #: Absolute due time (activation + target), or ``None``.
    due_at: datetime | None
    #: Target minus elapsed; negative once overdue. ``None`` without a target.
    remaining_seconds: float | None
    #: The criticality band (already including the process-slack bump).
    criticality: TimeCriticality


def assess(
    schema: ProcessSchema, node_id: str, ctx: TimeContext
) -> TimeAssessment:
    """Derive the full time view of one open task (Sections 5.1-5.2).

    Returns the ``NONE`` band (and all-``None`` numbers) when the task has no
    resolvable target time or no activation stamp yet, so an unannotated model or
    a pre-feature instance behaves exactly as before (backward compatible).
    The same ``NONE`` band answers a target time whose due date is not
    representable (a schema stored before the T1 upper bound, see
    :func:`shifted`); an unrepresentable process deadline only drops the
    slack bump.
    """

    constraint = schema.time_constraints.get(node_id)
    target, origin = effective_clock(
        constraint,
        ctx.activated_at.get(node_id),
        ctx.claimed_at.get(node_id),
        pause_credit_seconds(
            constraint,
            ctx.paused_seconds.get(node_id),
            ctx.suspended_at.get(node_id),
            ctx.now,
        ),
    )
    if target is None or target <= 0 or origin is None:
        return TimeAssessment(
            target_seconds=target,
            elapsed_seconds=None,
            due_at=None,
            remaining_seconds=None,
            criticality=TimeCriticality.NONE,
        )

    due_at = shifted(origin, target, f"node {node_id}")
    if due_at is None:
        # Stored before the T1 upper bound existed: no representable due date.
        return TimeAssessment(
            target_seconds=target,
            elapsed_seconds=None,
            due_at=None,
            remaining_seconds=None,
            criticality=TimeCriticality.NONE,
        )
    elapsed = (ctx.now - origin).total_seconds()
    remaining = target - elapsed
    band = criticality_from_ratio(elapsed / target)

    # Process-deadline slack (Section 5.2, optional second factor): when the
    # remaining wall-clock to the deadline is smaller than the target work still
    # ahead of this node, the step's criticality is raised one band. Omitted
    # geräuschlos when there is no deadline / start time / well-formed DAG.
    if (
        band is not TimeCriticality.OVERDUE
        and ctx.deadline_seconds is not None
        and ctx.started_at is not None
    ):
        remaining_ahead = remaining_critical_path_seconds(schema, node_id)
        deadline_at = shifted(ctx.started_at, ctx.deadline_seconds, "process deadline")
        if remaining_ahead is not None and deadline_at is not None:
            slack = (deadline_at - ctx.now).total_seconds() - remaining_ahead
            if slack < 0:
                band = _bump(band)

    return TimeAssessment(
        target_seconds=target,
        elapsed_seconds=elapsed,
        due_at=due_at,
        remaining_seconds=remaining,
        criticality=band,
    )


def sort_key(
    criticality: TimeCriticality,
    priority_rank: int,
    due_at: datetime | None,
    label: str,
    node_id: str,
) -> tuple[int, int, float, str, str]:
    """The lexicographic worklist sort key (Section 5.3, descending urgency).

    Ordered by (1) time criticality band -- deadline risk always dominates,
    (2) static business priority as the tie-break within a band, (3) earliest
    due date (EDD) so what breaks first comes first, (4) label/node_id for a
    stable, reproducible tail. Deliberately *not* a weighted score: a
    lexicographic banding is deterministic, testable and explainable (L4).

    Sort the list ascending by this key for the most-urgent-first ordering
    (ranks are negated so higher rank sorts earlier).
    """

    due = due_at.timestamp() if due_at is not None else float("inf")
    return (-CRITICALITY_RANK[criticality], -priority_rank, due, label, node_id)
