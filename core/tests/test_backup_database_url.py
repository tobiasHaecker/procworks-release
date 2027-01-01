# SPDX-License-Identifier: BUSL-1.1
"""The backup reaches the database exactly the way the server does.

Under Kubernetes the backup job gets nothing but ``DATABASE_URL`` -- the one
secret the API server reads. The shell library (``deploy/backup/lib.sh``)
turns it into the ``PG*`` variables of ``pg_dump``/``pg_restore``/``psql``.
Pinned here:

* account, password, host, port and database are read **like the server
  reads them** (compared against the server's own URL parser), including
  percent-encoded characters -- a strong password with ``@ : / % #`` works for
  the backup as it works for the server;
* what the URL says about **reaching and trusting** the database
  (``sslmode``, ``sslrootcert`` and the like) applies to the backup as well:
  a database the server only talks to over verified TLS is not dumped over
  an unverified connection;
* what the URL says about the server's own **session** (``options``,
  ``application_name``) is left out and named in the log -- a statement
  timeout of the server must not end a long dump;
* a database that does not answer is given up after a fixed time, unless the
  URL or the environment names another one;
* a URL the server could not use either is refused with the reason, and no
  message ever contains the URL or a part of the credentials.

Backup, self-test and restore share this one reading: none of the scripts
looks at the URL itself, and each of them -- started with nothing but
``DATABASE_URL`` -- hands the same account and password to every database
tool it calls.

Runs the library and the scripts in ``sh`` (no database needed; the database
tools are stand-ins that note the connection they were given).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

_REPO = Path(__file__).resolve().parents[2]
_SCRIPTS = _REPO / "deploy" / "backup"
_LIB = _SCRIPTS / "lib.sh"

pytestmark = [
    pytest.mark.skipif(not _LIB.is_file(), reason="no deploy/"),
    pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh"),
]

#: Every variable the library may export from the URL.
_VARIABLES = (
    "PGHOST", "PGHOSTADDR", "PGPORT", "PGUSER", "PGPASSWORD", "PGDATABASE",
    "PGSSLMODE", "PGSSLROOTCERT", "PGSSLCERT", "PGSSLKEY", "PGSSLCRL", "PGSSLCRLDIR",
    "PGSSLSNI", "PGSSLCERTMODE", "PGSSLNEGOTIATION", "PGSSLMINPROTOCOLVERSION",
    "PGSSLMAXPROTOCOLVERSION", "PGREQUIREPEER", "PGCHANNELBINDING", "PGREQUIREAUTH",
    "PGGSSENCMODE", "PGKRBSRVNAME", "PGGSSLIB", "PGCONNECT_TIMEOUT",
    "PGTARGETSESSIONATTRS", "PGPASSFILE", "PGSERVICE",
    "PGOPTIONS", "PGAPPNAME", "PGCLIENTENCODING",
)

#: Prints every variable of :data:`_VARIABLES` that is set, as ``NAME=value``
#: followed by the unit separator (a value may contain any other character).
_DUMP = "".join(
    f'[ -z "${{{name}+set}}" ] || printf \'%s=%s\\037\' {name} "${name}"; ' for name in _VARIABLES
)


def _load(url: str, **env: str) -> subprocess.CompletedProcess[str]:
    """Source the library with ``DATABASE_URL=url`` and print the ``PG*`` variables.

    The environment is minimal on purpose (``PATH`` only, plus ``env``): no
    ``PG*`` variable of the machine running the tests may leak in.

    :param url: the database URL as the secret would hold it.
    :param env: further variables of the container (e.g. an explicit ``PGHOST``).
    :returns: the finished process; a refused URL ends it with a non-zero status.
    """

    return subprocess.run(  # noqa: S603 - fixed arguments, files of this test
        ["sh", "-c", f'set -eu; . "{_LIB}"; {_DUMP}'],
        capture_output=True, text=True, check=False, timeout=30,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "DATABASE_URL": url, **env},
    )


def _variables(result: subprocess.CompletedProcess[str]) -> dict[str, str]:
    """The ``PG*`` variables a run of :func:`_load` printed.

    Log lines of the library (they start with ``ts=``) come before them and
    are skipped.
    """

    assert result.returncode == 0, result.stdout + result.stderr
    printed = result.stdout[result.stdout.rfind('"\n') + 2:] if 'msg="' in result.stdout \
        else result.stdout
    pairs = [item for item in printed.split("\x1f") if item]
    return dict(item.split("=", 1) for item in pairs)


def _env(url: str, **env: str) -> dict[str, str]:
    """Shorthand: the variables the library derives from ``url``."""

    return _variables(_load(url, **env))


#: URLs the server can use, with every character that needs care.
_SERVER_READABLE = [
    "postgresql+psycopg://process:process@postgres:5432/procworks",
    "postgresql://process:process@postgres/procworks",
    # the characters a generated password contains, percent-encoded
    "postgresql+psycopg://user:p%40ss%3Aw@host:5432/db?sslmode=verify-full",
    "postgresql+psycopg://user:a%40b%3Ac%2Fd%25e%23f%3Fg@db.example.com:6432/procworks",
    "postgresql+psycopg://us%40er%20one:a%20b%40c%3Ad%2Fe%25f%23g%3Fh@host:5432/db",
    "postgresql+psycopg://us%40er:pw@host/db",
    "postgresql+psycopg://user:%C3%A4%E2%82%AC%20x@host/db",
    "postgresql+psycopg://user:p%2Bw+x@host/db",          # "+" is no blank in a password
    "postgresql+psycopg://user:trailing%0A@host/db",
    # the same characters unencoded, as far as the server reads them
    "postgresql+psycopg://user:pa/ss@host:5432/db",
    "postgresql+psycopg://user:pa:ss@host:5432/db",
    "postgresql+psycopg://user:pa#ss@host:5432/db",
    "postgresql+psycopg://user:pa?ss@host:5432/db",
    "postgresql+psycopg://user:100%@host:5432/db",          # a "%" that encodes nothing
    "postgresql+psycopg://user:pa%zzss%4@host:5432/db",
    # shapes of the address
    "postgresql+psycopg://user:pw@[::1]:5433/db",
    "postgresql+psycopg://user:pw@[2001:db8::7]/db",
    "postgresql+psycopg://user:pw@10.0.0.5:5432/my%20db",
    "postgresql+psycopg://user@host/db",
    "postgresql+psycopg://host/db",
    "postgresql+psycopg://user:pw@host",
    "postgresql+psycopg://user:pw@host:5432/db?sslmode=require&sslrootcert=/etc/ca.pem",
]


@pytest.mark.parametrize("url", _SERVER_READABLE)
def test_the_backup_reads_the_url_like_the_server(url: str) -> None:
    server = make_url(url)

    backup = _env(url)

    assert backup.get("PGUSER") == server.username
    assert backup.get("PGPASSWORD") == server.password
    assert backup.get("PGHOST") == server.host
    assert backup.get("PGPORT") == str(server.port or 5432)
    assert backup.get("PGDATABASE") == server.database


def test_a_password_with_every_awkward_character_arrives_unchanged() -> None:
    backup = _env("postgresql+psycopg://user:a%40b%3Ac%2Fd%25e%23f%3Fg@db.example.com:6432/procworks")

    assert backup["PGPASSWORD"] == "a@b:c/d%e#f?g"
    assert backup["PGUSER"] == "user"
    assert (backup["PGHOST"], backup["PGPORT"]) == ("db.example.com", "6432")


def test_tls_settings_of_the_url_apply_to_the_backup() -> None:
    backup = _env(
        "postgresql+psycopg://user:p%40ss%3Aw@host:5432/db"
        "?sslmode=verify-full&sslrootcert=%2Fetc%2Fssl%2Fdb-ca.pem&channel_binding=require"
        "&connect_timeout=5"
    )

    assert backup["PGPASSWORD"] == "p@ss:w"
    assert backup["PGSSLMODE"] == "verify-full"
    assert backup["PGSSLROOTCERT"] == "/etc/ssl/db-ca.pem"
    assert backup["PGCHANNELBINDING"] == "require"
    assert backup["PGCONNECT_TIMEOUT"] == "5"


def test_without_tls_settings_none_are_invented() -> None:
    backup = _env("postgresql+psycopg://process:process@postgres:5432/procworks")

    assert set(backup) == {
        "PGHOST", "PGPORT", "PGUSER", "PGPASSWORD", "PGDATABASE", "PGCONNECT_TIMEOUT",
    }


@pytest.mark.parametrize(
    ("url", "env", "seconds"),
    [
        # Kubernetes: only the URL
        ("postgresql+psycopg://u:p@host/db", {}, "30"),
        ("postgresql+psycopg://u:p@host/db?connect_timeout=5", {}, "5"),
        ("postgresql+psycopg://u:p@host/db?connect_timeout=5", {"PGCONNECT_TIMEOUT": "9"}, "5"),
        ("postgresql+psycopg://u:p@host/db?connect_timeout=", {}, "30"),
        # the bundled stack: the variables themselves
        ("", {"PGHOST": "postgres"}, "30"),
        ("", {"PGHOST": "postgres", "PGCONNECT_TIMEOUT": ""}, "30"),
        ("", {"PGHOST": "postgres", "PGCONNECT_TIMEOUT": "120"}, "120"),
        # an operator who asks for no limit gets none
        ("", {"PGHOST": "postgres", "PGCONNECT_TIMEOUT": "0"}, "0"),
    ],
)
def test_connecting_has_a_time_limit(url: str, env: dict[str, str], seconds: str) -> None:
    """A server that accepts a connection and says nothing would otherwise keep
    a backup waiting without a word in the log."""

    assert _env(url, **env)["PGCONNECT_TIMEOUT"] == seconds


def test_an_address_given_as_a_parameter_is_used() -> None:
    backup = _env("postgresql+psycopg://user:pw@/db?host=%2Fvar%2Frun%2Fpostgresql&port=6000")

    assert backup["PGHOST"] == "/var/run/postgresql"
    assert backup["PGPORT"] == "6000"
    assert backup["PGDATABASE"] == "db"


def test_session_settings_of_the_server_do_not_reach_the_backup() -> None:
    """A statement timeout the server sets for itself would end a long dump."""

    result = _load(
        "postgresql+psycopg://user:pw@host/db"
        "?options=-c%20statement_timeout%3D5s&application_name=procworks-api&sslmode=require"
        "&client_encoding=utf8&keepalives=1"
    )
    backup = _variables(result)

    assert backup["PGSSLMODE"] == "require"
    assert not {"PGOPTIONS", "PGAPPNAME", "PGCLIENTENCODING"} & set(backup)
    # named in the log, by name only
    line = next(line for line in result.stdout.splitlines() if "not applied" in line)
    assert "level=info" in line
    assert line.endswith(
        'msg="DATABASE_URL: not applied to backup and restore: '
        'options application_name client_encoding keepalives"'
    )
    assert "statement_timeout" not in result.stdout


@pytest.mark.parametrize("query", ["password=s3&cret", "password=s3&cret=", "a=b&cr%65t=x"])
def test_only_names_of_settings_are_logged(query: str) -> None:
    """The rest of a password with an unencoded "&" looks like a name."""

    result = _load(f"postgresql+psycopg://user@host/db?{query}&keepalives=1")

    assert "cret" not in result.stdout + result.stderr
    assert "keepalives" in result.stdout and "(unknown name)" in result.stdout


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        # an unencoded "@": the server would take "ss@host" for the host
        ("postgresql+psycopg://user:p@ss@host:5432/db",
         "DATABASE_URL: an @ in the user name or password must be written %40"),
        ("postgresql+psycopg://user:s3cret@host:54x2/db", "DATABASE_URL: the port is not a number"),
        ("postgresql+psycopg://user:s3cret@host:5432,5433/db",
         "DATABASE_URL: the port is not a number"),
        ("postgresql+psycopg://user:s3cret%00x@host/db",
         "DATABASE_URL: %00 cannot be part of a value"),
        ("postgresql+psycopg://user:s3cret@host/db?sslmode=verify%00-full",
         "DATABASE_URL: %00 cannot be part of a value"),
        ("postgresql+psycopg://user:s3cret@host/db?port=abc",
         "DATABASE_URL: the port is not a number"),
        ("user:s3cret@host/db", "DATABASE_URL: no scheme (expected postgresql://...)"),
    ],
)
def test_a_url_the_server_could_not_use_is_refused_with_the_reason(url: str, reason: str) -> None:
    result = _load(url)

    assert result.returncode == 1
    lines = [line for line in result.stdout.splitlines() if "level=error" in line]
    assert len(lines) == 1
    assert lines[0].endswith(f'phase=fatal msg="{reason}"')
    # neither the URL nor a part of the credentials is in any message
    output = result.stdout + result.stderr
    assert "s3cret" not in output and "p@ss" not in output and "://" not in output.replace(
        "postgresql://...", ""
    )
    # and nothing was derived from the half-read URL
    assert "\x1f" not in result.stdout


#: The two halves of a password with an unencoded "@" in between.
_HALVES = ("Vorne7Kq", "Hinten9Zw")
_AT_SIGN = "DATABASE_URL: an @ in the user name or password must be written %40"


def _pieces(*secrets: str) -> set[str]:
    """Every run of four characters of the given texts."""

    return {text[at : at + 4] for text in secrets for at in range(len(text) - 3)}


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://process:{0}@{1}/x@host:5432/procworks",
        "postgresql+psycopg://process:{0}@{1}?x@host:5432/procworks",
        "postgresql+psycopg://process:{0}@{1}?x=y@host:5432/procworks",
        "postgresql+psycopg://process:{0}@{1}:77/x@host:5432/procworks",
        "postgresql+psycopg://process:{0}@{1}:77?x@host:5432/procworks",
        "postgresql+psycopg://process:{0}@{1}/x?y@host:5432/procworks",
        "postgresql+psycopg://process:{0}@{1}/@host/procworks",
        "postgresql+psycopg://process:{0}@[{1}/x@host/procworks",
        "postgresql+psycopg://process:{0}@{1}@host/procworks",
        # without a user name, and a user name with an unencoded "/"
        "postgresql://{0}/{1}@host/procworks",
        "postgresql://{0}/{1}@host",
        "postgresql://{0}/x:{1}@host/procworks",
        # the rest of the password reads like a setting
        "postgresql+psycopg://process:{0}@{1}?host={1}@pg/procworks",
        "postgresql+psycopg://process:{0}@{1}?hostaddr={1}@pg/procworks",
        "postgresql+psycopg://process:{0}@{1}?sslmode={1}@pg/procworks",
        "postgresql+psycopg://process:{0}@{1}?password={1}@pg/procworks",
        "postgresql+psycopg://process:{0}@{1}?user=@pg/procworks",
        "postgresql+psycopg://process:{0}@{1}/x?dbname={1}@pg/procworks",
        "postgresql+psycopg://process:{0}@{1}?options={1}@pg/procworks",
        "postgresql+psycopg://process:{0}@{1}?require_auth={1}@pg/procworks",
        "postgresql+psycopg://process:{0}@{1}?service={1}@pg/procworks",
        "postgresql+psycopg://process@/procworks?host={0}@{1}",
        "postgresql+psycopg://process:{0}@{1}?port@pg/procworks",
    ],
)
def test_no_part_of_a_password_is_taken_for_the_address(tmp_path: Path, url: str) -> None:
    """The run ends before any program is given a part of the password as the
    name of a host -- and would repeat it."""

    result = _run_backup(tmp_path, url.format(*_HALVES))

    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert f'phase=fatal msg="{_AT_SIGN}' in output
    assert [piece for piece in _pieces(*_HALVES) if piece in output] == []
    assert not (tmp_path / "notes").exists()  # no database tool was started


def _run_backup(tmp_path: Path, url: str) -> subprocess.CompletedProcess[str]:
    """One backup with nothing but ``url``; the database tools repeat the host
    they were given, as the real ones do when they cannot find it."""

    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("pg_dump", "psql"):
        (tools / name).write_text(
            '#!/bin/sh\n: >> "$NOTES"\n'
            "echo \"could not translate host name \\\"$PGHOST\\\" to address\" >&2\nexit 1\n",
            encoding="utf-8",
        )
        (tools / name).chmod(0o755)
    return subprocess.run(  # noqa: S603 - fixed arguments, files of this test
        ["sh", str(_SCRIPTS / "backup-once.sh")],
        capture_output=True, text=True, check=False, timeout=60,
        env={
            "PATH": f"{tools}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
            "DATABASE_URL": url,
            "BACKUP_DIR": str(tmp_path / "backups"),
            "NOTES": str(tmp_path / "notes"),
        },
    )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # an "@" that belongs to the value of a setting
        ("postgresql://user:p%40w@host/db?sslrootcert=/etc/a@b.pem",
         {"PGPASSWORD": "p@w", "PGHOST": "host", "PGSSLROOTCERT": "/etc/a@b.pem"}),
        ("postgresql://host/db?user=x&sslcert=/etc/a@b.pem&sslmode=require",
         {"PGHOST": "host", "PGSSLCERT": "/etc/a@b.pem", "PGSSLMODE": "require"}),
        ("postgresql://user:pw@host/db?application_name=a@b&options=-csearch_path=a@b",
         {"PGHOST": "host", "PGDATABASE": "db"}),
        ("postgresql://user:pw@host/db?passfile=/etc/a@b&sslcrl=/etc/a@b",
         {"PGPASSFILE": "/etc/a@b", "PGSSLCRL": "/etc/a@b"}),
        # written %40 it is accepted everywhere
        ("postgresql://user:pw@host/db?service=a%40b&dbname=a%40b", {"PGSERVICE": "a@b"}),
        ("postgresql://user@host/db?oauth_client_id=app@example&oauth_scope=a@b",
         {"PGHOST": "host"}),
        # a database name with an encoded one
        ("postgresql://user:pw@host/my%40db", {"PGHOST": "host", "PGDATABASE": "my@db"}),
        # a socket, also in the abstract name space
        ("postgresql://user:pw@/db?host=/var/run/a@b", {"PGHOST": "/var/run/a@b"}),
        ("postgresql:///db?host=@pg", {"PGHOST": "@pg", "PGDATABASE": "db"}),
        # several servers
        ("postgresql://user:p%40w@one,two/db", {"PGPASSWORD": "p@w", "PGHOST": "one,two"}),
        ("postgresql://user:pw@/db?host=one,two&port=5432",
         {"PGHOST": "one,two", "PGPORT": "5432"}),
        ("postgresql://us%40er:p%40w@[2001:db8::7]:5433/db?sslmode=require",
         {"PGUSER": "us@er", "PGHOST": "2001:db8::7", "PGPORT": "5433"}),
    ],
)
def test_an_at_sign_in_its_place_is_accepted(url: str, expected: dict[str, str]) -> None:
    backup = _env(url)

    assert {name: backup.get(name) for name in expected} == expected


def test_an_explicit_address_wins_and_the_url_is_not_read() -> None:
    """The bundled stack sets the ``PG*`` variables itself; a URL next to
    them -- even an unusable one -- changes nothing."""

    backup = _env(
        "postgresql+psycopg://other:p@ss@elsewhere:1/x?sslmode=disable",
        PGHOST="postgres", PGUSER="process", PGPASSWORD="process", PGDATABASE="procworks",
    )

    assert backup == {
        "PGHOST": "postgres", "PGUSER": "process", "PGPASSWORD": "process",
        "PGDATABASE": "procworks", "PGCONNECT_TIMEOUT": "30",
    }


def test_the_last_of_a_repeated_parameter_counts() -> None:
    backup = _env("postgresql://user:pw@host/db?sslmode=disable&sslmode=verify-full")

    assert backup["PGSSLMODE"] == "verify-full"


@pytest.mark.parametrize(
    ("encoded", "decoded"),
    [
        ("plain", "plain"),
        ("a%40b", "a@b"),
        ("%25", "%"),
        ("100%", "100%"),
        ("%4", "%4"),
        ("%zz%41", "%zzA"),
        ("%C3%A4%E2%82%AC", "ä€"),
        ("%2f%2F", "//"),
        ("a%0Ab%0A", "a\nb\n"),
        ("%%41", "%A"),
        ("", ""),
    ],
)
def test_percent_decoding(encoded: str, decoded: str) -> None:
    result = subprocess.run(  # noqa: S603 - fixed arguments, files of this test
        ["sh", "-c", f'set -eu; . "{_LIB}"; pct_decode "$1"; printf \'%s\\037\' "$_pct"',
         "sh", encoded],
        capture_output=True, text=True, check=False, timeout=30,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == decoded + "\x1f"


# -- backup, self-test and restore: one reading for all three ----------------

#: Account and password with every character that needs care in a URL:
#: blank, ``@``, ``:``, ``/``, ``%``, ``#`` and ``?``.
_ACCOUNT = "ops user@db"
_PASSWORD = "a b@c:d/e%f#g?h"
_URL = (
    "postgresql+psycopg://ops%20user%40db:a%20b%40c%3Ad%2Fe%25f%23g%3Fh"
    "@db.internal:6432/procworks?sslmode=verify-full"
)
_STAMP = "procworks-2026-07-01T02-00"
_DIGEST = "cd" * 32

#: Appends the connection a stand-in was given to the notes of the test.
_NOTE = """
note() {
    printf '%s\\037%s\\037%s\\037%s\\037%s\\037%s\\037%s\\037%s\\n' "$1" \\
        "${PGUSER-}" "${PGPASSWORD-}" "${PGHOST-}" "${PGPORT-}" "${PGDATABASE-}" \\
        "${PGSSLMODE-}" "${PGCONNECT_TIMEOUT-}" >> "$NOTES"
}
"""

_STAND_INS = {
    # Answers what backup, self-test and restore ask the database.
    "psql": """#!/bin/sh
""" + _NOTE + """
note psql
for _a in "$@"; do _q="$_a"; done
case "$_q" in
    *server_version_num*)        echo 160004 ;;
    *"count(*) FROM alembic"*)   echo 1 ;;
    *alembic_version*)           echo 0020_one_login_per_person ;;
    *pg_stat_activity*)          echo 0 ;;
    *"sum(n_live_tup)"*)         echo 0 ;;
    *"LEFT JOIN process_schema"*) echo 0 ;;
    *"count(DISTINCT seq)"*)     echo 0 ;;
esac
exit 0
""",
    "pg_dump": """#!/bin/sh
""" + _NOTE + """
note pg_dump
while [ $# -gt 0 ]; do
    case "$1" in --file) printf 'backup' > "$2"; shift ;; esac
    shift
done
""",
    "pg_restore": """#!/bin/sh
""" + _NOTE + """
note pg_restore
[ "$1" = "--list" ] && echo "216; 1259 16398 TABLE public process_instance process"
exit 0
""",
    "sha256sum": f"""#!/bin/sh
echo "{_DIGEST}  $1"
""",
}


def _run_script(tmp_path: Path, script: str, *args: str) -> list[tuple[str, ...]]:
    """Run one of the backup scripts with nothing but ``DATABASE_URL``.

    The database tools are stand-ins; each call notes its tool name and the
    connection it found in its environment.

    :param tmp_path: folder of the test; holds the stand-ins, the backup
        folder (one finished backup, so that self-test and restore have
        something to read) and the notes.
    :param script: file name under ``deploy/backup/``.
    :param args: arguments of the script.
    :returns: one tuple per call of a database tool:
        ``(tool, account, password, host, port, database, sslmode, time limit)``.
    """

    tools = tmp_path / "bin"
    tools.mkdir()
    for name, body in _STAND_INS.items():
        tool = tools / name
        tool.write_text(body, encoding="utf-8")
        tool.chmod(0o755)
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / f"{_STAMP}.dump").write_text("backup", encoding="utf-8")
    (backups / f"{_STAMP}.manifest.json").write_text(
        f'{{"file": "{_STAMP}.dump", "sha256": "{_DIGEST}", "pg_major_version": 16, '
        '"alembic_head": "0020_one_login_per_person"}\n',
        encoding="utf-8",
    )
    notes = tmp_path / "notes"

    result = subprocess.run(  # noqa: S603 - fixed arguments, files of this test
        ["sh", str(_SCRIPTS / script), *args],
        capture_output=True, text=True, check=False, timeout=60,
        env={
            "PATH": f"{tools}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
            "DATABASE_URL": _URL,
            "BACKUP_DIR": str(backups),
            "NOTES": str(notes),
        },
    )

    assert result.returncode == 0, result.stdout + result.stderr
    # no message of a script contains the password or the URL
    output = result.stdout + result.stderr
    assert _PASSWORD not in output and "a%20b" not in output and "://" not in output
    return [tuple(line.split("\x1f")) for line in notes.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize(
    ("script", "args", "tools"),
    [
        ("backup-once.sh", (), {"pg_dump", "psql"}),
        ("verify.sh", ("--latest",), {"pg_restore", "psql"}),
        ("restore.sh", ("--latest", "--yes", "--force"), {"pg_restore", "psql"}),
    ],
)
def test_every_script_connects_with_the_account_of_the_url(
    tmp_path: Path, script: str, args: tuple[str, ...], tools: set[str]
) -> None:
    """Backup and restore are two directions of one promise: whatever account
    the backup was taken with is the account the restore writes with."""

    calls = _run_script(tmp_path, script, *args)

    assert {call[0] for call in calls} == tools
    connections = {call[1:] for call in calls}
    assert connections == {
        (_ACCOUNT, _PASSWORD, "db.internal", "6432", "procworks", "verify-full", "30")
    }


def test_no_script_reads_the_url_on_its_own() -> None:
    """One reading in the library, used by all -- a second one in a script
    would sooner or later read the same URL differently."""

    for script in sorted(_SCRIPTS.glob("*.sh")):
        text = script.read_text(encoding="utf-8")
        if script.name == "lib.sh":
            assert text.count('db_env_from_url "$DATABASE_URL"') == 1
            continue
        code = "\n".join(
            line for line in text.splitlines() if not line.lstrip().startswith("#")
        )
        assert "DATABASE_URL" not in code, script.name
        assert "db_env_from_url" not in code, script.name
        assert "PGPASSWORD=" not in code and "PGUSER=" not in code, script.name
        assert '. "${_dir}/lib.sh"' in code, script.name
