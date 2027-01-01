# SPDX-License-Identifier: BUSL-1.1
"""A backup that is to be encrypted never lies readable in the backup folder.

With ``BACKUP_PASSPHRASE`` set, the dump runs through a pipe into the
encryption. Promised for every way a run can end -- success, a failing or
missing program, a full disk, a signal:

* at no moment is there a readable backup in the folder,
* a run that fails leaves no backup behind (and an earlier one untouched),
  exits non-zero, names the reason in its log and sends the alert,
* the passphrase is not an argument of any program.

Runs the delivered ``backup-once.sh`` in ``sh``; the database tools, ``gpg``
and ``curl`` are stand-ins that can be told to fail or to wait. The programs
the script may use are linked into one folder, so "not installed" can be
tested on a machine that has the program.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SCRIPTS = _REPO / "deploy" / "backup"
_HELM = _REPO / "deploy" / "helm"

pytestmark = [
    pytest.mark.skipif(not _SCRIPTS.is_dir(), reason="no deploy/"),
    pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh"),
]

#: What the stand-in for pg_dump writes: the readable backup.
_CLEAR = "THE WHOLE DATABASE IN THE CLEAR"
_PASSPHRASE = "a pass phrase with $pecial \\ 'signs' of this test"
_EARLIER = "procworks-2020-01-01T02-00.dump.gpg"

#: Programs of the operating system the scripts use.
_SYSTEM = (
    "basename cat chmod cut date dirname find grep head ls mkdir mkfifo mktemp mv rm sed "
    "sh sleep sort tr wc"
).split()

_PG_DUMP = """#!/bin/sh
: > "$STAGE/pg_dump.called"
_out=""
while [ $# -gt 0 ]; do
    case "$1" in --file) _out="$2"; shift ;; esac
    shift
done
[ -z "$_out" ] || exec > "$_out"
echo "$CLEAR"
if [ -n "${HOLD_DUMP:-}" ]; then
    : > "$STAGE/dump.started"
    _n=0
    while [ ! -f "$STAGE/release" ] && [ "$_n" -lt 100 ]; do sleep 0.1; _n=$((_n + 1)); done
fi
echo "end of dump" || exit 1
exit "${DUMP_STATUS:-0}"
"""

_GPG = """#!/bin/sh
echo "$*" >> "$STAGE/gpg.arguments"
_out=""
while [ $# -gt 0 ]; do
    case "$1" in --output) _out="$2"; shift ;; esac
    shift
done
IFS= read -r _given <&3
printf '%s' "$_given" > "$STAGE/passphrase.given"
echo "ENCRYPTED" > "$_out"
if [ "${GPG_STATUS:-0}" -ne 0 ]; then echo "gpg: write error" >&2; exit "$GPG_STATUS"; fi
tr 'A-Za-z' 'N-ZA-Mn-za-m' >> "$_out"
"""

_STAND_INS = {
    "pg_dump": _PG_DUMP,
    "gpg": _GPG,
    "psql": "#!/bin/sh\ncase \"$*\" in *server_version_num*) echo 160004 ;; esac\n",
    "sha256sum": f'#!/bin/sh\necho "{"ab" * 32}  $1"\n',
    "curl": '#!/bin/sh\necho "$*" >> "$STAGE/alerts"\n',
}


@dataclass
class _Stage:
    """A backup folder with an earlier backup, and the programs of the script.

    Attributes:
        root: Folder of this test; the stand-ins leave their notes here.
        store: The backup folder.
        env: Environment for the script.
    """

    root: Path
    store: Path
    env: dict[str, str]

    def new_files(self) -> list[str]:
        """Everything in the backup folder but the earlier backup and the
        marker of the last success -- hidden files included."""

        return sorted(
            path.name for path in self.store.iterdir()
            if path.name not in {_EARLIER, ".last-success"}
        )

    def readable_copies(self) -> list[str]:
        """Files below the test folder that hold the readable backup."""

        return sorted(
            str(path.relative_to(self.root)) for path in self.root.rglob("*")
            if path.is_file() and "bin" not in path.relative_to(self.root).parts
            and _CLEAR.encode() in path.read_bytes()
        )

    def alerts(self) -> str:
        """What the alert target was sent (empty: nothing)."""

        note = self.root / "alerts"
        return note.read_text(encoding="utf-8") if note.exists() else ""

    def left_in_tmp(self) -> list[str]:
        """Temporary files and folders that still exist."""

        return sorted(path.name for path in (self.root / "tmp").iterdir())

    def start(self, **switches: str) -> subprocess.Popen[str]:
        """Start one backup; ``switches`` are extra environment variables.

        SIGINT is back at its default for the script, whatever the test run
        inherited: a shell cannot trap a signal that was ignored when it
        started, and a background job of a shell script is started that way.
        """

        return subprocess.Popen(  # noqa: S603 - fixed arguments, files of this repository
            [str(self.root / "bin" / "sh"), str(_SCRIPTS / "backup-once.sh")],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env={**self.env, **switches},
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),  # noqa: PLW1509
        )

    def run(self, **switches: str) -> tuple[int, str]:
        """Run one backup to its end; exit status and complete output."""

        process = self.start(**switches)
        output, _ = process.communicate(timeout=60)
        return process.returncode, output


def _stage(tmp_path: Path, *, without: str = "", passphrase: str = _PASSPHRASE) -> _Stage:
    """Prepare a backup folder and the programs.

    Args:
        tmp_path: Empty folder of the test.
        without: Name of a program that is not installed.
        passphrase: Value of ``BACKUP_PASSPHRASE``.

    Returns:
        The stage; nothing has run yet.
    """

    tools, store = tmp_path / "bin", tmp_path / "backups"
    tools.mkdir()
    store.mkdir()
    (tmp_path / "tmp").mkdir()
    for name in _SYSTEM:
        real = shutil.which(name)
        assert real, f"{name} is part of every system these scripts run on"
        (tools / name).symlink_to(real)
    # a plain mktemp ignores TMPDIR on some systems
    (tools / "mktemp").unlink()
    (tools / "mktemp").write_text(
        f'#!/bin/sh\n[ -z "$MKTEMP_FAILS" ] || {{ echo "mktemp: no space left" >&2; exit 1; }}\n'
        f'if [ "$1" = -d ]; then exec "{shutil.which("mktemp")}" -d "$TMPDIR/d.XXXXXX"; fi\n'
        f'exec "{shutil.which("mktemp")}" "$TMPDIR/f.XXXXXX"\n', encoding="utf-8",
    )
    (tools / "mktemp").chmod(0o755)
    for name, body in _STAND_INS.items():
        if name != without:
            (tools / name).write_text(body, encoding="utf-8")
            (tools / name).chmod(0o755)
    (store / _EARLIER).write_text("earlier", encoding="utf-8")
    return _Stage(tmp_path, store, {
        "PATH": str(tools), "TMPDIR": str(tmp_path / "tmp"), "STAGE": str(tmp_path),
        "CLEAR": _CLEAR, "BACKUP_DIR": str(store), "BACKUP_PASSPHRASE": passphrase,
        "BACKUP_ALERT_WEBHOOK": "http://alerts.example.invalid/hook",
        "PGHOST": "db.example.invalid", "MKTEMP_FAILS": "",
    })


def _wait_for(path: Path) -> None:
    """Wait (at most ten seconds) until a stand-in has left its note."""

    deadline = time.monotonic() + 10
    while not path.exists():
        assert time.monotonic() < deadline, f"{path.name} never appeared"
        time.sleep(0.02)


# -- the encrypted backup ---------------------------------------------------


def test_an_encrypted_backup_is_complete_and_nothing_else_is_left(tmp_path: Path) -> None:
    stage = _stage(tmp_path)

    status, output = stage.run()

    assert status == 0, output
    dump, manifest = stage.new_files()
    assert re.fullmatch(r"procworks-[0-9T-]+\.dump\.gpg", dump)
    text = (stage.store / dump).read_text(encoding="utf-8")
    assert text.startswith("ENCRYPTED") and "raq bs qhzc" in text  # up to the last line
    record = json.loads((stage.store / manifest).read_text(encoding="utf-8"))
    assert (record["file"], record["encrypted"]) == (dump, True)
    assert stage.readable_copies() == []
    assert stage.left_in_tmp() == []
    assert "succeeded" in stage.alerts()


def test_the_passphrase_arrives_unchanged_and_is_no_argument(tmp_path: Path) -> None:
    stage = _stage(tmp_path)

    status, output = stage.run()

    assert status == 0, output
    assert (tmp_path / "passphrase.given").read_text(encoding="utf-8") == _PASSPHRASE
    assert "pecial" not in (tmp_path / "gpg.arguments").read_text(encoding="utf-8")
    assert "pecial" not in output


def test_there_is_no_readable_copy_while_the_dump_is_running(tmp_path: Path) -> None:
    stage = _stage(tmp_path)
    process = stage.start(HOLD_DUMP="1")

    _wait_for(tmp_path / "dump.started")
    during = stage.readable_copies()
    names = stage.new_files()
    (tmp_path / "release").touch()
    output, _ = process.communicate(timeout=60)

    assert process.returncode == 0, output
    assert during == []
    # nothing that looks like a finished backup before it is one
    assert [name for name in names if not name.endswith(".partial")] == []


# -- a run that fails -------------------------------------------------------


@pytest.mark.parametrize(
    ("without", "switches", "reason"),
    [
        ("", {"GPG_STATUS": "2"}, "encryption failed; no backup was written"),
        ("gpg", {}, "BACKUP_PASSPHRASE is set but gpg is not installed"),
        ("", {"MKTEMP_FAILS": "1"}, "no temporary folder for the encryption"),
        ("", {"DUMP_STATUS": "1"}, "pg_dump failed"),
        ("pg_dump", {}, "pg_dump failed"),
    ],
)
def test_a_failed_run_leaves_no_backup_names_the_reason_and_alerts(
    tmp_path: Path, without: str, switches: dict[str, str], reason: str
) -> None:
    stage = _stage(tmp_path, without=without)

    status, output = stage.run(**switches)

    assert status == 1, output
    assert "level=error" in output and reason in output
    assert '"status":"error"' in stage.alerts() and reason in stage.alerts()
    assert "succeeded" not in stage.alerts()
    assert stage.new_files() == []
    assert (stage.store / _EARLIER).read_text(encoding="utf-8") == "earlier"
    assert not (stage.store / ".last-success").exists()
    assert stage.readable_copies() == []
    assert stage.left_in_tmp() == []


@pytest.mark.parametrize(("without", "switches"), [("gpg", {}), ("", {"MKTEMP_FAILS": "1"})])
def test_what_the_encryption_needs_is_checked_before_the_dump(
    tmp_path: Path, without: str, switches: dict[str, str]
) -> None:
    stage = _stage(tmp_path, without=without)

    stage.run(**switches)

    assert not (tmp_path / "pg_dump.called").exists()


@pytest.mark.parametrize("passphrase", [_PASSPHRASE, ""])
def test_a_backup_without_its_manifest_does_not_stay(tmp_path: Path, passphrase: str) -> None:
    """The manifest cannot be written (as on a full disk): a command nobody
    asks for its result fails, and the run still ends with a report."""

    stage = _stage(tmp_path, passphrase=passphrase)
    full = tmp_path / "bin" / "cat"
    full.unlink()
    full.write_text("#!/bin/sh\necho 'write error: No space left' >&2; exit 1\n", encoding="utf-8")
    full.chmod(0o755)

    status, output = stage.run()

    assert status != 0, output
    assert "backup failed" in output and "backup failed" in stage.alerts()
    assert stage.new_files() == []


@pytest.mark.parametrize("passphrase", [_PASSPHRASE, ""])
@pytest.mark.parametrize(
    ("sent", "expected"), [(signal.SIGTERM, 143), (signal.SIGINT, 130)]
)
def test_an_interrupted_run_ends_at_once_and_leaves_nothing(
    tmp_path: Path, passphrase: str, sent: signal.Signals, expected: int
) -> None:
    stage = _stage(tmp_path, passphrase=passphrase)
    process = stage.start(HOLD_DUMP="1")
    _wait_for(tmp_path / "dump.started")

    began = time.monotonic()
    process.send_signal(sent)
    output, _ = process.communicate(timeout=60)

    assert process.returncode == expected, output
    assert time.monotonic() - began < 5  # does not wait for the end of the dump
    assert "backup interrupted" in output and "backup interrupted" in stage.alerts()
    assert stage.new_files() == []
    assert stage.readable_copies() == []
    assert stage.left_in_tmp() == []


@pytest.mark.parametrize("running", [True, False])
def test_stopping_the_service_stops_a_running_backup_cleanly(
    tmp_path: Path, running: bool
) -> None:
    """A container stop only reaches the scheduler. It passes the signal on, and
    it does not wait for the end of its own pause either."""

    stage = _stage(tmp_path)
    (tmp_path / "bin" / "awk").symlink_to(shutil.which("awk") or "")
    if running:
        (stage.store / ".run-now").touch()
    process = subprocess.Popen(  # noqa: S603 - fixed arguments, files of this repository
        [str(tmp_path / "bin" / "sh"), str(_SCRIPTS / "run-scheduler.sh")],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        # a minute that never comes: only the trigger starts a run
        env={**stage.env, "BACKUP_CRON": "99 99 * * *", "HOLD_DUMP": "1"},
    )
    if running:
        _wait_for(tmp_path / "dump.started")
    else:
        time.sleep(1)

    began = time.monotonic()
    process.send_signal(signal.SIGTERM)
    output, _ = process.communicate(timeout=60)

    assert process.returncode == 143, output
    assert time.monotonic() - began < 5
    assert 'msg="stopped"' in output
    assert ("backup interrupted" in stage.alerts()) is running
    assert stage.new_files() == []
    assert stage.left_in_tmp() == []


def test_a_day_old_rest_of_a_killed_run_is_removed_a_young_one_stays(tmp_path: Path) -> None:
    """After a kill nothing can clean up; the next runs do -- but never the
    file of a run that is still writing."""

    stage = _stage(tmp_path)
    old, young = (stage.store / f".procworks-2020-01-0{n}T02-00.1.partial" for n in (1, 2))
    for path in (old, young):
        path.write_text("rest", encoding="utf-8")
    two_days_ago = time.time() - 2 * 86400
    os.utime(old, (two_days_ago, two_days_ago))

    status, output = stage.run()

    assert status == 0, output
    assert (old.exists(), young.exists()) == (False, True)


# -- Kubernetes: no installation where every encrypted backup fails ----------


def _image_rule() -> str:
    """The pattern by which the chart recognises an image without ``gpg``."""

    template = (_HELM / "templates" / "backup-cronjob.yaml").read_text(encoding="utf-8")
    rule = re.search(
        r"\{\{- if and \.Values\.backup\.passphraseSecret "
        r'\(regexMatch "([^"]+)" \.Values\.backup\.image\) \}\}\s*'
        r'\{\{- fail "([^"]+)" \}\}',
        template,
    )
    assert rule, "the chart does not refuse a passphrase with an image without gpg"
    assert template.index("if .Values.backup.enabled") < rule.start()
    assert "backup.image" in rule.group(2) and "deploy/backup/Dockerfile" in rule.group(2)
    return rule.group(1).replace("\\\\", "\\")


@pytest.mark.skipif(not _HELM.is_dir(), reason="no Helm chart")
def test_the_chart_refuses_encryption_with_its_default_image() -> None:
    values = (_HELM / "values.yaml").read_text(encoding="utf-8")
    default = re.search(r"(?m)^  image: (postgres:\S+)", values)

    assert default and re.search(_image_rule(), default.group(1))


@pytest.mark.skipif(not _HELM.is_dir(), reason="no Helm chart")
@pytest.mark.parametrize(
    ("image", "refused"),
    [
        ("postgres:16-alpine", True),
        ("docker.io/library/postgres:16.4-alpine3.20", True),
        ("registry.example.com/procworks-backup:1", False),
        # the same image under its other names
        ("index.docker.io/library/postgres:16-alpine", True),
        ("registry-1.docker.io/library/postgres:16-alpine", True),
        ("postgres:alpine", True),
        (f"postgres:16-alpine@sha256:{'0' * 64}", True),
        # without a tag nobody can say which variant it is
        ("postgres", True),
        ("docker.io/postgres", True),
        (f"postgres@sha256:{'0' * 64}", True),
        # a copy under another address may well be an image with gpg added; if
        # not, the job fails and says that gpg is not installed
        ("registry.example.com/postgres:16-alpine", False),
        ("registry.example.com/postgres", False),
        ("localhost:5000/library/postgres", False),
        ("postgres-backup", False),
        ("example/postgres:16-alpine", False),
        ("postgres:16", False),  # not the variant known to lack gpg
        (f"postgres:16-bookworm@sha256:{'0' * 64}", False),
    ],
)
def test_the_chart_accepts_every_other_image(image: str, refused: bool) -> None:
    assert bool(re.search(_image_rule(), image)) is refused
