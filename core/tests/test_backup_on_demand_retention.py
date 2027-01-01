# SPDX-License-Identifier: BUSL-1.1
"""Backups made on demand never displace a daily one.

"Keep 14 daily backups" counts the newest backups, whatever made them. Those
made on demand ("back up now") therefore have a small retention of their own:
the newest five, and never longer than the settings keep anything at all. What
the settings mean stays the same for every backup of the schedule, and a backup
without a mark (made before there was one) counts as such. A dump without a
manifest is no backup and is not counted. A setting that is no number deletes
nothing at all.

The retention runs in the delivered ``lib.sh``; the schedule in the delivered
``run-scheduler.sh`` with a clock and a backup made up for the test.
"""

from __future__ import annotations

import datetime as dt
import json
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

_NOW = dt.datetime.now(dt.UTC).replace(hour=20, minute=0, second=0, microsecond=0)


def _name(moment: dt.datetime) -> str:
    """File name of a backup of this moment."""

    return f"procworks-{moment:%Y-%m-%dT%H-%M}.dump"


def _put(store: Path, moment: dt.datetime, on_demand: bool | None) -> str:
    """Put a backup into the folder; ``None`` = manifest without a mark."""

    name = _name(moment)
    (store / name).write_text("dump", encoding="utf-8")
    manifest: dict[str, object] = {"file": name, "sha256": "0" * 64, "encrypted": False}
    if on_demand is not None:
        manifest["on_demand"] = on_demand
    text = json.dumps(manifest, indent=2)
    (store / name.replace(".dump", ".manifest.json")).write_text(text, encoding="utf-8")
    return name


def _prune(
    store: Path, daily: int | str = 14, weekly: int | str = 0, monthly: int | str = 0
) -> set[str]:
    """Apply the retention; returns the backups that are left."""

    subprocess.run(  # noqa: S603 - fixed arguments, file of this repository
        ["sh", "-c", f'set -eu; . "{_SCRIPTS}/lib.sh"; prune'],
        env={
            "PATH": os.environ["PATH"], "BACKUP_DIR": str(store),
            "BACKUP_KEEP_DAILY": str(daily), "BACKUP_KEEP_WEEKLY": str(weekly),
            "BACKUP_KEEP_MONTHLY": str(monthly),
        },
        check=True, capture_output=True, text=True, timeout=60,
    )
    left = {path.name for path in store.glob("*.dump")}
    # a manifest goes together with its backup
    assert {path.name for path in store.glob("*.json")} <= {
        name.replace(".dump", ".manifest.json") for name in left
    }
    return left


def _days_ago(days: int, minutes: int = 0) -> dt.datetime:
    return _NOW - dt.timedelta(days=days) + dt.timedelta(minutes=minutes)


# -- retention ---------------------------------------------------------------


def test_many_backups_on_demand_leave_every_daily_one(tmp_path: Path) -> None:
    daily = {_put(tmp_path, _days_ago(day), on_demand=None) for day in range(1, 15)}
    asked = [_put(tmp_path, _days_ago(0, minute), on_demand=True) for minute in range(20)]

    left = _prune(tmp_path)

    assert daily <= left
    assert left - daily == set(asked[-5:])  # the newest five


def test_backups_of_the_schedule_are_counted_as_before(tmp_path: Path) -> None:
    """With and without a mark; one more than the setting drops the oldest."""

    kept = {_put(tmp_path, _days_ago(day), on_demand=False) for day in range(7)}
    kept |= {_put(tmp_path, _days_ago(day), on_demand=None) for day in range(7, 14)}
    _put(tmp_path, _days_ago(14), on_demand=False)
    _put(tmp_path, _days_ago(15), on_demand=None)

    assert _prune(tmp_path) == kept


def test_a_dump_without_a_manifest_takes_no_place(tmp_path: Path) -> None:
    """It is no backup: the newest complete one stays the one daily backup, and the
    retention does not touch the dump."""

    lone = _name(_days_ago(1))
    (tmp_path / lone).write_text("dump", encoding="utf-8")
    complete = _put(tmp_path, _days_ago(2), on_demand=False)
    _put(tmp_path, _days_ago(3), on_demand=False)

    assert _prune(tmp_path, daily=1) == {complete, lone}


@pytest.mark.parametrize(("days", "kept"), [(13, True), (16, False)])
def test_no_backup_on_demand_outlives_the_settings(tmp_path: Path, days: int, kept: bool) -> None:
    old = _put(tmp_path, _days_ago(days), on_demand=True)
    _put(tmp_path, _days_ago(0), on_demand=False)

    assert (old in _prune(tmp_path, daily=14)) is kept


def test_weekly_and_monthly_ones_come_from_the_schedule(tmp_path: Path) -> None:
    """A late one on demand does not take the place of the week's or month's."""

    scheduled = _put(tmp_path, _days_ago(40), on_demand=False)
    asked = _put(tmp_path, _days_ago(40, 30), on_demand=True)
    today = _put(tmp_path, _days_ago(0), on_demand=False)
    newer = {_put(tmp_path, _days_ago(0, minute), on_demand=True) for minute in range(1, 6)}

    left = _prune(tmp_path, daily=1, weekly=2, monthly=2)

    assert left == {scheduled, today} | newer
    assert asked not in left


@pytest.mark.parametrize(
    ("daily", "weekly", "monthly", "left"),
    [(0, 0, 1, 1), (0, 2, 0, 2), (3, 0, 0, 3), (0, 0, 0, 1), ("03", "00", 0, 3), ("010", 0, 0, 10)],
)
def test_zero_switches_a_rule_off_and_the_newest_one_stays(
    tmp_path: Path, daily: int | str, weekly: int | str, monthly: int | str, left: int
) -> None:
    """Also with every rule off: a run never deletes the backup it has just made."""

    middle = _NOW.replace(day=1) - dt.timedelta(days=5)  # all in one month
    names = [_put(tmp_path, middle - dt.timedelta(days=day), on_demand=False) for day in range(10)]

    kept = _prune(tmp_path, daily, weekly, monthly)

    assert names[0] in kept and len(kept) == left


# -- a setting that cannot be read -------------------------------------------

_UNREADABLE = ["14d", "14 Tage", "-14", "1 2", " ", "1.5", "+14", "1e+06", "9" * 10, "x[$(id)]"]


@pytest.mark.parametrize("value", _UNREADABLE)
@pytest.mark.parametrize("setting", ["DAILY", "WEEKLY", "MONTHLY"])
def test_an_unreadable_setting_deletes_nothing(tmp_path: Path, setting: str, value: str) -> None:
    names = {_put(tmp_path, _days_ago(day), on_demand=day % 2 == 0) for day in range(1, 60, 3)}
    settings = {f"BACKUP_KEEP_{name}": "1" for name in ("DAILY", "WEEKLY", "MONTHLY")}

    done = subprocess.run(  # noqa: S603 - fixed arguments, file of this repository
        ["sh", "-c", f'set -eu; . "{_SCRIPTS}/lib.sh"; prune || echo "status $?"; echo after'],
        env={"PATH": os.environ["PATH"], "BACKUP_DIR": str(tmp_path), **settings,
             f"BACKUP_KEEP_{setting}": value},
        capture_output=True, text=True, timeout=60, check=False,
    )

    assert {path.name for path in tmp_path.glob("*.dump")} == names
    assert "status 1\nafter\n" in done.stdout and done.stderr == ""
    assert f"no old backup is deleted: BACKUP_KEEP_{setting}: not a whole number" in done.stdout
    assert value not in done.stdout or value == " "


def test_an_empty_setting_is_the_default(tmp_path: Path) -> None:
    """``deploy/.env`` with ``BACKUP_KEEP_DAILY=``: as if the line were not there."""

    names = {_put(tmp_path, _days_ago(day), on_demand=False) for day in range(16)}

    kept = _prune(tmp_path, "", 0, 0)

    assert len(names) == 16 and len(kept) == 14


@pytest.mark.parametrize("room", ["none", "a file that takes nothing"])
def test_the_retention_is_the_same_without_room_for_temporary_files(
    tmp_path: Path, room: str
) -> None:
    """It needs none: on a full disk it keeps what it always keeps. The second case
    is a full ``/tmp``: the file can be created, but nothing is written to it."""

    tools = tmp_path / "bin"
    tools.mkdir()
    answer = "exit 1" if room == "none" else f"echo '{tools}'"  # a folder: no write works
    (tools / "mktemp").write_text(f"#!/bin/sh\n{answer}\n", encoding="utf-8")
    (tools / "mktemp").chmod(0o755)
    store = tmp_path / "store"
    store.mkdir()
    names = [_put(store, _days_ago(day), on_demand=False) for day in range(5)]

    subprocess.run(  # noqa: S603 - fixed arguments, file of this repository
        ["sh", "-c", f'set -eu; . "{_SCRIPTS}/lib.sh"; prune || true'],
        env={"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "BACKUP_DIR": str(store),
             "BACKUP_KEEP_DAILY": "3", "BACKUP_KEEP_WEEKLY": "0", "BACKUP_KEEP_MONTHLY": "0"},
        check=True, capture_output=True, text=True, timeout=60,
    )

    assert {path.name for path in store.glob("*.dump")} == set(names[:3])


# -- the mark ----------------------------------------------------------------

_TOOLS = {
    "pg_dump": (
        '#!/bin/sh\nwhile [ $# -gt 0 ]; do\n'
        '    [ "$1" != --file ] || echo d > "$2"\n    shift\ndone\n'
    ),
    "psql": '#!/bin/sh\ncase "$*" in *server_version_num*) echo 160004 ;; esac\n',
    "sha256sum": f'#!/bin/sh\necho "{"ab" * 32}  $1"\n',
}


def _backup(tmp_path: Path, *arguments: str) -> dict[str, object]:
    """One run of ``backup-once.sh`` at a fixed minute; returns the manifest."""

    tools = tmp_path / "bin"
    tools.mkdir(exist_ok=True)
    frozen = f'#!/bin/sh\ncase "$*" in *%dT%H-%M) echo {_NOW:%Y-%m-%dT%H-%M} ;; *) '
    frozen += f'{shutil.which("date")} "$@" ;; esac\n'
    for name, text in {**_TOOLS, "date": frozen}.items():
        (tools / name).write_text(text, encoding="utf-8")
        (tools / name).chmod(0o755)
    store = tmp_path / "store"
    subprocess.run(  # noqa: S603 - fixed arguments, file of this repository
        ["sh", str(_SCRIPTS / "backup-once.sh"), *arguments],
        env={"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "BACKUP_DIR": str(store)},
        check=True, capture_output=True, text=True, timeout=60,
    )
    (manifest,) = store.glob("*.manifest.json")
    loaded: dict[str, object] = json.loads(manifest.read_text(encoding="utf-8"))
    return loaded


@pytest.mark.parametrize(("arguments", "mark"), [((), False), (("on-demand",), True)])
def test_the_manifest_says_what_made_the_backup(
    tmp_path: Path, arguments: tuple[str, ...], mark: bool
) -> None:
    assert _backup(tmp_path, *arguments)["on_demand"] is mark


@pytest.mark.parametrize("order", [((), ("on-demand",)), (("on-demand",), ())])
def test_the_daily_backup_stays_one_when_both_fall_into_the_same_minute(
    tmp_path: Path, order: tuple[tuple[str, ...], tuple[str, ...]]
) -> None:
    """The later one replaces the file; the day still has its daily backup."""

    _backup(tmp_path, *order[0])

    assert _backup(tmp_path, *order[1])["on_demand"] is False


# -- the schedule ------------------------------------------------------------


def _schedule(tmp_path: Path, start: str, asked_at: int, takes: int) -> list[str]:
    """Run the schedule "02:00 daily" for five minutes of made-up time.

    Args:
        tmp_path: empty folder of the test.
        start: time of day the service starts at (``HH:MM:SS``).
        asked_at: seconds after the start at which somebody asks for a backup.
        takes: seconds a backup on demand takes.

    Returns:
        The runs, in order: ``schedule`` or ``on-demand``.
    """

    scripts, tools, store = (tmp_path / name for name in ("scripts", "bin", "store"))
    for folder in (scripts, tools, store):
        folder.mkdir()
    for name in ("lib.sh", "run-scheduler.sh"):
        shutil.copy(_SCRIPTS / name, scripts / name)
    first = dt.datetime.fromisoformat(f"2026-03-04T{start}+00:00")
    clock, runs = tmp_path / "clock", tmp_path / "runs"
    clock.write_text(str(int(first.timestamp())), encoding="utf-8")
    # what is asked for is due once the clock has reached it
    asked = int(first.timestamp()) + asked_at
    advance = (
        f'_t=$(( $(cat "{clock}") + $1 )); echo "$_t" > "{clock}"\n'
        f'if [ "$_t" -ge {asked} ] && [ ! -f "{tmp_path}/asked" ]; then\n'
        f'    : > "{tmp_path}/asked"; : > "{store}/.run-now"\nfi\n'
        f'[ "$_t" -lt {int(first.timestamp()) + 300} ] || : > "{tmp_path}/over"\n'
    )
    stand_ins = {
        tools / "sleep": f'#!/bin/sh\n[ ! -f "{tmp_path}/over" ] || kill -TERM $PPID\n{advance}',
        tools / "date": (
            f'#!{shutil.which("python3")}\nimport sys, time\n'
            f'now = time.gmtime(int(open("{clock}").read()))\n'
            'form = sys.argv[-1].lstrip("+").replace("%s", str(int(open('
            f'"{clock}").read())))\nprint(time.strftime(form, now))\n'
        ),
        scripts / "backup-once.sh": (
            f'#!/bin/sh\necho "${{1:-schedule}}" >> "{runs}"\n'
            f'[ "${{1:-}}" = on-demand ] || exit 0\nset -- {takes}\n{advance}'
        ),
    }
    for path, text in stand_ins.items():
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
    subprocess.run(  # noqa: S603 - fixed arguments, file of this repository
        ["sh", str(scripts / "run-scheduler.sh")],
        env={"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "BACKUP_DIR": str(store)},
        capture_output=True, text=True, timeout=60, check=False,
    )
    return runs.read_text(encoding="utf-8").split() if runs.exists() else []


@pytest.mark.parametrize(
    ("start", "asked_at", "takes", "runs"),
    [
        # nobody asks: one run at 02:00
        ("01:58:10", 9999, 0, ["schedule"]),
        # asked for well before
        ("01:58:10", 30, 5, ["on-demand", "schedule"]),
        # still running when 02:00 passes: the daily backup is made up for
        ("01:59:10", 30, 130, ["on-demand", "schedule"]),
        # asked for right after the daily one, in the same minute
        ("01:59:35", 60, 5, ["schedule", "on-demand"]),
        # not at the time of the schedule at all
        ("05:00:10", 30, 130, ["on-demand"]),
    ],
)
def test_a_backup_on_demand_never_costs_the_daily_one(
    tmp_path: Path, start: str, asked_at: int, takes: int, runs: list[str]
) -> None:
    assert _schedule(tmp_path, start, asked_at, takes) == runs
