# SPDX-License-Identifier: BUSL-1.1
"""The self-test passes an installation that works, and only that one.

A step passes on exactly the expected answer: a redirect, an error page or
somebody else's page is none. The script finds the address of the installation
itself, names a certificate this machine does not trust without failing on it,
and says about the database password what a login shows, not what a setting says.

It also tells an installation in use from a broken fresh one:
``deploy/selftest.sh`` checks among other things that an administrator can log
in. On a fresh installation the one-time password has to be in the server's
log; once an administrator has set a password of their own it is of no use
any more, and its absence is right. The script decides by what the database
says about the administrators, never by the missing log line alone.

Runs the delivered script in ``sh`` with stand-ins for ``docker`` and ``curl``
(no Docker, no network); everything but the step under test succeeds.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "deploy" / "selftest.sh"

pytestmark = [
    pytest.mark.skipif(not _SCRIPT.is_file(), reason="no deploy/"),
    pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh"),
]

#: Answers of ``docker compose -f <file> ...``; ``$*`` is matched as one text.
_DOCKER = """#!/bin/sh
shift 3
printf '%s\\037' "$*" >> "$STAGE/docker.calls"
case "$*" in
    "ps --status running --services") printf 'api\\nbackup\\npostgres\\nweb\\n' ;;
    "exec -T web printenv SITE_ADDRESS") echo "$FAKE_SITE" ;;
    "exec -T web printenv CADDY_TRUSTED_PROXIES") echo "$FAKE_WEB_TRUSTS" ;;
    "exec -T api printenv PROCWORKS_TRUSTED_PROXIES") echo "$FAKE_API_TRUSTS" ;;
    "port web 80") echo "$FAKE_PORT80" ;;
    "port web 443") echo "$FAKE_PORT443" ;;
    "port web "*) exit 1 ;;
    *pg_isready*) [ -n "$FAKE_PASSWORD" ] || exit 1; echo "$FAKE_PASSWORD" ;;
    *auth_user*) [ -n "$FAKE_ADMINS" ] || exit 1; echo "$FAKE_ADMINS" ;;
    *PROCWORKS_ADMIN_PASSWORD*) [ -n "$FAKE_PRESET" ] ;;
    *PROCWORKS_AUTH*) printf %s "$FAKE_AUTH" ;;
    "logs api") echo "started"; [ -z "$FAKE_LOG" ] || echo "$FAKE_LOG" ;;
    "exec -T backup sh /opt/backup/"*)
        [ "${FAKE_BACKUP:-0}" -eq 0 ] || echo 'ts=x level=error phase=dump msg="disk full"'
        exit "${FAKE_BACKUP:-0}" ;;
    *) echo "unexpected: $*" >&2; exit 97 ;;
esac
"""
#: Answers like the web server: "<status> <body>" per path from the environment.
#: ``FAKE_CERT`` is what curl says about a certificate it does not trust.
_CURL = """#!/bin/sh
printf '%s\\n' "$*" >> "$STAGE/curl.calls"
case " $* " in
    *" -k "*) ;;
    *) [ -z "$FAKE_CERT" ] || { echo "curl: (60) $FAKE_CERT" >&2; printf '\\n000 '; exit 60; } ;;
esac
for _url in "$@"; do :; done
case "$_url" in
    */api/health) _answer="$FAKE_HEALTH" ;;
    */api/ready) _answer="$FAKE_READY" ;;
    *) _answer="$FAKE_PAGE" ;;
esac
case "$_answer" in
    000*) _says="${_answer#000}"; echo "curl: ${_says:-(7) Connection refused}" >&2
          _says="${_says#(}"; printf '\\n000 '; exit "$(expr "${_says:-7}" : '\\([0-9]*\\)')" ;;
    3*) printf '\\n%s' "$_answer" ;;
    *) printf '%s\\n%s ' "${_answer#* }" "${_answer%% *}" ;;
esac
"""
_UNAME = """#!/bin/sh
if [ "$1" = -r ]; then echo "$FAKE_RELEASE"; else echo "$FAKE_SYSTEM"; fi
"""
_WORKING = {
    "system": "Linux", "release": "6.8.0-generic",
    "site": ":80", "port80": "0.0.0.0:80", "port443": "0.0.0.0:443",
    "password": "own", "auth": "password", "admins": "1 1",
    "health": '200 {"status":"ok","version":"1.2.3"}',
    "ready": '200 {"status":"ready"}',
    "page": "200 <title>ProcWorks &middot; Client</title>",
}
_LOG_LINE = "Initial admin account created (login='admin', temporary password='s3cret-value')."


def _run(tmp_path: Path, **facts: str) -> subprocess.CompletedProcess[str]:
    """Run the self-test against a stand-in installation.

    Args:
        tmp_path: empty directory of the test.
        facts: ``admins`` (``"<all> <with a password of their own>"``, empty =
            the database does not answer), ``log`` (a line of the server's
            log), ``preset`` (first password given by the operator), ``auth``
            (login mode, default ``password``), ``backup`` (exit status of the
            backup scripts), ``site`` / ``port80`` / ``port443`` (address and
            published ports), ``health`` / ``ready`` / ``page`` (answers of the
            web server), ``cert`` (complaint about the certificate),
            ``password`` (what a login to the database shows), ``env_file`` /
            ``env_mode`` (content and permissions of ``deploy/.env``; without
            them there is no such file), ``system`` / ``release`` (answers of
            ``uname``), ``web_trusts`` / ``api_trusts`` (the settings for an own
            proxy, as the two containers have them). What is not given is a
            working installation in use.

    Returns:
        The finished process; ``stdout`` holds the report.
    """

    tools = tmp_path / "bin"
    tools.mkdir()
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    (deploy / "docker-compose.full.yml").touch()
    if "env_file" in facts:
        (deploy / ".env").write_text(facts.pop("env_file"), encoding="utf-8")
        (deploy / ".env").chmod(int(facts.pop("env_mode", "600"), 8))
    for name, body in {"docker": _DOCKER, "curl": _CURL, "uname": _UNAME}.items():
        (tools / name).write_text(body, encoding="utf-8")
        (tools / name).chmod(0o755)
    env = {
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "WAIT_SECONDS": "0",
        "STAGE": str(tmp_path),
        "COMPOSE_FILE": str(deploy / "docker-compose.full.yml"),
        **({"PROCWORKS_URL": facts.pop("url")} if "url" in facts else {}),
        **{f"FAKE_{name.upper()}": value for name, value in {**_WORKING, **facts}.items()},
    }
    return subprocess.run(
        ["sh", str(_SCRIPT)], cwd=_REPO, env=env,
        capture_output=True, text=True, timeout=60, check=False,
    )


@pytest.mark.parametrize(
    ("facts", "reason"),
    [
        ({"admins": "1 1"}, "ein Administrator hat sein Passwort bereits selbst gesetzt"),
        # the line is still in the log, but the password in it no longer works
        ({"admins": "1 1", "log": _LOG_LINE}, "hat sein Passwort bereits selbst gesetzt"),
        # a second administrator who has not logged in yet changes nothing
        ({"admins": "2 1"}, "hat sein Passwort bereits selbst gesetzt"),
        ({"admins": "1 0", "preset": "1"}, "in deploy/.env vorgegeben"),
        ({"admins": "0 0", "auth": "jwt"}, 'entfaellt beim Anmeldeverfahren "jwt"'),
    ],
)
def test_the_step_is_skipped_with_its_reason(
    tmp_path: Path, facts: dict[str, str], reason: str
) -> None:
    done = _run(tmp_path, **facts)

    skipped = [line for line in done.stdout.splitlines() if "[UEBERSPR.]" in line]
    assert len(skipped) == 1 and reason in skipped[0], done.stdout + done.stderr
    assert "[FEHLER]" not in done.stdout
    assert "Ergebnis: bestanden" in done.stdout and "1 Schritt uebersprungen" in done.stdout
    assert done.returncode == 0


def test_a_fresh_installation_passes_with_the_password_in_the_log(tmp_path: Path) -> None:
    done = _run(tmp_path, admins="1 0", log=_LOG_LINE)

    assert "[OK]" in done.stdout and "Einmal-Passwort des Administrators steht" in done.stdout
    assert "UEBERSPR" not in done.stdout and "uebersprungen" not in done.stdout
    assert "s3cret-value" not in done.stdout + done.stderr
    assert done.returncode == 0


@pytest.mark.parametrize(
    ("facts", "reason"),
    [
        ({"admins": "1 0"}, "steht nicht (mehr) im API-Log"),
        ({"admins": "0 0"}, "kein Administrator-Login vorhanden"),
        ({"admins": "0 0", "log": _LOG_LINE}, "kein Administrator-Login vorhanden"),
        ({"admins": ""}, "Administrator-Logins nicht lesbar"),
        # the server reads the mode without regard to case, and so does the script
        ({"admins": "1 0", "auth": " Password "}, "steht nicht (mehr) im API-Log"),
        ({"admins": "", "auth": ""}, "Administrator-Logins nicht lesbar"),
    ],
)
def test_nobody_able_to_log_in_is_an_error(
    tmp_path: Path, facts: dict[str, str], reason: str
) -> None:
    done = _run(tmp_path, **facts)

    errors = [line for line in done.stdout.splitlines() if "[FEHLER]" in line]
    assert len(errors) == 1 and reason in errors[0], done.stdout + done.stderr
    assert "Ergebnis: NICHT bestanden" in done.stdout
    assert done.returncode == 1


def test_a_skipped_step_does_not_hide_another_error(tmp_path: Path) -> None:
    done = _run(tmp_path, admins="1 1", backup="1")

    assert "[UEBERSPR.]" in done.stdout
    assert "Sicherung konnte nicht angelegt werden: disk full" in done.stdout
    assert done.returncode == 1


def test_no_question_to_the_database_waits_without_a_limit(tmp_path: Path) -> None:
    """Every command of the script that opens a connection itself names how long
    it waits; the backup scripts bring their own limit."""

    _run(tmp_path)

    calls = (tmp_path / "docker.calls").read_text(encoding="utf-8").split("\x1f")
    asking = [call for call in calls if "psql" in call]
    assert len(asking) == 2, calls
    assert all("PGCONNECT_TIMEOUT=" in call for call in asking)


# -- exactly the expected answer ---------------------------------------------


def _errors(done: subprocess.CompletedProcess[str]) -> list[str]:
    """The lines of the report that name an error."""

    return [line for line in done.stdout.splitlines() if "[FEHLER]" in line]


@pytest.mark.parametrize(
    ("facts", "reason"),
    [
        # a redirect is an answer of the web server, not of the server behind it
        ({"health": "308 https://localhost/api/health"},
         "Umleitung nach https://localhost/api/health"),
        ({"ready": "308 https://localhost/api/ready"}, "Status 308"),
        ({"page": "302 https://login.example.com/"}, "nach https://login.example.com/"),
        # the right status with another content
        ({"health": "200 <html>Willkommen</html>"}, "/api/health (Status 200)"),
        ({"health": '200 {"status":"starting"}'}, "/api/health (Status 200)"),
        ({"ready": '200 {"status":"ok"}'}, "/api/ready: Status 200"),
        ({"page": "200 <title>Another product</title>"}, "nicht ausgeliefert (Status 200)"),
        # the right content with another status
        ({"ready": '503 {"status":"ready"}'}, "/api/ready: Status 503"),
        ({"page": "500 <title>ProcWorks</title>"}, "nicht ausgeliefert (Status 500)"),
        ({"health": "502 "}, "/api/health (Status 502)"),
        ({"health": "000"}, "keine Antwort: Connection refused"),
    ],
)
def test_only_the_expected_answer_passes(
    tmp_path: Path, facts: dict[str, str], reason: str
) -> None:
    done = _run(tmp_path, **facts)

    errors = _errors(done)
    assert len(errors) == 1 and reason in errors[0], done.stdout + done.stderr
    assert done.returncode == 1


# -- the address -------------------------------------------------------------


@pytest.mark.parametrize(
    ("facts", "address", "resolved"),
    [
        ({}, "http://localhost", "localhost:80:127.0.0.1"),
        ({"port80": "0.0.0.0:8080"}, "http://localhost:8080", "localhost:8080:127.0.0.1"),
        ({"port80": "127.0.0.1:80"}, "http://localhost", "localhost:80:127.0.0.1"),
        ({"port80": "192.0.2.7:80"}, "http://localhost", "localhost:80:192.0.2.7"),
        ({"port80": "[::]:8080"}, "http://localhost:8080", "localhost:8080:127.0.0.1"),
        ({"site": "work.example.com"}, "https://work.example.com",
         "work.example.com:443:127.0.0.1"),
        ({"site": "work.example.com", "port443": "0.0.0.0:8443"},
         "https://work.example.com:8443", "work.example.com:8443:127.0.0.1"),
        ({"site": "http://work.example.com"}, "http://work.example.com",
         "work.example.com:80:127.0.0.1"),
        ({"site": "work.example.com:443"}, "https://work.example.com",
         "work.example.com:443:127.0.0.1"),
        ({"site": "work.example.com, www.example.com"}, "https://work.example.com",
         "work.example.com:443:127.0.0.1"),
        ({"site": "localhost"}, "https://localhost", "localhost:443:127.0.0.1"),
    ],
)
def test_the_address_follows_the_settings(
    tmp_path: Path, facts: dict[str, str], address: str, resolved: str
) -> None:
    done = _run(tmp_path, **facts)

    assert f"Selbsttest gegen {address} (" in done.stdout
    calls = (tmp_path / "curl.calls").read_text(encoding="utf-8").splitlines()
    assert calls and all(f"--resolve {resolved} " in call for call in calls)
    assert calls[0].endswith(f"{address}/api/health")
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_given_address_is_asked_as_it_is(tmp_path: Path) -> None:
    done = _run(tmp_path, url="https://proxy.example.com/", site=":80")

    calls = (tmp_path / "curl.calls").read_text(encoding="utf-8").splitlines()
    assert calls[0].endswith(" https://proxy.example.com/api/health")
    assert all("--resolve" not in call for call in calls)
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_certificate_of_ones_own_is_named_but_no_error(tmp_path: Path) -> None:
    done = _run(tmp_path, site="localhost", cert="SSL certificate problem: self-signed")

    hints = [line for line in done.stdout.splitlines() if "[HINWEIS]" in line]
    assert len(hints) == 1 and "SSL certificate problem: self-signed" in hints[0]
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_trusted_certificate_is_checked_and_gives_no_hint(tmp_path: Path) -> None:
    done = _run(tmp_path, site="work.example.com")

    calls = (tmp_path / "curl.calls").read_text(encoding="utf-8")
    assert " -k " not in calls and "[HINWEIS]" not in done.stdout
    assert done.returncode == 0


# -- no credentials in the report --------------------------------------------


@pytest.mark.parametrize("address", [
    "https://name:Pa55q7xk@proxy.example.com/",
    "https://name:Pa55/q7?xk#x@proxy.example.com",
    "https://name:Pa55@q7xk@proxy.example.com",
    "https://Pa55q7xk@proxy.example.com/?key=Pa55q7xk",
    "name:Pa55q7xk@proxy.example.com",
    "https://proxy.example.com/#Pa55q7xk",
])
@pytest.mark.parametrize("facts", [
    {},
    {"health": "000", "ready": "000", "page": "000"},
    # what curl says when it takes a part of the password for host or port
    {"health": "000(6) Could not resolve host: Pa55", "ready": "500 ", "page": "404 "},
    {"health": "000(7) Failed to connect to name port 55", "page": "500 "},
    {"health": "000(3) URL rejected in position 9:\nhttps://name:Pa55q7xk@proxy", "page": "500 "},
    {"cert": "SSL: no alternative certificate subject name matches target host name 'Pa55'"},
    # curl completes a relative redirect with the address that was asked
    {"page": "302 https://name:Pa55q7xk@proxy.example.com/login?state=Pa55"},
], ids=["works", "no-answer", "host", "port", "malformed", "certificate", "redirect"])
def test_the_report_never_shows_credentials_of_the_address(
    tmp_path: Path, address: str, facts: dict[str, str]
) -> None:
    """The address is asked as given and shown without its credentials."""

    done = _run(tmp_path, url=address, **facts)

    report = done.stdout + done.stderr
    assert not [part for part in ("Pa55", "q7", "xk", "name:", "port 55") if part in report], report
    assert "gegen " in report and "proxy.example.com (" in report
    calls = (tmp_path / "curl.calls").read_text(encoding="utf-8").splitlines()
    assert calls[0].endswith(f" {address.rstrip('/')}/api/health")


@pytest.mark.parametrize(("says", "reason"), [
    ("(3) URL rejected: Port number was not a decimal number", "%2F"),
    ("(6) Could not resolve host: x", "Name nicht gefunden"),
    ("(7) Failed to connect to x port 1", "keine Verbindung"),
    ("(28) Operation timed out", "Zeit abgelaufen"),
    ("(35) TLS connect error", "curl-Fehler 35"),
])
def test_the_reason_stays_clear_without_the_words_of_curl(
    tmp_path: Path, says: str, reason: str
) -> None:
    done = _run(tmp_path, url="https://name:Pa55@proxy.example.com", health=f"000{says}")

    assert len(_errors(done)) == 1 and reason in _errors(done)[0], done.stdout


def test_a_redirect_is_shown_without_its_query(tmp_path: Path) -> None:
    done = _run(tmp_path, page="302 https://login.example.com/start?state=Pa55#x")

    assert "nach https://login.example.com/start)" in _errors(done)[0]


# -- the database password ---------------------------------------------------


@pytest.mark.parametrize(
    ("shown", "mark", "text"),
    [
        ("standard:same", "[HINWEIS]", "Datenbank laeuft mit dem Standardpasswort"),
        ("standard:other", "[FEHLER]", "in der Datenbank gilt noch das Standardpasswort"),
        ("rejected:same", "[FEHLER]", "deploy/.env nennt kein eigenes Datenbank-Passwort"),
        ("rejected:other", "[FEHLER]", "aus deploy/.env gilt in der Datenbank nicht"),
    ],
)
def test_the_password_step_names_what_does_not_fit(
    tmp_path: Path, shown: str, mark: str, text: str
) -> None:
    done = _run(tmp_path, password=shown)

    (line,) = [line for line in done.stdout.splitlines() if "asswort" in line and mark in line]
    assert text in line
    assert done.returncode == (1 if mark == "[FEHLER]" else 0)


@pytest.mark.parametrize("shown", ["own", ""])
def test_an_own_password_or_a_silent_database_gives_no_password_line(
    tmp_path: Path, shown: str
) -> None:
    done = _run(tmp_path, password=shown)

    assert "Standardpasswort" not in done.stdout and "Datenbank-Passwort" not in done.stdout


@pytest.mark.parametrize(
    ("in_database", "in_settings", "expected"),
    [
        ("process", "process", "standard:same"),
        ("process", "own value", "standard:other"),
        ("own value", "own value", "own"),
        ("own value", "process", "rejected:same"),
        ("own value", "older value", "rejected:other"),
    ],
)
def test_the_password_is_judged_by_logging_in(
    tmp_path: Path, in_database: str, in_settings: str, expected: str
) -> None:
    """Runs the part of the script that is meant for the backup container, with
    a database that accepts exactly one password."""

    script = _SCRIPT.read_text(encoding="utf-8")
    inside = script.split("password=$(dc exec -T backup sh -c '", 1)[1].split("\n' 2>", 1)[0]
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "pg_isready").write_text("#!/bin/sh\n", encoding="utf-8")
    (tools / "psql").write_text('#!/bin/sh\n[ "$PGPASSWORD" = "$IN_DATABASE" ]\n', encoding="utf-8")
    for name in ("pg_isready", "psql"):
        (tools / name).chmod(0o755)

    done = subprocess.run(  # noqa: S603 - text of a file of this repository
        ["sh", "-c", inside],
        env={"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
             "PGPASSWORD": in_settings, "IN_DATABASE": in_database},
        capture_output=True, text=True, timeout=30, check=False,
    )

    assert done.stdout.strip() == expected, done.stderr


# -- the settings file -------------------------------------------------------


def _hints(done: subprocess.CompletedProcess[str]) -> list[str]:
    """The lines of the report that give a recommendation."""

    return [line for line in done.stdout.splitlines() if "[HINWEIS]" in line]


@pytest.mark.parametrize(("mode", "hinted"), [("644", True), ("604", True), ("600", False),
                                              ("640", False)])
def test_a_settings_file_others_can_read_is_a_hint(
    tmp_path: Path, mode: str, hinted: bool
) -> None:
    done = _run(tmp_path, env_file="PROCWORKS_DB_PASSWORD=s3cret-value\n", env_mode=mode)

    found = [line for line in _hints(done) if "chmod 600" in line]
    assert len(found) == (1 if hinted else 0), done.stdout
    assert "s3cret-value" not in done.stdout + done.stderr
    assert done.returncode == 0


def test_without_a_settings_file_there_is_nothing_to_say_about_it(tmp_path: Path) -> None:
    assert _hints(_run(tmp_path)) == []


@pytest.mark.parametrize("system", ["MINGW64_NT-10.0-20348", "MSYS_NT-10.0"])
def test_windows_shells_show_no_real_permissions(tmp_path: Path, system: str) -> None:
    """Git Bash reports every file as readable for all; Windows decides by its
    own access lists, which the installation guide covers."""

    done = _run(tmp_path, env_file="A=b\n", env_mode="644", system=system)

    assert _hints(done) == []


# -- an own proxy in front ---------------------------------------------------


@pytest.mark.parametrize(
    ("web", "api", "hint"),
    [
        ("", "", ""),
        ("", "private", ""),
        ("", "none", ""),
        ("10.0.0.5", "", ""),
        ("10.0.0.5", "10.0.0.5,172.18.0.0/16", ""),
        # every internal address counts as a proxy
        ("private_ranges", "", "jede interne Adresse zaehlt als Proxy"),
        ("10.0.0.5", "private", "jede interne Adresse zaehlt als Proxy"),
        ("10.0.0.5", "10.0.0.5,private", "jede interne Adresse zaehlt als Proxy"),
        # an exact list at the API makes up for the wide one at the web server
        ("private_ranges", "10.0.0.5,172.18.0.0/16", ""),
        ("", "10.0.0.5", "CADDY_TRUSTED_PROXIES nicht"),
    ],
)
def test_settings_for_an_own_proxy_that_do_not_fit_are_a_hint(
    tmp_path: Path, web: str, api: str, hint: str
) -> None:
    done = _run(tmp_path, web_trusts=web, api_trusts=api)

    assert len(_hints(done)) == (1 if hint else 0), done.stdout
    assert all(hint in line for line in _hints(done))
    assert done.returncode == 0


# -- values that arrive shorter than they are written -------------------------


@pytest.mark.parametrize(
    "line",
    [
        "PROCWORKS_DB_PASSWORD=ab$cdef",
        "PROCWORKS_DB_PASSWORD=ab${cd}ef",
        "PROCWORKS_DB_PASSWORD=ab$$cd",
        'PROCWORKS_DB_PASSWORD="ab$cdef"',
        "PROCWORKS_DB_PASSWORD=ab #cdef",
        "BACKUP_PASSPHRASE=ab $cdef",
        "PROCWORKS_SMTP_PASSWORD = ab$cdef",
    ],
)
def test_a_password_docker_would_shorten_is_named_without_its_value(
    tmp_path: Path, line: str
) -> None:
    done = _run(tmp_path, env_file=f"# comment\nSITE_ADDRESS=:80\n{line}\n", env_mode="600")

    (hint,) = _hints(done)
    assert f"{line.split('=')[0].strip()} (Zeile 3)" in hint
    assert "einfache Anfuehrungszeichen" in hint
    assert "cdef" not in done.stdout + done.stderr
    assert done.returncode == 0


@pytest.mark.parametrize(
    "line",
    [
        "PROCWORKS_DB_PASSWORD='ab$cdef #x'",
        "PROCWORKS_DB_PASSWORD=ab#cdef",
        "PROCWORKS_DB_PASSWORD=ab$1cd$",
        'PROCWORKS_DB_PASSWORD="ab #cdef"',
        "PROCWORKS_DB_PASSWORD=0123456789abcdef",
        "# PROCWORKS_DB_PASSWORD=ab$cdef",
        "BACKUP_KEEP_DAILY=30 # a month",
        "",
    ],
)
def test_a_value_docker_takes_as_written_is_no_hint(tmp_path: Path, line: str) -> None:
    done = _run(tmp_path, env_file=f"SITE_ADDRESS=:80\n{line}\n", env_mode="600")

    assert _hints(done) == []


@pytest.mark.parametrize("text", [
    "PROCWORKS_DB_PASSWORD: s3cr=et$x",  # Docker also reads this form
    'PROCWORKS_DB_PASSWORD="first\ns3cr=et$x"',
])
def test_what_is_no_name_is_not_shown_as_one(tmp_path: Path, text: str) -> None:
    """A line in which a part of the value stands before the "=" has only a number."""

    done = _run(tmp_path, env_file=f"{text}\n", env_mode="600")

    (hint,) = _hints(done)
    assert f"wie er dasteht: Zeile {len(text.splitlines())} " in hint
    assert "s3cr" not in done.stdout + done.stderr


def test_several_shortened_values_are_one_hint(tmp_path: Path) -> None:
    done = _run(
        tmp_path, env_file="PROCWORKS_DB_PASSWORD=a$b\nBACKUP_PASSPHRASE=c$d\n", env_mode="600"
    )

    (hint,) = _hints(done)
    assert "PROCWORKS_DB_PASSWORD (Zeile 1), BACKUP_PASSPHRASE (Zeile 2)" in hint
