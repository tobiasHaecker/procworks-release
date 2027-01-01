# SPDX-License-Identifier: BUSL-1.1
"""A documented ``helm`` command never drops the operator's own settings, and a
restore under Kubernetes never runs next to the API.

``helm upgrade`` with ``--set`` starts from the defaults of the chart: without
``-f <own values>`` a restore command would also reset the database address,
the images and everything else the operator had configured. And an upgrade puts
the API back to ``api.replicaCount``, whatever ``kubectl scale`` did before --
so the restore command itself has to keep the API at 0, and the chart refuses
to render a restore job next to a running API.

There is no ``helm`` in the test environment: commands and templates are
checked as text.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from operator_guides import all_guides, backup_guide, integration_guide

_HELM_DIR = Path(__file__).resolve().parents[2] / "deploy" / "helm"

pytestmark = pytest.mark.skipif(not _HELM_DIR.is_dir(), reason="Helm chart not present")

#: Options that carry the settings of the running release over.
_KEEPS_VALUES = re.compile(
    r"(?:^|\s)(?:-f|--values|--reuse-values|--reset-then-reuse-values)(?=[\s=]|$)"
)


def helm_upgrades(text: str) -> list[str]:
    """Every ``helm upgrade`` command of a text, each as one line.

    A command starts at the beginning of a line (after a comment sign or an
    indentation); lines ending in a backslash continue it. A mention of the
    command within a sentence is no command.
    """

    plain = re.sub(r"(?m)^[ \t]*#?[ \t]*", "", text.replace("\r\n", "\n"))
    return re.findall(r"(?m)^helm upgrade .*$", re.sub(r"\\\n", " ", plain))


def _delivered() -> list[Path]:
    """Every delivered text that may tell an operator to run ``helm``."""

    texts = [*all_guides(), integration_guide(), _HELM_DIR / "values.yaml"]
    texts += sorted((_HELM_DIR / "templates").iterdir())
    return [path for path in texts if path.is_file()]


def test_the_search_finds_commands_in_guides_and_comments() -> None:
    text = (
        "Text\n  #   helm upgrade rel ./chart --set a=1 \\\n"
        "  #       --set b=2\nmit helm upgrade\n"
    )

    assert [" ".join(found.split()) for found in helm_upgrades(text)] == [
        "helm upgrade rel ./chart --set a=1 --set b=2"
    ]


@pytest.mark.parametrize(
    ("command", "kept"),
    [
        ("helm upgrade rel ./chart -f own.yaml --set a=1", True),
        ("helm upgrade rel ./chart --values=own.yaml", True),
        ("helm upgrade rel ./chart --reuse-values", True),
        ("helm upgrade rel ./chart --set backup.restore.file=x", False),
        ("helm upgrade rel ./chart --set backup.restore.force=true", False),
    ],
)
def test_only_an_option_for_the_own_values_counts(command: str, kept: bool) -> None:
    assert bool(_KEEPS_VALUES.search(command)) is kept


def test_every_documented_upgrade_keeps_the_settings_of_the_operator() -> None:
    commands = [(path.name, line) for path in _delivered()
                for line in helm_upgrades(path.read_text(encoding="utf-8"))]

    assert len(commands) >= 3  # guide, values.yaml, restore job
    assert [found for found in commands if not _KEEPS_VALUES.search(found[1])] == []


def test_every_documented_restore_keeps_the_api_stopped_and_can_overwrite() -> None:
    """``force``: the database of an existing installation is never empty."""

    texts = [backup_guide(), _HELM_DIR / "values.yaml",
             _HELM_DIR / "templates" / "backup-restore-job.yaml"]
    for path in texts:
        found = [line for line in helm_upgrades(path.read_text(encoding="utf-8"))
                 if "backup.restore.enabled=true" in line]
        assert found, path.name
        for line in found:
            assert "--set api.replicaCount=0" in line, path.name
            assert "--set backup.restore.force=true" in line, path.name


def test_the_chart_refuses_a_restore_next_to_a_running_api() -> None:
    template = (_HELM_DIR / "templates" / "backup-restore-job.yaml").read_text(encoding="utf-8")
    guard = re.search(
        # compared as text: a missing value means one replica, not none
        r'\{\{- if ne \(toString \.Values\.api\.replicaCount\) "0" \}\}\s*'
        r'\{\{- fail "([^"]+)" \}\}',
        template,
    )

    assert guard, "the chart renders the restore job although the API keeps running"
    assert "api.replicaCount=0" in guard.group(1)
    # only a restore is refused, not every installation with a running API
    assert template.index("if and .Values.backup.enabled .Values.backup.restore.enabled") \
        < guard.start() < template.index("kind: Job")
