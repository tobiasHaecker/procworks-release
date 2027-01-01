# SPDX-License-Identifier: BUSL-1.1
"""Operator settings of the bundled stack live in ``deploy/.env`` only.

An update replaces every file of the checkout, the Compose file included;
``deploy/.env`` is not part of it and stays. A setting made there -- the
address for HTTPS, the passphrase of the backups, the database password --
survives every update. So:

* every operator setting is a ``${VAR:-default}`` in the Compose file,
* ``deploy/.env.example`` names every variable the Compose file reads,
* no operator guide tells anybody to edit the Compose file for a setting,
* the database account is one pair of variables for the database, the API
  and the backup, and the API container percent-encodes it into its
  connection URL, so a password may contain any character.

Checked as text and with the container start script run under ``sh`` (a
stand-in replaces ``alembic``); no Docker and no database are needed.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from operator_guides import all_guides, integration_guide
from sqlalchemy.engine import make_url

_REPO = Path(__file__).resolve().parents[2]
_DEPLOY = _REPO / "deploy"
_COMPOSE = _DEPLOY / "docker-compose.full.yml"
_ENV_EXAMPLE = _DEPLOY / ".env.example"
_ENTRYPOINT = _REPO / "core" / "docker-entrypoint.sh"
_DEV_COMPOSE = _REPO / "core" / "deploy" / "docker-compose.yml"

#: The operator guides of this checkout (the quick start is the README at the
#: root of a delivered checkout); a guide that is missing is skipped.
_GUIDES = all_guides()

_needs_deploy = pytest.mark.skipif(not _COMPOSE.is_file(), reason="no deploy/")
_needs_sh = pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh")


def _service(compose: str, name: str) -> str:
    """The text of one service block of the Compose file (up to the next
    block at the same indentation or the top-level ``volumes:``)."""

    start = compose.index(f"\n  {name}:\n")
    rest = compose[start + 1 :]
    end = re.search(r"\n(  [a-z][a-z0-9_-]*:\n|[a-z])", rest[len(name) + 3 :])
    return rest if end is None else rest[: end.start() + len(name) + 3]


def compose_variables(compose: str) -> set[str]:
    """Every variable the Compose file takes from the operator's environment
    (``${NAME`` ...; ``$$NAME`` is evaluated inside the container and is not one)."""

    return set(re.findall(r"(?<!\$)\$\{([A-Z][A-Z0-9_]*)", compose))


def documented_variables(env_example: str) -> set[str]:
    """Every variable ``.env.example`` names: a line ``NAME=...``, active or
    commented out with a single ``#``."""

    return set(re.findall(r"(?m)^#? ?([A-Z][A-Z0-9_]*)=", env_example))


#: What an operator sets, per service, with the default the stack starts with.
_PASSED_THROUGH = {
    "postgres": {
        "POSTGRES_USER": "${PROCWORKS_DB_USER:-process}",
        "POSTGRES_PASSWORD": "${PROCWORKS_DB_PASSWORD:-process}",
    },
    "api": {
        "PROCWORKS_DB_USER": "${PROCWORKS_DB_USER:-process}",
        "PROCWORKS_DB_PASSWORD": "${PROCWORKS_DB_PASSWORD:-process}",
        "PROCWORKS_AUTH": "${PROCWORKS_AUTH:-password}",
        "PROCWORKS_ADMIN_NAME": "${PROCWORKS_ADMIN_NAME:-}",
        "PROCWORKS_SESSION_TTL_MINUTES": "${PROCWORKS_SESSION_TTL_MINUTES:-}",
        "PROCWORKS_CORS_ORIGINS": "${PROCWORKS_CORS_ORIGINS:-}",
        "PROCWORKS_JWT_ISSUER": "${PROCWORKS_JWT_ISSUER:-}",
        "PROCWORKS_JWT_AUDIENCE": "${PROCWORKS_JWT_AUDIENCE:-}",
        "PROCWORKS_JWT_JWKS_URL": "${PROCWORKS_JWT_JWKS_URL:-}",
        "PROCWORKS_JWT_HS256_SECRET": "${PROCWORKS_JWT_HS256_SECRET:-}",
        # An empty claim name would not mean "default" to the server.
        "PROCWORKS_JWT_ROLES_CLAIM": "${PROCWORKS_JWT_ROLES_CLAIM:-roles}",
        "PROCWORKS_JWT_AGENT_CLAIM": "${PROCWORKS_JWT_AGENT_CLAIM:-agent_id}",
        "PROCWORKS_JWT_SCOPES_CLAIM": "${PROCWORKS_JWT_SCOPES_CLAIM:-scope}",
        "PROCWORKS_JWT_AUTHORIZE_URL": "${PROCWORKS_JWT_AUTHORIZE_URL:-}",
        "PROCWORKS_JWT_TOKEN_URL": "${PROCWORKS_JWT_TOKEN_URL:-}",
        "PROCWORKS_JWT_CLIENT_ID": "${PROCWORKS_JWT_CLIENT_ID:-}",
        "PROCWORKS_JWT_OIDC_SCOPES": "${PROCWORKS_JWT_OIDC_SCOPES:-}",
        "PROCWORKS_WEBHOOK_ALLOWLIST": "${PROCWORKS_WEBHOOK_ALLOWLIST:-}",
        "PROCWORKS_EGRESS_DENY": "${PROCWORKS_EGRESS_DENY:-}",
        "PROCWORKS_EGRESS_REQUIRE_HTTPS": "${PROCWORKS_EGRESS_REQUIRE_HTTPS:-}",
        "PROCWORKS_PUSH_ENDPOINTS": "${PROCWORKS_PUSH_ENDPOINTS:-}",
        "PROCWORKS_CONNECTIONS": "${PROCWORKS_CONNECTIONS:-}",
        "PROCWORKS_SECRET_REFS": "${PROCWORKS_SECRET_REFS:-}",
        "PROCWORKS_MAX_BODY_BYTES": "${PROCWORKS_MAX_BODY_BYTES:-}",
    },
    "web": {
        "SITE_ADDRESS": "${SITE_ADDRESS:-:80}",
        "ACME_EMAIL": "${ACME_EMAIL:-admin@example.invalid}",
    },
    "backup": {
        "PGUSER": "${PROCWORKS_DB_USER:-process}",
        "PGPASSWORD": "${PROCWORKS_DB_PASSWORD:-process}",
        "BACKUP_CRON": "${BACKUP_CRON:-0 2 * * *}",
        "BACKUP_KEEP_DAILY": "${BACKUP_KEEP_DAILY:-14}",
        "BACKUP_KEEP_WEEKLY": "${BACKUP_KEEP_WEEKLY:-8}",
        "BACKUP_KEEP_MONTHLY": "${BACKUP_KEEP_MONTHLY:-6}",
        "BACKUP_PASSPHRASE": "${BACKUP_PASSPHRASE:-}",
        "BACKUP_SYNC_CMD": "${BACKUP_SYNC_CMD:-}",
        "BACKUP_ALERT_WEBHOOK": "${BACKUP_ALERT_WEBHOOK:-}",
    },
}


@_needs_deploy
@pytest.mark.parametrize("service", sorted(_PASSED_THROUGH))
def test_operator_settings_reach_the_service_from_the_environment(service: str) -> None:
    block = _service(_COMPOSE.read_text(encoding="utf-8"), service)

    for name, value in _PASSED_THROUGH[service].items():
        assert f'      {name}: "{value}"\n' in block, f"{service}: {name} is not passed through"


@_needs_deploy
def test_the_database_account_is_never_a_fixed_value_in_the_stack() -> None:
    """One pair of variables for all three services -- a fixed password in
    one place would lock the other two out as soon as the operator sets one."""

    compose = _COMPOSE.read_text(encoding="utf-8")
    settings = "\n".join(
        line for line in compose.splitlines() if not line.lstrip().startswith("#")
    )

    assert "process:process" not in settings
    assert not re.search(r"(POSTGRES_PASSWORD|PGPASSWORD):\s*process\b", settings)
    assert not re.search(r"pg_isready -U process\b", settings)
    assert (
        'DATABASE_URL: "postgresql+psycopg://${PROCWORKS_DB_USER:-process}:'
        '${PROCWORKS_DB_PASSWORD:-process}@postgres:5432/procworks"'
    ) in _service(compose, "api")


@_needs_deploy
def test_the_env_example_names_every_variable_the_stack_reads() -> None:
    wanted = compose_variables(_COMPOSE.read_text(encoding="utf-8"))
    documented = documented_variables(_ENV_EXAMPLE.read_text(encoding="utf-8"))

    assert wanted - documented == set(), "missing in deploy/.env.example"
    # ... and nothing the stack would ignore
    assert documented - wanted == set(), "deploy/.env.example names a variable nobody reads"


#: Variables a guide names for a way to run the server without this stack.
#: The value says which variable carries the same setting into the stack.
_OTHER_WAY_IN_THE_STACK = {
    # a file path, for a server started by hand; the file would have to exist
    # inside the container
    "PROCWORKS_TOKENS": "PROCWORKS_TOKENS_JSON",
}


def settings_without_effect(guide: str, compose: str) -> list[str]:
    """Settings a guide names that would change nothing in the bundled stack.

    Args:
        guide: text of an operator guide.
        compose: text of the Compose file.

    Returns:
        The ``PROCWORKS_*`` names of the guide, sorted, that neither reach
        the API container (a key of its ``environment``) nor are read by the
        Compose file itself (a port, the image version, the log limits). A
        name of :data:`_OTHER_WAY_IN_THE_STACK` counts as the variable that
        stands in for it. A name that ends in ``_`` is the beginning of a
        family of names (``PROCWORKS_WEBHOOK_SECRET_<NAME>``), not a setting.
    """

    api = set(re.findall(r"(?m)^      ([A-Z][A-Z0-9_]*):", _service(compose, "api")))
    known = api | compose_variables(compose)
    named = set(re.findall(r"\bPROCWORKS_[A-Z0-9_]*[A-Z0-9]\b", guide))
    return sorted(
        name for name in named if _OTHER_WAY_IN_THE_STACK.get(name, name) not in known
    )


@_needs_deploy
@pytest.mark.parametrize(
    "guide", (*_GUIDES, integration_guide()), ids=lambda path: path.name
)
def test_every_setting_a_guide_names_takes_effect_in_the_stack(guide: Path) -> None:
    if not guide.is_file():
        pytest.skip(f"{guide.name} is not part of this checkout")

    assert settings_without_effect(
        guide.read_text(encoding="utf-8"), _COMPOSE.read_text(encoding="utf-8")
    ) == []


def test_the_effect_check_names_a_setting_the_stack_drops() -> None:
    compose = (
        "services:\n  api:\n    environment:\n"
        '      PROCWORKS_AUTH: "${PROCWORKS_AUTH:-password}"\n'
        '      PROCWORKS_TOKENS_JSON: "${PROCWORKS_TOKENS_JSON:-}"\n'
        "  web:\n    environment:\n"
        '      PROCWORKS_ONLY_FOR_WEB: "fixed"\n'
        '    ports: ["${PROCWORKS_HTTP_PORT:-80}:80"]\n'
        "volumes:\n"
    )
    guide = (
        "Setzen Sie `PROCWORKS_AUTH`, `PROCWORKS_HTTP_PORT` oder `PROCWORKS_TOKENS`;\n"
        "Namen wie `PROCWORKS_WEBHOOK_SECRET_<NAME>` sind frei.\n"
        "PROCWORKS_NOWHERE=1 und PROCWORKS_ONLY_FOR_WEB=1\n"
    )

    assert settings_without_effect(guide, compose) == [
        "PROCWORKS_NOWHERE", "PROCWORKS_ONLY_FOR_WEB",
    ]


@pytest.mark.skipif(not (_DEPLOY / "helm").is_dir(), reason="no Helm chart")
def test_the_chart_says_how_the_signing_secrets_reach_the_server() -> None:
    """Under Kubernetes every further setting is a key of one Secret
    (``api.envFromSecret``); the chart hands all of its keys over and names
    this one where the operator looks for it."""

    values = (_DEPLOY / "helm" / "values.yaml").read_text(encoding="utf-8")
    comment = values[: values.index("  envFromSecret:")].rsplit("\n  adminSecret:", 1)[1]
    template = (_DEPLOY / "helm" / "templates" / "api-deployment.yaml").read_text("utf-8")

    assert "PROCWORKS_SECRET_REFS" in comment and "<NAME>_SECRET" in comment
    assert re.search(
        r"with \.Values\.api\.envFromSecret \}\}[^}]*envFrom:\r?\n\s+- secretRef:", template
    )


@pytest.mark.skipif(not (_DEPLOY / "helm").is_dir(), reason="no Helm chart")
@pytest.mark.parametrize(
    "name",
    [
        "PROCWORKS_WEBHOOK_ALLOWLIST",
        "PROCWORKS_EGRESS_DENY",
        "PROCWORKS_EGRESS_REQUIRE_HTTPS",
    ],
)
def test_the_chart_names_the_limits_for_outbound_connections(name: str) -> None:
    """They reach the server through ``api.envFromSecret`` like every further
    setting, so the chart has to name them there. That the Secret is handed
    over is checked by the test above."""

    values = (_DEPLOY / "helm" / "values.yaml").read_text(encoding="utf-8")
    comment = values[: values.index("  envFromSecret:")].rsplit("\n  adminSecret:", 1)[1]

    assert re.search(rf"\b{name}\b", comment), f"{name} is not named at api.envFromSecret"


def test_the_variable_readers_tell_container_variables_from_operator_variables() -> None:
    compose = (
        'A: "${ONE:-}"\nB: "x${TWO}y${THREE:?needed}"\n'
        'test: ["CMD-SHELL", "pg_isready -U \\"$$POSTGRES_USER\\" ${FOUR:-4} $${NOT_ONE}"]\n'
    )
    example = "ONE=1\n# TWO=\n#THREE=3\n## HEADING=no\n#   INDENTED=no\ntext FIVE=5\n"

    assert compose_variables(compose) == {"ONE", "TWO", "THREE", "FOUR"}
    assert documented_variables(example) == {"ONE", "TWO", "THREE"}


_OPERATOR_KEYS = (
    r"POSTGRES_[A-Z_]+|PG[A-Z]+|DATABASE_URL|SITE_ADDRESS|ACME_EMAIL|API_UPSTREAM"
    r"|BACKUP_[A-Z_]+|CADDY_[A-Z_]+|PROCWORKS_[A-Z0-9_]+"
)


def compose_edit_instructions(guide: str) -> list[str]:
    """Places where a guide makes the reader edit the Compose file for a
    setting: a setting written in YAML form (``NAME: value``, as it would
    stand in the Compose file -- ``deploy/.env`` uses ``NAME=value``), the
    account ``process:process`` as a value to keep, or the Compose file
    opened in an editor."""

    found = []
    for number, line in enumerate(guide.splitlines(), start=1):
        if re.match(rf"\s*#?\s*({_OPERATOR_KEYS}):(\s|$)", line):
            found.append(f"{number}: setting in Compose form: {line.strip()}")
        if "process:process" in line:
            found.append(f"{number}: fixed database account: {line.strip()}")
        if re.search(r"(notepad|nano|vi|vim|code)\s+\S*docker-compose\.full\.yml", line):
            found.append(f"{number}: opens the Compose file in an editor: {line.strip()}")
    return found


@pytest.mark.parametrize("guide", _GUIDES, ids=lambda path: path.name)
def test_no_operator_guide_makes_the_reader_edit_the_compose_file(guide: Path) -> None:
    if not guide.is_file():
        pytest.skip(f"{guide.name} is not part of this checkout")

    assert compose_edit_instructions(guide.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        ("      POSTGRES_PASSWORD: <SICHERES-DB-PASSWORT>", "setting in Compose form"),
        ('      SITE_ADDRESS: "prozesse.example.com"   # statt ":80"', "setting in Compose form"),
        ('      # PROCWORKS_SESSION_TTL_MINUTES: "720"', "setting in Compose form"),
        ('      BACKUP_PASSPHRASE: "geheim"', "setting in Compose form"),
        ("DATABASE_URL=postgresql+psycopg://process:process@postgres/x", "fixed database account"),
        ("notepad deploy\\docker-compose.full.yml", "opens the Compose file in an editor"),
    ],
)
def test_the_guide_check_names_what_it_found(line: str, reason: str) -> None:
    assert [hit.split(": ", 2)[1] for hit in compose_edit_instructions(f"Text\n{line}\n")] == [
        reason
    ]


def test_the_guide_check_accepts_settings_in_env_form() -> None:
    guide = (
        "Setzen Sie `SITE_ADDRESS` in `deploy/.env`:\n\n```ini\n"
        "SITE_ADDRESS=prozesse.example.com\n# BACKUP_PASSPHRASE=...\n```\n"
        "Die Datei `deploy/docker-compose.full.yml` bleibt unverändert.\n"
        "docker compose -f deploy/docker-compose.full.yml up -d\n"
    )

    assert compose_edit_instructions(guide) == []


@pytest.mark.skipif(not _DEV_COMPOSE.is_file(), reason="no development Compose file")
def test_the_development_database_is_published_on_the_local_interface_only() -> None:
    """The file is for a developer's own machine; its account is publicly
    known. Published without an address, the port would be open on every
    interface of whatever machine it is started on."""

    compose = _DEV_COMPOSE.read_text(encoding="utf-8")
    ports = re.findall(r'(?m)^\s*-\s*"?([0-9.:\[\]a-f]+)"?\s*$', compose.split("ports:", 1)[1]
                       .split("volumes:", 1)[0])

    assert ports == ["127.0.0.1:5432:5432"]


# --- the container start script builds the connection URL from the parts ----


def _url_after_entrypoint(
    tmp_path: Path, extra: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run the start script with ``extra`` in the environment and let it print
    the ``DATABASE_URL`` the server would get. ``alembic`` is a stand-in (no
    database); ``python`` is this interpreter, as in the image's venv."""

    fake = tmp_path / "bin"
    fake.mkdir(exist_ok=True)
    (fake / "alembic").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (fake / "python").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    for name in ("alembic", "python"):
        (fake / name).chmod(0o755)
    env = {k: v for k, v in os.environ.items()
           if k != "DATABASE_URL" and not k.startswith("PROCWORKS_DB_")}
    env["PATH"] = f"{fake}{os.pathsep}{env.get('PATH', '')}"
    env.update(extra)
    return subprocess.run(  # noqa: S603 - fixed arguments, files of this repository
        ["sh", str(_ENTRYPOINT), "sh", "-c", 'printf "%s" "$DATABASE_URL"'],
        env=env, capture_output=True, text=True, timeout=30, check=False,
    )


_PARTS = {"PROCWORKS_DB_HOST": "postgres", "PROCWORKS_DB_USER": "process"}

#: Passwords with every character that has a meaning inside a URL.
_AWKWARD_PASSWORDS = [
    "p@ss", "a:b", "a/b", "100%", "a#b", "a?b=c&d", "p@ss:w/o%rd#1", "%40", "a b", "ä€", "$HOME`x`",
    "'\"\\",
]


@_needs_sh
@pytest.mark.parametrize("password", _AWKWARD_PASSWORDS)
def test_the_start_script_encodes_any_password_into_the_url(tmp_path: Path, password: str) -> None:
    done = _url_after_entrypoint(
        tmp_path,
        {**_PARTS, "PROCWORKS_DB_PASSWORD": password,
         # what Compose interpolated without encoding -- must not survive
         "DATABASE_URL": f"postgresql+psycopg://process:{password}@postgres:5432/procworks"},
    )

    assert done.returncode == 0, done.stderr
    url = make_url(done.stdout.rsplit("\n", 1)[-1])
    assert (url.drivername, url.username) == ("postgresql+psycopg", "process")
    assert url.password == password
    assert (url.host, url.port, url.database) == ("postgres", 5432, "procworks")
    assert dict(url.query) == {}


@_needs_sh
def test_the_start_script_encodes_the_user_and_takes_port_and_database(tmp_path: Path) -> None:
    done = _url_after_entrypoint(
        tmp_path,
        {"PROCWORKS_DB_HOST": "db.example.test", "PROCWORKS_DB_PORT": "6432",
         "PROCWORKS_DB_NAME": "pw_prod", "PROCWORKS_DB_USER": "pro@cess",
         "PROCWORKS_DB_PASSWORD": "x"},
    )

    assert done.returncode == 0, done.stderr
    url = make_url(done.stdout.rsplit("\n", 1)[-1])
    assert (url.username, url.password, url.host, url.port, url.database) == (
        "pro@cess", "x", "db.example.test", 6432, "pw_prod",
    )


@_needs_sh
def test_without_the_parts_a_given_url_is_left_alone(tmp_path: Path) -> None:
    """Kubernetes and plain ``docker run`` hand over ``DATABASE_URL`` itself."""

    given = "postgresql+psycopg://u:p%40ss@db:5432/x?sslmode=verify-full"
    done = _url_after_entrypoint(tmp_path, {"DATABASE_URL": given})

    assert done.returncode == 0, done.stderr
    assert done.stdout.rsplit("\n", 1)[-1] == given


@_needs_sh
def test_without_parts_and_without_url_there_is_still_no_url(tmp_path: Path) -> None:
    done = _url_after_entrypoint(tmp_path, {})

    assert done.returncode == 0, done.stderr
    assert done.stdout.rsplit("\n", 1)[-1] == ""
    assert "in-memory" in done.stdout


@_needs_sh
@pytest.mark.parametrize(
    ("parts", "named"),
    [
        ({"PROCWORKS_DB_HOST": "postgres/evil?x=", "PROCWORKS_DB_USER": "u"}, "PROCWORKS_DB_HOST"),
        ({"PROCWORKS_DB_HOST": "db", "PROCWORKS_DB_USER": "u", "PROCWORKS_DB_PORT": "54a"},
         "PROCWORKS_DB_PORT"),
        ({"PROCWORKS_DB_HOST": "db", "PROCWORKS_DB_USER": "u", "PROCWORKS_DB_NAME": "a?sslmode=x"},
         "PROCWORKS_DB_NAME"),
        ({"PROCWORKS_DB_HOST": "db", "PROCWORKS_DB_USER": ""}, "PROCWORKS_DB_USER"),
    ],
)
def test_a_broken_part_stops_the_start_and_is_named(
    tmp_path: Path, parts: dict[str, str], named: str
) -> None:
    """Never start with a half-built URL -- and never without a database,
    which would look like an empty system."""

    done = _url_after_entrypoint(tmp_path, {**parts, "PROCWORKS_DB_PASSWORD": "s3cret-value"})

    assert done.returncode != 0
    assert named in done.stderr
    assert "s3cret-value" not in done.stderr + done.stdout
    assert "postgresql" not in done.stdout  # the server command never ran


def test_the_migration_accepts_an_encoded_url(tmp_path: Path) -> None:
    """The migration step reads the same ``DATABASE_URL``. A ``%`` in it (any
    encoded character) reaches the database layer as it is -- it is never
    read as a placeholder of the configuration file, so the migration and
    with it the container start. Uses a SQLite file whose *name* carries the
    encoded character: this is about reading the URL, not about a database.
    The file that appears has the decoded name -- the URL arrived intact."""

    env = {**os.environ, "DATABASE_URL": f"sqlite:///{tmp_path}/with%40sign.db",
           "PYTHONPATH": str(_REPO / "core" / "src")}
    done = subprocess.run(  # noqa: S603 - fixed arguments, this interpreter
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=_REPO / "core", env=env, capture_output=True, text=True, timeout=300, check=False,
    )

    assert done.returncode == 0, done.stderr[-2000:]
    assert [path.name for path in tmp_path.iterdir()] == ["with@sign.db"]
