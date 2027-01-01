# SPDX-License-Identifier: BUSL-1.1
"""The backup service says which part of ``BACKUP_CRON`` it cannot use.

It names the field and the reason, never what is entered there: a value in the
wrong line of the settings may be anything. The times it does use are shown.
The service keeps running either way -- a backup on demand needs no schedule.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "deploy" / "backup"

pytestmark = pytest.mark.skipif(not _SCRIPTS.is_dir(), reason="no deploy/")


def _log(tmp_path: Path, schedule: str) -> str:
    """What the service writes with ``BACKUP_CRON=schedule`` up to its first pause."""

    scripts, tools, store = (tmp_path / name for name in ("scripts", "bin", "store"))
    for folder in (scripts, tools, store):
        folder.mkdir()
    for name in ("lib.sh", "run-scheduler.sh"):
        shutil.copy(_SCRIPTS / name, scripts / name)
    for path, text in {
        tools / "sleep": "#!/bin/sh\nkill -TERM $PPID\n",
        scripts / "backup-once.sh": "#!/bin/sh\n",
    }.items():
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
    done = subprocess.run(  # noqa: S603 - fixed arguments, files of this repository
        ["sh", str(scripts / "run-scheduler.sh")],
        env={"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "BACKUP_DIR": str(store),
             "BACKUP_CRON": schedule},
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert done.returncode == 143, done.stderr  # it ran until the pause ended it
    return done.stdout + done.stderr


@pytest.mark.parametrize(
    ("schedule", "shown"),
    [("0 2 * * *", "0 2 * * *"), ("59 * * * *", "59 * * * *"), ("00 08 * * *", "00 08 * * *"),
     ("", "0 2 * * *")],
)
def test_a_usable_schedule_is_shown(tmp_path: Path, schedule: str, shown: str) -> None:
    log = _log(tmp_path, schedule)

    assert f"schedule='{shown}'" in log
    assert "BACKUP_CRON" not in log


def test_fields_that_are_ignored_are_named_not_shown(tmp_path: Path) -> None:
    log = _log(tmp_path, "0 2 7 * Passwort")

    assert "level=warn" in log and "BACKUP_CRON" in log and "day, month" in log
    assert "schedule='0 2 * * *'" in log  # what applies
    assert "Passwort" not in log and " 7 " not in log


@pytest.mark.parametrize(
    "schedule",
    ["Passwort", "Passwort 2 * * *", "0 Passwort * * *", "60 2 * * *", "0 24 * * *",
     "*/5 * * * *", "-1 2 * * *", "99999999999999999999 2 * * *", "Pass\nwort 2 * * *"],
)
def test_a_time_that_never_comes_is_an_error_without_the_value(
    tmp_path: Path, schedule: str
) -> None:
    log = _log(tmp_path, schedule)

    [error] = [line for line in log.splitlines() if "level=error" in line]
    assert "BACKUP_CRON" in error and "no scheduled backup" in error
    assert "started; schedule='none'" in log
    for word in ("Pass", "wort", "*/5", "-1 ", "99999"):
        assert word not in log
