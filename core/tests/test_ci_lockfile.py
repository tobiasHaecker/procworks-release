# SPDX-License-Identifier: BUSL-1.1
"""Guards for the pinned CI dependencies (``core/requirements-ci.txt``).

``pyproject.toml`` only states lower bounds. Until 2026-09-25 the CI installed
the newest release of every dependency on each run, so an upstream release
could turn ``main`` red without any change in this repository (SQLAlchemy
2.1.0 did exactly that: ``func.max`` became ``Any`` and ``mypy --strict``
failed). The CI now installs the exact versions from the lock file.

A lock file only helps while it stays complete and actually used. Three ways
to lose that silently, each guarded here:

1. A dependency is added to ``pyproject.toml`` but not to the lock file. With
   ``--no-deps`` the CI would then fail at ``pip check`` -- but only a direct
   dependency is checked there, and an optional ``dev`` tool would simply be
   missing. The guard names the gap before the CI run does.
2. A line loosens to a range (``>=``) -- the file would no longer pin anything.
3. The workflow drops back to ``pip install -e ".[dev]"`` and ignores the file.

Versions are one half, *content* the other: every entry carries the SHA-256
hashes of its release files, here and in the two sister files.
``requirements-image.txt`` lists only the runtime packages of the image,
``requirements-build.txt`` ``pip`` and the build backend. All three are
installed in hash-checking mode, so neither the image build nor a CI job runs
a package whose content is not written down in this repository, and the tests
run on the very files that ship. Guarded here:

4. An entry of any of the three files loses its hash or loosens to a range.
5. A pin there drifts away from the lock file (tested and shipped versions
   would differ again), a test tool slips into the image list, or a runtime
   dependency of ``pyproject.toml`` is missing from it.
6. ``pip`` or the build backend is no longer pinned.
7. A way to run the product that the delivered documentation describes needs a
   package the image does not have. The engine loads some packages only when a
   setting asks for them (the company login with the provider's signing keys,
   the licence check); without them the container would refuse to start with
   exactly the documented settings. So every extra of ``pyproject.toml`` except
   the test tools is part of the image, and so is whatever the code imports.

Text checks only, like the other pipeline guards. The workflow lives outside
``core/`` and is not shipped to the customer repository, so the workflow guard
skips there instead of failing a customer's test run.
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from importlib.metadata import packages_distributions
from pathlib import Path
from typing import Any

import pytest
from packaging.requirements import Requirement
from requirement_pins import hash_pin_problems, normalize, parse_requirements

_CORE = Path(__file__).resolve().parents[1]
_LOCK = _CORE / "requirements-ci.txt"
_IMAGE_PINS = _CORE / "requirements-image.txt"
_BUILD_PINS = _CORE / "requirements-build.txt"
_PYPROJECT = _CORE / "pyproject.toml"
_CI_WORKFLOW = _CORE.parent / ".github" / "workflows" / "ci.yml"

#: Hash-checking mode, wheels only -- how every pinned file is installed.
_HASHED = "--require-hashes --only-binary=:all: -r "

#: A requirement's distribution name, up to the first extra/version/marker.
_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _normalize(name: str) -> str:
    """Return the PEP 503 normalized form of a distribution name.

    ``PyYAML``, ``pyyaml`` and ``py_yaml`` all name the same distribution; pip
    freeze writes whichever spelling the package uses, pyproject another one.

    :param name: a distribution name as written anywhere.
    :returns: lower-case name with runs of ``-``, ``_`` and ``.`` folded to ``-``.
    """

    return re.sub(r"[-_.]+", "-", name).lower()


def _lock_pins() -> dict[str, str]:
    """Parse the lock file into ``{normalized name: version}``.

    Comment and blank lines are skipped. Every other entry must be an exact pin
    ``name==version`` -- anything else fails the calling test with the entry.

    :returns: mapping of normalized distribution name to pinned version.
    """

    pins: dict[str, str] = {}
    for entry in parse_requirements(_LOCK.read_text(encoding="utf-8")):
        assert entry.name, f"requirements-ci.txt: kein exakter Pin: {entry.text!r}"
        pins[entry.name] = entry.version
    return pins


def _declared(requirements: list[str]) -> set[str]:
    """Return the normalized distribution names of pyproject requirement strings.

    :param requirements: entries such as ``"uvicorn[standard]>=0.29"``.
    :returns: the set of bare, normalized names (extras and bounds dropped).
    """

    names = set()
    for requirement in requirements:
        match = _NAME.match(requirement)
        assert match, f"pyproject.toml: unlesbare Abhängigkeit {requirement!r}"
        names.add(_normalize(match.group(1)))
    return names


def test_every_line_is_an_exact_pin() -> None:
    """The lock file pins exact versions and a meaningful number of packages."""

    pins = _lock_pins()
    # Direct plus transitive dependencies; a handful would mean a hand-written
    # list, not a frozen environment.
    assert len(pins) >= 20, pins


def test_lock_covers_runtime_and_dev_dependencies() -> None:
    """Every direct runtime dependency and every extra of pyproject is pinned.

    The ``postgres`` extra (the PostgreSQL driver) belongs in the lock: the
    connection class the API builds on the driver, and the tests of it, are
    type-checked and run only where the driver is installed. Without it they
    are skipped or seen as ``Any`` -- a regression there would pass unnoticed.
    """

    project = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))["project"]
    extras = project["optional-dependencies"]
    wanted = (
        _declared(project["dependencies"])
        | {name for requirements in extras.values() for name in _declared(requirements)}
    )
    # The license-scan job installs this tool at the same pinned version.
    wanted.add("pip-licenses")
    missing = sorted(wanted - _lock_pins().keys())
    assert not missing, (
        f"requirements-ci.txt fehlt {missing} -- neu erzeugen (Rezept im Dateikopf)"
    )


def test_lock_does_not_pin_procworks_itself() -> None:
    """The package under test is installed from the checkout, never from the lock."""

    assert "procworks" not in _lock_pins()


@pytest.mark.skipif(not _CI_WORKFLOW.exists(), reason="CI-Workflow nur im internen Repo")
def test_ci_installs_from_the_lock_file() -> None:
    """Every core job takes its tools from the lock file, in hash-checking mode.

    The test jobs install the lock, then procworks with ``--no-deps`` (so no
    unpinned resolution happens) and run ``pip check``. The license scan takes
    its tool from the same file.
    """

    workflow = _CI_WORKFLOW.read_text(encoding="utf-8")
    assert workflow.count(f"pip install {_HASHED}requirements-ci.txt\n") == 3
    assert "pip install --no-deps --no-build-isolation -e ." in workflow
    assert "pip check" in workflow
    assert '".[dev]"' not in workflow, "Test-Job installiert wieder ungepinnt"
    assert "cache-dependency-path: core/pyproject.toml" not in workflow


def _ci_install_problems(workflow: str) -> list[str]:
    """Check that the CI test jobs install the files the image is built from.

    Every job that runs the test suite must install, in this order: the pinned
    build tools, the image's runtime packages and the lock file (which adds the
    test tools and finds the runtime packages already present) -- all three in
    hash-checking mode and from wheels only --, then procworks itself without
    dependencies and without an isolated build (so the build uses exactly the
    pinned backend).

    :param workflow: full text of ``ci.yml``.
    :returns: one message per problem; empty when every test job installs that
        way. A workflow without any test job is a problem as well.
    """

    hashed = f"pip install {_HASHED}"
    wanted = [
        hashed + "requirements-build.txt",
        hashed + "requirements-image.txt",
        hashed + "requirements-ci.txt",
        "pip install --no-deps --no-build-isolation -e .",
        "pip check",
    ]
    # One block per job: from its "run: pytest" back to the previous one.
    blocks = re.split(r"(?<=run: pytest -q\n)", workflow)[:-1]
    if not blocks:
        return ["ci.yml: no job runs the test suite"]
    problems = []
    for number, raw in enumerate(blocks, start=1):
        # Commands only: a comment may quote what the job must not do.
        block = "\n".join(line for line in raw.splitlines() if not line.lstrip().startswith("#"))
        positions = [block.find(command) for command in wanted]
        for command, position in zip(wanted, positions, strict=True):
            if position < 0:
                problems.append(f"ci.yml: test job {number} does not run '{command}'")
        if min(positions) >= 0 and positions != sorted(positions):
            problems.append(f"ci.yml: test job {number} installs in the wrong order")
        if re.search(r"pip install\s+(?:-U|--upgrade)\s+pip\b", block):
            problems.append(f"ci.yml: test job {number} fetches the newest pip unpinned")
    return problems


@pytest.mark.skipif(not _CI_WORKFLOW.exists(), reason="CI-Workflow nur im internen Repo")
def test_ci_tests_run_on_the_files_the_image_ships() -> None:
    """Both test jobs install the hashed image files before the lock file."""

    workflow = _CI_WORKFLOW.read_text(encoding="utf-8")
    assert workflow.count("run: pytest -q\n") == 2, "expected the two test jobs"
    assert _ci_install_problems(workflow) == []


@pytest.mark.skipif(not _CI_WORKFLOW.exists(), reason="CI-Workflow nur im internen Repo")
@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (
            "pip install --require-hashes --only-binary=:all: -r requirements-image.txt",
            "pip install -r requirements-image.txt",
            "ci.yml: test job 1 does not run 'pip install --require-hashes "
            "--only-binary=:all: -r requirements-image.txt'",
        ),
        (
            "pip install --require-hashes --only-binary=:all: -r requirements-build.txt",
            "pip install --upgrade pip",
            "ci.yml: test job 1 fetches the newest pip unpinned",
        ),
        (
            "pip install --require-hashes --only-binary=:all: -r requirements-ci.txt",
            "pip install -r requirements-ci.txt",
            "ci.yml: test job 1 does not run 'pip install --require-hashes "
            "--only-binary=:all: -r requirements-ci.txt'",
        ),
        (
            "pip install --no-deps --no-build-isolation -e .",
            "pip install --no-deps -e .",
            "ci.yml: test job 1 does not run 'pip install --no-deps --no-build-isolation -e .'",
        ),
    ],
)
def test_ci_install_check_names_the_missing_step(old: str, new: str, reason: str) -> None:
    """Each safeguard of the real workflow, removed from the first test job, is named."""

    workflow = _CI_WORKFLOW.read_text(encoding="utf-8")
    assert old in workflow, f"test fixture out of date: {old!r} not in ci.yml"
    assert reason in _ci_install_problems(workflow.replace(old, new, 1))


@pytest.mark.skipif(not _CI_WORKFLOW.exists(), reason="CI-Workflow nur im internen Repo")
def test_ci_install_check_notices_the_lock_file_before_the_image_files() -> None:
    """Boundary: all steps present, but the lock file would come before the image's."""

    workflow = _CI_WORKFLOW.read_text(encoding="utf-8")
    lock = (
        "          python -m pip install --require-hashes --only-binary=:all: "
        "-r requirements-ci.txt\n"
    )
    image = (
        "          python -m pip install --require-hashes --only-binary=:all: "
        "-r requirements-image.txt\n"
    )
    assert image + lock in workflow, "test fixture out of date: install lines not adjacent"
    swapped = workflow.replace(image + lock, lock + image, 1)
    assert _ci_install_problems(swapped) == ["ci.yml: test job 1 installs in the wrong order"]


def test_ci_install_check_rejects_a_workflow_without_tests() -> None:
    """Boundary: the check must not pass because there is nothing to check."""

    assert _ci_install_problems("jobs: {}\n") == ["ci.yml: no job runs the test suite"]


# --- what the image is built from: versions AND file content --------------------

#: Tools of the ``dev`` extra and of the CI itself -- none of them may ship.
_NOT_FOR_THE_IMAGE = {"pytest", "httpx2", "ruff", "mypy", "pip-licenses", "pip", "hatchling"}


def _pins(path: Path) -> dict[str, str]:
    """Parse a hashed requirements file into ``{normalized name: version}``.

    :param path: ``requirements-image.txt`` or ``requirements-build.txt``.
    :returns: mapping of every exactly pinned package to its version (entries
        that are not exact pins are reported by :func:`hash_pin_problems`).
    """

    requirements = parse_requirements(path.read_text(encoding="utf-8"))
    return {entry.name: entry.version for entry in requirements if entry.name}


def _drift_from_lock(name: str, pins: dict[str, str], *, all_in_lock: bool) -> list[str]:
    """List pins that differ from the version the CI lock file tests.

    :param name: file name used in the messages.
    :param pins: ``{normalized name: version}`` of that file.
    :param all_in_lock: ``True`` for the image file -- every package of it must
        be in the lock file. ``False`` for the build tools, of which only those
        the lock file also names are compared (the test environment holds one
        version of each package, so they must agree).
    :returns: one message per differing or missing package, sorted by name.
    """

    lock = _lock_pins()
    problems = []
    for package, version in sorted(pins.items()):
        if package not in lock:
            if all_in_lock:
                problems.append(f"{name}: {package} is not in requirements-ci.txt")
        elif lock[package] != version:
            problems.append(
                f"{name}: {package}=={version}, but requirements-ci.txt tests {lock[package]}"
            )
    return problems


@pytest.mark.parametrize("path", [_LOCK, _IMAGE_PINS, _BUILD_PINS], ids=lambda path: path.name)
def test_every_pinned_file_names_every_package_with_hashes(path: Path) -> None:
    """Every entry is ``name==version`` with complete SHA-256 hashes."""

    assert hash_pin_problems(path.name, path.read_text(encoding="utf-8")) == []


def test_image_file_ships_the_versions_the_lock_file_tests() -> None:
    """Tested equals shipped: no package of the image at another version."""

    assert _drift_from_lock(_IMAGE_PINS.name, _pins(_IMAGE_PINS), all_in_lock=True) == []


def test_build_tools_agree_with_the_lock_file_where_both_name_a_package() -> None:
    """The CI installs both files into one environment: one version per package."""

    assert _drift_from_lock(_BUILD_PINS.name, _pins(_BUILD_PINS), all_in_lock=False) == []


def test_drift_check_names_the_package_and_both_versions() -> None:
    """A raised pin, and a package the lock file does not know, are each named."""

    pins = _pins(_IMAGE_PINS)
    assert "fastapi" in pins, "test fixture out of date: fastapi not in requirements-image.txt"
    tested = _lock_pins()["fastapi"]
    drifted = {**pins, "fastapi": "0.0.1", "left-pad": "1.0"}
    assert _drift_from_lock("requirements-image.txt", drifted, all_in_lock=True) == [
        f"requirements-image.txt: fastapi==0.0.1, but requirements-ci.txt tests {tested}",
        "requirements-image.txt: left-pad is not in requirements-ci.txt",
    ]
    # Build tools may name packages the lock file does not have.
    assert _drift_from_lock("requirements-build.txt", {"left-pad": "1.0"}, all_in_lock=False) == []


#: Extras of ``pyproject.toml`` that are not part of the shipped product.
_NOT_SHIPPED_EXTRAS = {"dev"}
#: ``{module: reason}`` -- foreign modules the code imports although the image
#: does not have them. Empty on purpose: an entry means that a function of the
#: product does not work in the delivered image, and the documentation has to
#: say so.
_IMPORTED_BUT_NOT_SHIPPED: dict[str, str] = {}


def _image_problems(project: dict[str, Any], pins: dict[str, str]) -> list[str]:
    """List every requirement of the shipped product the image does not satisfy.

    :param project: the ``[project]`` table of ``pyproject.toml``.
    :param pins: ``{normalized name: version}`` of the image list.
    :returns: one message per requirement of ``dependencies`` or of an extra
        outside :data:`_NOT_SHIPPED_EXTRAS` that is missing from the list or
        pinned to a version outside the declared range. A new extra counts as
        shipped until somebody decides otherwise.
    """

    groups = {"dependencies": project["dependencies"]} | {
        f"extra '{name}'": requirements
        for name, requirements in project["optional-dependencies"].items()
        if name not in _NOT_SHIPPED_EXTRAS
    }
    problems = []
    for group, requirements in groups.items():
        for text in requirements:
            wanted = Requirement(text)
            version = pins.get(normalize(wanted.name))
            if version is None:
                problems.append(f"{group}: {wanted.name} is missing from the image")
            elif version not in wanted.specifier:
                problems.append(
                    f"{group}: {wanted.name} {version} does not satisfy {wanted.specifier}"
                )
    return problems


def _foreign_imports(source: str) -> dict[str, int]:
    """Find the packages from outside that a module of the engine loads.

    Looks at every import, wherever it stands: at the top, inside a function
    (loaded only when a setting asks for it) and by name through
    ``import_module("...")``/``__import__("...")``.

    :param source: Python source text.
    :returns: ``{top-level module: line of its first import}`` without the
        standard library, ``procworks`` itself and relative imports.
    """

    found: dict[str, int] = {}
    for node in ast.walk(ast.parse(source)):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names = [node.module or ""]
        elif isinstance(node, ast.Call) and node.args:
            called = node.func.attr if isinstance(node.func, ast.Attribute) else (
                node.func.id if isinstance(node.func, ast.Name) else ""
            )
            first = node.args[0]
            if called in {"import_module", "__import__"} and isinstance(first, ast.Constant):
                names = [str(first.value)]
        for name in names:
            top = name.partition(".")[0]
            if top and top != "procworks" and top not in sys.stdlib_module_names:
                line = getattr(node, "lineno", 0)
                found[top] = min(line, found.get(top, line))
    return found


def _import_problems(sources: dict[str, str], pins: dict[str, str]) -> list[str]:
    """List every foreign import that would fail in the image.

    :param sources: ``{file name: source text}`` of the engine.
    :param pins: ``{normalized name: version}`` of the image list.
    :returns: one message with file and line per module whose distribution the
        image list does not name and that is no reasoned exception.
    """

    provided = packages_distributions()
    problems = []
    for name, source in sorted(sources.items()):
        for module, line in sorted(_foreign_imports(source).items()):
            distributions = provided.get(module, [module])
            shipped = any(normalize(one) in pins for one in distributions)
            if not shipped and module not in _IMPORTED_BUT_NOT_SHIPPED:
                problems.append(f"{name}:{line}: imports '{module}', the image does not have it")
    return problems


def _engine_sources() -> dict[str, str]:
    """Return ``{file name: source text}`` of every module of the engine."""

    files = sorted((_CORE / "src" / "procworks").rglob("*.py"))
    return {path.name: path.read_text(encoding="utf-8") for path in files}


def test_image_file_holds_what_the_product_needs_and_no_test_tool() -> None:
    """Runtime dependencies and every shipped extra are listed, tools are not.

    Completeness beyond the direct dependencies is enforced where the file is
    installed: in hash-checking mode pip refuses any dependency the file does
    not name, and the image build compares the installed set with the file.
    """

    project = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))["project"]
    pins = _pins(_IMAGE_PINS)
    problems = _image_problems(project, pins)
    assert not problems, "\n".join(problems) + "\n-- neu erzeugen (Rezept im Kopf der Datei)"
    assert {"postgres", "jwt", "license"} <= project["optional-dependencies"].keys()
    unwanted = sorted(_NOT_FOR_THE_IMAGE & pins.keys())
    assert not unwanted, f"requirements-image.txt enthält Werkzeuge: {unwanted}"
    assert "procworks" not in pins


@pytest.mark.parametrize(
    ("pins", "problems"),
    [
        ({"a": "2.0", "b-c": "42"}, []),
        ({"a": "2.0"}, ["extra 'login': B_c is missing from the image"]),
        ({"a": "1.9", "b-c": "42"}, ["dependencies: a 1.9 does not satisfy >=2.0"]),
        ({"a": "2.0", "b-c": "41.0.7"}, ["extra 'login': B_c 41.0.7 does not satisfy >=42"]),
    ],
)
def test_a_missing_or_too_old_package_is_named(pins: dict[str, str], problems: list[str]) -> None:
    """Missing, too old and exactly the lowest version; test tools do not count."""

    project = {
        "dependencies": ["a[fast]>=2.0"],
        "optional-dependencies": {"login": ["B_c>=42"], "dev": ["tool>=1"]},
    }
    assert _image_problems(project, pins) == problems


def test_the_image_has_every_package_the_engine_imports() -> None:
    """No setting leads to an import that fails only in the delivered image."""

    sources = _engine_sources()
    assert not _import_problems(sources, _pins(_IMAGE_PINS))
    used = {module for source in sources.values() for module in _foreign_imports(source)}
    # The delayed ones are among those looked at -- the check is not blind.
    assert {"cryptography", "psycopg", "sqlalchemy", "fastapi"} <= used
    assert _IMPORTED_BUT_NOT_SHIPPED.keys() <= used, "an exception nobody needs any more"


@pytest.mark.parametrize(
    "line",
    [
        "import nowhere_to_be_found",
        "from nowhere_to_be_found.part import thing",
        'importlib.import_module("nowhere_to_be_found.part")',
    ],
)
def test_a_delayed_import_of_an_unshipped_package_is_named(line: str) -> None:
    """Negative: also inside a function with an error message of its own."""

    source = f"def start():\n    try:\n        {line}\n    except ImportError:\n        raise\n"
    assert _import_problems({"x.py": source}, {"fastapi": "1"}) == [
        "x.py:3: imports 'nowhere_to_be_found', the image does not have it"
    ]


def test_own_and_standard_modules_are_no_foreign_imports() -> None:
    """Boundary: the engine itself, relative imports and the standard library."""

    source = "import json\nfrom . import x\nfrom procworks.db import y\nimport os.path\n"
    assert _foreign_imports(source) == {}


def test_build_file_pins_pip_and_the_build_backend() -> None:
    """``pip`` and everything ``[build-system].requires`` names are pinned.

    ``editables`` belongs to them: the build backend needs it for the editable
    install of the CI, and without an isolated build nothing fetches it.
    """

    build_system = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))["build-system"]
    wanted = _declared(build_system["requires"]) | {"pip", "editables"}
    missing = sorted(wanted - _pins(_BUILD_PINS).keys())
    assert not missing, f"requirements-build.txt fehlt {missing}"
