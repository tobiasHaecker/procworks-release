# SPDX-License-Identifier: BUSL-1.1
"""``BACKUP_ALERT_WEBHOOK`` reports with what the backup image contains.

The image has ``wget`` (busybox), not ``curl``. Promised here:

* the message goes out with either program, as a JSON body,
* an alert that cannot be delivered never fails a backup, but is in the log --
  with the reason and without any part of the address, which may be a secret; of
  what the target answers, only the three digits of its status are taken over,
* a target that does not answer holds up neither this backup nor a later one:
  the alert ends after its time limit and leaves no process behind,
* stopping the service meanwhile takes less than the ten seconds a container
  gets, and a backup that is complete is never reported as interrupted,
* a run in which something failed never reports success afterwards,
* a run that ends before it has begun is reported like any other,
* the service says once at its start if it has no program to alert with.

The scripts run in ``sh`` with stand-ins for all programs (see
``test_backup_stays_encrypted``); no request leaves the machine.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import TCPServer
from threading import Thread

import pytest
from test_backup_stays_encrypted import _SCRIPTS, _Stage, _stage, _wait_for

pytestmark = [
    pytest.mark.skipif(not _SCRIPTS.is_dir(), reason="no deploy/"),
    pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh"),
]

_ADDRESS = "https://alerts.example.invalid/hook/a-secret-token"

_WGET = """#!/bin/sh
_n=0
while [ -e "$STAGE/wget.$_n" ]; do _n=$((_n + 1)); done
printf '%s\\n' "$@" > "$STAGE/wget.$_n"
[ -z "${WGET_SAYS:-}" ] || { echo "$WGET_SAYS" >&2; exit 1; }
"""


def _alerting_stage(tmp_path: Path, *programs: str) -> _Stage:
    """A stage with an alert target and exactly the given HTTP programs."""

    stage = _stage(tmp_path, without="curl")
    stage.env["BACKUP_ALERT_WEBHOOK"] = _ADDRESS
    tools = tmp_path / "bin"
    bodies = {"wget": _WGET, "curl": '#!/bin/sh\nprintf "%s\\n" "$@" > "$STAGE/curl.0"\n'}
    for name in programs:
        (tools / name).write_text(bodies[name], encoding="utf-8")
        (tools / name).chmod(0o755)
    for name in ("tail", "awk"):
        (tools / name).symlink_to(shutil.which(name) or "")
    return stage


def _sent(tmp_path: Path) -> list[dict[str, str]]:
    """The JSON bodies handed to ``wget``, in order."""

    bodies = []
    for note in sorted(tmp_path.glob("wget.*")):
        arguments = note.read_text(encoding="utf-8").splitlines()
        assert arguments[-1] == _ADDRESS
        assert "Content-Type: application/json" in arguments
        bodies.append(json.loads(arguments[arguments.index("--post-data") + 1]))
    return bodies


def test_success_is_reported_with_the_programs_of_the_image(tmp_path: Path) -> None:
    stage = _alerting_stage(tmp_path, "wget")

    status, output = stage.run()

    assert status == 0, output
    (body,) = _sent(tmp_path)
    assert body["status"] == "ok" and "succeeded" in body["message"] and body["ts"]
    assert "phase=alert" not in output


def test_a_failed_backup_is_reported_with_its_reason(tmp_path: Path) -> None:
    stage = _alerting_stage(tmp_path, "wget")

    status, _output = stage.run(DUMP_STATUS="1")

    assert status == 1
    (body,) = _sent(tmp_path)
    assert (body["status"], body["message"]) == ("error", "pg_dump failed")


_UNUSABLE_URL = "postgresql://process:Vorne7Kq@Hinten9Zw@db.example.com/procworks"


def _without_usable_address(stage: _Stage) -> None:
    """The backup gets its connection from ``DATABASE_URL``, which is unusable."""

    del stage.env["PGHOST"]
    stage.env["DATABASE_URL"] = _UNUSABLE_URL


def test_an_unusable_database_address_is_reported_with_the_reason(tmp_path: Path) -> None:
    """The run ends while it still reads its settings. The report names what
    has to be changed and repeats nothing of the address."""

    stage = _alerting_stage(tmp_path, "wget")
    _without_usable_address(stage)

    status, output = stage.run()

    assert status == 1, output
    (body,) = _sent(tmp_path)
    assert (body["status"], body["message"]) == (
        "error", "DATABASE_URL: an @ in the user name or password must be written %40"
    )
    (line,) = [text for text in output.splitlines() if "level=error" in text]
    assert body["message"] in line
    assert not any(part in output for part in ("Vorne", "Hinten", "db.example.com"))


def test_a_backup_folder_that_cannot_be_created_is_reported(tmp_path: Path) -> None:
    stage = _alerting_stage(tmp_path, "wget")
    (tmp_path / "file").touch()

    status, output = stage.run(BACKUP_DIR=str(tmp_path / "file" / "backups"))

    assert status != 0, output
    (body,) = _sent(tmp_path)
    assert body["status"] == "error" and "backup failed" in body["message"]


def test_the_service_reports_every_run_with_an_unusable_address(tmp_path: Path) -> None:
    """It keeps running: each run it starts ends with its own report, instead
    of a service that is gone before the first one."""

    stage = _alerting_stage(tmp_path, "wget")
    _without_usable_address(stage)
    (stage.store / ".run-now").touch()
    log = tmp_path / "output"
    with log.open("w") as sink:
        process = subprocess.Popen(  # noqa: S603 - fixed arguments, files of this repository
            [str(tmp_path / "bin" / "sh"), str(_SCRIPTS / "run-scheduler.sh")],
            stdout=sink, stderr=subprocess.STDOUT,
            env={**stage.env, "BACKUP_CRON": "99 99 * * *"},
        )
    try:
        _wait_for(tmp_path / "wget.0")
        time.sleep(0.5)
        assert process.poll() is None, log.read_text("utf-8")
    finally:
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=60)

    assert [body["status"] for body in _sent(tmp_path)] == ["error"]
    assert "on-demand backup failed" in log.read_text("utf-8")


def test_an_installed_curl_is_used_as_before(tmp_path: Path) -> None:
    stage = _alerting_stage(tmp_path, "wget", "curl")

    status, output = stage.run()

    assert status == 0, output
    assert _ADDRESS in (tmp_path / "curl.0").read_text(encoding="utf-8")
    assert _sent(tmp_path) == []


@pytest.mark.parametrize(
    ("says", "logged"),
    [
        ("wget: server returned error: HTTP/1.1 500 Internal", 'returned error: 500"'),
        ("ssl: certificate verify failed:x\nwget: error getting response",
         "certificate of the alert target is not trusted"),
        # a program that repeats the address does not put it into the log
        (f"wget: not an http or ftp url: {_ADDRESS}", "alert not delivered"),
    ],
)
def test_an_undelivered_alert_is_logged_without_the_address_and_fails_nothing(
    tmp_path: Path, says: str, logged: str
) -> None:
    stage = _alerting_stage(tmp_path, "wget")

    status, output = stage.run(WGET_SAYS=says)

    assert status == 0, output
    (line,) = [text for text in output.splitlines() if "phase=alert" in text]
    assert "level=warn" in line and logged in line
    assert "a-secret-token" not in output
    assert (stage.store / ".last-success").exists()


@pytest.mark.parametrize(
    ("says", "logged"),
    [
        # a password with an unencoded "/": its first part is taken for the port
        ("wget: bad port 'Pa55'", "percent-encoded"),
        ("curl: (3) URL rejected: Port number was not a decimal number", "percent-encoded"),
        ("wget: bad address 'Pa55'", "host name was not found"),
        ("curl: (6) Could not resolve host: Pa55", "host name was not found"),
        ("wget: can't connect to remote host (127.0.0.1): Connection refused",
         "connection refused"),
        ("wget: server returned error: HTTP/1.1 500 Internal", 'returned error: 500"'),
        ("curl: (7) Failed to connect to Pa55 port 55", "no usable answer"),
    ],
)
def test_no_part_of_a_password_in_the_address_is_logged(
    tmp_path: Path, says: str, logged: str
) -> None:
    stage = _alerting_stage(tmp_path, "wget")

    status, output = stage.run(
        WGET_SAYS=says, BACKUP_ALERT_WEBHOOK="https://name:Pa55/wort@hooks.example.com/x"
    )

    assert status == 0, output
    (line,) = [text for text in output.splitlines() if "phase=alert" in text]
    assert "level=warn" in line and logged in line
    assert "Pa55" not in output and "wort@" not in output


@pytest.mark.parametrize(
    ("says", "logged"),
    [
        ("wget: bad address 'hooks.example.com'", "the host name was not found"),
        ("curl: (6) Could not resolve host: hooks.example.com", "the host name was not found"),
        ("curl: (7) Failed to connect to hooks.example.com port 443: Connection refused",
         "connection refused"),
        ("wget: can't connect to remote host (192.0.2.7): Host is unreachable",
         "the host cannot be reached"),
        ("curl: (28) Failed to connect to hooks.example.com port 443: Timeout was reached",
         "timed out"),
        ("curl: (60) SSL: no alternative certificate subject name matches target host name "
         "'hooks.example.com'", "certificate of the alert target is not trusted"),
        ("curl: (7) Failed to connect to hooks.example.com port 9 after 0 ms: "
         "Could not connect to server", "no connection (refused or not reachable)"),
        ("curl: (60) SSL certificate OpenSSL verify result: self-signed certificate (18)",
         "certificate of the alert target is not trusted"),
        ("curl: (22) The requested URL returned error: 404", "returned error: 404"),
        ("something new about hooks.example.com", "no usable answer from the alert target"),
    ],
)
def test_the_host_of_the_alert_target_is_not_logged(
    tmp_path: Path, says: str, logged: str
) -> None:
    """Also without a password in the address: the operator reads what to look
    for, in our words; which target it is stands in the settings."""

    stage = _alerting_stage(tmp_path, "wget")

    _status, output = stage.run(
        WGET_SAYS=says, BACKUP_ALERT_WEBHOOK="https://hooks.example.com/x"
    )

    (line,) = [text for text in output.splitlines() if "phase=alert" in text]
    assert "level=warn" in line and logged in line
    assert "hooks" not in output and "192.0.2.7" not in output


#: What a target may put into its status line behind the number.
_WORDS = [
    "/hook/a-secret-token",
    "L" * 200_000,
    "\x85\x9b2J\x7f\u202eneu\tx",
    'x" ts=2026-01-01T00:00:00Z level=info phase=done msg="backup finished successfully',
    "certificate verify failed",
    "returned error: HTTP/1.1 200 /hook/a-secret-token",
]


@pytest.mark.parametrize("words", _WORDS, ids=range(len(_WORDS)))
@pytest.mark.parametrize(
    "says", ["wget: server returned error: HTTP/1.1 500 {}",
             "curl: (22) The requested URL returned error: 500 {}"],
)
def test_only_the_number_of_a_status_line_is_logged(
    tmp_path: Path, says: str, words: str
) -> None:
    """The same line for every target that answers 500, whatever else it says."""

    stage = _alerting_stage(tmp_path, "wget")
    answer = tmp_path / "answer"
    answer.write_text(says.format(words) + "\n", encoding="utf-8")
    (tmp_path / "bin" / "wget").write_text(
        '#!/bin/sh\ncat "$STAGE/answer" >&2\nexit 1\n', encoding="utf-8"
    )

    status, output = stage.run()

    assert status == 0, output
    (line,) = [text for text in output.split("\n") if "phase=alert" in text]
    assert line.partition(" ")[2] == (
        'level=warn phase=alert msg="alert not delivered: the alert target returned error: 500"'
    )
    assert output.count("finished successfully") == 1


@pytest.mark.parametrize(
    "status_line", ["HTTP/1.1 5x0 a-secret", "HTTP/1.1 5001", "HTTP/1.1", "", "HTTP/9 "]
)
def test_an_answer_without_a_status_is_named_without_one(tmp_path: Path, status_line: str) -> None:
    stage = _alerting_stage(tmp_path, "wget")

    _status, output = stage.run(WGET_SAYS=f"wget: server returned error: {status_line}")

    (line,) = [text for text in output.splitlines() if "phase=alert" in text]
    assert line.endswith('alert not delivered: the alert target returned an error"')


@pytest.mark.skipif(shutil.which("curl") is None, reason="no curl")
@pytest.mark.parametrize(
    ("status", "logged"),
    [(200, ""), (204, ""), (302, "answered with a redirect"), (308, "answered with a redirect"),
     (500, "returned error: 500")],
)
def test_the_answer_of_a_target_with_the_real_curl(
    tmp_path: Path, status: int, logged: str
) -> None:
    """An image of the operator may have curl. It does not follow a redirect -- the
    message did not arrive then, although curl calls that a success."""

    class _Target(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - name given by the base class
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status, "a-secret-token")
            self.send_header("Location", "http://127.0.0.1:9/a-secret-token")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - as in the base
            """Nothing: the test looks at the log of the backup only."""

    # not HTTPServer: that asks the resolver for the name of this machine
    server = TCPServer(("127.0.0.1", 0), _Target)
    Thread(target=server.serve_forever, daemon=True).start()
    stage = _alerting_stage(tmp_path)
    (tmp_path / "bin" / "curl").symlink_to(shutil.which("curl") or "")
    try:
        result, output = stage.run(
            BACKUP_ALERT_WEBHOOK=f"http://127.0.0.1:{server.server_address[1]}/a-secret-token"
        )
    finally:
        server.shutdown()
        server.server_close()

    assert result == 0, output
    lines = [text for text in output.splitlines() if "phase=alert" in text]
    assert len(lines) == (1 if logged else 0), output
    assert logged in "".join(lines) and "secret" not in output


def test_a_failed_offsite_copy_is_not_followed_by_a_success_message(tmp_path: Path) -> None:
    stage = _alerting_stage(tmp_path, "wget")

    status, output = stage.run(BACKUP_SYNC_CMD="exit 3")

    assert status == 0, output  # the local backup is fine
    assert [body["status"] for body in _sent(tmp_path)] == ["error"]
    assert "off-site" in _sent(tmp_path)[0]["message"]


def test_an_unreadable_retention_setting_is_reported_and_deletes_nothing(
    tmp_path: Path,
) -> None:
    """The backup is made, nothing is deleted, and nobody is told that all is well.
    The log names the setting before the dump begins."""

    stage = _alerting_stage(tmp_path, "wget")
    old = [f"procworks-2020-01-{day:02}T02-00" for day in range(2, 9)]
    for name in old:
        (stage.store / f"{name}.dump").write_text("dump", encoding="utf-8")
        (stage.store / f"{name}.manifest.json").write_text(
            json.dumps({"file": f"{name}.dump", "sha256": "0" * 64}), encoding="utf-8"
        )

    status, output = stage.run(BACKUP_KEEP_DAILY="14 Tage")

    assert status == 0, output
    assert {path.stem for path in stage.store.glob("*.dump")} == set(old)
    assert len(list(stage.store.glob("*.dump.gpg"))) == 2  # the earlier one and this run's
    named = output.index("this run deletes no old backup: BACKUP_KEEP_DAILY")
    assert named < output.index("starting consistent dump")
    assert "finished successfully" not in output and "backup failed" not in output
    assert "Tage" not in output
    (body,) = _sent(tmp_path)
    assert body["status"] == "error"
    assert "was written, but old backups were not deleted: BACKUP_KEEP_DAILY" in body["message"]


def test_the_service_names_an_unreadable_retention_setting_at_its_start(tmp_path: Path) -> None:
    stage = _alerting_stage(tmp_path, "wget")
    stage.env["BACKUP_KEEP_MONTHLY"] = "6 Monate"

    output = _scheduler_output(tmp_path, stage)

    start = output.split("on-demand trigger received")[0]
    assert "no old backup will be deleted: BACKUP_KEEP_MONTHLY" in start


def test_a_failure_after_the_backup_does_not_call_it_failed(tmp_path: Path) -> None:
    """The marker of the last success cannot be written: the backup is there, and
    the report says so instead of "backup failed"."""

    stage = _alerting_stage(tmp_path, "wget")
    (stage.store / ".last-success.new").mkdir()

    status, output = stage.run()

    assert status != 0, output
    (body,) = _sent(tmp_path)
    assert body["status"] == "error"
    assert "was written, but a step after it failed" in body["message"]
    assert "backup failed" not in output
    assert len([name for name in stage.new_files() if "last-success" not in name]) == 2


@pytest.mark.parametrize("state", ["missing", "empty", "unreadable", "cut off"])
def test_without_its_functions_the_run_says_why_it_ends(tmp_path: Path, state: str) -> None:
    """One line of its own as the last word, and none of the errors that follow from
    it. No alert: the program that sends it is what is missing."""

    if state == "unreadable" and os.geteuid() == 0:
        pytest.skip("root reads everything")
    stage = _alerting_stage(tmp_path, "wget")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(_SCRIPTS / "backup-once.sh", scripts)
    text = (_SCRIPTS / "lib.sh").read_text(encoding="utf-8")
    if state != "missing":
        kept = {"empty": "", "unreadable": text, "cut off": text[: text.index("\n}\n")]}[state]
        (scripts / "lib.sh").write_text(kept, encoding="utf-8")
    if state == "unreadable":
        (scripts / "lib.sh").chmod(0)

    done = subprocess.run(  # noqa: S603 - fixed arguments, files of this test
        ["sh", str(scripts / "backup-once.sh")],
        env=stage.env, capture_output=True, text=True, timeout=60, check=False,
    )

    assert done.returncode != 0
    (line,) = done.stdout.splitlines()
    assert "level=error phase=fatal" in line and "lib.sh next to this script is missing" in line
    assert "not found" not in done.stderr
    assert (done.stderr == "") is (state != "cut off")  # there the shell names the place
    assert _sent(tmp_path) == [] and stage.new_files() == []


def test_a_message_with_quotes_is_still_json(tmp_path: Path) -> None:
    stage = _alerting_stage(tmp_path, "wget")
    message = 'a "quoted" \\ back\\slash'

    done = subprocess.run(  # noqa: S603 - fixed arguments, file of this repository
        [str(tmp_path / "bin" / "sh"), "-c", '. "$1"; alert error "$2"', "sh",
         str(_SCRIPTS / "lib.sh"), message],
        env=stage.env, capture_output=True, text=True, timeout=30, check=False,
    )

    assert done.returncode == 0, done.stderr
    assert _sent(tmp_path)[0]["message"] == message


def _scheduler_output(tmp_path: Path, stage: _Stage) -> str:
    """Start the service, let it do one triggered backup, stop it."""

    (stage.store / ".run-now").touch()
    process = subprocess.Popen(  # noqa: S603 - fixed arguments, files of this repository
        [str(tmp_path / "bin" / "sh"), str(_SCRIPTS / "run-scheduler.sh")],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        env={**stage.env, "BACKUP_CRON": "99 99 * * *"},
    )
    _wait_for(stage.store / ".last-success")
    process.send_signal(signal.SIGTERM)
    output, _ = process.communicate(timeout=60)
    return output


@pytest.mark.parametrize(
    ("programs", "address", "reported"),
    [((), _ADDRESS, True), (("wget",), _ADDRESS, False), ((), "", False)],
)
def test_the_service_says_at_its_start_if_it_cannot_alert(
    tmp_path: Path, programs: tuple[str, ...], address: str, reported: bool
) -> None:
    stage = _alerting_stage(tmp_path, *programs)
    stage.env["BACKUP_ALERT_WEBHOOK"] = address

    output = _scheduler_output(tmp_path, stage)

    before_the_first_run = output.split("on-demand trigger received")[0]
    found = [line for line in before_the_first_run.splitlines() if "phase=alert" in line]
    assert len(found) == (1 if reported else 0)
    if reported:
        assert "level=error" in found[0] and "neither curl nor wget" in found[0]


#: ``wget`` as the image has it: https runs through a helper process that keeps
#: the output open and outlives its caller while the target says nothing. Both
#: note their number for the end of the test, and end by themselves in any case.
_WGET_WITH_HELPER = """#!/bin/sh
sleep 40 &
echo "$! $$" >> "$STAGE/helpers"
case "$TARGET" in
    silent) echo "wget: download timed out" >&2; exit 1 ;;    # its own limit per answer
    drops|holds) _n=0                                          # never reaches that limit
        while [ "$_n" -lt 200 ] && sleep 0.2; do _n=$((_n + 1)); done ;;
    answers) exit 0 ;;
esac
"""

#: ``timeout`` and ``setsid`` the way busybox runs them. Only for a target that
#: ``drops`` the time runs faster: the 20 seconds would make the tests slow.
_TIMEOUT = f"""#!{sys.executable} -IS
import os, signal, sys, time
arguments = sys.argv[1:]
number = signal.SIGTERM
if arguments[0] == "-s":
    number = getattr(signal, "SIG" + arguments[1])
    arguments = arguments[2:]
assert arguments[0] == "20", "the limit an alert is given altogether"
program = os.getpid()
if os.fork() == 0:
    end = time.monotonic() + (1 if os.environ["TARGET"] == "drops" else 20)
    try:
        while time.monotonic() < end:
            os.kill(program, 0)
            time.sleep(0.1)
        os.kill(program, number)
    except ProcessLookupError:
        pass
    os._exit(0)
os.execvp(arguments[1], arguments[1:])
"""
_SETSID = f"""#!{sys.executable} -IS
import os, sys
os.setsid()
with open(os.environ["STAGE"] + "/helpers", "a") as note:
    print(os.getpid(), file=note)
os.execvp(sys.argv[1], sys.argv[1:])
"""


@pytest.fixture
def with_helper(tmp_path: Path) -> Iterator[Callable[[str], _Stage]]:
    """Prepares a stage with the programs of the image; ends what they started.

    The value is a function: given how the target behaves (``silent``, ``drops``,
    ``holds`` -- like ``drops``, with the real time limit -- or ``answers``, see
    ``_WGET_WITH_HELPER``) it returns the stage. Whatever the test does -- pass,
    fail, get interrupted --, none of its processes outlives it.
    """

    def prepare(target: str) -> _Stage:
        stage = _alerting_stage(tmp_path)
        bodies = {"wget": _WGET_WITH_HELPER, "timeout": _TIMEOUT, "setsid": _SETSID}
        for name, body in bodies.items():
            (tmp_path / "bin" / name).write_text(body, encoding="utf-8")
            (tmp_path / "bin" / name).chmod(0o755)
        stage.env["TARGET"] = target
        return stage

    yield prepare
    group = tmp_path / "group"  # that of the script, see _run_within
    if group.exists():
        with contextlib.suppress(ProcessLookupError, PermissionError):  # nothing left
            os.killpg(int(group.read_text("utf-8")), signal.SIGKILL)
    for number in _alive(tmp_path):
        os.kill(number, signal.SIGKILL)


def _alive(tmp_path: Path) -> list[int]:
    """The noted processes of the stand-ins (see ``helpers``) that still run."""

    note = tmp_path / "helpers"
    alive = []
    for number in {int(word) for word in note.read_text("utf-8").split()} if note.exists() else ():
        try:
            os.kill(number, 0)
        except (ProcessLookupError, PermissionError):  # ended; the number may be reused
            continue
        alive.append(number)
    return alive


def _still_running(tmp_path: Path) -> list[int]:
    """What the sending program started, and itself, as far as not ended.

    A process that was just told to end needs a moment, so this looks for up to
    three seconds.
    """

    assert (tmp_path / "helpers").exists(), "the alert was never sent"
    deadline = time.monotonic() + 3
    while (alive := _alive(tmp_path)) and time.monotonic() < deadline:
        time.sleep(0.05)
    return alive


def _run_within(stage: _Stage, seconds: int, **switches: str) -> tuple[int, str]:
    """One backup that has to end within ``seconds``; status and output.

    A run that takes longer fails the test with what it had logged until then.
    The script is the head of a process group, which ``with_helper`` ends.
    """

    log = stage.root / "output"
    with log.open("w") as sink:
        process = subprocess.Popen(  # noqa: S603 - fixed arguments, files of this repository
            [str(stage.root / "bin" / "sh"), str(_SCRIPTS / "backup-once.sh")],
            stdout=sink, stderr=subprocess.STDOUT, start_new_session=True,
            env={**stage.env, **switches},
        )
    (stage.root / "group").write_text(str(process.pid), encoding="utf-8")
    try:
        process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        pytest.fail(f"the backup still waits for the alert target:\n{log.read_text('utf-8')}")
    return process.returncode, log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("target", "logged"),
    [("silent", "download timed out"), ("drops", "no complete answer within 20 seconds")],
)
@pytest.mark.parametrize("dump_status", ["0", "1"])
def test_an_alert_target_that_does_not_answer_holds_up_no_backup(
    tmp_path: Path, with_helper: Callable[[str], _Stage],
    target: str, logged: str, dump_status: str,
) -> None:
    """The alert ends after its time limit, and so does everything it started --
    also when it reports a failed run, which no signal interrupts any more."""

    stage = with_helper(target)

    status, output = _run_within(stage, 15, DUMP_STATUS=dump_status)

    assert status == int(dump_status), output
    (line,) = [text for text in output.splitlines() if "phase=alert" in text]
    assert "level=warn" in line and logged in line
    assert "a-secret-token" not in output
    assert _still_running(tmp_path) == []
    assert stage.left_in_tmp() == []


def test_a_run_that_never_began_does_not_wait_for_the_alert_target_either(
    tmp_path: Path, with_helper: Callable[[str], _Stage]
) -> None:
    stage = with_helper("drops")
    _without_usable_address(stage)

    status, output = _run_within(stage, 15)

    assert status == 1, output
    assert "must be written %40" in output and "alert not delivered" in output
    assert _still_running(tmp_path) == []
    assert stage.left_in_tmp() == []


def test_a_delivered_alert_leaves_no_process_either(
    tmp_path: Path, with_helper: Callable[[str], _Stage]
) -> None:
    stage = with_helper("answers")

    status, output = _run_within(stage, 15)

    assert status == 0, output
    assert "phase=alert" not in output
    assert _still_running(tmp_path) == []
    assert stage.left_in_tmp() == []


def test_a_system_without_process_groups_does_not_wait_for_a_helper(
    tmp_path: Path, with_helper: Callable[[str], _Stage]
) -> None:
    """An image of the operator may lack ``setsid``: the helper then outlives
    the alert, but nothing waits for it."""

    stage = with_helper("silent")
    (tmp_path / "bin" / "setsid").unlink()

    status, output = _run_within(stage, 15)

    assert status == 0, output
    assert "download timed out" in output
    assert len(_still_running(tmp_path)) == 1


def _stop_during_the_alert(
    stage: _Stage, script: str, **switches: str
) -> tuple[int, str, float]:
    """Send SIGTERM to ``script`` while it alerts; status, output and seconds.

    The script is the head of a process group, which ``with_helper`` ends.
    """

    log = stage.root / "output"
    with log.open("w") as sink:
        process = subprocess.Popen(  # noqa: S603 - fixed arguments, files of this repository
            [str(stage.root / "bin" / "sh"), str(_SCRIPTS / script)],
            stdout=sink, stderr=subprocess.STDOUT, start_new_session=True,
            env={**stage.env, "BACKUP_CRON": "99 99 * * *", **switches},
        )
    (stage.root / "group").write_text(str(process.pid), encoding="utf-8")
    _wait_for(stage.root / "helpers")
    time.sleep(0.3)
    began = time.monotonic()
    process.send_signal(signal.SIGTERM)
    process.wait(timeout=60)
    return process.returncode, log.read_text(encoding="utf-8"), time.monotonic() - began


def test_a_finished_backup_is_not_interrupted_by_a_stop_during_its_alert(
    tmp_path: Path, with_helper: Callable[[str], _Stage]
) -> None:
    stage = with_helper("drops")

    status, output, _seconds = _stop_during_the_alert(stage, "backup-once.sh")

    assert status == 0, output
    assert "finished successfully" in output
    assert "interrupted" not in output and "level=error" not in output
    assert (stage.store / ".last-success").exists()
    assert len(stage.new_files()) == 2  # the backup and its manifest


@pytest.mark.parametrize(
    ("dump_status", "logged", "files"),
    [("0", "finished successfully", 2), ("1", "pg_dump failed", 0)],
)
def test_the_service_stops_in_time_while_an_alert_is_on_its_way(
    tmp_path: Path, with_helper: Callable[[str], _Stage],
    dump_status: str, logged: str, files: int,
) -> None:
    """Docker waits ten seconds and then ends everything the hard way."""

    stage = with_helper("holds")
    (tmp_path / "bin" / "awk").unlink()
    (tmp_path / "bin" / "awk").symlink_to(shutil.which("awk") or "")
    (stage.store / ".run-now").touch()

    status, output, seconds = _stop_during_the_alert(
        stage, "run-scheduler.sh", DUMP_STATUS=dump_status
    )

    assert status == 143, output
    assert seconds < 9.5
    assert logged in output and 'msg="stopped"' in output
    assert "interrupted" not in output
    assert len(stage.new_files()) == files


def test_a_stop_during_the_offsite_copy_says_that_the_backup_is_there(tmp_path: Path) -> None:
    stage = _alerting_stage(tmp_path, "wget")
    process = stage.start(BACKUP_SYNC_CMD=': > "$STAGE/copying"; sleep 1')
    _wait_for(tmp_path / "copying")

    process.send_signal(signal.SIGTERM)
    output, _ = process.communicate(timeout=60)

    assert process.returncode == 143, output
    (body,) = _sent(tmp_path)
    assert body["status"] == "error"
    assert "stopped by a signal after the backup was written" in body["message"]
    assert len(stage.new_files()) == 2


def test_an_alert_is_sent_without_room_for_its_error_text(tmp_path: Path) -> None:
    """No temporary file: the reason is missing in the log, the alert is not."""

    stage = _alerting_stage(tmp_path, "wget")
    stage.env["BACKUP_PASSPHRASE"] = ""

    done = subprocess.run(  # noqa: S603 - fixed arguments, file of this repository
        [str(tmp_path / "bin" / "sh"), "-c", '. "$1"; alert error "disk full"', "sh",
         str(_SCRIPTS / "lib.sh")],
        env={**stage.env, "MKTEMP_FAILS": "1", "WGET_SAYS": "wget: some reason"},
        capture_output=True, text=True, timeout=30, check=False,
    )

    assert done.returncode == 0, done.stderr
    assert _sent(tmp_path)[0]["message"] == "disk full"
    assert "alert not delivered: no usable answer" in done.stdout
    assert Path("/dev/null").is_char_device()
