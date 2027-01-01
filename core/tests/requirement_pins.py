# SPDX-License-Identifier: BUSL-1.1
"""Reading requirement files that pin exact versions, with or without hashes.

Shared by the guards over the pinned dependency files. A requirement may span
several physical lines (pip's ``\\`` continuation), which is how hashes are
usually written::

    idna==3.20 \\
        --hash=sha256:<64 hex digits> \\
        --hash=sha256:<64 hex digits>

Not a test module itself -- imported flat (``from requirement_pins import ...``),
like the other helpers in this directory.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: ``name==version`` at the start of a requirement; the rest are its options.
_PIN = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9.+!-]+)(?=\s|$)")
#: One ``--hash=sha256:<digest>`` option with a complete SHA-256 digest.
_SHA256 = re.compile(r"--hash=sha256:([0-9a-f]{64})(?=\s|$)")


@dataclass(frozen=True)
class Requirement:
    """One logical requirement of a requirements file.

    :ivar line: number of its first physical line (starting at 1).
    :ivar text: the whole requirement with continuations joined by one space.
    :ivar name: PEP 503 normalized distribution name, ``""`` if the entry is
        not an exact pin (a range, an option line such as ``-r other.txt``).
    :ivar version: the pinned version, ``""`` if the entry is not an exact pin.
    :ivar hashes: the SHA-256 digests given for it, in file order.
    """

    line: int
    text: str
    name: str
    version: str
    hashes: tuple[str, ...]


def normalize(name: str) -> str:
    """Return the PEP 503 normalized form of a distribution name.

    ``PyYAML``, ``pyyaml`` and ``py_yaml`` name the same distribution; a frozen
    environment, a compiled lock file and ``pyproject.toml`` each spell it their
    own way.

    :param name: a distribution name as written anywhere.
    :returns: lower-case name with runs of ``-``, ``_`` and ``.`` folded to ``-``.
    """

    return re.sub(r"[-_.]+", "-", name).lower()


def parse_requirements(text: str) -> list[Requirement]:
    """Split the text of a requirements file into its logical requirements.

    Blank lines and comment lines are skipped, also between the continuation
    lines of one requirement (a tool may write ``# via ...`` there). A trailing
    ``# comment`` on a line is dropped. Nothing is rejected here: an entry that
    is not an exact pin comes back with an empty ``name``, so that the caller
    decides whether that is a problem.

    :param text: full text of a requirements file.
    :returns: the requirements in file order.
    """

    found: list[Requirement] = []
    pending: list[str] = []
    start = 0
    for number, raw in enumerate(text.splitlines(), start=1):
        line = re.sub(r"(^|\s)#.*$", "", raw).strip()
        if not line:
            continue
        if not pending:
            start = number
        continued = line.endswith("\\")
        pending.append(line.removesuffix("\\").strip())
        if continued:
            continue
        found.append(_requirement(start, " ".join(part for part in pending if part)))
        pending = []
    if pending:
        found.append(_requirement(start, " ".join(part for part in pending if part)))
    return found


def _requirement(line: int, text: str) -> Requirement:
    """Build a :class:`Requirement` from one joined logical line.

    :param line: number of the first physical line.
    :param text: the logical line, continuations already joined.
    :returns: the parsed requirement; ``name``/``version`` stay empty when the
        text does not start with ``name==version``.
    """

    pin = _PIN.match(text)
    return Requirement(
        line=line,
        text=text,
        name=normalize(pin.group(1)) if pin else "",
        version=pin.group(2) if pin else "",
        hashes=tuple(_SHA256.findall(text)),
    )


def hash_pin_problems(name: str, text: str) -> list[str]:
    """List every entry of a requirements file whose content is not fixed.

    The assurance behind it: an install from this file takes only files whose
    checksum is written down. So every entry must be ``name==version`` with at
    least one complete ``--hash=sha256:`` digest and no other kind of hash; a
    file without any entry is a problem too (a guard over an empty file would
    pass for nothing).

    :param name: file name used in the messages.
    :param text: full text of the requirements file.
    :returns: one message per problem as ``<file>:<line>: ...``; empty when
        every entry is pinned and hashed.
    """

    requirements = parse_requirements(text)
    if not requirements:
        return [f"{name}: no requirement found"]
    problems = []
    for requirement in requirements:
        where = f"{name}:{requirement.line}"
        if not requirement.name:
            problems.append(f"{where}: not an exact pin: {requirement.text.split()[0]}")
        elif not requirement.hashes:
            problems.append(f"{where}: {requirement.name} has no sha256 hash")
        elif requirement.text.count("--hash=") != len(requirement.hashes):
            problems.append(f"{where}: {requirement.name} has a hash that is not a full sha256")
    return problems
