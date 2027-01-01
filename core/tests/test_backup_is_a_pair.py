# SPDX-License-Identifier: BUSL-1.1
"""The latest backup is always a complete one.

A backup is a dump together with its manifest. Promised here:

* whenever a run ends the hard way -- nothing can clean up then --, "the latest
  backup" is a complete one, for the restore, the self-test, the index the admin
  view shows and the retention; that holds for every step of a run, also when it
  replaces a backup of the same minute,
* a dump without its manifest is no backup: it is named in the log when it is
  passed over, takes no place in the retention and is removed by a later run,
* a complete backup stays, also if a signal comes in the moment it is completed,
* the service waits for the work of a run and says so before its time is over;
  it does not wait for the report.

The scripts run in ``sh`` with stand-ins for all programs (see
``test_backup_stays_encrypted``).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from test_backup_stays_encrypted import _EARLIER, _SCRIPTS, _Stage, _stage, _wait_for

pytestmark = [
    pytest.mark.skipif(not _SCRIPTS.is_dir(), reason="no deploy/"),
    pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh"),
]

#: The minute every run of these tests belongs to.
_MINUTE = "2026-03-04T02-00"
_THIS = f"procworks-{_MINUTE}.dump"

_PROGRAMS = {
    "date": (
        f'#!/bin/sh\ncase "$*" in *%dT%H-%M) echo {_MINUTE} ;; *) exec {shutil.which("date")} "$@"'
        " ;; esac\n"
    ),
    "pg_dump": (
        '#!/bin/sh\n_out=""\nwhile [ $# -gt 0 ]; do\n'
        '    case "$1" in --file) _out="$2"; shift ;; esac\n    shift\ndone\n'
        '[ -z "$_out" ] || exec > "$_out"\n'
        'echo "first half"\nif [ -n "${IN_THE_DUMP:-}" ]; then . "$IN_THE_DUMP"; fi\n'
        'echo "second half"\n'
    ),
    "pg_restore": "#!/bin/sh\nexit 0\n",
    "psql": (
        '#!/bin/sh\ncase "$*" in\n    *server_version_num*) echo 160004 ;;\n'
        "    *version_num*) echo 0020_test ;;\n    *'count(*) FROM alembic_version'*) echo 1 ;;\n"
        '    *relname*) echo "process_instance 3" ;;\n    *) echo 0 ;;\nesac\n'
    ),
    "wget": "#!/bin/sh\nexit 0\n",
    "copy": '#!/bin/sh\nls "$BACKUP_DIR" > "$STAGE/copied"\n',
}


def _put(stage: _Stage, name: str, *, manifest: bool = True) -> None:
    """Put a complete backup into the folder; ``manifest=False``: the dump alone."""

    content = f"content of {name}\n"
    (stage.store / name).write_text(content, encoding="utf-8")
    if manifest:
        text = json.dumps({
            "file": name, "sha256": hashlib.sha256(content.encode()).hexdigest(),
            "alembic_head": "0020_test", "pg_major_version": 16,
        }, indent=2)
        path = stage.store / f"{name.split('.dump')[0]}.manifest.json"
        path.write_text(text, encoding="utf-8")


def _pair_stage(tmp_path: Path, passphrase: str = "") -> _Stage:
    """A stage with real checksums, a control folder and an empty backup folder."""

    stage = _stage(tmp_path, without="curl", passphrase=passphrase)
    (stage.store / _EARLIER).unlink()
    tools = tmp_path / "bin"
    real = shutil.which("sha256sum")
    checksum = f'{real} "$1"' if real else f'{shutil.which("shasum")} -a 256 "$1"'
    for name, body in {**_PROGRAMS, "sha256sum": f"#!/bin/sh\n{checksum}\n"}.items():
        (tools / name).unlink(missing_ok=True)
        (tools / name).write_text(body, encoding="utf-8")
        (tools / name).chmod(0o755)
    (tmp_path / "control").mkdir()
    stage.env["BACKUP_CONTROL_DIR"] = str(tmp_path / "control")
    return stage


def _script(stage: _Stage, *command: str) -> str:
    """Run a script of the folder to its end, which has to be a good one; its output."""

    done = subprocess.run(  # noqa: S603 - fixed arguments, files of this repository
        [str(stage.root / "bin" / "sh"), *command],
        env=stage.env, capture_output=True, text=True, timeout=60, check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def _known(stage: _Stage) -> list[str]:
    """The backups the scripts know, newest first; the index lists the same ones."""

    (stage.root / "bin" / "mktemp").unlink()
    (stage.root / "bin" / "mktemp").symlink_to(shutil.which("mktemp") or "")
    names = _script(
        stage, "-c", f'. "{_SCRIPTS}/lib.sh"; list_dumps; publish_index >&2'
    ).split()
    index = json.loads((stage.root / "control" / "backups-index.json").read_text("utf-8"))
    assert [entry["file"] for entry in index["backups"]] == names
    return names


# -- a hard end at every step ------------------------------------------------

#: The programs that change something or take their time. The run is ended before
#: each of their calls -- which is after the one before --, and halfway through the
#: dump.
_STEPS = ("cat", "copy", "gpg", "mv", "pg_dump", "rm", "sha256sum", "wget")

_COUNTED = """#!/bin/sh
echo "x NAME" >> "$STAGE/steps"
if [ "$(grep -c x "$STAGE/steps")" -ge "${END_AT:-9999}" ]; then
    echo "NAME $*" >> "$STAGE/ended"; kill -KILL 0
fi
PATH="$USUAL_PATH" exec "REAL" "$@"
"""


def _count_steps(stage: _Stage) -> None:
    """Let every program of :data:`_STEPS` count its calls and end the run at one."""

    tools, real = stage.root / "bin", stage.root / "bin" / "real"
    real.mkdir()
    for name in _STEPS:
        (tools / name).rename(real / name)
        text = _COUNTED.replace("NAME", name).replace("REAL", str(real / name))
        (tools / name).write_text(text, encoding="utf-8")
        (tools / name).chmod(0o755)
    halfway = stage.root / "halfway"
    # gpg starts next to pg_dump: only when it is counted, so that the step after the
    # two is this one in every run
    halfway.write_text(
        'if [ -n "$BACKUP_PASSPHRASE" ]; then\n'
        '    until grep -q "x gpg" "$STAGE/steps"; do PATH="$USUAL_PATH" sleep 0.02; done\nfi\n'
        'echo "x halfway" >> "$STAGE/steps"\n'
        'if [ "$(grep -c x "$STAGE/steps")" -ge "${END_AT:-9999}" ]; then\n'
        '    echo "halfway" >> "$STAGE/ended"; kill -KILL 0\nfi\n',
        encoding="utf-8",
    )
    # a program that looks for others does not find the counting ones again
    stage.env.update(IN_THE_DUMP=str(halfway), USUAL_PATH=os.environ["PATH"])


def _ended_at(folder: Path, step: int, *, passphrase: str, replaces: bool) -> tuple[_Stage, str]:
    """One run that is ended the hard way at ``step`` (0: not at all).

    :returns: the stage and the call the run was ended at.
    """

    folder.mkdir()
    stage = _pair_stage(folder, passphrase)
    for day in ("01", "02"):
        _put(stage, f"procworks-2026-03-{day}T02-00.dump")
    if replaces:
        _put(stage, _THIS)
    tools = {path.name: path for path in (folder / "bin").iterdir()}
    _count_steps(stage)
    stage.env.update(
        BACKUP_SYNC_CMD="copy", BACKUP_KEEP_DAILY="1", BACKUP_KEEP_WEEKLY="0",
        BACKUP_KEEP_MONTHLY="0",
    )
    log = folder / "output"
    with log.open("w") as sink:
        subprocess.run(  # noqa: S603 - fixed arguments, files of this repository
            [str(folder / "bin" / "sh"), str(_SCRIPTS / "backup-once.sh")],
            env={**stage.env, **({"END_AT": str(step)} if step else {})},
            stdout=sink, stderr=subprocess.STDOUT,
            start_new_session=True, timeout=60, check=False,
        )
    for name in _STEPS:  # the programs as they were, for what is asked afterwards
        (folder / "bin" / "real" / name).rename(tools[name])
    note = folder / "ended"
    assert note.exists() is bool(step), log.read_text(encoding="utf-8")
    # two lines when two programs that run side by side both came to their end here
    return stage, note.read_text(encoding="utf-8").strip() if step else ""


@pytest.mark.parametrize(
    ("passphrase", "replaces"), [("", False), ("a passphrase", True)],
    ids=["a new backup", "in place of one of the same minute"],
)
def test_a_hard_end_at_any_step_leaves_a_complete_latest_backup(
    tmp_path: Path, passphrase: str, replaces: bool
) -> None:
    this = f"{_THIS}.gpg" if passphrase else _THIS
    whole, _ = _ended_at(tmp_path / "0", 0, passphrase=passphrase, replaces=replaces)
    count = (whole.root / "steps").read_text(encoding="utf-8").count("x")
    with ThreadPoolExecutor(max_workers=6) as pool:
        ended = list(pool.map(
            lambda step: _ended_at(
                tmp_path / str(step), step, passphrase=passphrase, replaces=replaces
            ),
            range(1, count + 1),
        ))
    checked: dict[frozenset[tuple[str, bytes]], str] = {}  # {visible files: latest}
    for stage, place in ended:
        content = frozenset(
            (path.name, path.read_bytes()) for path in stage.store.iterdir()
            if not path.name.startswith(".")
        )
        if content in checked:
            continue
        known = _known(stage)
        assert known, place
        for name in known:
            manifest = stage.store / f"{name.split('.dump')[0]}.manifest.json"
            record = json.loads(manifest.read_text(encoding="utf-8"))
            dump = (stage.store / name).read_bytes()
            assert record["file"] == name, place
            assert record["sha256"] == hashlib.sha256(dump).hexdigest(), place
        assert "OK --" in _script(stage, str(_SCRIPTS / "verify.sh"), "--latest"), place
        asked = _script(
            stage, str(_SCRIPTS / "restore.sh"), "--latest", "--yes", "--force", "--pre-check-only"
        )
        assert f"selected {known[0]}" in asked, place
        checked[content] = known[0]

    # both the earlier one and that of this run were the latest at some step
    assert set(checked.values()) >= {"procworks-2026-03-02T02-00.dump", this}
    # the run was ended in every part of its work (pg_dump and gpg start together, so
    # either of them may have been the first step)
    places = "\n".join(place for _, place in ended)
    for part in (
        "(pg_dump|gpg)", "halfway", "sha256sum", "cat", f"mv -f .*{_MINUTE}.manifest.json",
        f"mv -f .*{re.escape(this)}$", "copy", "rm -f .*2026-03-01", "mv -f .*last-success", "wget",
    ):
        assert re.search(rf"(?m)^{part}", places), (part, places)


# -- a dump without its manifest ---------------------------------------------


def _alone(stage: _Stage, kind: str) -> str:
    """Put the newest dump into the folder without a manifest that describes it."""

    name = "procworks-2026-03-03T02-00.dump"
    _put(stage, name, manifest=False)
    manifest = stage.store / "procworks-2026-03-03T02-00.manifest.json"
    if kind == "empty":
        manifest.touch()
    elif kind == "of another file":
        manifest.write_text(f'{{"file": "{name}.gpg", "sha256": "0"}}', encoding="utf-8")
    return name


@pytest.mark.parametrize("kind", ["missing", "empty", "of another file"])
def test_a_dump_alone_is_never_the_latest_backup(tmp_path: Path, kind: str) -> None:
    stage = _pair_stage(tmp_path)
    _put(stage, "procworks-2026-03-02T02-00.dump")
    lone = _alone(stage, kind)

    verified = _script(stage, str(_SCRIPTS / "verify.sh"), "--latest")
    asked = _script(
        stage, str(_SCRIPTS / "restore.sh"), "--latest", "--yes", "--force", "--pre-check-only"
    )

    assert "OK -- procworks-2026-03-02T02-00.dump" in verified
    assert "selected procworks-2026-03-02T02-00.dump" in asked
    for output in (verified, asked):  # nobody takes the older one for the newest unknowingly
        (line,) = [text for text in output.splitlines() if "level=warn" in text]
        assert f"{lone} has no manifest of its own: it is not used" in line
    assert _known(stage) == ["procworks-2026-03-02T02-00.dump"]


@pytest.mark.parametrize("script", ["verify.sh", "restore.sh"])
def test_only_a_dump_alone_means_there_is_no_backup(tmp_path: Path, script: str) -> None:
    stage = _pair_stage(tmp_path)
    lone = _alone(stage, "missing")

    done = subprocess.run(  # noqa: S603 - fixed arguments, files of this repository
        [str(tmp_path / "bin" / "sh"), str(_SCRIPTS / script), "--latest"],
        env=stage.env, capture_output=True, text=True, timeout=60, check=False,
    )

    assert done.returncode == 1
    assert "no backups found" in done.stdout and lone in done.stdout


def test_no_run_deletes_a_dump_alone(tmp_path: Path) -> None:
    """However old it is and however little is to be kept: nobody but the operator
    knows what it is. Each run names each of them once, in the same words; a
    complete backup of the same age goes, so the retention did run."""

    stage = _pair_stage(tmp_path)
    before = time.time() - 30 * 86400
    lone = [f"procworks-2026-01-0{day}T02-00.dump" for day in (1, 2)]
    lone.append(f"{lone[0]}.gpg")
    old = "procworks-2026-01-03T02-00.dump"
    for name in lone:
        _put(stage, name, manifest=False)
    _put(stage, old)
    (stage.store / "procworks-2026-01-02T02-00.manifest.json").write_text(
        '{"file": "another.dump", "sha256": "0"}', encoding="utf-8"
    )
    for name in (*lone, old):
        os.utime(stage.store / name, (before, before))
    _every_file_is_old(stage)
    contents = {name: (stage.store / name).read_bytes() for name in lone}

    for _ in range(3):
        status, output = stage.run(
            BACKUP_KEEP_DAILY="1", BACKUP_KEEP_WEEKLY="0", BACKUP_KEEP_MONTHLY="0"
        )

        assert status == 0, output
        assert {name: (stage.store / name).read_bytes() for name in lone} == contents
        for name in lone:
            (line,) = [text for text in output.splitlines() if f"{name} " in text]
            assert "level=warn" in line
            assert "has no manifest of its own" in line
            assert "not used as a backup and not deleted" in line
    assert not (stage.store / old).exists()
    assert _known(stage) == [_THIS]


def _every_file_is_old(stage: _Stage) -> None:
    """Let ``find`` take the date a test can set for the one it cannot (ctime), so
    that a rule about the time a file has been in the folder would apply."""

    tool = stage.root / "bin" / "find"
    tool.unlink()
    tool.write_text(
        '#!/bin/sh\n_n=$#\nwhile [ "$_n" -gt 0 ]; do\n'
        '    _a="$1"; shift; _n=$((_n - 1))\n'
        '    case "$_a" in -ctime) _a=-mtime ;; esac\n    set -- "$@" "$_a"\ndone\n'
        f'exec {shutil.which("find")} "$@"\n', encoding="utf-8",
    )
    tool.chmod(0o755)


#: Contents of a manifest that is damaged; NAME and SUM stand for the right values.
_DAMAGED = {
    "unreadable": "\x00\x7f no manifest at all",
    "cut off after the name": '{\n  "file": "NAME",\n  "created_at": "2026-0',
    "no name": '{"sha256": "SUM", "pg_major_version": 16}',
    "empty checksum": '{"file": "NAME", "sha256": "", "pg_major_version": 16}',
    "half a checksum": '{"file": "NAME", "sha256": "0123456789abcdef", "pg_major_version": 16}',
    "no digits": f'{{"file": "NAME", "sha256": "{"x" * 64}", "pg_major_version": 16}}',
}


@pytest.mark.parametrize("kind", _DAMAGED)
def test_a_damaged_manifest_makes_no_backup(tmp_path: Path, kind: str) -> None:
    """The complete backup before it stays the latest one and the last one to be
    kept. The dump next to the damaged manifest is named and stays, both files."""

    stage = _pair_stage(tmp_path)
    good, damaged = (f"procworks-2026-03-0{day}T02-00.dump" for day in (2, 3))
    _put(stage, good)
    _put(stage, damaged)
    manifest = stage.store / "procworks-2026-03-03T02-00.manifest.json"
    total = json.loads(manifest.read_text(encoding="utf-8"))["sha256"]
    content = _DAMAGED[kind].replace("NAME", damaged).replace("SUM", total)
    manifest.write_text(content, encoding="utf-8")

    outputs = [
        _script(stage, str(_SCRIPTS / "verify.sh"), "--latest"),
        _script(stage, str(_SCRIPTS / "restore.sh"),
                "--latest", "--yes", "--force", "--pre-check-only"),
    ]
    assert f"OK -- {good}" in outputs[0] and f"selected {good}" in outputs[1]
    assert _known(stage) == [good]
    smallest = "BACKUP_KEEP_DAILY=1 BACKUP_KEEP_WEEKLY=0 BACKUP_KEEP_MONTHLY=0"
    _script(stage, "-c", f'export {smallest}; . "{_SCRIPTS}/lib.sh"; prune')
    assert _known(stage) == [good]

    status, output = stage.run()

    assert status == 0, output
    for text in (*outputs, output):
        (line,) = [text for text in text.splitlines() if f"{damaged} " in text]
        assert "level=warn" in line and "has a damaged manifest" in line
        assert "not used as a backup and not deleted" in line
    assert _known(stage) == [_THIS, good]
    assert (stage.store / damaged).read_text(encoding="utf-8") == f"content of {damaged}\n"
    assert manifest.read_text(encoding="utf-8") == content


def test_a_run_without_a_usable_checksum_is_no_backup(tmp_path: Path) -> None:
    """What none of the scripts would accept is not written in the first place: the
    run fails, and the backup before it stays the latest."""

    stage = _pair_stage(tmp_path)
    earlier = "procworks-2026-03-02T02-00.dump"
    _put(stage, earlier)
    (tmp_path / "bin" / "sha256sum").write_text('#!/bin/sh\necho "ab12  $1"\n', encoding="utf-8")

    status, output = stage.run()

    assert status == 1
    assert "sha256sum gave no usable checksum" in output
    assert _known(stage) == [earlier]
    assert not (stage.store / _THIS).exists()


#: A manifest as the released versions before the mark "on_demand" wrote it.
_EARLIER_MANIFEST = """{
  "file": "NAME",
  "created_at": "2026-07-08T03:38:13Z",
  "app_version": "unknown",
  "alembic_head": "HEAD",
  "pg_server_version_num": 160016,
  "pg_major_version": 16,
  "size_bytes": 4901,
  "sha256": "SUM",
  "encrypted": false,
  "table_rows": { ROWS }
}
"""


@pytest.mark.parametrize(
    ("head", "rows"),
    [
        ("unknown", ""),
        ("0007_x", '"alembic_version":1,"audit_event":0,"process_instance":0'),
        ("0007_x", '"a,b}":0,"file":100,"sha256":0,"with":blank 0,"Ünicode":0'),
    ],
    ids=["no table", "usual tables", "tables called like the entries"],
)
def test_a_backup_of_an_earlier_version_stays_one(tmp_path: Path, head: str, rows: str) -> None:
    """Also where its database held nothing, or tables with unusual names."""

    stage = _pair_stage(tmp_path)
    older, newer = (f"procworks-2026-03-0{day}T02-00.dump" for day in (2, 3))
    for name in (older, newer):
        _put(stage, name)
        path = stage.store / f"{name.split('.dump')[0]}.manifest.json"
        total = json.loads(path.read_text(encoding="utf-8"))["sha256"]
        text = _EARLIER_MANIFEST.replace("NAME", name).replace("SUM", total)
        path.write_text(text.replace("HEAD", head).replace("ROWS", rows), encoding="utf-8")

    asked = _script(
        stage, str(_SCRIPTS / "restore.sh"), "--latest", "--yes", "--force", "--pre-check-only"
    )
    assert f"selected {newer}" in asked and "checksum OK" in asked
    names = _script(stage, "-c", f'. "{_SCRIPTS}/lib.sh"; list_dumps').split()
    assert names == [newer, older]

    status, output = stage.run(
        BACKUP_KEEP_DAILY="2", BACKUP_KEEP_WEEKLY="0", BACKUP_KEEP_MONTHLY="0"
    )

    assert status == 0, output
    assert f"deleted {older}" in output and "manifest of its own" not in output
    assert "damaged manifest" not in output
    assert {path.name for path in stage.store.glob("*.dump")} == {newer, _THIS}


def test_unfinished_hidden_files_are_removed_after_a_day(tmp_path: Path) -> None:
    """Both the dump and the manifest of a run that was ended the hard way; those of
    a run that may still be writing stay."""

    stage = _pair_stage(tmp_path)
    old = [f".procworks-2026-03-01T02-00.7{kind}.partial" for kind in ("", ".manifest")]
    young = ".procworks-2026-03-04T01-59.8.partial"
    for name in (*old, young):
        (stage.store / name).write_text("x", encoding="utf-8")
    before = time.time() - 2 * 86400
    for name in old:
        os.utime(stage.store / name, (before, before))

    status, output = stage.run()

    assert status == 0, output
    assert [path.name for path in stage.store.glob(".procworks-*")] == [young]
    for name in old:
        assert f"removed the unfinished {name}" in output


def test_a_dump_alone_of_the_same_minute_is_not_replaced(tmp_path: Path) -> None:
    """Its name is taken: the run ends before the dump, with the reason. In the other
    form it is not in the way and stays."""

    for folder in ("same", "other"):
        (tmp_path / folder).mkdir()
    stage = _pair_stage(tmp_path / "same")
    _put(stage, _THIS, manifest=False)
    status, output = stage.run()

    assert status == 1
    assert f"{_THIS} is there without a usable manifest and is not replaced" in output
    assert "starting consistent dump" not in output
    assert (stage.store / _THIS).read_text(encoding="utf-8") == f"content of {_THIS}\n"

    stage = _pair_stage(tmp_path / "other")
    _put(stage, f"{_THIS}.gpg", manifest=False)
    status, output = stage.run()

    assert status == 0, output
    assert (stage.store / f"{_THIS}.gpg").exists()
    assert _known(stage) == [_THIS]


def test_a_dump_that_cannot_be_deleted_keeps_its_manifest(tmp_path: Path) -> None:
    """No run leaves a dump alone behind: without its manifest it could not be
    restored any more."""

    stage = _pair_stage(tmp_path)
    old = "procworks-2026-01-03T02-00.dump"
    _put(stage, old)
    tool = tmp_path / "bin" / "rm"
    tool.unlink()
    tool.write_text(
        '#!/bin/sh\n_failed=0\nfor _a in "$@"; do\n    case "$_a" in\n        -*) ;;\n'
        f'        */{old}) _failed=1 ;;\n        *) /bin/rm -f "$_a" ;;\n'
        "    esac\ndone\nexit $_failed\n", encoding="utf-8",
    )
    tool.chmod(0o755)

    status, output = stage.run(
        BACKUP_KEEP_DAILY="1", BACKUP_KEEP_WEEKLY="0", BACKUP_KEEP_MONTHLY="0"
    )

    assert status == 0, output
    assert f"could not delete {old}" in output
    assert _known(stage) == [_THIS, old]


@pytest.mark.parametrize(
    ("query", "tables"),
    [
        ("process_instance", "process_instance, process_schema"),
        ("audit_event", "audit_event"),
        ("alembic_version", "alembic_version"),
    ],
)
def test_the_self_test_names_the_table_it_cannot_read(
    tmp_path: Path, query: str, tables: str
) -> None:
    """A restored backup without one of the tables fails the self-test -- with the
    table, the words of the database, and no mark of a success."""

    stage = _pair_stage(tmp_path)
    _put(stage, _THIS)
    tool = tmp_path / "bin" / "psql"
    usual = tool.read_text(encoding="utf-8").removeprefix("#!/bin/sh\n")
    tool.write_text(
        f'#!/bin/sh\ncase "$*" in *"FROM {query}"*)\n'
        f"    echo 'ERROR: relation \"{query}\" does not exist' >&2; exit 1 ;;\nesac\n{usual}",
        encoding="utf-8",
    )

    done = subprocess.run(  # noqa: S603 - fixed arguments, files of this repository
        [str(tmp_path / "bin" / "sh"), str(_SCRIPTS / "verify.sh"), "--latest"],
        env=stage.env, capture_output=True, text=True, timeout=60, check=False,
    )

    assert done.returncode == 1
    (line,) = [text for text in done.stdout.splitlines() if "level=error" in text]
    assert f"verify FAILED for {_THIS}: cannot read {tables} in the restored backup" in line
    assert f'relation "{query}" does not exist' in done.stderr
    assert not (stage.store / ".last-verify-success").exists()


# -- a signal in the wrong moment --------------------------------------------


@pytest.mark.parametrize(
    ("last", "left"),
    [(".dump", [_THIS, f"procworks-{_MINUTE}.manifest.json"]), (".manifest.json", [])],
    ids=["the backup is complete", "the dump has no name yet"],
)
def test_a_signal_while_the_backup_gets_its_name(
    tmp_path: Path, last: str, left: list[str]
) -> None:
    """Complete or not there at all -- and the report says which."""

    stage = _pair_stage(tmp_path)
    tool = tmp_path / "bin" / "mv"
    tool.unlink()
    tool.write_text(
        f'#!/bin/sh\n{shutil.which("mv")} "$@"\n'
        f'case "$3" in *{last}) kill -TERM "$PPID"; sleep 0.2 ;; esac\n', encoding="utf-8",
    )
    tool.chmod(0o755)

    status, output = stage.run()

    assert status == 143, output
    assert stage.new_files() == left
    assert ("after the backup was written" in output) is bool(left)
    assert ("backup interrupted by a signal" in output) is not bool(left)


def test_the_service_waits_for_the_work_of_a_run_and_says_so(tmp_path: Path) -> None:
    """The checksum of a large backup takes longer than the eight seconds: the
    service names that in its log while it still can, and lets the run clean up
    and report -- a container with a longer stop timeout loses nothing."""

    stage = _pair_stage(tmp_path)
    tools = tmp_path / "bin"
    (tools / "awk").symlink_to(shutil.which("awk") or "")
    (tools / "sha256sum").write_text(
        f'#!/bin/sh\n: > "$STAGE/summing"\nsleep 10\necho "{"ab" * 32}  $1"\n', encoding="utf-8"
    )
    (tools / "wget").write_text('#!/bin/sh\necho "$*" >> "$STAGE/alerts"\n', encoding="utf-8")
    (stage.store / ".run-now").touch()
    process = subprocess.Popen(  # noqa: S603 - fixed arguments, files of this repository
        [str(tools / "sh"), str(_SCRIPTS / "run-scheduler.sh")],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        env={**stage.env, "BACKUP_CRON": "99 99 * * *"},
    )
    _wait_for(tmp_path / "summing")
    began = time.monotonic()
    process.send_signal(signal.SIGTERM)
    assert process.stdout is not None
    for line in process.stdout:
        if "did not end within 8 seconds" in line:
            break
    said = time.monotonic() - began
    rest, _ = process.communicate(timeout=60)

    assert process.returncode == 143
    assert 7 < said < 9.8  # before a container with the usual timeout is ended
    assert "backup interrupted by a signal" in rest and 'msg="stopped"' in rest
    assert "backup interrupted" in stage.alerts()
    assert stage.new_files() == []
    assert stage.left_in_tmp() == []
