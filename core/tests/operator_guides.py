# SPDX-License-Identifier: BUSL-1.1
"""Where the operator guides are, in whichever checkout the tests run.

The guides are delivered: the quick start is the ``README.md`` at the root of
a delivered checkout, the others live below ``docs/``. Where the software is
developed the same quick start is kept below ``docs/`` under its release name,
and the README at the root is a different document. Guards over the guides
ask here instead of spelling a path, so they check the delivered text in both
places and never skip the quick start.

Imported flat (``from operator_guides import ...``); the test directory is no
package.
"""

from __future__ import annotations

from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]


def quick_start() -> Path:
    """The quick start guide of this checkout.

    :returns: the release README below ``docs/`` when this checkout keeps
        one (development), otherwise the ``README.md`` at the root (a
        delivered checkout, where that file *is* the quick start). The path
        is returned even when neither exists -- callers skip on
        ``is_file()``.
    """

    kept_for_release = (_REPO / "docs" / "Release-README").with_suffix(".md")
    return kept_for_release if kept_for_release.is_file() else _REPO / "README.md"


def installation_guide() -> Path:
    """The step-by-step installation guide (same place in both checkouts)."""

    return _REPO / "docs" / "Windows-Server-Setup.md"


def backup_guide() -> Path:
    """The backup and restore guide (same place in both checkouts)."""

    return _REPO / "docs" / "Betriebs-Backup-Leitfaden.md"


def integration_guide() -> Path:
    """The guide for connecting other systems (same place in both checkouts).
    It names operator settings too, but mostly speaks to developers -- it is
    not part of :func:`all_guides`."""

    return _REPO / "docs" / "Integrations-Leitfaden.md"


def all_guides() -> tuple[Path, ...]:
    """Every guide an operator follows to install, configure or update.

    :returns: quick start, installation guide, backup guide, point-in-time
        recovery guide and the security notes -- in that order. A guide that
        a checkout does not contain is still listed; callers skip it.
    """

    return (
        quick_start(),
        installation_guide(),
        backup_guide(),
        _REPO / "docs" / "PITR-Leitfaden.md",
        _REPO / "SECURITY.md",
    )
