# SPDX-License-Identifier: BUSL-1.1
"""What the guides tell an operator to expect is what the stack answers.

An operator compares the screen with the guide. An answer that differs looks
like a fault in a sound installation. Covered here: the health answers, the
form of the archived log segments, and the way to a server whose HTTPS port is
not the standard one (the redirect from ``http://`` cannot know that port).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from operator_guides import installation_guide, quick_start

from procworks.api import app

_REPO = Path(__file__).resolve().parents[2]
_EXAMPLE = _REPO / "deploy" / ".env.example"
_PITR = _REPO / "docs" / "PITR-Leitfaden.md"

pytestmark = pytest.mark.skipif(not installation_guide().is_file(), reason="no guides")


def test_every_health_answer_in_the_guide_has_the_fields_of_the_real_one() -> None:
    guide = installation_guide().read_text(encoding="utf-8")
    shown = [json.loads(text) for text in re.findall(r'`(\{"status":[^`]*\})`', guide)]
    health = TestClient(app).get("/health").json()

    alive = [answer for answer in shown if answer["status"] == "ok"]
    assert alive, "the guide shows no health answer any more"
    assert all(set(answer) == set(health) for answer in alive), alive
    assert all(set(answer) == {"status"} for answer in shown if answer["status"] == "ready")


@pytest.mark.skipif(not _PITR.is_file(), reason="no recovery guide")
def test_the_recovery_guide_describes_the_names_of_archived_segments() -> None:
    """Timeline, log and segment: three times eight hexadecimal digits."""

    text = _PITR.read_text(encoding="utf-8")
    example = re.search(r"24-stelligen Hex-Namen[^`]*`([0-9A-F]+)`", text)

    assert example is not None and len(example.group(1)) == 24
    assert "16-stellig" not in text


def _about_the_https_port(path: Path) -> str:
    """The paragraphs of ``path`` that name the setting for the HTTPS port."""

    text = path.read_text(encoding="utf-8")
    text = re.sub(r"(?m)^# ?", "", text) if path == _EXAMPLE else text
    return " ".join(
        " ".join(part.split()) for part in text.split("\n\n") if "PROCWORKS_HTTPS_PORT" in part
    )


@pytest.mark.skipif(not _EXAMPLE.is_file(), reason="no deploy/")
@pytest.mark.parametrize("path", [_EXAMPLE, quick_start(), installation_guide()],
                         ids=["settings", "quick-start", "installation"])
def test_a_different_https_port_comes_with_the_address_to_use(path: Path) -> None:
    about = _about_the_https_port(path)

    assert "https://prozesse." in about and ":8443" in about
    assert "leitet" in about and "Standardport" in about
