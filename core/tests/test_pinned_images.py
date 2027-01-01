# SPDX-License-Identifier: BUSL-1.1
"""Which PostgreSQL build an installation runs is written down, not looked up.

The bundled stack, the backup image and the Helm chart name the PostgreSQL
image by tag **and** digest: the same build everywhere, on every platform, and
a new one only with a new version of ProcWorks. Pinned here:

* every image that is not one of our own release images carries a digest,
* all places name the same PostgreSQL image,
* it stays PostgreSQL 16 -- the data volume of an existing installation can
  only be read by the major version that wrote it,
* the update steps of the guides rebuild the backup image. It is built on the
  server, so neither ``pull`` nor ``up -d`` replaces an existing one,
* that build fetches the pending security updates, anew for every version, and
  leaves out what a backup never uses.

Our own images are named by version; the release workflow builds, scans and
publishes them. Whether a digest exists is checked when it is changed (the
internal notes describe how), not here -- the tests use no network.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from operator_guides import installation_guide, quick_start

_REPO = Path(__file__).resolve().parents[2]
_COMPOSE = _REPO / "deploy" / "docker-compose.full.yml"
_BACKUP_DOCKERFILE = _REPO / "deploy" / "backup" / "Dockerfile"
_VALUES = _REPO / "deploy" / "helm" / "values.yaml"
_DEV_COMPOSE = _REPO / "core" / "deploy" / "docker-compose.yml"

#: Every delivered file that names a foreign image.
_FILES = (_COMPOSE, _BACKUP_DOCKERFILE, _VALUES, _DEV_COMPOSE)

pytestmark = pytest.mark.skipif(not _COMPOSE.is_file(), reason="no deploy/")

_OWN_IMAGE = re.compile(r"ghcr\.io/tobiashaecker/procworks-")
_PINNED = re.compile(r"[a-z0-9./-]+:[A-Za-z0-9_.-]+@sha256:[0-9a-f]{64}")


def image_references(text: str) -> list[str]:
    """The images a Compose file, a values file or a Dockerfile names.

    Args:
        text: content of the file.

    Returns:
        The value of every ``image: <name>`` and ``FROM <name>`` line, in
        order, without quotes and without a trailing comment. Comment lines
        do not count, nor does a key ``image:`` that opens a block.
    """

    return re.findall(r"(?m)^\s*(?:image:|FROM)[ \t]+[\"']?([^\s\"'#]+)", text)


def pin_problems(files: dict[str, str]) -> list[str]:
    """Why the foreign images of an installation are not one fixed set.

    Args:
        files: file name -> content.

    Returns:
        One sentence per problem: a file that names no image at all (then the
        reader above no longer fits), a foreign image without tag and digest,
        a PostgreSQL image of another major version than 16, and PostgreSQL
        images that differ between the files.
    """

    problems = []
    databases = set()
    for name, text in files.items():
        references = image_references(text)
        if not references:
            problems.append(f"{name}: names no image")
        for reference in references:
            if _OWN_IMAGE.match(reference):
                continue
            if not _PINNED.fullmatch(reference):
                problems.append(f"{name}: {reference} is not pinned by tag and digest")
            if reference.startswith("postgres:"):
                databases.add(reference)
                if not reference.startswith("postgres:16-"):
                    problems.append(f"{name}: {reference} is not PostgreSQL 16")
    if len(databases) > 1:
        problems.append("the files name different PostgreSQL images")
    return problems


def _delivered() -> dict[str, str]:
    """Name -> content of every file of :data:`_FILES` in this checkout."""

    return {
        path.relative_to(_REPO).as_posix(): path.read_text(encoding="utf-8")
        for path in _FILES
        if path.is_file()
    }


def test_every_foreign_image_of_an_installation_is_pinned() -> None:
    files = _delivered()

    assert len(files) == len(_FILES)
    assert pin_problems(files) == []


_A = "postgres:16-alpine@sha256:" + "a" * 64
_B = "postgres:16-alpine@sha256:" + "b" * 64


@pytest.mark.parametrize(
    ("files", "problems"),
    [
        ({"a.yml": "    image: postgres:16-alpine\n"},
         ["a.yml: postgres:16-alpine is not pinned by tag and digest"]),
        # a digest alone does not tell a reader which version it is
        ({"a.yml": f"    image: postgres@sha256:{'a' * 64}\n"},
         [f"a.yml: postgres@sha256:{'a' * 64} is not pinned by tag and digest"]),
        ({"a.yml": f"  image: {_A}\n", "Dockerfile": f"FROM {_B}\n"},
         ["the files name different PostgreSQL images"]),
        ({"a.yml": f"  image: {_A.replace(':16-', ':17-')}\n"},
         [f"a.yml: {_A.replace(':16-', ':17-')} is not PostgreSQL 16"]),
        ({"a.yml": "# image: postgres:16-alpine\nimage:\n  registry: ghcr.io\n"},
         ["a.yml: names no image"]),
    ],
)
def test_the_check_names_what_is_not_fixed(files: dict[str, str], problems: list[str]) -> None:
    assert pin_problems(files) == problems


def test_our_own_images_are_named_by_version() -> None:
    assert pin_problems({
        "a.yml": '  image: "ghcr.io/tobiashaecker/procworks-api:${PROCWORKS_VERSION:-1.0.0}"\n'
                 f"  image: {_A}   # comment\n",
    }) == []


def update_steps(guide: str) -> list[list[str]]:
    """The Compose subcommands of every update recipe in a guide.

    Args:
        guide: text of the guide.

    Returns:
        For each code block that moves the checkout to a new version
        (``git reset --hard``), what follows ``docker-compose.full.yml`` in
        its Compose commands, in order (``["pull", "build backup", "up -d"]``).
    """

    blocks = re.findall(r"```\w*\r?\n(.*?)```", guide, flags=re.DOTALL)
    return [
        re.findall(r"docker compose -f deploy/docker-compose\.full\.yml +(.+?)\s*$", block, re.M)
        for block in blocks
        if "git reset --hard" in block
    ]


@pytest.mark.parametrize("guide", [quick_start(), installation_guide()], ids=lambda p: p.name)
def test_an_update_also_renews_the_backup_image(guide: Path) -> None:
    if not guide.is_file():
        pytest.skip(f"{guide.name} not present")

    assert update_steps(guide.read_text(encoding="utf-8")) == [["pull", "build backup", "up -d"]]


def test_the_update_steps_are_read_from_the_recipe_only() -> None:
    compose = "docker compose -f deploy/docker-compose.full.yml"
    text = f"```bash\n{compose} down\n```\n```bash\ngit reset --hard x\n{compose} pull\n```\n"

    assert update_steps(text) == [["pull"]]


def backup_image_problems(dockerfile: str, scripts: str) -> list[str]:
    """Why the backup image carries more, or older, software than it needs.

    Args:
        dockerfile: text of ``deploy/backup/Dockerfile``.
        scripts: text of all scripts that run in the image.

    Returns:
        One sentence per problem: no operating system updates, updates that a
        new version of ProcWorks would not fetch again (Docker reuses the layer
        unless the version is an input of the step), the server's start tool
        still in the image, and a script that would need that tool.
    """

    lines = [line.strip() for line in dockerfile.splitlines()]
    problems = []
    updates = [i for i, line in enumerate(lines) if re.match(r"RUN apk\b.*\bupgrade\b", line)]
    version = [i for i, line in enumerate(lines) if line.startswith("ARG PROCWORKS_VERSION")]
    if not updates:
        problems.append("no operating system security updates")
    elif not version or version[0] > updates[0]:
        problems.append("the updates are not fetched again for a new version")
    if not any(re.match(r"RUN rm -f /usr/local/bin/gosu\b", line) for line in lines):
        problems.append("the start tool of the database server stays in the image")
    if re.search(r"^[^#\n]*\b(?:gosu|docker-entrypoint\.sh)\b", scripts, re.MULTILINE):
        problems.append("a script needs the start tool of the database server")
    return problems


def _backup_scripts() -> str:
    """The text of every script that runs in the backup image."""

    scripts = sorted(_BACKUP_DOCKERFILE.parent.glob("*.sh"))
    assert len(scripts) >= 5, scripts
    return "\n".join(path.read_text(encoding="utf-8") for path in scripts)


def test_the_backup_image_is_up_to_date_and_carries_no_server_start() -> None:
    text = _BACKUP_DOCKERFILE.read_text(encoding="utf-8")

    assert backup_image_problems(text, _backup_scripts()) == []


@pytest.mark.parametrize(
    ("old", "new", "script", "problem"),
    [
        ("RUN apk --no-cache -U upgrade\n", "", "", "no operating system security updates"),
        ("ARG PROCWORKS_VERSION=unset\n", "", "",
         "the updates are not fetched again for a new version"),
        ("RUN rm -f /usr/local/bin/gosu\n", "", "",
         "the start tool of the database server stays in the image"),
        ("", "", "# comment about gosu\nexec gosu postgres sh\n",
         "a script needs the start tool of the database server"),
    ],
)
def test_the_backup_image_check_names_the_problem(
    old: str, new: str, script: str, problem: str
) -> None:
    text = _BACKUP_DOCKERFILE.read_text(encoding="utf-8")
    assert old in text

    assert backup_image_problems(text.replace(old, new, 1), script) == [problem]


def test_a_new_version_builds_the_backup_image_anew() -> None:
    """Compose hands the version to the build -- the one the stack runs."""

    text = _COMPOSE.read_text(encoding="utf-8")
    build = re.search(r"(?ms)^  backup:\n    build:\n(.*?)^    \w", text)
    assert build is not None and "context: ./backup" in build.group(1)
    argument = re.search(r'PROCWORKS_VERSION: "\$\{PROCWORKS_VERSION:-([\d.]+)\}"', build.group(1))
    assert argument is not None, "the build does not depend on the version"
    assert set(re.findall(r"\$\{PROCWORKS_VERSION:-([^}]+)\}", text)) == {argument.group(1)}
