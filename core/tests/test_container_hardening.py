# SPDX-License-Identifier: BUSL-1.1
"""Every container of the bundled stack runs with the rights it needs, no more.

Pinned here, for ``deploy/docker-compose.full.yml``:

* every service drops **all** capabilities and adds back exactly the ones
  reviewed for it (:data:`_CAPABILITIES`), and none can gain privileges
  (``no-new-privileges``);
* the API and the web server -- which write to their volumes only -- run on
  a read-only file system with ``/tmp`` in memory;
* every service writes its log through ``json-file`` with a size limit, so
  that requests from outside cannot fill the disk;
* a service nobody reviewed fails the check (a new one has to be classified
  here), and so does a container with host access.

And for the folder the backup scheduler shares with the API: it carries the
sticky bit, so the API can drop its trigger file there but can neither replace
nor remove the list of backups the scheduler publishes.

Checked as text and with ``sh`` (no Docker in the test environment).
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

yaml = pytest.importorskip("yaml")

_REPO = Path(__file__).resolve().parents[2]
_DEPLOY = _REPO / "deploy"
_COMPOSE = _DEPLOY / "docker-compose.full.yml"
_ENV_EXAMPLE = _DEPLOY / ".env.example"
_BACKUP = _DEPLOY / "backup"
_HELM_BACKUP = _DEPLOY / "helm" / "files" / "backup"
_LIB = _BACKUP / "lib.sh"
_SCHEDULER = _BACKUP / "run-scheduler.sh"

pytestmark = pytest.mark.skipif(not _COMPOSE.is_file(), reason="no deploy/")
_needs_sh = pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh")

#: The capabilities each service gets back after ``cap_drop: [ALL]``, and why.
#:
#: * ``postgres``: the start script of the image runs as root, takes over a
#:   fresh data volume (``CHOWN``, ``FOWNER``), has to look into an existing
#:   one that belongs to the database user (``DAC_OVERRIDE``) and then
#:   switches to that user (``SETUID``, ``SETGID``). The database itself runs
#:   without any.
#: * ``api``: runs as an unprivileged user and needs none.
#: * ``web``: binds ports 80 and 443 (``NET_BIND_SERVICE``).
#: * ``backup``: the file rights root had there before -- reading and writing
#:   the backup volume whatever owns its files (``DAC_OVERRIDE``), and what an
#:   operator's own copy command may do to its target (``CHOWN``,
#:   ``FOWNER``). No network, identity or device capability.
_CAPABILITIES: dict[str, set[str]] = {
    "postgres": {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"},
    "api": set(),
    "web": {"NET_BIND_SERVICE"},
    "backup": {"CHOWN", "DAC_OVERRIDE", "FOWNER"},
}

#: Services whose root file system is read-only (with ``/tmp`` in memory):
#: the API writes nothing but its trigger file on a volume, the web server
#: nothing but certificates and state on its two volumes. The database and
#: the backup scheduler write to their container (socket, temporary dumps).
_READ_ONLY = {"api", "web"}

#: The log limits every service carries: the operator's values from
#: ``deploy/.env`` with these defaults.
_LOG_OPTIONS = {
    "max-size": "${PROCWORKS_LOG_MAX_SIZE:-10m}",
    "max-file": "${PROCWORKS_LOG_MAX_FILES:-5}",
}


def _compose() -> dict[str, Any]:
    """The parsed Compose file (anchors and merge keys resolved by the YAML
    loader, as Compose itself reads them)."""

    data = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def hardening_problems(compose: dict[str, Any]) -> list[str]:
    """Why a stack definition does not start its containers with least rights.

    Args:
        compose: a parsed Compose file.

    Returns:
        One sentence per problem, each beginning with the service name; empty
        when every service

        * is known to :data:`_CAPABILITIES` (an unreviewed service is a
          problem of its own),
        * carries ``no-new-privileges:true`` in ``security_opt``,
        * drops exactly ``ALL`` and adds back exactly its reviewed set,
        * asks for no host access (``privileged``, host network/PID/IPC, the
          Docker socket, added devices),
        * is read-only with ``/tmp`` as ``tmpfs`` where :data:`_READ_ONLY`
          says so,
        * logs through ``json-file`` with :data:`_LOG_OPTIONS`.
    """

    problems: list[str] = []
    services = compose.get("services") or {}
    for name, service in services.items():
        if name not in _CAPABILITIES:
            problems.append(f"{name}: no reviewed capability set for this service")
            continue
        if "no-new-privileges:true" not in (service.get("security_opt") or []):
            problems.append(f"{name}: may gain new privileges (no-new-privileges missing)")
        if service.get("cap_drop") != ["ALL"]:
            problems.append(f"{name}: does not drop all capabilities")
        added = set(service.get("cap_add") or [])
        if added != _CAPABILITIES[name]:
            unexpected = ", ".join(sorted(added - _CAPABILITIES[name])) or "-"
            missing = ", ".join(sorted(_CAPABILITIES[name] - added)) or "-"
            problems.append(
                f"{name}: capabilities differ from the reviewed set "
                f"(unexpected: {unexpected}; missing: {missing})"
            )
        for key in ("privileged", "devices", "cap_add_all"):
            if service.get(key):
                problems.append(f"{name}: asks for host access ({key})")
        for key in ("network_mode", "pid", "ipc", "userns_mode"):
            if service.get(key) == "host":
                problems.append(f"{name}: asks for host access ({key}: host)")
        if any("docker.sock" in str(volume) for volume in service.get("volumes") or []):
            problems.append(f"{name}: asks for host access (Docker socket)")
        if name in _READ_ONLY:
            if service.get("read_only") is not True:
                problems.append(f"{name}: root file system is writable")
            if "/tmp" not in (service.get("tmpfs") or []):
                problems.append(f"{name}: no /tmp in memory for the read-only file system")
        logging = service.get("logging") or {}
        if logging.get("driver") != "json-file":
            problems.append(f"{name}: log driver is not json-file")
        if (logging.get("options") or {}) != _LOG_OPTIONS:
            problems.append(f"{name}: log is not limited in size")
    for name in _CAPABILITIES:
        if name not in services:
            problems.append(f"{name}: service is missing from the stack")
    return problems


def test_every_container_starts_with_least_rights() -> None:
    assert hardening_problems(_compose()) == []


def _changed(service: str, **keys: Any) -> dict[str, Any]:
    """The shipped stack with ``keys`` set on ``service`` (``None`` removes a
    key) -- the starting point of the negative cases."""

    compose = copy.deepcopy(_compose())
    for key, value in keys.items():
        if value is None:
            compose["services"][service].pop(key, None)
        else:
            compose["services"][service][key] = value
    return compose


@pytest.mark.parametrize(
    ("service", "keys", "reason"),
    [
        ("web", {"security_opt": None},
         "web: may gain new privileges (no-new-privileges missing)"),
        ("web", {"security_opt": ["seccomp:unconfined"]},
         "web: may gain new privileges (no-new-privileges missing)"),
        ("backup", {"cap_drop": None}, "backup: does not drop all capabilities"),
        ("backup", {"cap_drop": ["NET_RAW"]}, "backup: does not drop all capabilities"),
        ("api", {"cap_add": ["SYS_ADMIN"]},
         "api: capabilities differ from the reviewed set (unexpected: SYS_ADMIN; missing: -)"),
        ("web", {"cap_add": None},
         "web: capabilities differ from the reviewed set "
         "(unexpected: -; missing: NET_BIND_SERVICE)"),
        ("postgres", {"cap_add": [*sorted(_CAPABILITIES["postgres"]), "NET_RAW"]},
         "postgres: capabilities differ from the reviewed set (unexpected: NET_RAW; missing: -)"),
        ("backup", {"privileged": True}, "backup: asks for host access (privileged)"),
        ("web", {"network_mode": "host"}, "web: asks for host access (network_mode: host)"),
        ("api", {"pid": "host"}, "api: asks for host access (pid: host)"),
        ("backup", {"volumes": ["/var/run/docker.sock:/var/run/docker.sock"]},
         "backup: asks for host access (Docker socket)"),
        ("api", {"read_only": None}, "api: root file system is writable"),
        ("api", {"tmpfs": None}, "api: no /tmp in memory for the read-only file system"),
        ("postgres", {"logging": {"driver": "journald", "options": dict(_LOG_OPTIONS)}},
         "postgres: log driver is not json-file"),
        ("api", {"logging": {"driver": "json-file"}}, "api: log is not limited in size"),
        ("web", {"logging": {"driver": "json-file", "options": {"max-size": "10m"}}},
         "web: log is not limited in size"),
    ],
)
def test_the_check_names_the_right_that_is_too_wide(
    service: str, keys: dict[str, Any], reason: str
) -> None:
    assert hardening_problems(_changed(service, **keys)) == [reason]


def test_an_unreviewed_service_is_a_problem_of_its_own() -> None:
    compose = copy.deepcopy(_compose())
    compose["services"]["sidecar"] = {"image": "busybox"}

    assert hardening_problems(compose) == [
        "sidecar: no reviewed capability set for this service"
    ]


def test_a_service_that_vanished_is_named() -> None:
    compose = copy.deepcopy(_compose())
    del compose["services"]["backup"]

    assert hardening_problems(compose) == ["backup: service is missing from the stack"]


def test_the_log_limits_are_operator_settings_with_a_default() -> None:
    """Both limits come from ``deploy/.env`` and are described there; without
    a value the default keeps 5 files of 10 MB per container."""

    template = _ENV_EXAMPLE.read_text(encoding="utf-8")

    assert "# PROCWORKS_LOG_MAX_SIZE=10m" in template
    assert "# PROCWORKS_LOG_MAX_FILES=5" in template


def test_the_web_server_keeps_its_own_authority_out_of_the_container() -> None:
    """With an internal certificate (``localhost``) Caddy would write its
    authority into the trust store of its container -- which the read-only
    file system refuses, as an error in the log at every start. The global
    option switches the attempt off; it must stand in the global block (the
    first one), not in the site."""

    caddyfile = (_DEPLOY / "Caddyfile").read_text(encoding="utf-8")
    start = caddyfile.index("\n{\n")
    global_block = caddyfile[start: caddyfile.index("\n}\n", start)]

    assert re.search(r"(?m)^\tskip_install_trust$", global_block)


# --- the folder shared by the backup scheduler and the API ------------------


def _sh(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run ``script`` in ``sh`` with the backup library loaded.

    Args:
        script: shell text executed after sourcing ``lib.sh``.
        env: variables added to the environment of the test process.

    Returns:
        The finished process (never raises for a non-zero status).
    """

    return subprocess.run(  # noqa: S603 - fixed arguments, files of this test
        ["sh", "-c", f'set -eu; . "{_LIB}"; {script}'],
        capture_output=True, text=True, check=False, timeout=30,
        env={**os.environ, **env},
    )


@_needs_sh
def test_the_shared_folder_gets_the_sticky_bit(tmp_path: Path) -> None:
    """Writable for the API (another user), but a file in it can only be
    removed or replaced by its owner -- so the published list stays the
    scheduler's."""

    control = tmp_path / "control"

    result = _sh("prepare_control_dir", {"BACKUP_CONTROL_DIR": str(control),
                                           "BACKUP_DIR": str(tmp_path / "backups")})

    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(control.stat().st_mode) == 0o1777


@_needs_sh
def test_an_existing_shared_folder_gets_the_sticky_bit_and_keeps_its_files(
    tmp_path: Path,
) -> None:
    control = tmp_path / "control"
    control.mkdir()
    control.chmod(0o777)
    (control / "backups-index.json").write_text("{}", encoding="utf-8")

    result = _sh("prepare_control_dir", {"BACKUP_CONTROL_DIR": str(control),
                                           "BACKUP_DIR": str(tmp_path / "backups")})

    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(control.stat().st_mode) == 0o1777
    assert (control / "backups-index.json").read_text(encoding="utf-8") == "{}"


@_needs_sh
def test_without_a_shared_folder_nothing_is_prepared(tmp_path: Path) -> None:
    """Kubernetes has no such folder: the call is a no-op and no stray
    directory appears."""

    result = _sh("prepare_control_dir; echo done",
                 {"BACKUP_CONTROL_DIR": "", "BACKUP_DIR": str(tmp_path / "backups")})

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("done")
    assert list(tmp_path.iterdir()) == []


@_needs_sh
def test_the_list_of_backups_is_written_inside_the_shared_folder(tmp_path: Path) -> None:
    """The list is prepared next to its final place and renamed -- one step
    on one file system, so the API never reads half a list and nothing can be
    slipped in between. A temporary file elsewhere would be copied across
    file systems instead. ``mktemp`` is wrapped here to see where the
    temporary file is asked for."""

    real_mktemp = shutil.which("mktemp")
    if real_mktemp is None:
        pytest.skip("no mktemp")
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "procworks-2026-12-01T02-00.dump").write_text("dump", encoding="utf-8")
    manifest = {"file": "procworks-2026-12-01T02-00.dump", "sha256": "ab" * 32}
    (backups / "procworks-2026-12-01T02-00.manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    control = tmp_path / "control"
    control.mkdir()
    wrapped = tmp_path / "bin"
    wrapped.mkdir()
    calls = tmp_path / "mktemp-calls.txt"
    (wrapped / "mktemp").write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{calls}"\nexec "{real_mktemp}" "$@"\n',
        encoding="utf-8",
    )
    (wrapped / "mktemp").chmod(0o755)

    result = _sh("publish_index", {
        "BACKUP_CONTROL_DIR": str(control),
        "BACKUP_DIR": str(backups),
        "PATH": f"{wrapped}{os.pathsep}{os.environ.get('PATH', '')}",
    })

    assert result.returncode == 0, result.stderr
    asked_for = calls.read_text(encoding="utf-8").splitlines()
    assert asked_for and all(call.startswith(f"{control}/.") for call in asked_for), asked_for
    assert [path.name for path in control.iterdir()] == ["backups-index.json"]
    index = control / "backups-index.json"
    assert stat.S_IMODE(index.stat().st_mode) == 0o644
    assert json.loads(index.read_text(encoding="utf-8"))["backups"] == [manifest]


@_needs_sh
def test_a_shared_folder_that_cannot_be_written_does_not_fail_the_backup(tmp_path: Path) -> None:
    """Publishing the list is the last step of a backup: a folder that is not
    writable is reported, the finished backup stays a success."""

    backups = tmp_path / "backups"
    backups.mkdir()
    control = tmp_path / "control"
    control.mkdir()
    control.chmod(0o555)
    if os.access(control, os.W_OK):  # running as root: the folder stays writable
        pytest.skip("cannot make a folder unwritable for this user")
    try:
        result = _sh("publish_index; echo after",
                     {"BACKUP_CONTROL_DIR": str(control), "BACKUP_DIR": str(backups)})
    finally:
        control.chmod(0o755)

    assert result.returncode == 0, result.stderr
    assert "cannot write to control dir" in result.stdout
    assert result.stdout.strip().endswith("after")
    assert list(control.iterdir()) == []


def world_writable_modes(script: str) -> list[str]:
    """The ``chmod`` calls of a shell script that open a path to everybody
    without the sticky bit (``777``, ``0777``, ``a+w``, ``o+w`` ...).

    Args:
        script: text of a shell script.

    Returns:
        The offending commands as ``chmod <mode>``, comments left out. A
        numeric mode counts when "others" may write and the sticky bit is
        not set (``1777`` is fine, ``2777`` is not); a symbolic one when it
        adds ``w`` for others or for everybody without adding ``t``.
    """

    found = []
    for line in script.splitlines():
        code = line.split("#", 1)[0]
        for mode in re.findall(r"chmod\s+(?:-\S+\s+)*(\S+)", code):
            numeric = re.fullmatch(r"([0-7])?[0-7][0-7]([0-7])", mode)
            symbolic = re.fullmatch(r"([ugoa]*)\+([rwxXst]+)", mode)
            if numeric is not None:
                special, others = int(numeric.group(1) or 0), int(numeric.group(2))
                open_to_all = bool(others & 2) and not special & 1
            elif symbolic is not None:
                who, rights = symbolic.groups()
                open_to_all = (
                    "w" in rights and "t" not in rights and (not who or "o" in who or "a" in who)
                )
            else:
                open_to_all = False
            if open_to_all:
                found.append(f"chmod {mode}")
    return found


def test_no_backup_script_opens_a_path_to_everybody() -> None:
    scripts = sorted(_BACKUP.glob("*.sh")) + sorted(_HELM_BACKUP.glob("*.sh"))
    assert scripts
    for script in scripts:
        assert world_writable_modes(script.read_text(encoding="utf-8")) == [], script


@pytest.mark.parametrize(
    ("line", "found"),
    [
        ('chmod 0777 "$BACKUP_CONTROL_DIR" 2>/dev/null || true', ["chmod 0777"]),
        ("chmod 777 /control", ["chmod 777"]),
        ("chmod -R 0666 /backups", ["chmod 0666"]),
        ("chmod a+w /control", ["chmod a+w"]),
        ("chmod o+rw /control", ["chmod o+rw"]),
        ("chmod +w /control", ["chmod +w"]),
        ("chmod 2777 /control", ["chmod 2777"]),
        ('chmod 1777 "$BACKUP_CONTROL_DIR"', []),
        ("chmod a+wt /control", []),
        ('chmod 700 "$BACKUP_DIR"', []),
        ("chmod 0644 index.json", []),
        ("chmod u+w file", []),
        ("# chmod 0777 was the mode until 2026", []),
    ],
)
def test_the_mode_check_tells_open_from_sticky(line: str, found: list[str]) -> None:
    assert world_writable_modes(line) == found


def test_the_scheduler_prepares_the_shared_folder_through_the_library() -> None:
    script = _SCHEDULER.read_text(encoding="utf-8")

    assert re.search(r"(?m)^\s*prepare_control_dir\s*$", script)
    assert "chmod" not in "\n".join(
        line.split("#", 1)[0] for line in script.splitlines()
    )
