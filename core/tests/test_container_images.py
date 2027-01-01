# SPDX-License-Identifier: BUSL-1.1
"""Guards for the two shipped container images (and the internal demo image).

The release workflow gates on a Trivy scan: if it finds a fixable HIGH/CRITICAL
issue, the image is **not** pushed and the version tag ends up without an
artifact (that cost the v1.9.0/v1.9.1 releases). Two properties keep that gate
green, and both are easy to undo by accident:

1. **The web image compiles Caddy itself.** The official ``caddy:2-alpine``
   ships a pre-built binary whose Go toolchain keeps ageing between Caddy
   releases; on 2026-08-30 it had accumulated 14 HIGH findings that we could not
   fix, forcing 13 scan exceptions. Rebuilding the *same* Caddy version with the
   builder image's newer toolchain removed all of them. Reverting to a plain
   ``FROM caddy:2-alpine`` would silently bring the backlog back -- the image
   would still work, so nothing but the next release would notice.
2. **Both build stages must reference the same, exact Caddy release.** The
   version that gets compiled comes from ``CADDY_VERSION`` inside the *builder*
   image. Bump only one of the two tags and the image runs a different Caddy
   than its runtime layer was built for; name only a line (``2-alpine``) and
   the file no longer says which Caddy ships.

Plus the rule for the exception list itself: an entry is a last resort and has
to say when it may go away, otherwise nobody ever removes it.

These are text checks against the repository -- there is no Docker daemon in
CI. The real verification of an image change stays manual (build + scan + run).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WEB_DOCKERFILE = _REPO_ROOT / "web" / "Dockerfile"
_API_DOCKERFILE = _REPO_ROOT / "core" / "Dockerfile"
_TRIVYIGNORE = _REPO_ROOT / ".trivyignore"
_RELEASE_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "release.yml"

#: The release pipeline (workflow + scan exceptions) lives only in the internal
#: repository; the public release repo carries the Dockerfiles but not the CI.
#: Guards about the pipeline skip there instead of failing a customer's run.
_needs_release_pipeline = pytest.mark.skipif(
    not (_TRIVYIGNORE.exists() and _RELEASE_WORKFLOW.exists()),
    reason="release pipeline (.trivyignore, release.yml) is not part of this checkout",
)


def test_web_image_compiles_caddy_from_source() -> None:
    """The self-build must not silently degrade back to the prebuilt binary."""

    text = _WEB_DOCKERFILE.read_text(encoding="utf-8")
    assert re.search(r"^FROM (?:--platform=\S+ )?caddy:\S*builder-alpine", text, re.M), (
        "web/Dockerfile no longer uses the Caddy builder image -- the prebuilt "
        "binary carries whatever Go version the last Caddy release shipped with"
    )
    assert re.search(r"go build\b", text), "no 'go build' step left in web/Dockerfile"
    assert re.search(r"COPY --from=builder\s+/usr/bin/caddy\s+/usr/bin/caddy", text), (
        "the compiled binary is not copied over the one from the base image"
    )


def _dockerfile_instructions(text: str) -> str:
    """Return the Dockerfile without comment lines (explanations mention ``go get``)."""

    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def test_caddy_dependency_floors_never_downgrade() -> None:
    """Security floors for Caddy's dependencies may only raise a version.

    ``go get module@version`` sets exactly that version and downgrades when
    Caddy already needs a newer one -- taking other modules with it. That broke
    a release build: the floor for x/net had been overtaken, ``go get`` stepped
    back, a dependency fell out of go.sum and the web image was never built.
    ``go mod edit -require`` plus ``go mod tidy`` only adds a lower bound; Go's
    version selection keeps the maximum.
    """

    commands = _dockerfile_instructions(_WEB_DOCKERFILE.read_text(encoding="utf-8"))
    pinned = re.findall(r"go get\s+((?:[^\s\\&]+\s*\\?\s*)+)", commands)
    fetched = [part for group in pinned for part in group.split() if "@" in part]
    assert fetched, "expected the 'go get' of Caddy itself"
    assert all(part.startswith('"github.com/caddyserver/caddy/v2@') for part in fetched), (
        f"'go get' pins a dependency version and may downgrade it: {fetched} -- "
        "use 'go mod edit -require=module@version' followed by 'go mod tidy'"
    )
    floors = re.findall(r"-require=(\S+@v\S+)", commands)
    assert floors, "no dependency floors left -- remove this guard deliberately if intended"
    last_floor = commands.rindex("-require=")
    assert "go mod tidy" in commands[last_floor:], (
        "the floors need a 'go mod tidy' afterwards, otherwise go.sum is incomplete"
    )


def test_both_caddy_stages_use_the_same_tag() -> None:
    """Builder and runtime stage must stay on the same Caddy tag."""

    text = _WEB_DOCKERFILE.read_text(encoding="utf-8")
    # ``FROM`` kann ein ``--platform=...`` tragen (Kreuz-Uebersetzung), deshalb
    # optional mitparsen statt strikt am Zeilenanfang zu verankern.
    stage = r"^FROM (?:--platform=\S+ )?caddy:"
    builder = re.findall(stage + r"(\S+)-builder-alpine", text, re.M)
    runtime = [
        tag
        for tag in re.findall(stage + r"(\S+?)-alpine", text, re.M)
        if not tag.endswith("-builder")
    ]
    assert len(builder) == 1, f"expected exactly one builder stage, got {builder}"
    assert len(runtime) == 1, f"expected exactly one runtime stage, got {runtime}"
    assert builder[0] == runtime[0], (
        f"Caddy tags drifted apart: builder is '{builder[0]}', runtime is "
        f"'{runtime[0]}'. The compiled version comes from the builder image, so "
        f"the runtime layer would host a different Caddy than it expects."
    )
    assert re.fullmatch(r"\d+\.\d+\.\d+", builder[0]), (
        f"Caddy tag '{builder[0]}' names a release line, not one release -- the "
        "file has to say which Caddy version ships (e.g. '2.11.9')"
    )


def test_api_image_applies_base_image_security_updates() -> None:
    """``python:3.12-slim`` lags behind Debian's security updates between rebuilds."""

    text = _API_DOCKERFILE.read_text(encoding="utf-8")
    assert re.search(r"apt-get\s+upgrade", text), (
        "core/Dockerfile no longer refreshes the base image packages -- on "
        "2026-08-30 that gap was worth 40 HIGH findings"
    )


@_needs_release_pipeline
def test_every_trivy_exception_states_when_it_may_be_removed() -> None:
    """An exception without a resolution condition never gets cleaned up.

    Empty is the expected state and passes vacuously. Each entry must be
    preceded by a comment block naming the condition under which it goes away.
    """

    lines = _TRIVYIGNORE.read_text(encoding="utf-8").splitlines()
    undocumented = []
    for index, line in enumerate(lines):
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        block = []
        cursor = index - 1
        while cursor >= 0 and lines[cursor].lstrip().startswith("#"):
            block.append(lines[cursor])
            cursor -= 1
        if "entfernen, sobald" not in " ".join(block).lower():
            undocumented.append(entry)
    assert not undocumented, (
        "Trivy exceptions without a resolution condition "
        "(add a comment saying 'entfernen, sobald ...'): " + ", ".join(undocumented)
    )


@_needs_release_pipeline
def test_release_builds_and_scans_both_architectures() -> None:
    """Images must ship for amd64 *and* arm64, and every architecture is scanned.

    Until 2026-08-30 the release built amd64 only, so ``docker pull`` on an ARM
    machine (Apple Silicon, ARM servers) failed with "no matching manifest".
    Dropping a platform again would be invisible until someone on the wrong
    architecture tried to install -- and scanning only one of them would let a
    finding hide behind the other.
    """

    text = _RELEASE_WORKFLOW.read_text(encoding="utf-8")
    for arch in ("amd64", "arm64"):
        assert f"platforms: linux/{arch}\n" in text, f"no build for linux/{arch}"
    assert "        arch: [amd64, arm64]\n" in text, (
        "each architecture needs its own Trivy scan -- one scan cannot cover both"
    )
    assert "input: ${{ runner.temp }}/images/${{ matrix.arch }}\n" in text, (
        "the scan does not look at the architecture of its matrix entry"
    )
    assert text.count("for arch in amd64 arm64; do\n") == 1, (
        "the pushed image is no longer multi-arch"
    )


@_needs_release_pipeline
def test_release_can_be_rehearsed_without_a_version_tag() -> None:
    """A Dockerfile change must be provable without burning a version tag.

    A tag cannot be withdrawn, and a failing scan leaves it without an artifact
    (v1.9.0/v1.9.1). The manual trigger builds and scans without publishing, so
    the push step has to be conditional.
    """

    text = _RELEASE_WORKFLOW.read_text(encoding="utf-8")
    assert "workflow_dispatch:" in text, "release.yml cannot be triggered manually"
    assert "if: github.event_name != 'workflow_dispatch' || inputs.push" in text, (
        "the push step is not guarded -- a rehearsal run would publish images"
    )


#: OCI labels the published images must carry, as written in release.yml.
#: The images are public while this repository is private: without these
#: overrides ``docker/metadata-action`` derives source/url from
#: ``github.repository`` (a 404 for every customer), puts an internal commit into
#: ``revision`` and reports the licence as ``NOASSERTION``. An empty value is a
#: deliberate override -- it displaces the default instead of dropping the key.
_EXPECTED_OCI_METADATA = {
    "org.opencontainers.image.source": "https://github.com/tobiasHaecker/procworks-release",
    "org.opencontainers.image.url": "https://github.com/tobiasHaecker/procworks-release",
    "org.opencontainers.image.licenses": "BUSL-1.1",
    "org.opencontainers.image.title": "procworks-${{ matrix.name }}",
    "org.opencontainers.image.revision": "",
}


def _metadata_block(step: str, key: str) -> dict[str, str] | None:
    """Parse a ``key: |`` block of ``key=value`` lines from a workflow step.

    Args:
        step: The text of one workflow step (as found by
            :func:`_oci_metadata_problems`).
        key: The ``with:`` input holding the block, e.g. ``"labels"``.

    Returns:
        The entries as a mapping (value may be empty), or ``None`` when the
        step has no such block. Lines without ``=`` are ignored; a repeated key
        keeps its last value, like metadata-action does.
    """

    match = re.search(rf"^([ \t]*){key}: \|\n((?:\1[ \t]+\S.*\n?)+)", step, re.M)
    if match is None:
        return None
    entries: dict[str, str] = {}
    for line in match.group(2).splitlines():
        name, sep, value = line.strip().partition("=")
        if sep:
            entries[name] = value.strip()
    return entries


def _oci_metadata_problems(workflow: str) -> list[str]:
    """List every way ``release.yml`` would publish internal metadata.

    Checks, on the raw workflow text (no Docker, no YAML dependency):

    * no ``type=sha`` tag (it names an internal commit);
    * the ``docker/metadata-action`` step sets every entry of
      :data:`_EXPECTED_OCI_METADATA` plus a non-empty ``description``, both in
      ``labels`` (image config) and in ``annotations`` (manifests);
    * every build step gets labels and annotations, and the publishing step
      copies the annotations of the manifest to the multi-arch index;
    * every build step switches the provenance attachment off, so the
      published index holds the images and no record of the build run.

    Args:
        workflow: Full text of a release workflow.

    Returns:
        Human-readable problems, each naming the offending label, block, tag or
        step setting; empty when the workflow is correct. A workflow without
        any build step is reported too -- the check would otherwise
        pass on a restructured file it no longer reads.
    """

    problems: list[str] = []
    if re.search(r"^\s*type=sha\b", workflow, re.M):
        problems.append("tags still contain 'type=sha' (sha-<internal commit> tag)")
    # The action is pinned to a commit with the release as trailing comment
    # (``@<sha> # v6.2.0``), so the rest of the ``uses:`` line is skipped.
    step_match = re.search(
        r"uses: docker/metadata-action@\S+[^\n]*\n(.*?)(?=^\s*- name:|\Z)", workflow, re.M | re.S
    )
    if step_match is None:
        return [*problems, "no docker/metadata-action step found"]
    step = step_match.group(1)
    for block in ("labels", "annotations"):
        entries = _metadata_block(step, block)
        if entries is None:
            problems.append(f"metadata-action sets no '{block}' block")
            continue
        for name, expected in _EXPECTED_OCI_METADATA.items():
            if name not in entries:
                problems.append(f"{block}: '{name}' missing")
            elif entries[name] != expected:
                problems.append(
                    f"{block}: '{name}' is '{entries[name]}', expected '{expected}'"
                )
        if not entries.get("org.opencontainers.image.description"):
            problems.append(f"{block}: 'org.opencontainers.image.description' missing or empty")
    if '"index:\\(.key)=\\(.value)"' not in workflow:
        problems.append("annotations do not reach the multi-arch index level")
    # A step ends at the next step or at a line indented like a job key.
    builds = re.findall(
        r"uses: docker/build-push-action@\S+[^\n]*\n(.*?)(?=^\s*- name:|^ {0,4}\S|\Z)",
        workflow,
        re.M | re.S,
    )
    if not builds:
        problems.append("no docker/build-push-action step found")
    for body in builds:
        for block in ("labels", "annotations"):
            if f"{block}: ${{{{ steps.meta.outputs.{block} }}}}" not in body:
                problems.append(f"a build step does not pass '{block}' from metadata-action")
        if not re.search(r"^\s*provenance:\s*false\s*(?:#.*)?$", body, re.M):
            problems.append(
                "a build step does not set 'provenance: false' "
                "(the published index must hold the images only)"
            )
    return problems


@_needs_release_pipeline
def test_release_images_point_to_the_public_repo_without_internal_commits() -> None:
    """Public images must not link to the private repo or name internal commits.

    The 2026-09-30 audit found every published tag labelled with the private
    repository as source/url, an internal commit as revision, ``NOASSERTION``
    as licence and extra ``sha-<commit>`` tags -- all metadata-action defaults.
    The push also switches the provenance attachment off: the published
    index holds the images and nothing about the build run.
    """

    problems = _oci_metadata_problems(_RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    assert not problems, "release.yml leaks internal metadata:\n" + "\n".join(problems)


@_needs_release_pipeline
@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (
            "type=semver,pattern={{major}}.{{minor}}\n",
            "type=semver,pattern={{major}}.{{minor}}\n            type=sha\n",
            "type=sha",
        ),
        (
            "            org.opencontainers.image.licenses=BUSL-1.1\n",
            "",
            "labels: 'org.opencontainers.image.licenses' missing",
        ),
        (
            "org.opencontainers.image.revision=\n",
            "org.opencontainers.image.revision=${{ github.sha }}\n",
            "labels: 'org.opencontainers.image.revision' is '${{ github.sha }}'",
        ),
        (
            "org.opencontainers.image.source=https://github.com/tobiasHaecker/procworks-release",
            "org.opencontainers.image.source=https://example.invalid/private",
            "labels: 'org.opencontainers.image.source' is 'https://example.invalid/private'",
        ),
        (
            "org.opencontainers.image.title=procworks-${{ matrix.name }}",
            "org.opencontainers.image.title=procworks",
            "labels: 'org.opencontainers.image.title' is 'procworks'",
        ),
        (
            "org.opencontainers.image.description=${{ matrix.description }}",
            "org.opencontainers.image.description=",
            "labels: 'org.opencontainers.image.description' missing or empty",
        ),
        (
            "          annotations: |\n",
            "          notes: |\n",
            "metadata-action sets no 'annotations' block",
        ),
        (
            "          annotations: ${{ steps.meta.outputs.annotations }}\n",
            "",
            "a build step does not pass 'annotations'",
        ),
        (
            "          labels: ${{ steps.meta.outputs.labels }}\n",
            "",
            "a build step does not pass 'labels'",
        ),
        ('"index:\\(.key)', '"manifest:\\(.key)', "multi-arch index"),
        (
            "          provenance: false\n",
            "",
            "a build step does not set 'provenance: false'",
        ),
        (
            "          provenance: false\n",
            "          provenance: true\n",
            "a build step does not set 'provenance: false'",
        ),
        (
            "          provenance: false\n",
            "          provenance: mode=min\n",
            "a build step does not set 'provenance: false'",
        ),
    ],
)
def test_oci_metadata_check_names_the_broken_entry(old: str, new: str, reason: str) -> None:
    """Each defect is reported with the label, block or tag that causes it.

    Mutates the real workflow once (first occurrence only, so for labels the
    ``labels`` block is hit and ``annotations`` stays intact) and pins the
    reported reason, not just "something is wrong".
    """

    workflow = _RELEASE_WORKFLOW.read_text(encoding="utf-8")
    assert old in workflow, f"test fixture out of date: {old!r} not in release.yml"
    problems = _oci_metadata_problems(workflow.replace(old, new, 1))
    assert any(reason in problem for problem in problems), problems


@_needs_release_pipeline
def test_oci_metadata_check_does_not_pass_without_a_build_step() -> None:
    """Boundary: on a restructured file it cannot read, the check fails."""

    workflow = _RELEASE_WORKFLOW.read_text(encoding="utf-8")
    renamed = workflow.replace("uses: docker/build-push-action@", "uses: docker/other-action@")
    assert _oci_metadata_problems(renamed) == ["no docker/build-push-action step found"]


# --- The web image's own build recipe must not be served ---------------------

_ROOT_DOCKERIGNORE = _REPO_ROOT / ".dockerignore"
_DEMO_DOCKERFILE = _REPO_ROOT / "deploy" / "demo" / "Dockerfile"

#: Root ``.dockerignore`` and the demo Dockerfile exist only in the internal
#: repository (neither is synced); a customer checkout skips these guards.
_needs_internal_build_files = pytest.mark.skipif(
    not (_ROOT_DOCKERIGNORE.exists() and _DEMO_DOCKERFILE.exists()),
    reason="root .dockerignore and deploy/demo/Dockerfile exist only internally",
)

#: Per image: (label, COPY of web/, removal of the copied Dockerfile).
_WEB_COPY_AND_REMOVE = {
    "web": (
        "web/Dockerfile",
        re.compile(r"^COPY\s+web/?\s+/srv/?\s*$", re.M),
        re.compile(r"^RUN\s+rm\s+-f\s+/srv/Dockerfile\s*$", re.M),
    ),
    "demo": (
        "deploy/demo/Dockerfile",
        re.compile(r"^COPY\s+web/?\s+\./web/?\s*$", re.M),
        re.compile(r"^RUN\s+rm\s+-f\s+\./web/Dockerfile\s*$", re.M),
    ),
}


def _copy_then_remove_problems(image: str, dockerfile: str) -> list[str]:
    """Check that an image deletes ``web/Dockerfile`` right after copying ``web/``.

    ``web/Dockerfile`` copies ``web/`` wholesale to ``/srv/`` and the demo image
    copies it to ``/app/web`` (``PROCWORKS_WEB_DIR``); both serve that
    directory, so the build recipe was reachable as ``/Dockerfile``. The
    ``.dockerignore`` exclusion only helps where that file exists -- the
    release repo has none (neither for a customer's ``docker compose --build``
    nor for the demo, built from a release-repo clone) -- so each Dockerfile
    removes the copied file itself.

    Args:
        image: ``"web"`` or ``"demo"`` (key of :data:`_WEB_COPY_AND_REMOVE`).
        dockerfile: Text of that image's Dockerfile.

    Returns:
        Human-readable problems naming the file and the missing step; empty
        when the file is copied and then removed.
    """

    label, copy_re, remove_re = _WEB_COPY_AND_REMOVE[image]
    copy = copy_re.search(dockerfile)
    remove = remove_re.search(dockerfile)
    if copy is None:
        return [f"{label}: no COPY of web/ found"]
    if remove is None:
        return [f"{label}: the copied Dockerfile is not removed"]
    if remove.start() < copy.start():
        return [f"{label}: the Dockerfile is removed before web/ is copied"]
    return []


def _dockerignore_problems(dockerignore: str) -> list[str]:
    """Check that the root ``.dockerignore`` keeps ``web/Dockerfile`` out.

    Defence in depth for the published web image (built from the internal
    repository root) -- the file then never reaches a layer at all. BuildKit
    still reads the Dockerfile given with ``-f``; only COPY/ADD no longer see
    it.

    Args:
        dockerignore: Text of the root ``.dockerignore``.

    Returns:
        Human-readable problems naming the pattern; empty when it is excluded
        and not re-included by a later ``!web/Dockerfile``.
    """

    patterns = [
        line.strip()
        for line in dockerignore.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if "web/Dockerfile" not in patterns:
        return [".dockerignore: 'web/Dockerfile' is not excluded"]
    if "!web/Dockerfile" in patterns[patterns.index("web/Dockerfile") :]:
        return [".dockerignore: 'web/Dockerfile' is re-included by '!web/Dockerfile'"]
    return []


def test_web_image_does_not_serve_its_dockerfile() -> None:
    """The shipped web/Dockerfile removes itself from ``/srv`` -- in any checkout."""

    problems = _copy_then_remove_problems("web", _WEB_DOCKERFILE.read_text(encoding="utf-8"))
    assert not problems, problems


@_needs_internal_build_files
def test_demo_image_and_build_context_keep_the_dockerfile_out() -> None:
    """Demo image removes it; the root ``.dockerignore`` keeps it out of the context."""

    problems = [
        *_copy_then_remove_problems("demo", _DEMO_DOCKERFILE.read_text(encoding="utf-8")),
        *_dockerignore_problems(_ROOT_DOCKERIGNORE.read_text(encoding="utf-8")),
    ]
    assert not problems, "web/Dockerfile would be served:\n" + "\n".join(problems)


@pytest.mark.parametrize(
    ("image", "old", "new", "reason"),
    [
        (
            "web",
            "RUN rm -f /srv/Dockerfile\n",
            "",
            "web/Dockerfile: the copied Dockerfile is not removed",
        ),
        (
            "web",
            "COPY web/ /srv/\nRUN rm -f /srv/Dockerfile\n",
            "RUN rm -f /srv/Dockerfile\nCOPY web/ /srv/\n",
            "web/Dockerfile: the Dockerfile is removed before web/ is copied",
        ),
        (
            "web",
            "COPY web/ /srv/\n",
            "COPY web/app.js /srv/\n",
            "web/Dockerfile: no COPY of web/ found",
        ),
        (
            "demo",
            "RUN rm -f ./web/Dockerfile\n",
            "",
            "deploy/demo/Dockerfile: the copied Dockerfile is not removed",
        ),
        (
            "demo",
            "COPY web ./web\nRUN rm -f ./web/Dockerfile\n",
            "RUN rm -f ./web/Dockerfile\nCOPY web ./web\n",
            "deploy/demo/Dockerfile: the Dockerfile is removed before web/ is copied",
        ),
    ],
)
def test_copy_then_remove_check_names_the_missing_step(
    image: str, old: str, new: str, reason: str
) -> None:
    """Each broken removal is reported with the file and the reason.

    Mutates the real Dockerfile once and pins the reported reason.
    """

    path = _WEB_DOCKERFILE if image == "web" else _DEMO_DOCKERFILE
    if not path.exists():
        pytest.skip(f"{path.name} is not part of this checkout")
    text = path.read_text(encoding="utf-8")
    assert old in text, f"test fixture out of date: {old!r} not in {path}"
    assert _copy_then_remove_problems(image, text.replace(old, new, 1)) == [reason]


@_needs_internal_build_files
@pytest.mark.parametrize(
    ("new", "reason"),
    [
        ("\n", "'web/Dockerfile' is not excluded"),
        ("\n# web/Dockerfile\n", "'web/Dockerfile' is not excluded"),
        ("\nweb/Dockerfile\n!web/Dockerfile\n", "re-included by '!web/Dockerfile'"),
    ],
)
def test_dockerignore_check_names_the_missing_pattern(new: str, reason: str) -> None:
    """A missing or re-included exclusion is reported with the pattern."""

    text = _ROOT_DOCKERIGNORE.read_text(encoding="utf-8")
    old = "\nweb/Dockerfile\n"
    assert old in text, "test fixture out of date: 'web/Dockerfile' not in .dockerignore"
    problems = _dockerignore_problems(text.replace(old, new, 1))
    assert len(problems) == 1 and reason in problems[0], problems


# --- the images install exactly the versions the CI tested -----------------------

_LOCK_NAME = "requirements-ci.txt"
_IMAGE_PINS_NAME = "requirements-image.txt"
_BUILD_PINS_NAME = "requirements-build.txt"
_CORE_DOCKERIGNORE = _REPO_ROOT / "core" / ".dockerignore"

#: Hash-checking mode, wheels only -- how both hashed files must be installed.
_HASHED = "--require-hashes --only-binary=:all: -r "


def _commands(dockerfile: str) -> str:
    """Return a Dockerfile without its comment lines.

    A comment may quote the very command a check forbids (the explanation of
    why it is gone); only instructions count.

    :param dockerfile: full text of a Dockerfile.
    :returns: the text without lines whose first non-blank character is ``#``.
    """

    return "\n".join(line for line in dockerfile.splitlines() if not line.lstrip().startswith("#"))


def _hash_locked_install_problems(dockerfile: str, dockerignore: str) -> list[str]:
    """Check that the API image is built only from files whose hash is versioned.

    The assurance: the image comes only from packages with a verified
    checksum, built with tools in fixed versions. In detail:

    * ``pip`` and the build backend come from ``requirements-build.txt``,
      the runtime packages from ``requirements-image.txt`` -- both in
      hash-checking mode and from wheels only;
    * procworks itself is built without an isolated environment (so with
      exactly the pinned backend) and installed from that local wheel with the
      package index switched off;
    * the runtime environment is created without ``pip``, so none ever exists
      in the layer that ships;
    * the build compares the installed packages with ``requirements-image.txt``
      and fails on any difference.

    :param dockerfile: text of ``core/Dockerfile``.
    :param dockerignore: text of ``core/.dockerignore``.
    :returns: one message per problem, each naming the file and the missing
        safeguard; empty if the image is built that way. Every ``pip install``
        of the file is looked at: one that neither checks hashes nor switches
        the index off is reported with its arguments.
    """

    name = "core/Dockerfile"
    commands = _commands(dockerfile)
    problems = []
    for pins in (_IMAGE_PINS_NAME, _BUILD_PINS_NAME):
        if not re.search(rf"^COPY\b[^\n]*\s{re.escape(pins)}\s", commands, re.MULTILINE):
            problems.append(f"{name}: {pins} is not copied into the build")
    if f"pip install {_HASHED}{_BUILD_PINS_NAME}" not in commands:
        problems.append(f"{name}: pip and the build backend are not installed from hashed pins")
    if f" install {_HASHED}{_IMAGE_PINS_NAME}" not in commands:
        problems.append(f"{name}: the runtime packages are not installed from hashed pins")
    if not re.search(r"pip wheel [^\n&]*--no-build-isolation\b", commands):
        problems.append(f"{name}: procworks is built in an isolated (unpinned) environment")
    if not re.search(r"python -m venv --without-pip /opt/venv\b", commands):
        problems.append(f"{name}: the runtime environment is created with pip in it")
    if re.search(r"pip install\s+(?:-U|--upgrade)\s+pip\b", commands):
        problems.append(f"{name}: fetches the newest pip without version or hash")
    for arguments in re.findall(r"pip(?: --python \S+)? install ([^\n&\\]*)", commands):
        if "--require-hashes" not in arguments and "--no-index" not in arguments:
            problems.append(
                f"{name}: 'pip install {arguments.strip()}' neither checks hashes "
                "nor switches the package index off"
            )
    if f"weicht von {_IMAGE_PINS_NAME} ab" not in commands:
        problems.append(f"{name}: no build check that the image holds exactly the pinned set")
    ignored = {line.strip() for line in dockerignore.splitlines()}
    for pins in (_IMAGE_PINS_NAME, _BUILD_PINS_NAME):
        if {pins, "*.txt", "requirements-*.txt"} & ignored:
            problems.append(f"{name}: .dockerignore keeps {pins} out of the build context")
    return problems


def _demo_install_problems(dockerfile: str, dockerignore: str) -> list[str]:
    """Check that the demo image installs from the hashed files of ``core/``.

    The same assurance as for the API image
    (:func:`_hash_locked_install_problems`): the runtime packages, ``pip`` and
    the build backend come only with a verified checksum. The demo image has a
    single stage, so the build tools live in an environment of their own that
    is removed in the same layer.

    :param dockerfile: text of ``deploy/demo/Dockerfile`` (build context =
        repository root).
    :param dockerignore: the root ``.dockerignore``.
    :returns: one message per problem, naming the file and the missing
        safeguard; empty if the image is built that way.
    """

    name = "deploy/demo/Dockerfile"
    commands = _commands(dockerfile)
    ignored = {line.strip() for line in dockerignore.splitlines()}
    problems = []
    for pins in (_IMAGE_PINS_NAME, _BUILD_PINS_NAME):
        source = f"core/{pins}"
        if not re.search(rf"^COPY\b[^\n]*\s{re.escape(source)}\s", commands, re.MULTILINE):
            problems.append(f"{name}: {source} is not copied into the build")
        if f" install {_HASHED}{pins}" not in commands:
            problems.append(f"{name}: {pins} is not installed in hash-checking mode")
        if {pins, source, "*.txt"} & ignored:
            problems.append(f"{name}: .dockerignore keeps {source} out of the build context")
    if not re.search(r"pip wheel [^\n&]*--no-build-isolation\b", commands):
        problems.append(f"{name}: procworks is built in an isolated (unpinned) environment")
    if not re.search(r"&& rm -rf /opt/build\b", commands):
        problems.append(f"{name}: the build tools stay in the finished image")
    return problems


def test_api_image_installs_only_hashed_files() -> None:
    """The shipped API image is built from hashed pins with pinned build tools."""

    problems = _hash_locked_install_problems(
        _API_DOCKERFILE.read_text(encoding="utf-8"),
        _CORE_DOCKERIGNORE.read_text(encoding="utf-8"),
    )
    assert not problems, problems


@_needs_internal_build_files
def test_demo_image_installs_only_hashed_files() -> None:
    """The public demo runs the packages of the API image, checked the same way."""

    problems = _demo_install_problems(
        _DEMO_DOCKERFILE.read_text(encoding="utf-8"),
        _ROOT_DOCKERIGNORE.read_text(encoding="utf-8"),
    )
    assert not problems, problems


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (
            "COPY pyproject.toml README.md requirements-image.txt requirements-build.txt ./",
            "COPY pyproject.toml README.md requirements-build.txt ./",
            "core/Dockerfile: requirements-image.txt is not copied into the build",
        ),
        (
            "pip install --require-hashes --only-binary=:all: -r requirements-build.txt",
            "pip install --require-hashes -r requirements-build.txt",
            "core/Dockerfile: pip and the build backend are not installed from hashed pins",
        ),
        (
            "install --require-hashes --only-binary=:all: -r requirements-image.txt",
            "install --no-index -r requirements-image.txt",
            "core/Dockerfile: the runtime packages are not installed from hashed pins",
        ),
        (
            "pip wheel --no-deps --no-build-isolation ",
            "pip wheel --no-deps ",
            "core/Dockerfile: procworks is built in an isolated (unpinned) environment",
        ),
        (
            "python -m venv --without-pip /opt/venv",
            "python -m venv /opt/venv",
            "core/Dockerfile: the runtime environment is created with pip in it",
        ),
        (
            "install --no-deps --no-index /tmp/wheel/",
            "install --no-deps /tmp/wheel/",
            "core/Dockerfile: 'pip install --no-deps /tmp/wheel/procworks-*.whl' neither "
            "checks hashes nor switches the package index off",
        ),
        (
            "sys.exit('Image weicht von requirements-image.txt ab: '",
            "sys.exit('differs: '",
            "core/Dockerfile: no build check that the image holds exactly the pinned set",
        ),
    ],
)
def test_hash_locked_install_check_names_the_missing_safeguard(
    old: str, new: str, reason: str
) -> None:
    """Each removed safeguard of the real API Dockerfile is reported with its reason."""

    text = _API_DOCKERFILE.read_text(encoding="utf-8")
    assert old in _commands(text), f"test fixture out of date: {old!r} not in core/Dockerfile"
    ignore = _CORE_DOCKERIGNORE.read_text(encoding="utf-8")
    assert _hash_locked_install_problems(text.replace(old, new, 1), ignore) == [reason]


def test_hash_locked_install_check_notices_the_newest_pip() -> None:
    """The old first step, put back in front of the hashed install, is reported twice.

    Once by name (the newest ``pip`` of the day) and once by the general rule
    that no ``pip install`` may go without hash check or switched-off index.
    """

    text = _API_DOCKERFILE.read_text(encoding="utf-8")
    old = "RUN python -m venv /opt/build \\\n"
    assert old in text, "test fixture out of date: build venv line not in core/Dockerfile"
    mutated = text.replace(old, old + "    && /opt/build/bin/pip install --upgrade pip \\\n", 1)
    ignore = _CORE_DOCKERIGNORE.read_text(encoding="utf-8")
    assert _hash_locked_install_problems(mutated, ignore) == [
        "core/Dockerfile: fetches the newest pip without version or hash",
        "core/Dockerfile: 'pip install --upgrade pip' neither checks hashes "
        "nor switches the package index off",
    ]


def test_hash_locked_install_check_ignores_commands_quoted_in_comments() -> None:
    """Boundary: the explanation may name the command that is gone."""

    text = _API_DOCKERFILE.read_text(encoding="utf-8")
    quoted = "# formerly: RUN pip install --upgrade pip && pip install -c x .\n" + text
    ignore = _CORE_DOCKERIGNORE.read_text(encoding="utf-8")
    assert _hash_locked_install_problems(quoted, ignore) == []


@pytest.mark.parametrize("pattern", ["*.txt", "requirements-image.txt", "requirements-*.txt"])
def test_hash_locked_install_check_notices_an_ignored_pin_file(pattern: str) -> None:
    """Boundary: a ``.dockerignore`` entry would make the COPY fail or vanish."""

    text = _API_DOCKERFILE.read_text(encoding="utf-8")
    ignore = _CORE_DOCKERIGNORE.read_text(encoding="utf-8") + f"\n{pattern}\n"
    problems = _hash_locked_install_problems(text, ignore)
    assert (
        "core/Dockerfile: .dockerignore keeps requirements-image.txt out of the build context"
        in problems
    ), problems


@_needs_internal_build_files
@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (
            " core/requirements-image.txt ./",
            " ./",
            "deploy/demo/Dockerfile: core/requirements-image.txt is not copied into the build",
        ),
        (
            "install --require-hashes --only-binary=:all: -r requirements-image.txt",
            "install -r requirements-image.txt",
            "deploy/demo/Dockerfile: requirements-image.txt is not installed in hash-checking mode",
        ),
        (
            "install --require-hashes --only-binary=:all: -r requirements-build.txt",
            "install --upgrade pip hatchling",
            "deploy/demo/Dockerfile: requirements-build.txt is not installed in hash-checking mode",
        ),
        (
            "pip wheel --no-deps --no-build-isolation ",
            "pip wheel --no-deps ",
            "deploy/demo/Dockerfile: procworks is built in an isolated (unpinned) environment",
        ),
        (
            "&& rm -rf /opt/build ",
            "&& rm -rf ",
            "deploy/demo/Dockerfile: the build tools stay in the finished image",
        ),
    ],
)
def test_demo_install_check_names_the_missing_step(old: str, new: str, reason: str) -> None:
    """Each removed safeguard of the real demo Dockerfile is reported with its reason."""

    text = _DEMO_DOCKERFILE.read_text(encoding="utf-8")
    assert old in _commands(text), f"test fixture out of date: {old!r} not in the demo Dockerfile"
    ignore = _ROOT_DOCKERIGNORE.read_text(encoding="utf-8")
    assert _demo_install_problems(text.replace(old, new, 1), ignore) == [reason]


@_needs_internal_build_files
def test_demo_install_check_notices_an_ignored_pin_file() -> None:
    """Boundary: a ``.dockerignore`` entry would make the COPY fail or vanish."""

    text = _DEMO_DOCKERFILE.read_text(encoding="utf-8")
    ignore = _ROOT_DOCKERIGNORE.read_text(encoding="utf-8") + "\n*.txt\n"
    assert _demo_install_problems(text, ignore) == [
        "deploy/demo/Dockerfile: .dockerignore keeps core/requirements-image.txt "
        "out of the build context",
        "deploy/demo/Dockerfile: .dockerignore keeps core/requirements-build.txt "
        "out of the build context",
    ]


# --- the base image is fixed by content, not only by name ------------------------

#: ``FROM [--platform=...] <image> [AS <stage>]``.
_FROM_LINE = re.compile(
    r"^FROM\s+(?:--platform=\S+\s+)?(?P<image>\S+)(?:\s+AS\s+(?P<stage>\S+))?\s*$",
    re.IGNORECASE,
)
#: ``name:tag@sha256:<64 hex digits>`` -- tag for the reader and for Dependabot
#: (it follows the tag and raises the digest), digest for the content.
_TAG_AND_DIGEST = re.compile(r"(?P<name>[^\s:@]+):(?P<tag>[^\s:@]+)@sha256:[0-9a-f]{64}")

#: Dockerfiles whose base images are pinned by digest: both shipped images.
_DIGEST_PINNED_DOCKERFILES = [
    ("core/Dockerfile", _API_DOCKERFILE),
    ("web/Dockerfile", _WEB_DOCKERFILE),
]


def _base_image_problems(name: str, dockerfile: str) -> list[str]:
    """List every base image of a Dockerfile that is not fixed by content.

    The assurance: every build of a commit starts from the same base image.
    ``python:3.12-slim@sha256:...`` names exactly one image (for a multi-arch
    build: the digest of the image *index*, so both architectures resolve from
    it). The tag stays next to the digest: without it nobody can read which
    release the digest is, and Dependabot has nothing to follow.

    A ``FROM`` that names an earlier stage of the same file is not a base
    image and is skipped. All stages that start from the same ``name:tag``
    must use the same digest -- the image is built from one base, not two.

    :param name: path of the Dockerfile, used in the messages.
    :param dockerfile: text of that Dockerfile.
    :returns: one message per problem as ``<file>:<line>: ...``; a file without
        any base image is a problem as well (the check would pass for nothing).
    """

    problems = []
    stages: set[str] = set()
    digests: dict[str, set[str]] = {}
    for number, line in enumerate(dockerfile.split("\n"), start=1):  # as the build does
        found = _FROM_LINE.match(line.strip())
        if found is None:
            continue
        image, stage = found.group("image"), found.group("stage")
        if image.lower() not in stages and image.lower() != "scratch":
            pinned = _TAG_AND_DIGEST.fullmatch(image)
            if pinned is not None:
                tagged = f"{pinned.group('name')}:{pinned.group('tag')}"
                digests.setdefault(tagged, set()).add(image.rpartition("@")[2])
            elif re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", image):
                problems.append(f"{name}:{number}: {image} has a digest but no tag")
            else:
                problems.append(f"{name}:{number}: {image} is not pinned to a digest")
        if stage:
            stages.add(stage.lower())
    for tagged, found_digests in sorted(digests.items()):
        if len(found_digests) > 1:
            problems.append(f"{name}: the stages use different digests of {tagged}")
    if not digests and not problems:
        problems.append(f"{name}: no base image found")
    return problems


@pytest.mark.parametrize(
    ("name", "path"), _DIGEST_PINNED_DOCKERFILES, ids=[n for n, _ in _DIGEST_PINNED_DOCKERFILES]
)
def test_base_images_are_pinned_to_a_digest(name: str, path: Path) -> None:
    """Every stage starts from an image named by tag *and* digest."""

    assert _base_image_problems(name, path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    ("pattern", "replacement", "reason"),
    [
        (
            r"(FROM python:3\.12-slim)@sha256:[0-9a-f]{64}( AS runtime)",
            r"\1\2",
            r"core/Dockerfile:\d+: python:3\.12-slim is not pinned to a digest",
        ),
        (
            r"FROM python:3\.12-slim(@sha256:[0-9a-f]{64} AS runtime)",
            r"FROM python\1",
            r"core/Dockerfile:\d+: python@sha256:[0-9a-f]{64} has a digest but no tag",
        ),
        (
            # Another digest for one stage: the same one read backwards.
            r"(FROM python:3\.12-slim@sha256:)([0-9a-f]{64})( AS runtime)",
            lambda found: found.group(1) + found.group(2)[::-1] + found.group(3),
            r"core/Dockerfile: the stages use different digests of python:3\.12-slim",
        ),
        (
            r"(FROM python:3\.12-slim@sha256:[0-9a-f]{60})[0-9a-f]{4}( AS runtime)",
            r"\1\2",
            r"core/Dockerfile:\d+: python:3\.12-slim@sha256:[0-9a-f]{60} is not pinned to a digest",
        ),
    ],
)
def test_base_image_check_names_the_movable_reference(
    pattern: str, replacement: str | Callable[[re.Match[str]], str], reason: str
) -> None:
    """A bare tag, a bare digest, two different digests and a cut-off one are named."""

    text = _API_DOCKERFILE.read_text(encoding="utf-8")
    mutated, count = re.subn(pattern, replacement, text, count=1)
    assert count == 1, f"test fixture out of date: {pattern!r} not in core/Dockerfile"
    problems = _base_image_problems("core/Dockerfile", mutated)
    assert len(problems) == 1 and re.fullmatch(reason, problems[0]), problems


@pytest.mark.parametrize(
    ("pattern", "tag"),
    [
        (r"(caddy:[\d.]+-builder-alpine)@sha256:[0-9a-f]{64}( AS builder)", "builder-alpine"),
        (r"(caddy:[\d.]+-alpine)@sha256:[0-9a-f]{64}()", "alpine"),
    ],
    ids=["builder", "runtime"],
)
def test_base_image_check_covers_both_stages_of_the_web_image(pattern: str, tag: str) -> None:
    """Dropping the digest of either Caddy stage is reported with that stage's tag.

    The builder line carries ``--platform=$BUILDPLATFORM`` and compiles the
    server that ships, so it matters as much as the runtime base.
    """

    text = _WEB_DOCKERFILE.read_text(encoding="utf-8")
    mutated, count = re.subn(pattern, r"\1\2", text, count=1)
    assert count == 1, f"test fixture out of date: {pattern!r} not in web/Dockerfile"
    problems = _base_image_problems("web/Dockerfile", mutated)
    expected = rf"web/Dockerfile:\d+: caddy:[\d.]+-{tag} is not pinned to a digest"
    assert len(problems) == 1 and re.fullmatch(expected, problems[0]), problems


def test_base_image_check_skips_stage_references_and_rejects_an_empty_file() -> None:
    """Boundary: ``FROM <earlier stage>`` is no base image; nothing to check fails."""

    digest = "a" * 64
    staged = (
        f"FROM --platform=$BUILDPLATFORM golang:1.26@sha256:{digest} AS build\n"
        "FROM build AS test\n"
        "FROM scratch\n"
    )
    assert _base_image_problems("x/Dockerfile", staged) == []
    assert _base_image_problems("x/Dockerfile", "RUN true\n") == [
        "x/Dockerfile: no base image found"
    ]


# --- distrusted root certificates ------------------------------------------------

#: Root certificates both images must not trust: emSign Root CA G1/C1 and emSign
#: ECC Root CA G3/C3, whose intermediates have compromised keys (removed from
#: ``certifi`` with 2026.10.18). Debian's and Alpine's ``ca-certificates`` still
#: shipped some of them on 2026-11-27. Name in ``/etc/ca-certificates.conf`` ->
#: SHA-256 fingerprint.
_DISTRUSTED_ROOTS = {
    "emSign_Root_CA_-_G1": "40f6af0346a99aa1cd1d555a4e9cce62c7f9634603ee406615833dc8c8d00367",
    "emSign_Root_CA_-_C1": "125609aa301da0a249b97a8239cb6a34216f44dcac9f3954b14292f2e8c8608f",
    "emSign_ECC_Root_CA_-_G3": "86a1ecba089c4a8d3bbe2734c612ba341d813e043cf9e8a862cd5c57a36bbe6b",
    "emSign_ECC_Root_CA_-_C3": "bc4d809b15189d78db3e1d8cf4f9726a795da1643ca5f1358e1ddb0edc0d7eb3",
}


def _distrust_problems(image: str, dockerfile: str) -> list[str]:
    """Check that an image deselects the four roots and verifies it while building.

    Three steps, each easy to lose in a later edit: the ``!`` deselection in
    ``/etc/ca-certificates.conf`` (by the ``sed`` that names every root), the
    rebuild of the store (``update-ca-certificates --fresh``), and the build
    check that fails when a root is still trusted. The API image checks by
    fingerprint (Python is there); the web image has no Python and compares
    the certificate body with the bundle in the shell.

    :param image: ``"api"`` or ``"web"``.
    :param dockerfile: the Dockerfile text to check.
    :returns: one message per missing step, naming the file; empty if complete.
    """

    name = "core/Dockerfile" if image == "api" else "web/Dockerfile"
    problems = []
    deselect = re.search(r"^RUN sed -i -E '[^']*' /etc/ca-certificates\.conf", dockerfile, re.M)
    for root in _DISTRUSTED_ROOTS:
        short = root.removeprefix("emSign_")
        if deselect is None or short not in deselect.group(0):
            problems.append(f"{name}: {root} is not deselected")
    if "update-ca-certificates --fresh" not in dockerfile:
        problems.append(f"{name}: the trust store is not rebuilt")
    if image == "api":
        missing = [fp for fp in _DISTRUSTED_ROOTS.values() if fp not in dockerfile]
        if missing or "weiterhin vertrauenswuerdig" not in dockerfile:
            problems.append(f"{name}: no build check of the distrusted roots")
    elif not all(root in dockerfile for root in _DISTRUSTED_ROOTS) or (
        "weiterhin vertrauenswuerdig" not in dockerfile
    ):
        problems.append(f"{name}: no build check of the distrusted roots")
    return problems


@pytest.mark.parametrize("image", ["api", "web"])
def test_images_do_not_trust_the_compromised_emsign_roots(image: str) -> None:
    path = _API_DOCKERFILE if image == "api" else _WEB_DOCKERFILE
    assert _distrust_problems(image, path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    ("image", "old", "new", "reason"),
    [
        (
            "api",
            "Root_CA_-_G1|Root_CA_-_C1|ECC_Root_CA_-_C3|ECC_Root_CA_-_G3",
            "Root_CA_-_G1|Root_CA_-_C1|ECC_Root_CA_-_C3",
            "core/Dockerfile: emSign_ECC_Root_CA_-_G3 is not deselected",
        ),
        (
            "api",
            "update-ca-certificates --fresh > /dev/null",
            "true",
            "core/Dockerfile: the trust store is not rebuilt",
        ),
        (
            "api",
            "sys.exit('weiterhin vertrauenswuerdig: '",
            "sys.exit('left: '",
            "core/Dockerfile: no build check of the distrusted roots",
        ),
        (
            "web",
            "case \"$bundle\" in *\"$body\"*) echo \"weiterhin vertrauenswuerdig: $name\"",
            "case \"$bundle\" in *\"$body\"*) echo \"still trusted: $name\"",
            "web/Dockerfile: no build check of the distrusted roots",
        ),
    ],
)
def test_distrust_check_names_the_missing_step(
    image: str, old: str, new: str, reason: str
) -> None:
    """Each removed step of the real Dockerfile is reported with its reason."""

    path = _API_DOCKERFILE if image == "api" else _WEB_DOCKERFILE
    text = path.read_text(encoding="utf-8")
    assert old in text, f"test fixture out of date: {old!r} not in {path.name}"
    assert _distrust_problems(image, text.replace(old, new, 1)) == [reason]
