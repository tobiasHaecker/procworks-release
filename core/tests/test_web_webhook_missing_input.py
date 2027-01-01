# SPDX-License-Identifier: BUSL-1.1
"""„Anlegen“ im Webhook-Dialog sagt, was noch fehlt, statt nichts zu tun."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from web_vm import needs_node, run_app_js

_OPEN = r"""
const sent = [];
respond((p, m, body) => { if (m === "POST" && p === "/v1/webhooks") sent.push(body);
  return { body: [] }; });
state.principal = { subject: "a", roles: ["admin"] }; state.view = "integration";
document.body.appendChild(byId("modal-root"));
addWebhook();
const root = byId("modal-root");
const inputs = root.querySelectorAll("input");
const url = inputs.find((i) => i.getAttribute("type") === "url");
const event = inputs.find((i) => i.getAttribute("type") === "checkbox");
const create = () => root.querySelectorAll("button").find((b) => textOf(b) === "Anlegen").click();
const marks = () => root.querySelectorAll(".field-error-msg").map((m) => textOf(m));
const stand = () => ({ open: root.children.length > 0, sent: sent.length, marks: marks(),
  toasts: textOf(byId("toast-root")) });
"""

_URL = "Bitte eine Ziel-URL angeben"
_EVENT = "Bitte mindestens ein Ereignis ankreuzen"


def _run(scenario: str, tmp_path: Path) -> Any:
    """Fuehrt ``scenario`` im offenen Webhook-Dialog aus."""
    return run_app_js(_OPEN + scenario, tmp_path)


@needs_node
@pytest.mark.parametrize(
    ("fill", "missing"),
    [
        ('url.value = "https://example.invalid/x";', [_EVENT]),
        ('url.value = "  "; event.checked = true;', [_URL]),
        ("", [_URL, _EVENT]),
    ],
)
def test_what_is_missing_is_named_at_its_place_and_in_a_message(
    tmp_path: Path, fill: str, missing: list[str]
) -> None:
    res = _run(fill + " await create(); return stand();", tmp_path)
    assert res["open"] is True and res["sent"] == 0
    assert res["marks"] == missing
    for text in (_URL, _EVENT):
        assert (text in res["toasts"]) is (text in missing)


@needs_node
def test_filling_the_gap_removes_the_mark_and_creates_the_webhook(tmp_path: Path) -> None:
    res = _run(
        r"""
await create();
const both = marks().length;
url.value = "https://example.invalid/x"; await url.dispatch("input");
const eventOnly = marks();
event.checked = true; await event.dispatch("change");
const none = { marks: marks(), invalid: root.querySelectorAll("[aria-invalid]").length };
await create();
return { both, eventOnly, none, after: { open: root.children.length > 0, sent } };
""",
        tmp_path,
    )
    assert res["both"] == 2 and res["eventOnly"] == [_EVENT]
    assert res["none"] == {"marks": [], "invalid": 0}
    assert res["after"]["open"] is False
    assert res["after"]["sent"][0]["url"] == "https://example.invalid/x"
    assert len(res["after"]["sent"][0]["events"]) == 1
