# SPDX-License-Identifier: BUSL-1.1
"""``deploy/.env`` holds passwords: only the operator can read it.

The quick start for macOS and Linux creates the file. Its commands are run here
as they stand in the guide, under the usual ``umask 022`` -- on a fresh
checkout and on one whose file already exists. At no moment is there a password
in a file that others can read. The self-test points out a file created another
way.
"""

from __future__ import annotations

import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from operator_guides import installation_guide, quick_start

pytestmark = [
    pytest.mark.skipif(not quick_start().is_file(), reason="no quick start"),
    pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh"),
]

_SETTING = "PROCWORKS_DB_PASSWORD="


def _commands() -> list[str]:
    """The commands of the quick start (shell part) that touch the file."""

    text = quick_start().read_text(encoding="utf-8")
    blocks = re.findall(r"```bash\n(.*?)```", text, flags=re.S)
    (block,) = [block for block in blocks if "git clone" in block and _SETTING in block]
    return [line for line in block.splitlines()
            if "deploy/.env" in line and not line.lstrip().startswith("#")]


def _mode(path: Path) -> int:
    """The permission bits of a file."""

    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.parametrize("existing", [False, True])
def test_the_quick_start_leaves_a_file_only_the_operator_can_read(
    tmp_path: Path, existing: bool
) -> None:
    (tmp_path / "deploy").mkdir()
    settings = tmp_path / "deploy" / ".env"
    if existing:
        settings.write_text("SITE_ADDRESS=work.example.com\n", encoding="utf-8")
        settings.chmod(0o644)
    tools = tmp_path / "bin"
    tools.mkdir()
    # the password generator, which at the same time looks at the file it is for
    (tools / "openssl").write_text(
        '#!/bin/sh\nls -l deploy/.env | cut -c1-10 > seen\necho 0123456789abcdef\n',
        encoding="utf-8",
    )
    (tools / "openssl").chmod(0o755)

    done = subprocess.run(  # noqa: S603 - commands of a guide of this repository
        ["sh", "-ec", "umask 022; PATH=\"$PWD/bin:$PATH\"\n" + "\n".join(_commands())],
        cwd=tmp_path, capture_output=True, text=True, timeout=30, check=False,
    )

    assert done.returncode == 0, done.stderr
    lines = settings.read_text(encoding="utf-8").splitlines()
    assert lines[-1] == _SETTING + "0123456789abcdef"
    assert lines[:-1] == (["SITE_ADDRESS=work.example.com"] if existing else [])
    assert _mode(settings) == 0o600
    # closed before the password goes in, not only afterwards
    assert (tmp_path / "seen").read_text(encoding="utf-8").strip() == "-rw-------"


def test_the_windows_guide_restricts_the_file_right_after_creating_it() -> None:
    """Below ``C:\\`` a new file is readable for every account of the computer.
    Accounts are given by their fixed identifiers: their names are translated
    on a German Windows."""

    text = installation_guide().read_text(encoding="utf-8")
    section = text.split("### 5.1", 1)[1].split("### 5.2", 1)[0]
    command = re.search(r"(?m)^icacls deploy\\\.env (.*)$", section)

    assert command, "section 5.1 does not restrict deploy\\.env"
    assert section.index("Add-Content") < section.index("icacls deploy")
    assert "/inheritance:r" in command.group(1)
    granted = re.findall(r'"([^"]+):F"', command.group(1))
    assert granted == ["$(whoami)", "*S-1-5-32-544", "*S-1-5-18"]
