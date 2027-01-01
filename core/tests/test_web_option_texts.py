# SPDX-License-Identifier: BUSL-1.1
"""The web client words a value outside a dropdown's options in plain German.

The options of a dropdown bind every way a value enters a case. When the core
refuses a value (``U4.not-an-option``), the message names the field and the
entries that can be chosen -- from the message catalogue, never the raw
English sentence.
"""

from __future__ import annotations

from pathlib import Path

from web_vm import needs_node, run_app_js


@needs_node
def test_a_value_outside_the_list_names_the_field_and_the_entries(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const finding = { rule: "U4", node_id: "act_1", code: "U4.not-an-option",
  message: "'f1' is none of the options of the dropdown",
  params: { field: "Risiko", options: "hoch, niedrig" } };
const refused = describeError({ status: 422, detail: { message: "x", findings: [finding] } });
return { text: findingText(finding, { withHint: true }),
         shown: [refused.title, ...refused.lines].join(" "),
         rule: HELP_RULES.flatMap((g) => g[1]).find((r) => r[0] === "U4")[1] };
""",
        tmp_path,
    )
    for text in (res["text"], res["shown"]):
        assert "„Risiko“" in text
        assert "hoch, niedrig" in text  # what can be chosen
        assert "none of the options" not in text
    assert "Auswahlliste" in res["rule"]
