# SPDX-License-Identifier: BUSL-1.1
"""The security notes describe the product as it is delivered.

``SECURITY.md`` is what an operator reads before putting an installation into
a network. Each statement below is checked against the source it is about --
the Compose file, the chart, the password backend -- so that a change there
which makes the notes wrong is noticed here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from procworks.auth_password import MIN_PASSWORD_LENGTH

_REPO = Path(__file__).resolve().parents[2]
_NOTES = _REPO / "SECURITY.md"
_COMPOSE = _REPO / "deploy" / "docker-compose.full.yml"
_VALUES = _REPO / "deploy" / "helm" / "values.yaml"

pytestmark = pytest.mark.skipif(not _NOTES.is_file(), reason="SECURITY.md not present")


def outdated_statements(notes: str) -> list[str]:
    """Statements that no longer hold for the delivered product.

    Args:
        notes: text of ``SECURITY.md`` (line breaks do not matter).

    Returns:
        One sentence per statement found, in the order of the checks: a
        branch named as the supported version (fixes arrive as versions of
        the release repository), token mode recommended for production (it
        has no login for people), and sessions said to end with a restart
        (with a database they outlive it).
    """

    text = " ".join(notes.split())
    found = []
    if re.search(r"\| *`?main`? *\||`main`-Branch", text):
        found.append("a branch is named as the supported version")
    if re.search(r"[Pp]roduktiv\W{1,4}(\w+ )?`PROCWORKS_AUTH=token`", text):
        found.append("token mode is recommended for production")
    if re.search(r"Neustart (erzwingt|beendet)", text):
        found.append("sessions are said to end with a restart")
    return found


def test_the_notes_hold_no_outdated_statement() -> None:
    assert outdated_statements(_NOTES.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    ("line", "problem"),
    [
        ("| `main`  | ja |", "a branch is named as the supported version"),
        ("- **Produktiv** `PROCWORKS_AUTH=token` setzen",
         "token mode is recommended for production"),
        ("im Speicher\n  gehalten (Neustart erzwingt erneutes Login)",
         "sessions are said to end with a restart"),
    ],
)
def test_the_check_names_the_outdated_statement(line: str, problem: str) -> None:
    assert outdated_statements(f"Text\n{line}\n") == [problem]


def test_the_notes_name_what_an_operator_has_to_set_up() -> None:
    """HTTPS, a database password of one's own and encrypted backups are the
    operator's part; the notes name the setting for each of them."""

    notes = _NOTES.read_text(encoding="utf-8")

    for setting in ("SITE_ADDRESS", "PROCWORKS_DB_PASSWORD", "BACKUP_PASSPHRASE"):
        assert f"`{setting}`" in notes, setting


@pytest.mark.skipif(not _COMPOSE.is_file(), reason="no deploy/")
def test_the_login_mode_called_standard_is_the_delivered_one() -> None:
    notes = _NOTES.read_text(encoding="utf-8")

    assert "**`password`** – Standard des Stacks und des Helm-Charts" in notes
    assert 'PROCWORKS_AUTH: "${PROCWORKS_AUTH:-password}"' in _COMPOSE.read_text("utf-8")
    assert re.search(r"(?m)^  authMode: password\r?$", _VALUES.read_text("utf-8"))


def test_the_password_length_in_the_notes_is_the_enforced_one() -> None:
    notes = " ".join(_NOTES.read_text(encoding="utf-8").split())

    assert re.search(rf"mindestens {MIN_PASSWORD_LENGTH}\b[^.()]*Zeichen", notes)
