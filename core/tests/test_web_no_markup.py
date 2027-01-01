# SPDX-License-Identifier: BUSL-1.1
"""The web client builds every element by itself and never parses markup.

Names, values and messages are data: they reach the page as text nodes and
attributes, so what somebody typed is shown and never interpreted. The one
place where a string would become markup is a browser interface that parses
HTML -- the client uses none of them. Emptying an element by assigning the
empty string is the only exception, because there is nothing to parse.

Like the other guards of the client this reads the source text; there is no
JavaScript build in the project.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from web_source import INDEX_HTML, WEB_DIR, script_sources

pytestmark = pytest.mark.skipif(not INDEX_HTML.is_file(), reason="web/ not present")

#: Browser interfaces that turn a string into elements.
_PARSES_MARKUP = re.compile(
    r"\b(innerHTML|outerHTML|insertAdjacentHTML|setHTML|setHTMLUnsafe|parseHTMLUnsafe"
    r"|createContextualFragment|DOMParser|srcdoc)\b|\bdocument\s*\.\s*write(?:ln)?\b"
)
#: Emptying an element: the empty string and nothing behind it.
_EMPTIES = re.compile(r"\.innerHTML\s*=\s*(\"\"|''|``)\s*;")


def markup_insertions(source: str) -> list[str]:
    """Places where a script would let the browser parse a string as HTML.

    Args:
        source: text of one script. Comments count too -- a name in a comment
            is cheap to reword, and telling comments apart reliably is not.

    Returns:
        ``"<line>: <text>"`` for every line that names one of the parsing
        interfaces of :data:`_PARSES_MARKUP`, except a line that only empties
        an element (``x.innerHTML = "";``).
    """

    return [
        f"{number}: {line.strip()}"
        for number, line in enumerate(source.splitlines(), start=1)
        if _PARSES_MARKUP.search(_EMPTIES.sub("", line))
    ]


def _scripts() -> list[Path]:
    """Every script of the client: the ones the page loads (the guided tour
    included) and any other file below ``web/`` that is not loaded yet."""

    loaded = {WEB_DIR / source for source in script_sources() if "://" not in source}
    return sorted(loaded | set(WEB_DIR.rglob("*.js")))


def test_no_script_of_the_client_parses_markup() -> None:
    scripts = _scripts()
    assert {"core.js", "app.js", "tours.js"} <= {path.name for path in scripts}

    found = {
        path.relative_to(WEB_DIR).as_posix(): hits
        for path in scripts
        if (hits := markup_insertions(path.read_text(encoding="utf-8")))
    }
    assert found == {}


@pytest.mark.parametrize(
    "line",
    [
        'else if (k === "html") node.innerHTML = v;',
        'box.innerHTML = "" + name;',
        "box.innerHTML += text;",
        'box.insertAdjacentHTML("beforeend", text);',
        'frame.setAttribute("srcdoc", text);',
        "document.write(text);",
        'new DOMParser().parseFromString(text, "text/html");',
    ],
)
def test_the_check_names_the_place(line: str) -> None:
    assert markup_insertions(f"const a = 1;\n  {line}\n") == [f"2: {line}"]


def test_emptying_an_element_and_text_nodes_are_fine() -> None:
    assert markup_insertions(
        'list.innerHTML = "";\nnode.textContent = name;\n'
        "node.appendChild(document.createTextNode(name));\n"
    ) == []
