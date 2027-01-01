# SPDX-License-Identifier: BUSL-1.1
"""One evaluation of a condition takes a bounded number of steps.

A condition is evaluated whenever a case completes, on values the case
carries. Whatever the condition says and however large the values are, all
operators of one evaluation together stay within ``MAX_CONDITION_WORK`` steps:
each states its share before it runs, and an evaluation that would need more
is refused by name (``too-much-work``). The count depends on the expression
and the values alone -- no clock is involved, here or in the module.

Ordinary conditions, among them every one the product delivers, stay far below
the bound and evaluate as before.

The conditions of one engine operation -- a start or a completion with all the
cases it touches -- share ``MAX_OPERATION_WORK`` steps on top of that, the
reading of each expression included. Beyond it the operation is refused before
anything is stored (``test_refused_start_stores_nothing.py``).
"""

from __future__ import annotations

from typing import Any

import pytest

from procworks import ConditionError, conditions, evaluate_condition
from procworks.conditions import (
    MAX_CONDITION_LENGTH,
    MAX_CONDITION_WORK,
    MAX_OPERATION_WORK,
    MAX_VALUE_LENGTH,
    ConditionBudget,
)


def _terms(term: str, joined_by: str = " or ") -> str:
    """As many of ``term`` as a condition of the permitted length holds."""

    count = (MAX_CONDITION_LENGTH + len(joined_by)) // (len(term) + len(joined_by))
    return joined_by.join([term] * count)


def _refused(expression: str, values: dict[str, Any]) -> ConditionError:
    with pytest.raises(ConditionError) as exc:
        evaluate_condition(expression, values)
    return exc.value


class _Counted:
    """An element that counts how often it is compared or written out."""

    seen = 0

    def __eq__(self, other: object) -> bool:
        _Counted.seen += 1
        return True

    __hash__ = None  # type: ignore[assignment]  # defines __eq__ only

    def __repr__(self) -> str:
        _Counted.seen += 1
        return "x"


@pytest.fixture(autouse=True)
def _fresh_count() -> None:
    _Counted.seen = 0


@pytest.mark.parametrize(
    ("expression", "values"),
    [
        ("f % 1 == ''", {"f": "%" + "-" * MAX_CONDITION_WORK + "s"}),
        (_terms("f%1==''"), {"f": "%" + "-" * 10_000 + "s"}),
        (_terms("f%1==''"), {"f": "x" * 10_000 + "%s"}),
        (_terms("'%s'%a==''"), {"a": list(range(2_000))}),
        (_terms("'%(k)s'%a==''"), {"a": {"k": 1, "l": list(range(2_000))}}),
        (_terms("a!=b"), {"a": list(range(2_000)), "b": list(range(2_000))}),
        (_terms("a!=b"), {"a": {str(i): i for i in range(2_000)},
                          "b": {str(i): i for i in range(2_000)}}),
        (_terms("a!=b"), {"a": "x" * 400_000, "b": "x" * 400_000}),
        (_terms("a", "=="), {"a": [list(range(500))]}),
        (_terms("a*n==1"), {"a": "x", "n": MAX_VALUE_LENGTH}),
        (_terms("a+a==1"), {"a": list(range(MAX_VALUE_LENGTH // 2))}),
    ],
    ids=[
        "one long format text", "format text in every term", "literal format text",
        "list written out", "record written out", "lists compared", "records compared",
        "texts compared", "chained comparison", "repetition", "joining",
    ],
)
def test_the_steps_of_all_operators_are_bounded_together(
    expression: str, values: dict[str, Any]
) -> None:
    assert len(expression) <= MAX_CONDITION_LENGTH  # the length is not what refuses it

    error = _refused(expression, values)

    assert error.reason == "too-much-work"
    assert error.limit == MAX_CONDITION_WORK
    assert str(MAX_CONDITION_WORK) in str(error)


@pytest.mark.parametrize("operator", ["==", "!=", "<"])
def test_a_repeated_list_counts_every_time_its_content_is_compared(operator: str) -> None:
    """Repeating a list copies references; comparing it goes through the
    content each time. The refusal comes before the comparison starts."""

    left, right = [[_Counted() for _ in range(20)]], [[_Counted() for _ in range(20)]]

    error = _refused(
        f"a * n {operator} b * n", {"a": left, "b": right, "n": MAX_VALUE_LENGTH}
    )

    assert error.reason == "too-much-work"
    assert _Counted.seen == 0


def test_a_repeated_list_is_never_written_out_to_measure_it() -> None:
    values = {"a": [[_Counted() for _ in range(20)]], "n": MAX_VALUE_LENGTH}

    error = _refused("'%s' % (a * n) == ''", values)

    assert error.reason in {"too-large", "too-much-work"}
    assert _Counted.seen == 0


def test_a_long_list_beside_a_short_one_costs_no_more_than_the_short_one() -> None:
    values = {"a": list(range(MAX_CONDITION_WORK * 2)), "b": [], "c": [0, 1]}

    assert evaluate_condition(_terms("a==b"), values) is False
    assert evaluate_condition(_terms("b==a"), values) is False
    assert evaluate_condition(_terms("a==c"), values) is False


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("notiz == ''", False),
        ("notiz != '' and betrag > 10", True),
        ("notiz == kopie", True),
        ("posten == gleiche_posten", True),
        ("posten + gleiche_posten == posten", False),
        ("'%s' % betrag == '12'", True),
        ("'%(a)s/%(b)s' % kopf == '1/2'", True),
    ],
)
def test_large_values_of_a_case_are_compared_as_before(expression: str, expected: bool) -> None:
    """A text as long as a request can carry, and a list of thousands."""

    values = {
        "notiz": "ä" * 1_000_000,
        "kopie": "ä" * 1_000_000,
        "betrag": 12,
        "posten": [{"nr": i, "menge": 1.5} for i in range(5_000)],
        "gleiche_posten": [{"nr": i, "menge": 1.5} for i in range(5_000)],
        "kopf": {"a": 1, "b": 2},
    }

    assert evaluate_condition(expression, values) is expected


def test_the_bound_itself_is_still_allowed() -> None:
    # Besides the flags: "%" and "s", four steps for the formatted number, one
    # for the comparison.
    flags = "-" * (MAX_CONDITION_WORK - 7)

    assert evaluate_condition("f % 1 == '1'", {"f": f"%{flags}s"}) is True
    assert _refused("f % 1 == '1'", {"f": f"%-{flags}s"}).reason == "too-much-work"


def test_the_delivered_conditions_stay_far_below_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_condition_limits import _delivered_conditions

    used: list[int] = []

    class Watched(conditions._Work):
        def spend(self, steps: int) -> None:
            super().spend(steps)
            used.append(MAX_CONDITION_WORK - self.left)

    monkeypatch.setattr(conditions, "_Work", Watched)
    for condition in _delivered_conditions():
        names = conditions.referenced_names(condition)
        try:
            evaluate_condition(condition, dict.fromkeys(names, "x" * 1_000))
        except ConditionError as exc:
            assert exc.reason == "operands", condition  # text compared with a number

    assert used
    assert max(used) * 100 <= MAX_CONDITION_WORK


# --- all conditions of one operation -----------------------------------------


def test_conditions_that_share_a_budget_are_bounded_together() -> None:
    values = {"f": "%" + "-" * (MAX_CONDITION_WORK - 1_000) + "s"}
    budget = ConditionBudget()
    count = 0

    with pytest.raises(ConditionError) as exc:
        while True:
            evaluate_condition("f%1==''", values, budget)
            count += 1

    assert (exc.value.reason, exc.value.limit) == ("too-much-work", MAX_OPERATION_WORK)
    assert count == MAX_OPERATION_WORK // MAX_CONDITION_WORK
    assert evaluate_condition("f%1==''", values) is False  # on its own it still fits


def test_reading_an_expression_counts_towards_the_shared_budget() -> None:
    long = _terms("1==1")
    budget = ConditionBudget()
    evaluate_condition("1==1", {}, budget)
    short = MAX_OPERATION_WORK - budget.left

    evaluate_condition(long, {}, budget)

    # The evaluation stops after the first term; the reading does not.
    assert MAX_OPERATION_WORK - budget.left - short > len(long)
