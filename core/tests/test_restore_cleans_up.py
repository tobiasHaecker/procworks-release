# SPDX-License-Identifier: BUSL-1.1
"""A restore leaves no decrypted copy of the backup behind -- however it ends.

An encrypted backup is decrypted into a temporary file for ``pg_restore``.
The script removes that file, and every other temporary file, when it exits --
after a success, a failed step or an interrupt. What an interrupt may do is
part of the promise tested here:

* Before the replace step an interrupt **ends** the script: a restore that
  is stopped before it touched the database leaves it untouched, and says so.
* During the replace step an interrupt changes nothing. The shell handles it
  only after ``pg_restore`` has ended, and the script then reports what
  ``pg_restore`` did -- committed or rolled back. It never ends silently after
  the database has been replaced.

Tested without a database and without gpg: ``psql``, ``pg_restore``, ``gpg``
and ``sha256sum`` are stand-ins that can be told to fail or to wait. ``mktemp``
is wrapped so that every temporary file lands where the test can see it (on
some systems a plain ``mktemp`` ignores ``TMPDIR``).
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_RESTORE = _REPO / "deploy" / "backup" / "restore.sh"

_needs_sh = pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh")

#: What the stand-in for gpg writes as the decrypted backup.
_CLEAR = "THE WHOLE DATABASE IN THE CLEAR"
_STAMP = "procworks-2026-07-01T02-00"
_DIGEST = "ab" * 32

#: Waits until the test releases the stand-in (at most ten seconds, so a test
#: that fails early never leaves a process behind for long).
_HOLD = """
hold() {
    : > "$STAGE/$1.started"
    _n=0
    while [ ! -f "$STAGE/release" ] && [ "$_n" -lt 100 ]; do
        sleep 0.1
        _n=$((_n + 1))
    done
}
"""

_PSQL = """#!/bin/sh
# Answers the questions the restore asks the database.
for _a in "$@"; do _q="$_a"; done
if [ -n "${DB_SAYS:-}" ]; then echo "$DB_SAYS" >&2; exit 2; fi
""" + _HOLD + """
case "$_q" in
    *server_version_num*) echo 160004 ;;
    *alembic_version*)    echo 0020_one_login_per_person ;;
    *pg_stat_activity*)
        [ -n "${HOLD_CHECK:-}" ] && hold check
        echo 0 ;;
    *n_live_tup*)         echo 0 ;;
esac
"""

_PG_RESTORE = """#!/bin/sh
""" + _HOLD + """
if [ "$1" = "--list" ]; then
    [ -f "$2" ] || { echo "pg_restore: cannot open $2" >&2; exit 1; }
    [ -n "${LIST_FAILS:-}" ] && exit 1
    echo "216; 1259 16398 TABLE public process_instance process"
    exit 0
fi
for _a in "$@"; do _dump="$_a"; done
# What the replace step was given -- proves it read the decrypted copy.
cat "$_dump" > "$STAGE/replace.called" 2>/dev/null || : > "$STAGE/replace.called"
[ -n "${HOLD_REPLACE:-}" ] && hold replace
exit "${REPLACE_STATUS:-0}"
"""

_GPG = """#!/bin/sh
""" + _HOLD + """
_out=""
while [ $# -gt 0 ]; do
    case "$1" in --output) _out="$2"; shift ;; esac
    shift
done
cat > /dev/null
printf '%s' "$CLEAR" > "$_out"
[ -n "${HOLD_DECRYPT:-}" ] && hold decrypt
exit "${GPG_STATUS:-0}"
"""

_SHA256SUM = f"""#!/bin/sh
echo "{_DIGEST}  $1"
"""

#: The real mktemp, told where to create: a plain call ignores TMPDIR on some
#: systems, and the test could then not see what is left behind.
_MKTEMP = """#!/bin/sh
if [ "${{1:-}}" = "-d" ]; then exec "{real}" -d "$TMPDIR/folder.XXXXXX"; fi
exec "{real}" "$TMPDIR/file.XXXXXX"
"""


@dataclass
class _Stage:
    """A backup folder, a folder for temporary files and the stand-in tools.

    Attributes:
        root: Folder of this test; the stand-ins leave their notes here.
        tmp: Where ``mktemp`` of the script creates its files (``TMPDIR``).
            Empty after a run means: nothing was left behind.
        env: Environment for the script.
    """

    root: Path
    tmp: Path
    env: dict[str, str]

    def left_behind(self) -> list[str]:
        """Names of the temporary files and folders that still exist."""

        return sorted(p.name for p in self.tmp.iterdir())

    def replace_was_given(self) -> str | None:
        """Content of the file the replace step read, ``None`` if the replace
        step never ran."""

        note = self.root / "replace.called"
        return note.read_text(encoding="utf-8") if note.exists() else None

    def run(self, **switches: str) -> subprocess.CompletedProcess[str]:
        """Run the restore to its end.

        Args:
            switches: Switches of the stand-ins (``GPG_STATUS``,
                ``REPLACE_STATUS``, ``LIST_FAILS``).

        Returns:
            The finished process, output and error stream as one text.
        """

        return subprocess.run(  # noqa: S603 - fixed arguments, files of this test
            ["sh", str(_RESTORE), "--latest", "--yes", "--force"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env={**self.env, **switches}, check=False, timeout=60,
        )

    def interrupt(
        self, waiting_in: str, sig: signal.Signals, *, whole_group: bool
    ) -> tuple[int, str]:
        """Run the restore, interrupt it while a stand-in waits, let it end.

        Args:
            waiting_in: ``check``, ``decrypt`` or ``replace`` -- the step whose
                stand-in waits until the signal has been sent.
            sig: The signal.
            whole_group: ``True`` sends it to the script and the tool it is
                running (Ctrl-C at a terminal), ``False`` to the script alone
                (stopping the container).

        Returns:
            Exit status and output of the script. A negative status means the
            signal ended the script itself.
        """

        env = {**self.env, f"HOLD_{waiting_in.upper()}": "1"}
        # Own process group, so the signal never reaches the test run; SIGINT
        # back to its default, because a shell cannot trap a signal that was
        # ignored when it started (as in a background job).
        process = subprocess.Popen(  # noqa: S603 - fixed arguments, files of this test
            ["sh", str(_RESTORE), "--latest", "--yes", "--force"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env,
            start_new_session=True,
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),  # noqa: PLW1509
        )
        try:
            started = self.root / f"{waiting_in}.started"
            deadline = time.monotonic() + 20
            while not started.exists():
                assert process.poll() is None, process.communicate()[0]
                assert time.monotonic() < deadline, f"the {waiting_in} step never started"
                time.sleep(0.02)
            if whole_group:
                os.killpg(process.pid, sig)
            else:
                process.send_signal(sig)
            # Give the shell the moment it needs to die of the signal, if that
            # is what it does -- only then may the stand-in go on.
            time.sleep(0.3)
            (self.root / "release").write_text("", encoding="utf-8")
            output, _ = process.communicate(timeout=30)
            return process.returncode, output
        finally:
            (self.root / "release").write_text("", encoding="utf-8")
            if process.poll() is None:
                process.kill()
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def _stage(tmp_path: Path, *, encrypted: bool = True) -> _Stage:
    """Build a backup folder with one backup and the stand-in tools.

    Args:
        tmp_path: Folder of the test.
        encrypted: ``True`` for a backup that has to be decrypted first.

    Returns:
        The stage; nothing has run yet.
    """

    tools = tmp_path / "bin"
    tools.mkdir()
    real_mktemp = shutil.which("mktemp")
    assert real_mktemp, "mktemp is part of every system these scripts run on"
    stand_ins = {
        "psql": _PSQL, "pg_restore": _PG_RESTORE, "gpg": _GPG, "sha256sum": _SHA256SUM,
        "mktemp": _MKTEMP.format(real=real_mktemp),
    }
    for name, body in stand_ins.items():
        tool = tools / name
        tool.write_text(body, encoding="utf-8")
        tool.chmod(0o755)

    backups = tmp_path / "backups"
    backups.mkdir()
    name = f"{_STAMP}.dump.gpg" if encrypted else f"{_STAMP}.dump"
    (backups / name).write_text("backup", encoding="utf-8")
    (backups / f"{_STAMP}.manifest.json").write_text(
        f'{{"file": "{name}", "sha256": "{_DIGEST}", "pg_major_version": 16, '
        '"alembic_head": "0020_one_login_per_person"}\n',
        encoding="utf-8",
    )
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    env = {
        "PATH": f"{tools}{os.pathsep}{os.environ.get('PATH', '')}",
        "BACKUP_DIR": str(backups),
        "BACKUP_PASSPHRASE": "a passphrase of this test",
        "TMPDIR": str(tmp),
        "PGHOST": "stand-in",
        "STAGE": str(tmp_path),
        "CLEAR": _CLEAR,
    }
    return _Stage(root=tmp_path, tmp=tmp, env=env)


# -- the script runs to its end ---------------------------------------------


@_needs_sh
def test_a_restored_encrypted_backup_leaves_no_copy_in_the_clear(tmp_path: Path) -> None:
    stage = _stage(tmp_path)

    result = stage.run()

    assert result.returncode == 0, result.stdout
    assert "restore committed" in result.stdout
    assert stage.replace_was_given() == _CLEAR  # the decrypted copy was used ...
    assert stage.left_behind() == []            # ... and is gone


@_needs_sh
def test_a_failed_decryption_leaves_nothing_behind(tmp_path: Path) -> None:
    """The tool has already written (part of) the clear text when it fails."""

    stage = _stage(tmp_path)

    result = stage.run(GPG_STATUS="2")

    assert result.returncode == 1
    assert "gpg decryption failed" in result.stdout
    assert stage.replace_was_given() is None
    assert stage.left_behind() == []


@_needs_sh
def test_an_unreadable_backup_leaves_nothing_behind(tmp_path: Path) -> None:
    stage = _stage(tmp_path)

    result = stage.run(LIST_FAILS="1")

    assert result.returncode == 1
    assert "cannot read the table of contents of the backup" in result.stdout
    assert stage.replace_was_given() is None
    assert stage.left_behind() == []


@_needs_sh
def test_a_failed_replace_leaves_nothing_behind(tmp_path: Path) -> None:
    stage = _stage(tmp_path)

    result = stage.run(REPLACE_STATUS="1")

    assert result.returncode == 1
    assert "pg_restore FAILED -- transaction rolled back, database is unchanged" in result.stdout
    assert stage.left_behind() == []


@_needs_sh
@pytest.mark.parametrize("options", [(), ("--yes",), ("--yes", "--force"), ("--pre-check-only",)])
def test_a_database_that_does_not_answer_is_named_as_the_reason(
    tmp_path: Path, options: tuple[str, ...]
) -> None:
    """Every later check asks the database and would read "no answer" as an
    answer: version 0, nobody connected, an empty database."""

    stage = _stage(tmp_path)

    result = subprocess.run(  # noqa: S603 - fixed arguments, files of this test
        ["sh", str(_RESTORE), "--latest", *options],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False, timeout=60,
        env={**stage.env, "DB_SAYS": "psql: error: connection failed: timeout expired"},
    )

    assert result.returncode == 1, result.stdout
    (line,) = [text for text in result.stdout.splitlines() if "level=error" in text]
    assert "no connection to the database" in line and "database is unchanged" in line
    assert "timeout expired" in result.stdout  # what the program says, once
    assert "newer than" not in result.stdout
    assert stage.replace_was_given() is None
    assert stage.left_behind() == []


# -- the script is interrupted ----------------------------------------------


@_needs_sh
def test_stopping_the_script_while_it_decrypts_removes_the_clear_text(tmp_path: Path) -> None:
    stage = _stage(tmp_path)

    status, output = stage.interrupt("decrypt", signal.SIGTERM, whole_group=False)

    assert status == 143, output  # 128 + SIGTERM: ended by its own decision
    assert "interrupted -- database is unchanged" in output
    assert stage.replace_was_given() is None
    assert stage.left_behind() == []


@_needs_sh
def test_an_interrupted_check_never_continues_into_the_replace(tmp_path: Path) -> None:
    """Whoever stops the restore during its checks gets an untouched database
    and is told so."""

    stage = _stage(tmp_path)

    status, output = stage.interrupt("check", signal.SIGINT, whole_group=True)

    assert status == 130, output  # 128 + SIGINT
    assert "interrupted -- database is unchanged" in output
    assert "restoring in a single transaction" not in output
    assert stage.replace_was_given() is None
    assert stage.left_behind() == []


@_needs_sh
def test_stopping_the_script_during_the_replace_reports_what_happened(tmp_path: Path) -> None:
    """Only the script gets the signal; the replace runs on and commits. The
    script must say so instead of ending without a word -- and clean up."""

    stage = _stage(tmp_path)

    status, output = stage.interrupt("replace", signal.SIGTERM, whole_group=False)

    assert status == 0, output
    assert "restore committed" in output
    assert "interrupted" not in output  # "unchanged" would be wrong here
    assert stage.left_behind() == []


@_needs_sh
def test_an_interrupt_that_ends_the_replace_reports_the_rollback(tmp_path: Path) -> None:
    """Ctrl-C at a terminal reaches the replace as well; it ends, the
    transaction is rolled back."""

    stage = _stage(tmp_path)

    status, output = stage.interrupt("replace", signal.SIGINT, whole_group=True)

    assert status == 1, output
    assert "pg_restore FAILED -- transaction rolled back, database is unchanged" in output
    assert "restore committed" not in output
    assert stage.left_behind() == []


@_needs_sh
def test_an_unencrypted_backup_leaves_no_temporary_file_either(tmp_path: Path) -> None:
    """Nothing is decrypted, but the list of what to restore is a temporary
    file as well."""

    stage = _stage(tmp_path, encrypted=False)

    status, output = stage.interrupt("replace", signal.SIGTERM, whole_group=False)

    assert status == 0, output
    assert stage.replace_was_given() == "backup"  # the backup itself, no copy
    assert stage.left_behind() == []


def test_the_cleanup_is_installed_before_the_first_temporary_file() -> None:
    script = _RESTORE.read_text(encoding="utf-8")

    installed = script.index("trap cleanup EXIT")
    assert installed < script.index("mktemp")
    # No environment may name a folder for the cleanup to remove.
    assert script.index('_gh=""') < installed
