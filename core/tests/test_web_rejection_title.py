# SPDX-License-Identifier: BUSL-1.1
"""„Mehrere Gründe“ kündigt eine Ablehnung nur an, wenn mehrere dastehen."""

from __future__ import annotations

from pathlib import Path

import pytest
from web_vm import needs_node, run_app_js

_ROLE = '{ rule: "Z1", code: "Z1.unknown-role", node_id: "%s", params: { ref: "%s" } }'


@needs_node
@pytest.mark.parametrize(
    ("findings", "several", "lines"),
    [
        ([("a", "x")], False, 1),
        ([("a", "x"), ("b", "x")], False, 1),  # derselbe Satz an zwei Stellen
        ([("a", "x"), ("b", "y")], True, 2),
    ],
)
def test_the_title_counts_the_reasons_that_are_shown(
    tmp_path: Path, findings: list[tuple[str, str]], several: bool, lines: int
) -> None:
    listed = ", ".join(_ROLE % f for f in findings)
    res = run_app_js(
        f"return describeError({{ status: 422, detail: {{ findings: [{listed}] }} }});", tmp_path
    )
    assert res["title"] == "Diese Änderung ist nicht zulässig" + (
        " – mehrere Gründe" if several else ""
    )
    assert len(res["lines"]) == lines
    assert "unbekannte Rolle „x“" in res["lines"][0]
