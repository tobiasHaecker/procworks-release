# SPDX-License-Identifier: BUSL-1.1
"""E6: side-effect-free what-if simulation.

The walk uses the pure engine on a throw-away instance: chosen XOR branches
and loop rounds follow the seeded values, a missing decision value aborts
with a clear finding, endless loops hit the cap, and the expected duration
is the longest target-duration path over the executed nodes -- parallel
branches as maximum, loop bodies multiplied by their simulated rounds.
Purity is asserted directly: a simulation leaves no instance behind.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from procworks import (
    AccessMode,
    BranchSpec,
    DataType,
    LoopCell,
    NodeState,
    add_data_element,
    conditional_insert,
    connect_data,
    create_empty_schema,
    insert_loop,
    parallel_insert,
    serial_insert,
    set_time_constraint,
)
from procworks import api as api_module
from procworks.model import TimeConstraint
from procworks.simulation import simulate

client = TestClient(api_module.app)


def _nid(schema: object, label: str) -> str:
    return next(n.id for n in schema.nodes.values() if n.label == label)  # type: ignore[attr-defined]


def _xor_schema():
    """Erfassen writes 'eilig'; XOR branches Schnell (true) / Gruendlich."""

    schema = create_empty_schema("Sim")
    schema = serial_insert(schema, "Erfassen", after_node_id="start")
    schema = add_data_element(schema, "eilig", DataType.BOOLEAN, element_id="eilig")
    schema = connect_data(schema, _nid(schema, "Erfassen"), "eilig", AccessMode.WRITE)
    return conditional_insert(
        schema,
        after_node_id=_nid(schema, "Erfassen"),
        discriminator="eilig",
        branches=[
            BranchSpec(label="Schnell", bool_value=True),
            BranchSpec(label="Gruendlich", bool_value=False),
        ],
    )


def test_simulation_takes_the_branch_the_values_select() -> None:
    schema = _xor_schema()
    fast = simulate(schema, {"eilig": True})
    assert fast.completed
    assert fast.node_states[_nid(schema, "Schnell")] is NodeState.COMPLETED
    assert fast.node_states[_nid(schema, "Gruendlich")] is NodeState.SKIPPED
    assert list(fast.decisions.values()) == [_nid(schema, "Schnell")]

    slow = simulate(schema, {"eilig": False})
    assert slow.node_states[_nid(schema, "Gruendlich")] is NodeState.COMPLETED
    assert slow.node_states[_nid(schema, "Schnell")] is NodeState.SKIPPED


def test_simulation_reports_a_missing_decision_value() -> None:
    result = simulate(_xor_schema(), {})
    assert not result.completed
    assert any("Abbruch" in f for f in result.findings)


def test_simulation_runs_loops_and_caps_endless_repetition() -> None:
    schema = create_empty_schema("Schleife")
    schema = serial_insert(schema, "Erfassen", after_node_id="start")
    schema = add_data_element(schema, "disc", DataType.INTEGER, element_id="disc")
    schema = insert_loop(
        schema,
        _nid(schema, "Erfassen"),
        "Pruefen",
        discriminator="disc",
        cells=[LoopCell(repeat=False, upper=1), LoopCell(repeat=True)],
    )
    le = next(nid for nid, n in schema.nodes.items() if n.type.value == "LOOP_END")

    exits = simulate(schema, {"disc": 0})
    assert exits.completed and exits.loop_iterations.get(le, 0) == 0

    endless = simulate(schema, {"disc": 5}, loop_cap=7)
    assert not endless.completed
    assert endless.loop_iterations[le] >= 7
    assert any("Schleifen-Abbruch" in f for f in endless.findings)


def test_simulation_duration_uses_maximum_of_parallel_branches() -> None:
    schema = create_empty_schema("Parallel")
    schema = parallel_insert(schema, ["Links", "Rechts"], after_node_id="start")
    schema = set_time_constraint(
        schema, _nid(schema, "Links"), TimeConstraint(max_duration_seconds=100)
    )
    schema = set_time_constraint(
        schema, _nid(schema, "Rechts"), TimeConstraint(max_duration_seconds=40)
    )
    result = simulate(schema)
    assert result.completed
    assert result.expected_duration_seconds == 100  # max, not sum


def test_simulation_duration_multiplies_simulated_loop_rounds() -> None:
    schema = create_empty_schema("Runden")
    schema = serial_insert(schema, "Erfassen", after_node_id="start")
    schema = add_data_element(schema, "disc", DataType.INTEGER, element_id="disc")
    schema = insert_loop(
        schema,
        _nid(schema, "Erfassen"),
        "Pruefen",
        discriminator="disc",
        cells=[LoopCell(repeat=False, upper=1), LoopCell(repeat=True)],
        max_iterations=3,  # the engine brake ends the endless seed after 3 runs
    )
    schema = set_time_constraint(
        schema, _nid(schema, "Pruefen"), TimeConstraint(max_duration_seconds=10)
    )
    result = simulate(schema, {"disc": 5})
    assert result.completed  # the modelled brake, not the simulation cap
    assert result.expected_duration_seconds == 30  # 3 simulated rounds x 10s
    assert not result.findings


def _nested_loops(outer: int | None, inner: int | None, inner_steps: int = 1):
    """Outer loop [Aussen → inner loop [Innen, …]], each with its bound."""

    schema = create_empty_schema("Verschachtelt")
    after = "start"
    for label, element, bound in (("Aussen", "na", outer), ("Innen", "nb", inner)):
        schema = add_data_element(schema, element, DataType.BOOLEAN, element_id=element)
        schema = insert_loop(schema, after, label, discriminator=element, max_iterations=bound)
        after = _nid(schema, label)
    for number in range(2, inner_steps + 1):
        schema = serial_insert(schema, f"Innen {number}", after_node_id=after)
    ends = {d.discriminator: end for end, d in schema.loop_decisions.items()}
    return schema, ends["na"], ends["nb"]


def test_simulation_walks_every_round_the_bounds_of_nested_loops_allow() -> None:
    """What was walked, the reported rounds and the duration tell one story."""

    schema, outer, inner = _nested_loops(4, 3)
    step = _nid(schema, "Innen")
    schema = set_time_constraint(schema, step, TimeConstraint(max_duration_seconds=10))

    result = simulate(schema, {"na": True, "nb": True})

    assert result.completed and result.findings == []
    assert result.executed.count(step) == 12
    # The repetitions of the inner loop in the outer round shown last.
    assert result.loop_iterations == {outer: 3, inner: 2}
    assert result.expected_duration_seconds == 120


@pytest.mark.parametrize(
    ("outer", "inner"), [(4, None), (None, 3), (None, None)], ids=["inner", "outer", "both"]
)
def test_simulation_stops_nested_loops_without_a_bound(
    outer: int | None, inner: int | None
) -> None:
    schema, _, _ = _nested_loops(outer, inner)
    result = simulate(schema, {"na": True, "nb": True})
    assert not result.completed
    assert [f.split(":")[0] for f in result.findings] == ["Schleifen-Abbruch"]


@pytest.mark.parametrize("inner_steps", [1, 4])
def test_simulation_stops_nested_loops_whose_bounds_allow_more_than_the_cap(
    inner_steps: int,
) -> None:
    """Each bound stays below the round cap, together they allow more
    repetitions than it: the walk stops at the cap -- however many steps a
    round takes -- and does not call the process endless, because it is not."""

    schema, outer, inner = _nested_loops(10, 10, inner_steps=inner_steps)
    result = simulate(schema, {"na": True, "nb": True})
    assert not result.completed
    assert len(result.findings) == 1
    finding = result.findings[0]
    assert finding.startswith("Schleifen-Abbruch:")
    assert "endlos" not in finding and "setzen Sie" not in finding
    assert "Höchstzahlen" in finding and "mehr als 25 Runden" in finding
    # 26 repetitions were walked: two full outer rounds (2 x 9 inner, 2 outer)
    # and six inner ones of the third, which stops with the sixth.
    assert result.loop_iterations == {outer: 2, inner: 6}
    assert result.executed.count(_nid(schema, "Innen")) == 10 + 10 + 6


def test_the_round_cap_counts_every_repetition_of_the_walk() -> None:
    """The counts of the instance no longer add up to the repetitions walked
    (an inner loop begins anew with each outer round), so the walk counts them
    itself: 4 x 2 inner repetitions and 3 outer ones are 11."""

    schema, _, _ = _nested_loops(4, 3)
    values = {"na": True, "nb": True}
    assert simulate(schema, values, loop_cap=11).completed
    stopped = simulate(schema, values, loop_cap=10)
    assert not stopped.completed
    assert [f.split(":")[0] for f in stopped.findings] == ["Schleifen-Abbruch"]


@pytest.mark.parametrize(
    ("outer", "inner", "endless"),
    [(None, 3, True), (30, None, True), (30, 3, False)],
    ids=["outer-unbounded", "inner-unbounded", "both-bounded"],
)
def test_the_cap_finding_calls_a_process_endless_only_without_a_bound(
    outer: int | None, inner: int | None, endless: bool
) -> None:
    schema, _, _ = _nested_loops(outer, inner, inner_steps=3)
    result = simulate(schema, {"na": True, "nb": True})
    assert not result.completed
    assert len(result.findings) == 1
    assert result.findings[0].startswith("Schleifen-Abbruch:")
    assert ("endlos" in result.findings[0]) is endless
    assert ("setzen Sie eine Höchstzahl" in result.findings[0]) is endless


def test_loops_with_a_bound_that_fill_the_cap_alone_promise_no_end() -> None:
    """The loop without a bound lies around two loops that reach the cap
    before it repeats once. The process is endless all the same."""

    schema = create_empty_schema("Drei Ebenen")
    after = "start"
    for label, element, bound in (("Aussen", "na", None), ("Mitte", "nb", 10), ("Innen", "nc", 10)):
        schema = add_data_element(schema, element, DataType.BOOLEAN, element_id=element)
        schema = insert_loop(schema, after, label, discriminator=element, max_iterations=bound)
        after = _nid(schema, label)
    ends = {d.discriminator: end for end, d in schema.loop_decisions.items()}

    result = simulate(schema, {"na": True, "nb": True, "nc": True})

    assert not result.completed
    assert result.loop_iterations.get(ends["na"], 0) == 0  # never got its turn
    assert len(result.findings) == 1
    assert "endlos" in result.findings[0]
    assert "setzen Sie eine Höchstzahl" in result.findings[0]


def test_a_loop_without_a_bound_behind_the_capped_one_promises_no_end() -> None:
    """The walk never reaches the second loop, so it cannot know whether the
    process ends: it keeps the text it always had."""

    schema = create_empty_schema("Hintereinander")
    for label, element, bound in (("Dann", "nb", None), ("Erst", "na", 30)):
        schema = add_data_element(schema, element, DataType.BOOLEAN, element_id=element)
        schema = insert_loop(schema, "start", label, discriminator=element, max_iterations=bound)
    ends = {d.discriminator: end for end, d in schema.loop_decisions.items()}

    result = simulate(schema, {"na": True, "nb": True})

    assert not result.completed
    assert result.loop_iterations == {ends["na"]: 26}
    assert len(result.findings) == 1 and "endlos" in result.findings[0]


def test_a_walk_the_cap_stopped_carries_no_expected_duration() -> None:
    """Its rounds were cut off, so a figure would be wrong either way; a walk
    that reaches the end keeps its duration."""

    schema, _, _ = _nested_loops(10, 10)
    step = _nid(schema, "Innen")
    schema = set_time_constraint(schema, step, TimeConstraint(max_duration_seconds=10))

    stopped = simulate(schema, {"na": True, "nb": True})
    assert not stopped.completed and stopped.expected_duration_seconds is None

    through = simulate(schema, {"na": False, "nb": False})
    assert through.completed and through.expected_duration_seconds == 10


def test_a_single_loop_with_a_bound_above_the_cap_is_not_called_endless() -> None:
    schema = create_empty_schema("Eine Schleife")
    schema = add_data_element(schema, "nochmal", DataType.BOOLEAN, element_id="nochmal")
    schema = insert_loop(schema, "start", "Prüfen", discriminator="nochmal", max_iterations=40)
    result = simulate(schema, {"nochmal": True})
    assert not result.completed
    assert len(result.findings) == 1
    assert "endlos" not in result.findings[0]
    assert "mehr als 25 Runden" in result.findings[0]


def test_simulation_is_pure_no_instance_is_left_behind() -> None:
    sid = client.post("/schemas", json={"name": "Sim-API"}).json()["id"]
    client.post(
        f"/schemas/{sid}/serial-insert",
        json={"label": "Erfassen", "after_node_id": "start"},
    )
    before = client.get("/instances").json()

    resp = client.post(f"/schemas/{sid}/simulate", json={"data": {}})
    assert resp.status_code == 200
    body = resp.json()
    assert body["completed"] is True
    assert body["executed"], "der Arbeitsschritt wurde durchgespielt"

    assert client.get("/instances").json() == before  # nichts angelegt
