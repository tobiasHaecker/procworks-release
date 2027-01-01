# SPDX-License-Identifier: BUSL-1.1
"""Follow-up conditions are evaluated within fixed bounds and never crash.

A follow-up condition is written by a modeller and evaluated whenever a case
of the model completes. Three promises:

* **Bounded.** No operator produces a value beyond a fixed size: a repeated
  or concatenated text, a formatted text and a multiplied whole number are
  refused *before* the operation runs when the result would exceed it. The
  expression itself is limited in length and nesting.
* **Every failure is a** :class:`ConditionError`. A comparison of text with a
  number, a division by zero, an expression too deep for the parser -- none of
  them leaves the evaluator as another exception. The model check therefore
  answers ``F4.invalid-condition`` (422) and a completion
  ``EX.follow-up-condition`` (409), never 500.
* **Unchanged for everything else.** Every condition of the delivered example
  models and a corpus of ordinary expressions evaluate exactly as before.
"""

from __future__ import annotations

import ast
import operator
import random
import re
import time
import tracemalloc
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sql_backed_api import use_sql_backend
from staffing import TEST_AGENT_ID, staff_via_api
from web_vm import needs_node, run_app_js

import procworks.api as api_module
from procworks import ConditionError, demo, demo_o2c, evaluate_condition, referenced_names
from procworks.api import app
from procworks.audit import InMemoryAuditLog
from procworks.conditions import (
    MAX_CONDITION_DEPTH,
    MAX_CONDITION_LENGTH,
    MAX_NUMBER_BITS,
    MAX_VALUE_LENGTH,
    _formatted_length,
)
from procworks.store import InMemoryInstanceStore, InMemoryOrgStore, InMemorySchemaStore
from procworks.templates import builtin_templates

# --- the evaluator as it was: the reference for "unchanged" ---------------------

_REF_COMPARE: dict[type[ast.cmpop], Callable[[Any, Any], bool]] = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
    ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
}
_REF_BINARY: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.Mod: operator.mod,
}
_REF_UNARY: dict[type[ast.unaryop], Callable[[Any], Any]] = {
    ast.UAdd: operator.pos, ast.USub: operator.neg, ast.Not: operator.not_,
}


def _reference_value(node: ast.AST, variables: Mapping[str, object]) -> Any:
    """Value of ``node`` by the plain operator tables, without any limit."""

    if isinstance(node, ast.BoolOp):
        results = (_reference_value(value, variables) for value in node.values)
        return all(results) if isinstance(node.op, ast.And) else any(results)
    if isinstance(node, ast.UnaryOp):
        return _REF_UNARY[type(node.op)](_reference_value(node.operand, variables))
    if isinstance(node, ast.BinOp):
        return _REF_BINARY[type(node.op)](
            _reference_value(node.left, variables), _reference_value(node.right, variables)
        )
    if isinstance(node, ast.Compare):
        left = _reference_value(node.left, variables)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = _reference_value(comparator, variables)
            if not _REF_COMPARE[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.Name):
        return variables[node.id]
    assert isinstance(node, ast.Constant), type(node).__name__
    return node.value


def _reference(expression: str, variables: Mapping[str, object]) -> bool | None:
    """The former result of ``expression``; ``None`` when it used to fail."""

    try:
        return bool(_reference_value(ast.parse(expression, mode="eval").body, variables))
    except Exception:  # noqa: BLE001 -- any former failure counts as "no result"
        return None


def _delivered_conditions() -> list[str]:
    """Every follow-up condition of the delivered example models and templates."""

    schemas, instances, orgs = InMemorySchemaStore(), InMemoryInstanceStore(), InMemoryOrgStore()
    log = InMemoryAuditLog()
    demo.load_demo(schema_store=schemas, instance_store=instances, org_store=orgs, audit_log=log)
    demo_o2c.load_o2c(
        schema_store=schemas, instance_store=instances, org_store=orgs, audit_log=log
    )
    models = [schemas.get(schema_id) for schema_id in schemas.list_ids()]
    models += [template.blueprint for template in builtin_templates()]
    return sorted({
        link.condition
        for model in models
        if model is not None
        for link in model.follow_up_links
        if link.condition
    })


#: Ordinary conditions as a modeller writes them: comparisons, arithmetic,
#: text, truth values -- including the forms the limits look at (repeated,
#: concatenated and formatted text, products) at ordinary sizes.
ORDINARY_CONDITIONS = [
    "betrag > 1000",
    "betrag >= 1000.5 and status == 'offen'",
    "0 < anzahl < 10",
    "anzahl * betrag == 5000",
    "anzahl + 1 > betrag - 1",
    "betrag / anzahl >= 0.5",
    "anzahl % 2 == 0",
    "-anzahl < 0 and +anzahl == anzahl",
    "flag",
    "not flag",
    "flag == True",
    "flag or status != ''",
    "status == 'offen' or status == 'neu' or status == 'geprueft'",
    "name + '-' + status == 'Acme-offen'",
    "name * 2 == 'AcmeAcme'",
    "2 * name == 'AcmeAcme'",
    "'Kunde %s' % name == 'Kunde Acme'",
    "'%5.1f' % betrag == '1500.0'",
    "'%05d' % anzahl == '00004'",
    "leer == None",
    "leer != None or anzahl == 4",
    "(anzahl + 2) * 3 <= 18 or name == 'x'",
    "status < name",
    "betrag > 1000 and unbekannt > 1",
    "flag or unbekannt > 1",
    "betrag > status",
    "anzahl / 0 > 1",
]

#: Data as cases carry it: one ordinary set, one with other types (a number
#: that arrived as text, an empty value), one nearly empty.
VALUE_SETS: list[dict[str, object]] = [
    {"betrag": 1500.0, "anzahl": 4, "status": "offen", "name": "Acme", "flag": True,
     "leer": None, "forderung_offen": True, "reklamation": False},
    {"betrag": "1500", "anzahl": 0, "status": "", "name": "", "flag": False,
     "leer": 0, "forderung_offen": False, "reklamation": True},
    {"betrag": None, "anzahl": 7, "forderung_offen": None, "reklamation": 1},
    {},
]


# --- unchanged for ordinary conditions ----------------------------------------


def test_the_delivered_models_carry_conditions_at_all() -> None:
    """The comparison below would prove nothing over an empty list."""

    assert len(_delivered_conditions()) >= 2


@pytest.mark.parametrize(
    "values", VALUE_SETS, ids=["gewoehnlich", "andere-typen", "luecken", "leer"]
)
def test_delivered_and_ordinary_conditions_evaluate_as_before(values: dict[str, object]) -> None:
    for expression in _delivered_conditions() + ORDINARY_CONDITIONS:
        expected = _reference(expression, values)
        if expected is None:
            with pytest.raises(ConditionError):
                evaluate_condition(expression, values)
        else:
            assert evaluate_condition(expression, values) is expected, expression


def test_the_corpus_covers_results_and_failures() -> None:
    """Both outcomes occur, so neither branch of the comparison is idle."""

    outcomes = {
        _reference(expression, values)
        for expression in ORDINARY_CONDITIONS
        for values in VALUE_SETS
    }
    assert outcomes == {True, False, None}


def test_names_are_still_reported() -> None:
    assert referenced_names("betrag > 1000 and status == 'offen'") == {"betrag", "status"}


# --- bounded: no value beyond the bound is ever built -------------------------


def _refused_cheaply(expression: str, values: Mapping[str, object]) -> ConditionError:
    """Evaluate ``expression``; it must be refused fast and without a big allocation."""

    tracemalloc.start()
    started = time.perf_counter()
    try:
        with pytest.raises(ConditionError) as exc:
            evaluate_condition(expression, values)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert time.perf_counter() - started < 1.0, expression
    assert peak < 2 * 2**20, f"{expression}: {peak} bytes"
    return exc.value


#: One item more than an operator may produce.
BEYOND = MAX_VALUE_LENGTH + 1
#: A size at which building the value would show in the measurement below.
FAR_BEYOND = 500 * MAX_VALUE_LENGTH


@pytest.mark.parametrize(
    ("expression", "values"),
    [
        (f"'x' * {BEYOND} == ''", {}),
        (f"{BEYOND} * 'x' == ''", {}),
        (f"'x' * {MAX_VALUE_LENGTH} * 2 == 'y'", {}),
        (f"b'x' * {BEYOND} == b''", {}),
        ("a * n == ''", {"a": "xx", "n": MAX_VALUE_LENGTH // 2 + 1}),
        ("n * a == ''", {"a": "xx", "n": MAX_VALUE_LENGTH // 2 + 1}),
        ("a * n == ''", {"a": ["x"], "n": BEYOND}),
        ("a + a == ''", {"a": "x" * (MAX_VALUE_LENGTH // 2 + 1)}),
        (f"'%0{BEYOND}d' % 1 == ''", {}),
        (f"'%.{BEYOND}f' % 1.5 == ''", {}),
        ("'%*d' % 5 == ''", {}),
        ("'%.*f' % a == ''", {"a": [5, 1.5]}),
        (f"'%-0{BEYOND}d' % 1 == ''", {}),
        (f"'%#0{BEYOND}x' % 1 == ''", {}),
        (f"'%(k)0{BEYOND}d' % a == ''", {"a": {"k": 1}}),
        (f"'%((k))0{BEYOND}d' % a == ''", {"a": {"(k)": 1}}),
        (f"'%(k)s%((k))0{BEYOND}d' % a == ''", {"a": {"k": 1, "(k)": 1}}),
        (f"'%0{BEYOND}ld' % 1 == ''", {}),
        (f"b'%0{BEYOND}d' % 1 == b''", {}),
        ("a % 1 == ''", {"a": f"%0{BEYOND}d"}),
        ("'%s' % a == ''", {"a": "x" * BEYOND}),
        ("a * a * a * a > 0", {"a": 1 << (MAX_NUMBER_BITS // 2)}),
    ],
)
def test_a_value_beyond_the_bound_is_refused(
    expression: str, values: dict[str, object]
) -> None:
    error = _refused_cheaply(expression, values)

    assert error.reason == "too-large"


@pytest.mark.parametrize(
    "expression",
    [
        f"'x' * {FAR_BEYOND} == ''",
        f"a * {FAR_BEYOND} == ''",
        f"'%0{FAR_BEYOND}d' % 1 == ''",
        f"'%.{FAR_BEYOND}f' % 1.5 == ''",
    ],
)
def test_the_refusal_comes_before_the_value_is_built(expression: str) -> None:
    """The size is judged from the operands: no memory is taken for a result
    that is refused (the measurement in ``_refused_cheaply`` would show it)."""

    assert _refused_cheaply(expression, {"a": "xy"}).reason == "too-large"


def test_the_bound_itself_is_still_allowed() -> None:
    """Exactly at the limit an expression evaluates; one beyond it does not."""

    half = "x" * (MAX_VALUE_LENGTH // 2)
    assert evaluate_condition("a + a == b", {"a": half, "b": half + half}) is True
    assert evaluate_condition("a * n == b", {"a": "x", "n": MAX_VALUE_LENGTH,
                                             "b": "x" * MAX_VALUE_LENGTH}) is True
    with pytest.raises(ConditionError) as exc:
        evaluate_condition("a * n == ''", {"a": "x", "n": MAX_VALUE_LENGTH + 1})
    assert exc.value.reason == "too-large"

    edge = 1 << (MAX_NUMBER_BITS // 2 - 1)  # two factors of half the bits each
    assert evaluate_condition("a * a > 0", {"a": edge}) is True
    with pytest.raises(ConditionError) as exc:
        evaluate_condition("a * a * 4 > 0", {"a": edge})
    assert exc.value.reason == "too-large"


def test_a_negative_repetition_is_the_empty_value_as_before() -> None:
    assert evaluate_condition("a * n == ''", {"a": "xx", "n": -5}) is True


def _format_templates() -> list[str]:
    """Format texts put together at random from everything a conversion can
    contain -- reproducible, and without long digit runs (formatting them for
    the comparison below must stay cheap)."""

    pieces = ["%", "%", "%", "%%", "(", ")", "(k)", "k", ".", "*", "0", "7", "12", "250",
              "-", "+", " ", "#", "h", "l", "L", "s", "r", "a", "d", "i", "f", "e", "g",
              "x", "o", "c", "b", "Text ", "\u00e9", "\n"]
    rng = random.Random(20261230)
    templates = {"".join(rng.choices(pieces, k=rng.randint(1, 9))) for _ in range(6000)}
    return sorted(t for t in templates if not re.search(r"\d{5,}", t))


FORMAT_ARGUMENTS: list[object] = [
    "", "Acme", "\u00e9\x00\U0001f600" * 3, 0, -7, True, None, 1.5, 1e308, -1e-300, 10**400,
    ("a", 5), (1.5, "x", None), (10**4000,), (3, 4, 2.5), [1, "zwei", 3.0],
    {"k": "wert", "(k)": 10**50}, {"k": 2.5}, b"\x00ab", (b"\xff" * 20, 9),
]


def test_the_estimate_for_a_formatted_text_is_never_too_small() -> None:
    """Whatever the format text says: where formatting succeeds, the result is
    no longer than the estimate that decides beforehand -- for text and bytes."""

    checked = 0
    for template in _format_templates():
        for argument in FORMAT_ARGUMENTS:
            forms: tuple[Any, ...] = (template, template.encode("latin-1"))
            for form in forms:
                bound = _formatted_length(form, argument)
                if "*" in template and bound <= MAX_VALUE_LENGTH:
                    continue  # a literal asterisk outside any conversion
                if bound > MAX_VALUE_LENGTH:
                    continue  # refused: never formatted
                try:
                    result = form % argument
                except Exception:  # noqa: BLE001 -- the interpreter refused the format
                    continue
                assert len(result) <= bound, (form, argument)
                checked += 1
    assert checked > 10_000  # the comparison is not idle


def test_an_asterisk_in_a_conversion_is_always_refused() -> None:
    """A width or precision taken from the arguments is bounded by nothing here."""

    for template in ("%*d", "%-*d", "%.*f", "%(k)*d", "%((k))*d", "%5.*f", "%#*x", "x%%%*s"):
        assert _formatted_length(template, (5, 1)) > MAX_VALUE_LENGTH, template
    # ... while a literal asterisk is ordinary text.
    assert evaluate_condition("'%s * 2' % a == 'x * 2'", {"a": "x"}) is True
    assert evaluate_condition("'100%% von %s' % a == '100% von x'", {"a": "x"}) is True


# --- the expression itself: length and nesting --------------------------------


def test_an_expression_up_to_the_length_limit_is_accepted() -> None:
    longest = " or ".join(["a == 1"] * 400)
    longest += " " * (MAX_CONDITION_LENGTH - len(longest))
    assert len(longest) == MAX_CONDITION_LENGTH

    assert evaluate_condition(longest, {"a": 1}) is True
    with pytest.raises(ConditionError) as exc:
        evaluate_condition(longest + " ", {"a": 1})
    assert exc.value.reason == "too-long" and exc.value.limit == MAX_CONDITION_LENGTH


@pytest.mark.parametrize(
    "expression",
    [
        "not " * 500 + "a",
        "-" * 3000 + "1 > 0",
        "+".join(["1"] * 1500) + " > 0",
        "(" * 150 + "a" + " + 1)" * 150 + " > 0",
    ],
    ids=["not-kette", "vorzeichen-kette", "summe-1500", "klammern-150"],
)
def test_an_expression_nested_too_deep_is_refused_by_name(expression: str) -> None:
    assert len(expression) <= MAX_CONDITION_LENGTH  # the length limit is not what refuses it

    with pytest.raises(ConditionError) as exc:
        referenced_names(expression)
    assert exc.value.reason == "too-deep" and exc.value.limit == MAX_CONDITION_DEPTH
    with pytest.raises(ConditionError):
        evaluate_condition(expression, {"a": True})


def test_ordinary_nesting_stays_far_below_the_limit() -> None:
    sum_of_thirty = " + ".join(["a"] * 30) + " == 30"
    nested = "(" * 20 + "a" + " + 1)" * 20 + " == 21"

    assert evaluate_condition(sum_of_thirty, {"a": 1}) is True
    assert evaluate_condition(nested, {"a": 1}) is True


@pytest.mark.parametrize(
    "expression",
    ["(" * 300 + "1" + ")" * 300 + " > 0", "a\x00b", "x >", ""],
    ids=["klammern-300", "nul", "syntax", "leer"],
)
def test_what_the_parser_cannot_read_is_a_condition_error(expression: str) -> None:
    with pytest.raises(ConditionError):
        referenced_names(expression)


def test_a_long_number_is_read_but_never_multiplied_beyond_the_bound() -> None:
    """The longest number the length limit admits is a value like any other;
    a product with it is refused before it is computed."""

    number = "9" * (MAX_CONDITION_LENGTH - 10)

    assert evaluate_condition(number + " > 1", {}) is True
    with pytest.raises(ConditionError) as exc:
        evaluate_condition(number + " * 9 > 1", {})
    assert exc.value.reason == "too-large" and exc.value.limit == MAX_NUMBER_BITS


# --- every failure of an operator is a condition error ------------------------


@pytest.mark.parametrize(
    ("expression", "values"),
    [
        ("'a' < 1", {}),
        ("a < 1", {"a": "xx"}),
        ("betrag > 1000", {"betrag": "1500"}),
        ("betrag > 1000", {"betrag": None}),
        ("1/0 > 1", {}),
        ("a % 0 == 1", {"a": 5}),
        ("a + 1 > 2", {"a": "x"}),
        ("-a > 0", {"a": "x"}),
        ("a < b", {"a": {"k": 1}, "b": {"k": 2}}),
        ("a / 2 > 1", {"a": 10**400}),
    ],
)
def test_an_operator_failure_is_a_condition_error(
    expression: str, values: dict[str, object]
) -> None:
    with pytest.raises(ConditionError) as exc:
        evaluate_condition(expression, values)

    assert exc.value.reason == "operands"


def test_an_unknown_variable_keeps_its_own_reason() -> None:
    with pytest.raises(ConditionError, match="unknown variable 'x'") as exc:
        evaluate_condition("x > 0", {})

    assert exc.value.reason == "unknown-variable"


def test_an_unsupported_element_keeps_its_own_reason() -> None:
    with pytest.raises(ConditionError, match="unsupported expression element: Call") as exc:
        evaluate_condition("len(x) > 0", {"x": [1]})

    assert exc.value.reason == "syntax"


# --- the API: 422 while modelling, 409 at completion, never 500 ---------------


def _model_with_one_step(client: TestClient, name: str) -> str:
    sid = client.post("/schemas", json={"name": name}).json()["id"]
    step = {"label": "S", "after_node_id": "start"}
    res = client.post(f"/schemas/{sid}/serial-insert", json=step)
    assert res.status_code == 200, res.text
    return str(sid)


def _released_target(client: TestClient) -> str:
    target = _model_with_one_step(client, "Ziel")
    staff_via_api(client, target)
    assert client.post(f"/schemas/{target}/release").status_code == 200
    return target


def _link(client: TestClient, source: str, target: str, condition: str) -> Response:
    return client.post(
        f"/schemas/{source}/follow-up",
        json={"target_schema_id": target, "target_version": 1, "trigger": "CONDITIONAL",
              "condition": condition},
    )


@pytest.mark.parametrize(
    ("condition", "reason"),
    [
        ("not " * 500 + "True", "too-deep"),
        ("+".join(["1"] * 1500) + " > 0", "too-deep"),
        (" and ".join(["True"] * 2000), "too-long"),
        ("x >", "syntax"),
    ],
    ids=["not-kette", "summe-1500", "zu-lang", "syntax"],
)
def test_modelling_an_unreadable_condition_is_422_with_its_reason(
    condition: str, reason: str
) -> None:
    with TestClient(app, raise_server_exceptions=False) as client:
        target = _released_target(client)
        source = _model_with_one_step(client, "Quelle")

        res = _link(client, source, target, condition)

    assert res.status_code == 422, res.text[:200]
    finding = next(f for f in res.json()["detail"]["findings"] if f["rule"] == "F4")
    assert finding["code"] == "F4.invalid-condition"
    assert finding["params"]["reason"] == reason
    if reason == "too-long":
        assert finding["params"]["limit"] == str(MAX_CONDITION_LENGTH)
    if reason == "too-deep":
        assert finding["params"]["limit"] == str(MAX_CONDITION_DEPTH)


def _completed_with(client: TestClient, condition: str) -> tuple[str, Response]:
    """Release a model with ``condition``, run its one step; return (case id, answer)."""

    target = _released_target(client)
    source = _model_with_one_step(client, "Quelle")
    assert _link(client, source, target, condition).status_code == 200
    staff_via_api(client, source)
    assert client.post(f"/schemas/{source}/release").status_code == 200
    case = client.post(f"/schemas/{source}/instances").json()
    step = next(node for node in case["node_states"] if node.startswith("act"))
    action = {"node_id": step, "agent_id": TEST_AGENT_ID}
    started = client.post(f"/instances/{case['id']}/start", json=action)
    assert started.status_code == 200, started.text
    return case["id"], client.post(f"/instances/{case['id']}/complete", json=action)


@pytest.mark.parametrize(
    "condition",
    ["'a' < 1", "1/0 > 1", f"'x' * {FAR_BEYOND} == ''", f"'%0{FAR_BEYOND}d' % 1 == ''"],
    ids=["text-gegen-zahl", "durch-null", "wiederholung", "formatierung"],
)
def test_a_condition_that_cannot_be_evaluated_ends_the_completion_with_409(
    condition: str,
) -> None:
    with TestClient(app, raise_server_exceptions=False) as client:
        _case, res = _completed_with(client, condition)

    assert res.status_code == 409, res.text[:200]
    assert res.json()["detail"]["code"] == "EX.follow-up-condition"


@pytest.mark.parametrize("database", [False, True], ids=["im-speicher", "datenbank"])
def test_the_refused_completion_stores_nothing(
    database: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The follow-ups are decided before the case is stored: after the 409 the
    step is still running, nothing was started, and it can be completed once
    the data or the model is corrected."""

    if database:
        use_sql_backend(monkeypatch, tmp_path)
    with TestClient(app, raise_server_exceptions=False) as client:
        case, res = _completed_with(client, "1/0 > 1")
        after = client.get(f"/instances/{case}").json()
        events = [event.event_type.value for event in api_module._audit.for_instance(case)]

    assert res.status_code == 409
    assert res.json()["detail"]["code"] == "EX.follow-up-condition"
    assert after["state"] == "RUNNING"
    assert "RUNNING" in after["node_states"].values()  # the step itself
    assert after["follow_up_instances"] == []
    assert "ACTIVITY_COMPLETED" not in events and "INSTANCE_COMPLETED" not in events


def test_an_ordinary_condition_still_starts_its_follow_up() -> None:
    with TestClient(app, raise_server_exceptions=False) as client:
        case, res = _completed_with(client, "1 + 1 == 2")
        after = client.get(f"/instances/{case}").json()

    assert res.status_code == 200, res.text[:200]
    assert after["state"] == "COMPLETED"
    assert len(after["follow_up_instances"]) == 1


# --- the wording in the web client ---------------------------------------------


@needs_node
def test_the_refusals_are_worded_in_plain_german(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const finding = (params) => findingText(
  { rule: "F4", code: "F4.invalid-condition", message: "invalid", params }, { withHint: true });
const completion = describeError({ status: 409, detail: {
  message: "follow-up 'f1' condition 'x' could not be evaluated: ...",
  code: "EX.follow-up-condition", params: {} } });
return {
  long: finding({ link: "f1", reason: "too-long", limit: "LENGTH", error: "too long" }),
  deep: finding({ link: "f1", reason: "too-deep", limit: "DEPTH", error: "too deep" }),
  syntax: finding({ link: "f1", reason: "syntax", error: "cannot parse condition 'x >'" }),
  old: finding({ link: "f1", error: "cannot parse condition 'x >'" }),
  completion: completion.title,
};
""".replace("LENGTH", str(MAX_CONDITION_LENGTH)).replace("DEPTH", str(MAX_CONDITION_DEPTH)),
        tmp_path,
    )

    assert f"zu lang (mehr als {MAX_CONDITION_LENGTH} Zeichen)" in res["long"]
    assert "kürzer" in res["long"] and "too long" not in res["long"]
    assert "zu tief verschachtelt" in res["deep"] and "too deep" not in res["deep"]
    # Other reasons keep the text they had, with the parser's detail.
    assert res["syntax"].startswith("Die Bedingung des Folgeprozesses ist ungültig: cannot parse")
    assert res["old"] == res["syntax"]
    assert res["completion"].startswith(
        "Die Bedingung eines Folgeprozesses lässt sich nicht auswerten."
    )
    assert "Daten des Vorgangs" in res["completion"]  # what to do
