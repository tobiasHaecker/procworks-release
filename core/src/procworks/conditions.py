# SPDX-License-Identifier: BUSL-1.1
"""Safe boolean condition evaluator (roadmap step 11+, CONDITIONAL follow-ups).

Conditions are short expressions over the process data values, e.g.
``"betrag > 1000"`` or ``"status == 'open' and amount >= 0"``. They are
evaluated against a variable mapping (an instance's ``data_values``).

Security: expressions are parsed with the ``ast`` module and only a small,
explicit whitelist of node types is allowed -- comparisons, boolean operators,
basic arithmetic, names and literals. Anything else (function calls, attribute
access, subscripts, comprehensions, lambdas) is rejected. ``eval`` is never
used on the raw string, so a condition cannot execute arbitrary code.

Bounded by construction: a condition is written once and evaluated whenever a
case completes, so no expression may cost more than a fixed amount of time
and memory, whatever it says and whatever values a case carries.

* The expression is limited in length (:data:`MAX_CONDITION_LENGTH`) and
  nesting (:data:`MAX_CONDITION_DEPTH`), checked before it is validated or
  evaluated.
* An operator that could build a large value -- repeating or concatenating
  text, formatting text with ``%``, multiplying whole numbers -- is refused
  *before* it runs when its result would exceed :data:`MAX_VALUE_LENGTH`
  items or :data:`MAX_NUMBER_BITS` bits. Results within the bounds are
  computed exactly as Python computes them.
* What one evaluation reads, compares and builds is counted and bounded as a
  whole (:data:`MAX_CONDITION_WORK`): every operator whose effort depends on
  the size of a value states its share before it runs. The count depends on
  the expression and the values alone, never on a clock, so a condition is
  accepted or refused in the same way on every machine.
* The conditions of one operation of the engine -- everything a start or a
  completion evaluates, in the case itself and in the cases it starts or
  completes along the way -- share one allowance on top of that
  (:class:`ConditionBudget`), in which reading an expression counts as well.
  However many follow-ups a model has, the operation stays bounded.

One error type: whatever goes wrong -- unreadable text, an unknown variable,
text compared with a number, a division by zero -- leaves this module as
:class:`ConditionError` and nothing else, so every caller needs to handle
exactly one exception.
"""

from __future__ import annotations

import ast
import operator
from collections.abc import Callable, Iterator, Mapping
from itertools import chain
from typing import Any

#: Longest condition, in characters. A condition compares a few data elements
#: ("betrag > 1000 and status == 'offen'"); a page of text is far beyond any
#: real one.
MAX_CONDITION_LENGTH = 4_000
#: Deepest nesting of a condition's syntax tree (operators inside operators,
#: counted in tree levels). A sum of thirty terms needs about 35 levels; the
#: limit keeps the recursive validation and evaluation far away from the
#: interpreter's recursion limit, whatever the depth of the calling stack.
MAX_CONDITION_DEPTH = 100
#: Longest text (or other sequence) an operator may produce, in items. Far
#: above any text a condition joins or formats.
MAX_VALUE_LENGTH = 100_000
#: Largest whole number a multiplication may produce, in bits (about 1200
#: decimal digits -- business figures need fewer than a hundred bits).
MAX_NUMBER_BITS = 4_096
#: Most steps one evaluation may take, all its operators together. A step is
#: one character of a format text, one element of a list or record that is
#: compared or written out, or :data:`_TEXT_PER_STEP` characters that are only
#: compared or copied. An ordinary condition takes a few dozen.
MAX_CONDITION_WORK = 200_000
#: Most steps all conditions of one engine operation may take together: five
#: evaluations at their own limit, or well over a thousand ordinary conditions.
MAX_OPERATION_WORK = 1_000_000

#: Steps that reading one character of an expression counts as (parsing and
#: checking it) towards :data:`MAX_OPERATION_WORK`. A single evaluation does
#: not count it: there the length of the expression is the bound.
_READING_PER_CHARACTER = 20
#: Characters (or items) that count as one step when an operator merely
#: compares or copies them in one go instead of looking at each.
_TEXT_PER_STEP = 100
#: Room for one formatted number (``'%f' % 1e308`` is 317 characters long).
_FORMATTED_NUMBER_LENGTH = 330
#: Flag characters of a ``%`` conversion.
_FORMAT_FLAGS = "-+ #0"


class ConditionError(ValueError):
    """A condition expression is malformed or cannot be evaluated.

    The only exception this module raises. ``reason`` names the cause in a
    stable, language-neutral way, so a caller can word it without parsing the
    message:

    * ``"syntax"`` -- not a readable expression of the permitted kind (empty,
      a syntax error, an element outside the whitelist);
    * ``"too-long"`` / ``"too-deep"`` -- the expression exceeds
      :data:`MAX_CONDITION_LENGTH` / :data:`MAX_CONDITION_DEPTH` (``limit``);
    * ``"unknown-variable"`` -- a name without a value;
    * ``"operands"`` -- an operator cannot be applied to its values (text
      compared with a number, a division by zero, an empty value);
    * ``"too-large"`` -- an operator's result would exceed
      :data:`MAX_VALUE_LENGTH` / :data:`MAX_NUMBER_BITS` (``limit``);
    * ``"too-much-work"`` -- the evaluation as a whole would take more than
      :data:`MAX_CONDITION_WORK` steps, or the conditions of one operation
      together more than :data:`MAX_OPERATION_WORK` (``limit``).
    """

    def __init__(
        self, message: str, *, reason: str = "syntax", limit: int | None = None
    ) -> None:
        """Create the error.

        :param message: technical description (logs, API ``message``); names
            types and limits, never a value of a case.
        :param reason: one of the reasons above.
        :param limit: the exceeded limit, for ``too-long``, ``too-deep``,
            ``too-large`` and ``too-much-work``; ``None`` otherwise.
        """

        super().__init__(message)
        self.reason = reason
        self.limit = limit


_COMPARE_OPS: dict[type[ast.cmpop], Callable[[Any, Any], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
}
_BIN_OPS: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Mod: operator.mod,
}
_UNARY_OPS: dict[type[ast.unaryop], Callable[[Any], Any]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
    ast.Not: operator.not_,
}


def _validate(node: ast.AST) -> None:
    """Reject any node type outside the whitelist."""

    if isinstance(node, ast.Expression):
        _validate(node.body)
    elif isinstance(node, ast.BoolOp):
        if not isinstance(node.op, (ast.And, ast.Or)):
            raise ConditionError("unsupported boolean operator")
        for value in node.values:
            _validate(value)
    elif isinstance(node, ast.UnaryOp):
        if type(node.op) not in _UNARY_OPS:
            raise ConditionError("unsupported unary operator")
        _validate(node.operand)
    elif isinstance(node, ast.BinOp):
        if type(node.op) not in _BIN_OPS:
            raise ConditionError("unsupported arithmetic operator")
        _validate(node.left)
        _validate(node.right)
    elif isinstance(node, ast.Compare):
        _validate(node.left)
        for op in node.ops:
            if type(op) not in _COMPARE_OPS:
                raise ConditionError("unsupported comparison operator")
        for comparator in node.comparators:
            _validate(comparator)
    elif isinstance(node, ast.Name):
        if not isinstance(node.ctx, ast.Load):
            raise ConditionError("names may only be read in a condition")
    elif isinstance(node, ast.Constant):
        return
    else:
        raise ConditionError(
            f"unsupported expression element: {type(node).__name__}"
        )


def _exceeds_depth(tree: ast.AST, limit: int) -> bool:
    """Whether the syntax tree ``tree`` nests deeper than ``limit`` levels.

    Walks the tree with an explicit stack, so it measures any depth without
    recursing itself -- it is what protects the recursive :func:`_validate`
    and :func:`_evaluate` from a tree deeper than the interpreter can follow.

    :param tree: a parsed expression.
    :param limit: the permitted number of levels (the root is level 1).
    :returns: ``True`` as soon as one node lies deeper than ``limit``.
    """

    stack: list[tuple[ast.AST, int]] = [(tree, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > limit:
            return True
        stack.extend((child, depth + 1) for child in ast.iter_child_nodes(node))
    return False


def _too_deep() -> ConditionError:
    """The refusal of an expression nested deeper than the limit."""

    return ConditionError(
        f"condition is nested deeper than {MAX_CONDITION_DEPTH} levels",
        reason="too-deep",
        limit=MAX_CONDITION_DEPTH,
    )


def parse_condition(expression: str) -> ast.Expression:
    """Parse and whitelist-validate a condition.

    The limits come first: the length before the parser sees the text, the
    nesting before the recursive validation walks the tree.

    :param expression: the condition as written.
    :returns: the syntax tree, containing whitelisted node types only and no
        deeper than :data:`MAX_CONDITION_DEPTH`.
    :raises ConditionError: reason ``syntax`` for an empty or unreadable
        expression and for an element outside the whitelist; ``too-long`` for
        more than :data:`MAX_CONDITION_LENGTH` characters; ``too-deep`` for a
        tree deeper than :data:`MAX_CONDITION_DEPTH` -- also when the parser
        itself gives up on the nesting (it then raises ``RecursionError`` or
        ``MemoryError``, never passed on).
    """

    if not expression or not expression.strip():
        raise ConditionError("empty condition")
    if len(expression) > MAX_CONDITION_LENGTH:
        raise ConditionError(
            f"condition is longer than {MAX_CONDITION_LENGTH} characters",
            reason="too-long",
            limit=MAX_CONDITION_LENGTH,
        )
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise ConditionError(
            f"cannot parse condition '{expression}': {exc.msg}"
        ) from exc
    except (RecursionError, MemoryError) as exc:
        raise _too_deep() from exc
    except ValueError as exc:
        # Text the parser refuses outright (a NUL character in older
        # interpreters, a number literal beyond the conversion limit).
        raise ConditionError(f"cannot parse condition: {exc}") from exc
    if _exceeds_depth(tree, MAX_CONDITION_DEPTH):
        raise _too_deep()
    _validate(tree)
    return tree


def referenced_names(expression: str) -> set[str]:
    """Return the set of variable names a (valid) condition reads."""

    tree = parse_condition(expression)
    return {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}


def _too_large(what: str, limit: int) -> ConditionError:
    """The refusal of an operation whose result would exceed ``limit``.

    :param what: the kind of result and its unit, e.g. ``"a repeated value
        longer than 10000 items"``.
    :param limit: the exceeded limit.
    """

    return ConditionError(
        f"condition would build {what}", reason="too-large", limit=limit
    )


class ConditionBudget:
    """The steps the conditions of one operation may still take together.

    Whoever evaluates several conditions for one answer creates one budget
    and hands it to every :func:`evaluate_condition`. It counts exactly what
    the evaluations count, plus the reading of each expression.
    """

    def __init__(self) -> None:
        """Start with the full allowance (:data:`MAX_OPERATION_WORK`)."""

        self.left = MAX_OPERATION_WORK

    def spend(self, steps: int) -> None:
        """Take ``steps`` from the allowance.

        :param steps: the share of what is about to run (at least 0).
        :raises ConditionError: reason ``too-much-work`` when less is left.
        """

        self.left -= steps
        if self.left < 0:
            raise ConditionError(
                "the conditions of this operation would take more than "
                f"{MAX_OPERATION_WORK} steps together",
                reason="too-much-work",
                limit=MAX_OPERATION_WORK,
            )


class _Work:
    """The steps one evaluation may still take (:data:`MAX_CONDITION_WORK`).

    One object accompanies one evaluation; every operator spends its share
    **before** it runs, so nothing is computed that the bound refuses.
    """

    def __init__(self, budget: ConditionBudget | None = None) -> None:
        """Start with the full allowance.

        :param budget: the shared allowance of the operation this evaluation
            belongs to; every step is taken from it as well.
        """

        self.left = MAX_CONDITION_WORK
        self._budget = budget

    def spend(self, steps: int) -> None:
        """Take ``steps`` from the allowance.

        :param steps: the share of the operator about to run (at least 0).
        :raises ConditionError: reason ``too-much-work`` when less is left,
            here or in the shared budget.
        """

        self.left -= steps
        if self.left < 0:
            raise ConditionError(
                f"condition would take more than {MAX_CONDITION_WORK} steps on its values",
                reason="too-much-work",
                limit=MAX_CONDITION_WORK,
            )
        if self._budget is not None:
            self._budget.spend(steps)


def _parts(value: object, per_step: int) -> Iterator[int]:
    """The steps of every part of ``value``, one after the other.

    Goes through lists and records of any nesting in the order the interpreter
    compares and writes them, without recursion and without copying anything:
    a caller that stops early has paid only for what it has seen. A value that
    occurs several times counts each time -- so it does for the interpreter.

    :param value: any value of a case, or a list an operator has built.
    :param per_step: how many characters make one step (1 when each is
        written out, :data:`_TEXT_PER_STEP` when they are merely compared).
    :returns: at least 1 per part: a list or record itself, each element, each
        key; more for long texts and long whole numbers.
    """

    pending: list[Iterator[object]] = [iter((value,))]
    while pending:
        for part in pending[-1]:
            if isinstance(part, (str, bytes, bytearray)):
                yield 1 + len(part) // per_step
            elif isinstance(part, int):
                # A whole number has at least a quarter as many digits as bits.
                yield 1 + part.bit_length() // 4 // per_step
            elif isinstance(part, Mapping):
                yield 1
                pending.append(chain.from_iterable(part.items()))
                break
            elif isinstance(part, (list, tuple)):
                yield 1
                pending.append(iter(part))
                break
            else:
                yield 1
        else:
            pending.pop()


def _spend_on_comparison(left: object, right: object, work: _Work) -> None:
    """Spend the steps of comparing two values, before they are compared.

    :param left: one value.
    :param right: the other.
    :param work: the allowance of this evaluation.
    :raises ConditionError: reason ``too-much-work``.

    Two texts are compared up to the end of the shorter one at most. Two lists
    or records are compared part by part until one of them ends -- both are
    gone through side by side here, so a long list beside a short one costs no
    more than the short one. Any other pair (numbers, a list and a text, an
    empty value) is settled at once.
    """

    texts = (str, bytes, bytearray)
    containers = (list, tuple, Mapping)
    if isinstance(left, texts) and isinstance(right, texts):
        work.spend(1 + min(len(left), len(right)) // _TEXT_PER_STEP)
    elif isinstance(left, containers) and isinstance(right, containers):
        for pair in zip(
            _parts(left, _TEXT_PER_STEP), _parts(right, _TEXT_PER_STEP), strict=False
        ):
            work.spend(max(pair))
    else:
        work.spend(1)


def _sequence_length(value: object) -> int | None:
    """Number of items of a value that ``+`` and ``*`` can make longer.

    :returns: the length of a text, byte string, list or tuple; ``None`` for
        everything else (numbers, truth values, ``None``, records).
    """

    if isinstance(value, (str, bytes, bytearray, list, tuple)):
        return len(value)
    return None


def _rendered_length(value: object, work: _Work, *, escaped: bool) -> int:
    """An upper bound for the text one ``%`` conversion makes of ``value``.

    :param value: the value on the right of ``%`` (for a tuple or a record
        the bound holds for each of its parts as well: a part is never
        rendered longer than twice the text form of the whole -- twice,
        because an octal number is slightly longer than its decimal form).
    :param work: the allowance of this evaluation; a list or record is counted
        part by part before its text form is built.
    :param escaped: whether the format text contains an escaping conversion
        (``%r``, ``%a``), which can write one character as up to ten.
    :returns: a number of characters the rendering of ``value`` -- or of any
        part of it -- cannot exceed, with any conversion letter; more than
        :data:`MAX_VALUE_LENGTH` for a list or record whose text form is
        longer than that, which is then never built.
    :raises ConditionError: reason ``too-much-work``.
    """

    if isinstance(value, str):
        return len(value) * (10 if escaped else 1) + 3
    if isinstance(value, (bytes, bytearray)):
        # Shown in its text form: up to four characters a byte, plus wrapper.
        return len(value) * 4 + 16
    if isinstance(value, int):  # includes truth values
        # No more digits than bits (octal: a third of them, plus sign and
        # prefix); a float conversion of a whole number is a formatted number.
        return value.bit_length() // 3 + 3 + _FORMATTED_NUMBER_LENGTH
    if value is None or isinstance(value, float):
        return _FORMATTED_NUMBER_LENGTH
    # A list, tuple or record: its own text form bounds each part. It is only
    # built once it is known to be short -- a list an operator has repeated
    # holds the same part many times and writes it out as often.
    shown = 0
    for part in _parts(value, 1):
        work.spend(part)
        shown += part  # never more characters than the text form has
        if shown > MAX_VALUE_LENGTH:
            return shown
    return len(repr(value)) * (10 if escaped else 2) + _FORMATTED_NUMBER_LENGTH


def _formatted_length(
    template: str | bytes | bytearray, argument: object, work: _Work | None = None
) -> int:
    """An upper bound for the length of ``template % argument``.

    Computed from the format text and the size of the argument alone, without
    formatting anything: the literal text, every width and precision a
    conversion names, and for each conversion the longest rendering of the
    argument (:func:`_rendered_length`).

    The format text is read exactly as the interpreter reads it -- ``%``,
    an optional mapping key in (nested) parentheses, flags, width, ``.`` and
    precision, a length modifier, the conversion character -- so that no
    conversion is overlooked and no width is taken for literal text.

    :param template: the format text on the left of ``%``.
    :param argument: the value on the right.
    :param work: the allowance of this evaluation (default: a full one). The
        whole format text is spent before its first character is read.
    :returns: the bound in characters; more than :data:`MAX_VALUE_LENGTH`
        whenever nothing bounds the result here: a width or precision taken
        from the arguments (``*``) or longer than the limit has digits, and a
        conversion the text ends in (the interpreter refuses that one itself).
    :raises ConditionError: reason ``too-much-work``.
    """

    work = work or _Work()
    work.spend(len(template))
    text = template if isinstance(template, str) else bytes(template).decode("latin-1")
    unbounded = MAX_VALUE_LENGTH + 1
    end = len(text)
    literal = padding = conversions = 0
    escaped = False
    position = 0
    while position < end:
        if text[position] != "%":
            literal += 1
            position += 1
            continue
        position += 1
        if position < end and text[position] == "(":
            open_parentheses = 1
            position += 1
            while position < end and open_parentheses:
                if text[position] == "(":
                    open_parentheses += 1
                elif text[position] == ")":
                    open_parentheses -= 1
                position += 1
            if open_parentheses:
                return unbounded
        while position < end and text[position] in _FORMAT_FLAGS:
            position += 1
        for precision in (False, True):
            if precision:
                if position >= end or text[position] != ".":
                    break
                position += 1
            if position < end and text[position] == "*":
                return unbounded
            start = position
            while position < end and "0" <= text[position] <= "9":
                position += 1
            if position - start > len(str(MAX_VALUE_LENGTH)):
                # More digits than the limit has: settled without converting
                # an arbitrarily long number.
                return unbounded
            if position > start:
                padding += int(text[start:position])
        if position < end and text[position] in "hlL":
            position += 1
        if position >= end:
            return unbounded
        letter = text[position]
        position += 1
        if letter == "%":
            literal += 1  # a literal per-cent sign
            continue
        conversions += 1
        escaped = escaped or letter in "ra"
    if not conversions:
        return literal + padding
    return literal + padding + conversions * _rendered_length(argument, work, escaped=escaped)


def _refuse_oversized_result(
    op: type[ast.operator], left: Any, right: Any, work: _Work
) -> None:
    """Refuse a binary operation whose result or effort would exceed the bounds.

    Called with the evaluated operands, right before the operator runs. Only
    three operators can turn small operands into a large result:

    * ``*`` -- a text (byte string, list, tuple) repeated by a whole number,
      in either order, and the product of two whole numbers;
    * ``+`` -- two sequences concatenated;
    * ``%`` -- a text formatted with a value.

    Everything else (sums and differences of numbers, quotients, remainders,
    comparisons) yields a result no larger than its operands allow and is
    left alone -- as are operand combinations Python itself refuses (they
    fail in the operator and become a :class:`ConditionError` there).

    :param op: the operator's AST type.
    :param left: the evaluated left operand.
    :param right: the evaluated right operand.
    :param work: the allowance of this evaluation; the operator's share is
        spent here (reading a format text, writing out a list or record,
        copying the items of the result).
    :raises ConditionError: reason ``too-large`` or ``too-much-work``, before
        anything is built.
    """

    built = 0
    if op is ast.Mult:
        for sequence, count in ((left, right), (right, left)):
            length = _sequence_length(sequence)
            if length is None or not isinstance(count, int):
                continue
            if length * max(count, 0) > MAX_VALUE_LENGTH:
                raise _too_large(
                    f"a repeated value longer than {MAX_VALUE_LENGTH} items",
                    MAX_VALUE_LENGTH,
                )
            built = length * max(count, 0)
        if isinstance(left, int) and isinstance(right, int):
            if left.bit_length() + right.bit_length() > MAX_NUMBER_BITS:
                raise _too_large(
                    f"a whole number larger than {MAX_NUMBER_BITS} bits", MAX_NUMBER_BITS
                )
    elif op is ast.Add:
        left_length, right_length = _sequence_length(left), _sequence_length(right)
        if left_length is not None and right_length is not None:
            built = left_length + right_length
            if built > MAX_VALUE_LENGTH:
                raise _too_large(
                    f"a joined value longer than {MAX_VALUE_LENGTH} items", MAX_VALUE_LENGTH
                )
    elif op is ast.Mod and isinstance(left, (str, bytes, bytearray)):
        built = _formatted_length(left, right, work)
        if built > MAX_VALUE_LENGTH:
            raise _too_large(
                f"a formatted text longer than {MAX_VALUE_LENGTH} characters",
                MAX_VALUE_LENGTH,
            )
    work.spend(1 + built // _TEXT_PER_STEP)


def _evaluate(node: ast.AST, variables: Mapping[str, object], work: _Work) -> Any:
    """Recursively compute the value of an already whitelisted AST node.

    Args:
        node: A node that passed :func:`_validate`; the operator tables are
            indexed directly because validation guarantees every operator is
            known.
        variables: Values for the names the expression reads.
        work: The allowance shared by all operators of this evaluation.

    Returns:
        The node's value -- not necessarily a boolean; the caller converts.
        ``and``/``or`` short-circuit and return ``True``/``False``; a chained
        comparison (``a < b < c``) stops at the first false link.

    Raises:
        ConditionError: For a name missing from ``variables``
            (``unknown-variable``), a binary operation whose result would
            exceed the bounds (``too-large``,
            :func:`_refuse_oversized_result`), an operator the allowance no
            longer covers (``too-much-work``), or (defensive fallback) a node
            type outside the whitelist. An operator's own error
            (``TypeError``, ``ZeroDivisionError`` ...) propagates from here;
            :func:`evaluate_condition` turns it into a ``ConditionError``.
    """

    if isinstance(node, ast.Expression):
        return _evaluate(node.body, variables, work)
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            return all(_evaluate(v, variables, work) for v in node.values)
        return any(_evaluate(v, variables, work) for v in node.values)
    if isinstance(node, ast.UnaryOp):
        return _UNARY_OPS[type(node.op)](_evaluate(node.operand, variables, work))
    if isinstance(node, ast.BinOp):
        left = _evaluate(node.left, variables, work)
        right = _evaluate(node.right, variables, work)
        _refuse_oversized_result(type(node.op), left, right, work)
        return _BIN_OPS[type(node.op)](left, right)
    if isinstance(node, ast.Compare):
        left = _evaluate(node.left, variables, work)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = _evaluate(comparator, variables, work)
            _spend_on_comparison(left, right, work)
            if not _COMPARE_OPS[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.Name):
        if node.id not in variables:
            raise ConditionError(
                f"unknown variable '{node.id}' in condition", reason="unknown-variable"
            )
        return variables[node.id]
    if isinstance(node, ast.Constant):
        return node.value
    raise ConditionError(f"unsupported expression element: {type(node).__name__}")


def evaluate_condition(
    expression: str,
    variables: Mapping[str, object],
    budget: ConditionBudget | None = None,
) -> bool:
    """Evaluate ``expression`` against ``variables`` and return a boolean.

    :param expression: the condition as written.
    :param variables: values for the names the condition reads (a case's data
        values); may hold any JSON-like value, also ``None``.
    :param budget: the allowance this evaluation shares with the other
        conditions of the same operation; ``None`` for one on its own.
    :returns: the truth value of the result.
    :raises ConditionError: always and only this type -- for a malformed
        expression (:func:`parse_condition`), a name without a value, a
        result beyond the bounds (``too-large``), an evaluation of more than
        :data:`MAX_CONDITION_WORK` steps or beyond ``budget``
        (``too-much-work``) and for **every** failure of an operator on
        the given values (reason ``operands``: text compared with a number,
        an empty value in a comparison, a division by zero, a number too large
        to convert). The message names the operator's error and types, never a
        value.
    """

    if budget is not None:
        # A longer expression is refused by its length, unread.
        budget.spend(_READING_PER_CHARACTER * min(len(expression), MAX_CONDITION_LENGTH))
    tree = parse_condition(expression)
    try:
        return bool(_evaluate(tree, variables, _Work(budget)))
    except ConditionError:
        raise
    except Exception as exc:
        # Whatever an operator raises on these values is the condition's
        # failure, not the caller's: one error type for every caller.
        raise ConditionError(
            f"condition cannot be applied to its values: {type(exc).__name__}: {exc}",
            reason="operands",
        ) from exc
