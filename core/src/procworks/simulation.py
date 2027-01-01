# SPDX-License-Identifier: BUSL-1.1
"""Read-only what-if simulation of one schema run (roadmap E6).

A **pure** module like ``metrics.py``: :func:`simulate` drives a throw-away
in-memory instance through the *pure* engine -- no context, no store, no
audit, no mail, no external tasks, no clock stamps -- so the token walk uses
exactly the operational semantics while being strictly side-effect free.
The result is a synthetic marking view the web
client renders with the same graph as every runtime view, plus the chosen
XOR branches, the expected duration over the executed path and advisory
findings (German, like the model hints -- user-facing aid, never a verdict).
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from procworks import execution as exe
from procworks.model import (
    EdgeType,
    InstanceState,
    NodeState,
    NodeType,
    ProcessInstance,
    ProcessSchema,
    loop_block,
)

#: Default round cap for loops: with static seeded values a REPEAT-UNTIL
#: either exits at once or repeats until its bound, if it has one, so the
#: simulation cuts off honestly after this many repetitions in total -- over
#: all loops and all rounds of the loops around them.
MAX_LOOP_ITERATIONS = 25


class SimulationResult(BaseModel):
    """Outcome of one side-effect-free token walk (never persisted)."""

    #: True when the walk reached the END node with the seeded values.
    completed: bool
    #: Completion order of the interactive/automatic work steps.
    executed: list[str] = Field(default_factory=list)
    #: Final node marking -- a synthetic instance view for rendering.
    node_states: dict[str, NodeState] = Field(default_factory=dict)
    #: Chosen XOR branch (split node id -> chosen target node id).
    decisions: dict[str, str] = Field(default_factory=dict)
    #: Simulated repeat counts per LOOP_END node id.
    loop_iterations: dict[str, int] = Field(default_factory=dict)
    #: Data values at the end of the walk (the seeded values).
    data_values: dict[str, object] = Field(default_factory=dict)
    #: Longest target-duration path over the *executed* nodes (parallel
    #: branches count as their maximum, loop bodies multiplied by their
    #: simulated rounds), or ``None`` without time annotations.
    expected_duration_seconds: float | None = None
    #: Advisory findings (abort reason, loop cap) -- German, display-only.
    findings: list[str] = Field(default_factory=list)


def simulate(
    schema: ProcessSchema,
    data: dict[str, object] | None = None,
    *,
    loop_cap: int = MAX_LOOP_ITERATIONS,
) -> SimulationResult:
    """Run one deterministic, side-effect-free token walk (E6).

    Seeds a throw-away instance with ``data`` (drafts allowed -- semantic
    validation happens while modelling), then repeatedly completes the
    alphabetically first ready activity: deterministic and reproducible; the
    interleaving of parallel branches affects neither path nor duration. The
    walk assumes steps deliver exactly the seeded values (static); a missing
    decision value aborts with a clear finding -- which *is* the insight.

    Args:
        schema: The model to walk; a draft is allowed.
        data: The seeded values, by data element id.
        loop_cap: Repetitions the walk takes in total before it stops with a
            finding. The walk counts them itself: the counts of the instance
            do not add up to them, because a loop inside another one begins
            anew with each round of the outer one.

    Returns:
        The marking, the completed steps in order, the expected duration and
        the findings. ``completed`` is False for every walk that stopped early.
        A walk the cap stopped carries no expected duration -- its rounds were
        cut off, so any figure would be wrong -- and its finding calls the
        process endless unless every loop of the model has a bound
        (:func:`_loop_cap_finding`).
    """

    try:
        instance = exe.instantiate(
            schema,
            "simulation",
            allow_unreleased=True,
            is_test=True,
            initial_data=dict(data or {}),
        )
    except exe.ExecutionError as err:
        return SimulationResult(
            completed=False,
            findings=[f"Abbruch beim Start: {_engine_reason(err)}"],
        )

    executed: list[str] = []
    findings: list[str] = []
    # Hard guard against any unforeseen non-progress: generous, never the
    # mechanism that ends a loop (the loop cap below reports first).
    max_steps = max(1, len(schema.nodes)) * (loop_cap + 2)
    # Repetitions walked so far, over all loops.
    repetitions = 0
    capped = False
    while instance.state is InstanceState.RUNNING:
        ready = sorted(exe.worklist(instance, schema))
        if not ready:
            findings.append(
                "Die Simulation kommt nicht weiter: keine bereite Aktivität "
                "(der Vorgang wartet, z. B. auf einen Teilprozess)."
            )
            break
        node_id = ready[0]
        if len(executed) >= max_steps:  # pragma: no cover - loop cap fires first
            findings.append("Abbruch: Schrittlimit der Simulation erreicht.")
            break
        counted = dict(instance.loop_iterations)
        try:
            instance = exe.complete_activity(instance, schema, node_id)
        except exe.ExecutionError as err:
            findings.append(
                f"Abbruch bei „{_label_of(schema, node_id)}“: {_engine_reason(err)}"
            )
            break
        executed.append(node_id)
        # A repeating loop raises its own count and removes the counts of the
        # loops in its body, so every rise of a count is one repetition; a
        # count that went away is none.
        repetitions += sum(
            max(0, count - counted.get(end_id, 0))
            for end_id, count in instance.loop_iterations.items()
        )
        if repetitions > loop_cap:
            findings.append(_loop_cap_finding(schema, loop_cap))
            capped = True
            break

    return SimulationResult(
        completed=instance.state is InstanceState.COMPLETED,
        executed=executed,
        node_states=dict(instance.node_states),
        decisions=dict(instance.decisions),
        loop_iterations=dict(instance.loop_iterations),
        data_values=dict(instance.data_values),
        expected_duration_seconds=(
            None if capped else _expected_duration(schema, instance)
        ),
        findings=findings,
    )


def _label_of(schema: ProcessSchema, node_id: str) -> str:
    """Display name of a step in a simulation finding.

    The node's label, or its id when the node has no label or is unknown.
    Deliberately not ``validator.node_name``: that one describes unlabelled
    gateways by type, while a simulation only ever names activities here.
    """

    node = schema.nodes.get(node_id)
    return (node.label or node_id) if node is not None else node_id


def _expected_duration(
    schema: ProcessSchema, instance: ProcessInstance
) -> float | None:
    """Longest target-duration path over the executed (COMPLETED) nodes.

    The runtime twin of the validator's T2 critical path, restricted to the
    walk that actually happened: skipped branches drop out, parallel branches
    contribute their maximum, and loop-block nodes are multiplied by their
    *simulated* round count (unlike T2, which needs the modelled
    ``max_iterations`` bound at design time). ``None`` without any time
    annotation -- no fake precision.
    """

    if not schema.time_constraints:
        return None

    multiplier = _loop_multipliers(schema, instance)
    completed = {
        nid
        for nid, state in instance.node_states.items()
        if state is NodeState.COMPLETED
    }
    if not completed:
        return 0.0

    durations = {
        nid: _node_duration(schema, multiplier, nid) for nid in completed
    }
    return _longest_completed_path(schema, completed, durations)


def _loop_cap_finding(schema: ProcessSchema, loop_cap: int) -> str:
    """The finding of a walk that stopped at the round cap.

    Args:
        schema: The simulated schema.
        loop_cap: The cap that stopped it.

    Returns:
        When every loop of the model has a bound, the process does end once
        the bounds are reached -- only later than the simulation follows it --
        so the text does not call it endless and does not ask for a bound that
        is already set. With any loop without a bound the text stays the one
        it always was ("endlos", both remedies).

        The question is put to the model, never to the loops that repeated so
        far: loops with a bound can fill the cap alone before a loop without
        one around or behind them gets its turn, and the walk would then
        promise an end that never comes.
    """

    every_loop_bounded = all(
        (decision := schema.loop_decisions.get(node_id)) is not None
        and decision.max_iterations is not None
        for node_id, node in schema.nodes.items()
        if node.type is NodeType.LOOP_END
    )
    if every_loop_bounded:
        return (
            f"Schleifen-Abbruch: Mit diesen Werten wiederholt der Prozess, bis die "
            f"Höchstzahlen seiner Schleifen erreicht sind – das sind mehr als "
            f"{loop_cap} Runden, die Simulation bricht hier ab. Prüfen Sie das "
            f"Wiederholen-Merkmal."
        )
    return (
        f"Schleifen-Abbruch: Mit diesen Werten wiederholt der Prozess "
        f"endlos (nach {loop_cap} Runden abgebrochen). Prüfen Sie das "
        f"Wiederholen-Merkmal oder setzen Sie eine Höchstzahl an "
        f"Durchläufen."
    )


def _loop_multipliers(
    schema: ProcessSchema, instance: ProcessInstance
) -> dict[str, float]:
    """Factor by which each loop-block node's duration counts in the walk.

    Args:
        schema: The simulated schema.
        instance: The finished throw-away instance; its ``loop_iterations``
            (per ``LOOP_END`` id) hold the simulated repeat counts.

    Returns:
        ``node id -> factor`` for every node inside a loop block that ran more
        than once (body plus ``LOOP_START``/``LOOP_END``). A loop that ran a
        single round contributes no entry, so callers default to ``1.0``.
        Nested loops multiply: an inner body counts outer rounds times inner
        rounds. A ``LOOP_START`` whose block cannot be resolved is skipped
        (only reachable for schemas that are not K6a-valid).
    """

    multiplier: dict[str, float] = {}
    for nid, node in schema.nodes.items():
        if node.type is not NodeType.LOOP_START:
            continue
        try:
            end_id, body = loop_block(schema, nid)
        except ValueError:  # pragma: no cover - K6a-valid schemas only
            continue
        rounds = instance.loop_iterations.get(end_id, 0) + 1
        if rounds > 1:
            for member in body | {nid, end_id}:
                multiplier[member] = multiplier.get(member, 1.0) * rounds
    return multiplier


def _node_duration(
    schema: ProcessSchema, multiplier: dict[str, float], node_id: str
) -> float:
    """Target duration one node contributes to the expected duration.

    Args:
        schema: The simulated schema (source of the time constraints).
        multiplier: Loop factors from :func:`_loop_multipliers`.
        node_id: The node to weigh.

    Returns:
        The node's ``max_duration_seconds`` times its loop factor. A node
        without a time constraint, or with a constraint that sets no maximum
        duration, contributes ``0.0`` -- it still lies on the path, it just
        adds no time.
    """

    constraint = schema.time_constraints.get(node_id)
    base = 0.0
    if constraint is not None and constraint.max_duration_seconds is not None:
        base = constraint.max_duration_seconds
    return base * multiplier.get(node_id, 1.0)


def _longest_completed_path(
    schema: ProcessSchema, completed: set[str], durations: dict[str, float]
) -> float:
    """Longest weighted path through the completed nodes (topological walk).

    Only CONTROL edges between two completed nodes count: skipped branches
    drop out, and parallel branches meet at their join, which takes the
    maximum of its predecessors. SYNC edges (K4) only order execution and are
    ignored, consistent with the validator's T2 critical path.

    Args:
        schema: The simulated schema (source of the edges).
        completed: Ids of the nodes the walk completed; must not be empty.
        durations: Weighted duration per completed node.

    Returns:
        The largest accumulated duration of any completed node, ``0.0`` when
        no node could be reached in topological order.
    """

    indegree = {nid: 0 for nid in completed}
    succ: dict[str, list[str]] = {nid: [] for nid in completed}
    pred: dict[str, list[str]] = {nid: [] for nid in completed}
    for edge in schema.edges:
        if edge.type is not EdgeType.CONTROL:
            continue  # SYNC (K4) is ordering-only (consistent with T2)
        if edge.source in completed and edge.target in completed:
            succ[edge.source].append(edge.target)
            pred[edge.target].append(edge.source)
            indegree[edge.target] += 1

    longest: dict[str, float] = {}
    queue = [nid for nid, deg in indegree.items() if deg == 0]
    while queue:
        current = queue.pop()
        best = max(
            (longest[p] for p in pred[current] if p in longest),
            default=0.0,
        )
        longest[current] = best + durations[current]
        for target in succ[current]:
            indegree[target] -= 1
            if indegree[target] == 0:
                queue.append(target)
    return max(longest.values(), default=0.0)


def _engine_reason(err: exe.ExecutionError) -> str:
    """German reason for an engine refusal inside a simulation.

    Simulation findings are plain sentences (no codes), so the few refusals a
    what-if run realistically hits are worded here; anything else falls back
    to the technical message rather than hiding it.
    """

    element = err.params.get("element", "")
    texts = {
        "EX.value-missing": f"Für die Entscheidung fehlt der Wert „{element}“.",
        "EX.no-branch": f"Für den Wert von „{element}“ passt kein Zweig der Entscheidung.",
        "EX.no-decision": "Eine Entscheidung hat keine Regel, nach der sie verzweigt.",
        "EX.loop-broken": (
            "Eine Schleife wiederholt sich ohne Arbeit dazwischen – das Modell ist "
            "nicht sauber geschachtelt und muss korrigiert werden."
        ),
        "EX.target-missing": "Ein Teil- oder Folgeprozess ist nicht (mehr) vorhanden.",
        "EX.not-released": "Der Prozess ist nicht freigegeben.",
    }
    return texts.get(err.code, err.message)
