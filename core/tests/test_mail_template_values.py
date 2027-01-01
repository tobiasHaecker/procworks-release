# SPDX-License-Identifier: BUSL-1.1
"""A mail template takes a case's values exactly as they are.

Placeholders are replaced in one pass over the template: a value is text, also
when it looks like a placeholder itself. For every other value the result is
what replacing one placeholder after the other yields.
"""

from __future__ import annotations

import pytest

from procworks import demo_o2c
from procworks.mail_runtime import render_template
from procworks.model import MailBinding, ProcessInstance, template_placeholders


def _case(**values: object) -> ProcessInstance:
    return ProcessInstance(id="i1", schema_id="s1", data_values=values)


def _one_after_the_other(template: str, values: dict[str, object]) -> str:
    """The plain reading: replace each placeholder of the template in turn."""

    text = template
    for ref in template_placeholders(template):
        value = values.get(ref)
        text = text.replace("{" + ref + "}", "" if value is None else str(value))
    return text


@pytest.mark.parametrize(
    ("template", "values", "expected"),
    [
        ("{a} / {b}", {"a": "{b}", "b": "vertraulich"}, "{b} / vertraulich"),
        ("{b} / {a}", {"a": "{b}", "b": "x"}, "x / {b}"),
        ("{a}{b}", {"a": "{b", "b": "}x"}, "{b}x"),
        ("{a}b}", {"a": "{", "b": "x"}, "{b}"),
        ("{a}", {"a": "{a}{a}"}, "{a}{a}"),
        ("{a}", {"a": r"\1 \g<0> $&"}, r"\1 \g<0> $&"),
    ],
)
def test_a_value_is_never_read_as_a_placeholder(
    template: str, values: dict[str, object], expected: str
) -> None:
    assert render_template(template, _case(**values)) == expected


_TEMPLATES = [
    "",
    "Ohne Platzhalter",
    "Antrag von {name}",
    "{name}, {name} und {betrag} EUR",
    "Fehlt: {fehlt}.",
    "Leer: {leer}; Null: {null}; Falsch: {nein}; Liste: {liste}",
    "Wörtlich {{name}} und {name} und {{fehlt}}",
    "{ name } {} {na me} {name",
    "Zeile 1 {name}\nZeile 2 {a.b-c_1}",
    "{{{name}}}",
]


@pytest.mark.parametrize("template", _TEMPLATES)
def test_ordinary_values_render_as_before(template: str) -> None:
    values: dict[str, object] = {
        "name": "Müller & Söhne",
        "betrag": 1234.5,
        "leer": "",
        "null": None,
        "nein": False,
        "liste": ["a", 1],
        "a.b-c_1": "x\\n",
    }
    assert render_template(template, _case(**values)) == _one_after_the_other(template, values)


def test_every_delivered_mail_template_renders_as_before() -> None:
    org = demo_o2c._build_org()
    build = (demo_o2c._build_bonitaet, demo_o2c._build_versand, demo_o2c._build_forderung)
    bindings: list[MailBinding] = [b for make in build for b in make(org).mail_bindings.values()]
    assert any(template_placeholders(b.subject + b.body) for b in bindings)
    for binding in bindings:
        for template in (binding.subject, binding.body):
            values: dict[str, object] = {
                ref: f"Wert {n}" for n, ref in enumerate(template_placeholders(template))
            }
            rendered = render_template(template, _case(**values))
            assert rendered == _one_after_the_other(template, values)
            assert template_placeholders(rendered) == []
