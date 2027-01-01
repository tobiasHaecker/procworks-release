# SPDX-License-Identifier: BUSL-1.1
"""A backup says so when it is no longer encrypted.

Encryption is one setting (``BACKUP_PASSPHRASE``). When it gets lost -- not
carried over in an update, forgotten on a new server -- the backups go on
unencrypted. The script cannot know whether that is intended; it keeps backing
up and reports it for as long as the directory holds an encrypted backup.

Runs the delivered script in ``sh``; the database tools and ``gpg`` are
stand-ins (no database, no key material).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "deploy" / "backup"

pytestmark = [
    pytest.mark.skipif(not _SCRIPTS.is_dir(), reason="no deploy/"),
    pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh"),
]

_WARNING = "this backup is NOT encrypted, earlier ones are: BACKUP_PASSPHRASE is not set"

#: Stand-ins: each writes the file named by its output option, if any.
_TOOLS = {
    "pg_dump": 'while [ $# -gt 0 ]; do [ "$1" = --file ] && echo dump > "$2"; shift; done',
    "gpg": 'while [ $# -gt 0 ]; do [ "$1" = --output ] && echo secret > "$2"; shift; done',
    "psql": "echo 0",
}


def _backup(tmp_path: Path, earlier: str | None, passphrase: str) -> tuple[str, list[str]]:
    """Run ``backup-once.sh`` once.

    Args:
        tmp_path: empty directory of the test.
        earlier: name of a backup that is already there, or ``None``.
        passphrase: value of ``BACKUP_PASSPHRASE`` (empty as Compose hands an
            unset variable over).

    Returns:
        The output of the script and the names of the new dumps.
    """

    tools, store = tmp_path / "bin", tmp_path / "backups"
    tools.mkdir()
    store.mkdir()
    for name, body in _TOOLS.items():
        (tools / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (tools / name).chmod(0o755)
    if earlier is not None:
        (store / earlier).write_text("earlier", encoding="utf-8")
    result = subprocess.run(
        ["sh", str(_SCRIPTS / "backup-once.sh")],
        env={
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "TMPDIR": str(tmp_path),
            "BACKUP_DIR": str(store),
            "BACKUP_PASSPHRASE": passphrase,
            "PGHOST": "db.example.invalid",
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    return output, sorted(p.name for p in store.glob("*.dump*") if p.name != earlier)


def test_a_backup_reports_that_encryption_was_dropped(tmp_path: Path) -> None:
    output, written = _backup(tmp_path, "procworks-2020-01-01T02-00.dump.gpg", "")

    assert _WARNING in output
    assert len(written) == 1 and written[0].endswith(".dump")  # still backed up


@pytest.mark.parametrize(
    ("earlier", "passphrase", "suffix"),
    [
        (None, "", ".dump"),  # never encrypted
        ("procworks-2020-01-01T02-00.dump", "", ".dump"),
        ("other-2020-01-01T02-00.dump.gpg", "", ".dump"),  # not one of ours
        ("procworks-2020-01-01T02-00.dump.gpg", "a passphrase", ".dump.gpg"),
    ],
)
def test_no_report_when_nothing_was_dropped(
    tmp_path: Path, earlier: str | None, passphrase: str, suffix: str
) -> None:
    output, written = _backup(tmp_path, earlier, passphrase)

    assert _WARNING not in output
    assert len(written) == 1 and written[0].endswith(suffix)
