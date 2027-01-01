# SPDX-License-Identifier: BUSL-1.1
"""Where and how the delivered files start the web server ``uvicorn``.

Shared by the tests about the *head* of a request (request line and header
fields). The assurance they check: **every delivered start of the server
bounds the head of a request to** :data:`HEAD_LIMIT` **bytes**. Nothing in the
application can do that -- the head is read before the application is asked --
so it depends on two switches of the start command:

* ``--http h11``: the HTTP parser that knows such a bound (uvicorn picks
  another one by itself when it is installed), and
* ``--h11-max-incomplete-event-size``: the bound in bytes.

The start command is *read* from the files here, never repeated in a test.

Not a test module itself -- imported flat (``from server_start import ...``),
like the other helpers in this directory.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import uvicorn

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Bytes the head of a request may take. Room for a company login: a bearer
#: token of 20 KiB plus as much in cookies uses less than two thirds of it.
HEAD_LIMIT = 64 * 1024

#: The two switches that together make the bound.
PARSER = "--http"
LIMIT = "--h11-max-incomplete-event-size"

#: Options of the uvicorn command that take no value (``--reload`` ...), asked
#: from the installed uvicorn itself.
_FLAGS = frozenset(
    name
    for option in uvicorn.main.params
    if getattr(option, "is_flag", False)
    for name in (*option.opts, *option.secondary_opts)
)

#: ``package.module:attribute`` -- the application a uvicorn command names.
_APPLICATION = re.compile(r"[A-Za-z_][\w.]*:[A-Za-z_][\w.]*")

#: Files that can contain or replace the start command of a container or
#: service: image recipes, Compose, Helm, platform configuration, scripts.
_START_SUFFIXES = frozenset(
    {".dockerfile", ".sh", ".yml", ".yaml", ".tpl", ".toml", ".service", ".ps1", ".bat", ".cmd"}
)


@dataclass(frozen=True)
class ServerStart:
    """One place where a file starts uvicorn.

    :ivar place: ``<file>:<line>`` of the word ``uvicorn``.
    :ivar application: the application named there (``module:attribute``), ""
        when the command cannot be read (a variable, another way of starting).
    :ivar options: the options in file order, a flag with ``None``. When an
        option is given twice the last one counts, as for uvicorn itself.
    """

    place: str
    application: str = ""
    options: dict[str, str | None] = field(default_factory=dict)

    def command(self, application: str, port: int) -> list[str]:
        """The arguments of the same start for a test on this machine.

        :param application: application to serve instead of the named one.
        :param port: port on 127.0.0.1 to listen on instead of the named one.
        :returns: the arguments after ``uvicorn``; every option except host
            and port exactly as the file gives it.
        """

        arguments = [application, "--host", "127.0.0.1", "--port", str(port)]
        for name, value in self.options.items():
            if name not in ("--host", "--port"):
                arguments += [name] if value is None else [name, value]
        return arguments


def _words(text: str) -> Iterator[tuple[int, str]]:
    """Split a file into its words, whatever notation the command uses.

    The JSON form of a Dockerfile (``["uvicorn", "app:app"]``), a shell line
    and a YAML list with one word per line all yield the same words. Lines
    that are a comment as a whole are skipped.

    :param text: text of the file.
    :returns: pairs of line number (from 1) and word.
    """

    for number, line in enumerate(text.splitlines(), start=1):
        if line.lstrip().startswith("#"):
            continue
        for raw in re.split(r"[\s,;&|()\"'`]+", line):
            word = raw.lstrip("[").rstrip("]")
            if word and word not in ("-", "\\"):
                yield number, word


def server_starts(name: str, text: str) -> list[ServerStart]:
    """List every start of uvicorn in one file.

    :param name: path of the file, used for :attr:`ServerStart.place`.
    :param text: text of the file.
    :returns: one entry per word ``uvicorn`` outside a comment line (also with
        a path in front, after ``python -m`` or as a module such as
        ``uvicorn.workers...``). A mention that names no application yields an
        entry with an empty ``application`` instead of being skipped: a start
        nobody can read must not pass as "no start".
    """

    words = list(_words(text))
    starts = []
    for position, (number, word) in enumerate(words):
        if not re.fullmatch(r"(?:.*/)?uvicorn(?:\.\w[\w.]*)?", word):
            continue
        application = ""
        options: dict[str, str | None] = {}
        rest = [following for _, following in words[position + 1 :]]
        while rest:
            current = rest.pop(0)
            if current.startswith("--"):
                option, equals, value = current.partition("=")
                if equals:
                    options[option] = value
                elif option in _FLAGS or not rest:
                    options[option] = None
                else:
                    options[option] = rest.pop(0)
            elif not application and _APPLICATION.fullmatch(current):
                application = current
            else:
                break
        starts.append(ServerStart(f"{name}:{number}", application, options))
    return starts


def head_limit_problems(name: str, text: str) -> list[str]:
    """List every start of the server in one file that leaves the head unbounded.

    :param name: path of the file, used in the messages.
    :param text: text of the file.
    :returns: one message per missing switch, ``<file>:<line>: ...``; empty
        when the file starts no server or bounds every start by exactly
        :data:`HEAD_LIMIT` (one number everywhere -- it is documented).
    """

    problems = []
    for start in server_starts(name, text):
        if not start.application:
            problems.append(f"{start.place}: this start of uvicorn cannot be read")
            continue
        if start.options.get(PARSER) != "h11":
            problems.append(f"{start.place}: the bounding HTTP parser is not set ({PARSER} h11)")
        if start.options.get(LIMIT) != str(HEAD_LIMIT):
            problems.append(f"{start.place}: the head is not bounded ({LIMIT} {HEAD_LIMIT})")
    return problems


def start_files(root: Path = REPO_ROOT) -> list[Path]:
    """List the delivered files that can start or restart a server.

    :param root: root of the checkout.
    :returns: every file below ``core/``, ``web/`` and ``deploy/`` that is an
        image recipe, a Compose, Helm or platform file or a script -- found by
        its name, so a new one is looked at without being registered.
        ``pyproject.toml`` (names uvicorn as a dependency), the tests and
        hidden directories (virtual environments) are left out.
    """

    found = []
    for area in ("core", "web", "deploy"):
        for directory, below, files in os.walk(root / area):
            below[:] = sorted(
                d for d in below if not d.startswith(".") and d not in ("tests", "node_modules")
            )
            found += [
                Path(directory) / file
                for file in sorted(files)
                if file != "pyproject.toml"
                and (
                    file.startswith(("Dockerfile", "Procfile"))
                    or Path(file).suffix.lower() in _START_SUFFIXES
                )
            ]
    return found


def delivered_starts(root: Path = REPO_ROOT) -> list[ServerStart]:
    """Every start of the server in the delivered files (see :func:`start_files`)."""

    return [
        start
        for path in start_files(root)
        for start in server_starts(
            path.relative_to(root).as_posix(), path.read_text(encoding="utf-8")
        )
    ]


def api_image_start() -> ServerStart:
    """The start command of the API image (``core/Dockerfile``)."""

    path = REPO_ROOT / "core" / "Dockerfile"
    (start,) = server_starts("core/Dockerfile", path.read_text(encoding="utf-8"))
    return start
