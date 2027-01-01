# SPDX-License-Identifier: BUSL-1.1
"""A message that ends the start names setting, place and reason -- no value.

It goes to the server log and from there into support requests, and anything
may stand in a setting by mistake. Every case enters a recognisable text and
looks for it in all the start would print, chained errors included.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from procworks import api, db
from procworks.auth import auth_mode_from_env
from procworks.auth_jwt import JwtAuthBackend
from procworks.auth_password import PasswordAuthBackend, machine_tokens_from_env
from procworks.auth_token import TokenAuthBackend
from procworks.config_text import whole_number
from procworks.connections import build_connection_registry
from procworks.escalation_timer import sweep_interval
from procworks.mail_runtime import create_mail_sender
from procworks.outbox import build_push_endpoint_registry, check_egress_switch, resolve_target
from procworks.web_address import UnreadableAddress, check_web_address, read_address

MARK = "GEHEIM-4711"


def _printed(start: Callable[[], object]) -> str:
    """What the server would print when ``start`` ends it."""

    with pytest.raises(Exception) as stopped:  # noqa: PT011 -- the text is judged by the caller
        start()
    return "".join(traceback.format_exception(stopped.value))


def _refused(start: Callable[[], object], *expected: str) -> None:
    printed = _printed(start)
    assert MARK.lower() not in printed.lower()
    for part in expected:
        assert part in printed.splitlines()[-1]


_ERP = {"connector_id": "erp", "url": "sqlite://"}


@pytest.mark.parametrize(
    ("entered", "expected"),
    [
        (f'[{{"url": "{MARK}"', ["names no file and is not JSON", "in line 1, column"]),
        (f"/etc/{MARK}.json", ["names no file and is not JSON"]),
        ({"url": MARK}, ["must be a JSON array"]),
        ([_ERP, MARK], ["entry 2", "'connector_id' and 'url'"]),
        ([_ERP, {"url": f"postgresql://u:{MARK}@h/x"}], ["entry 2", "'connector_id'", "required"]),
        ([_ERP | {"kind": MARK}], ["entry 1", "'kind'", "'MS_SQL'"]),
        ([{"connector_id": "erp", "url": [MARK]}], ["entry 1", "'url'", "valid string"]),
        ([_ERP | {"entity_key_columns": {MARK: 1}}], ["entry 1", "'entity_key_columns'"]),
        (
            [{"connector_id": "erp", "kind": "SAP", "url": f"https://u:{MARK}@[x]/{MARK}"}],
            ["connector 'erp'", "cannot be read"],
        ),
    ],
)
def test_connections(monkeypatch: pytest.MonkeyPatch, entered: Any, expected: list[str]) -> None:
    text = entered if isinstance(entered, str) else json.dumps(entered)
    monkeypatch.setenv("PROCWORKS_CONNECTIONS", text)
    _refused(build_connection_registry, "PROCWORKS_CONNECTIONS", *expected)


def test_a_file_that_is_no_json_is_named_as_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file = tmp_path / f"{MARK}.json"
    file.write_text(f'[\n{{"url": {MARK}}}]', encoding="utf-8")
    monkeypatch.setenv("PROCWORKS_CONNECTIONS", str(file))
    _refused(build_connection_registry, "PROCWORKS_CONNECTIONS", "the file it names", "line 2")
    file.write_bytes(b"\xff\xfe" + MARK.encode())
    _refused(build_connection_registry, "PROCWORKS_CONNECTIONS", "no UTF-8 text")


def test_valid_connections_are_read_from_text_and_from_a_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = json.dumps([_ERP])
    (tmp_path / "c.json").write_text(text, encoding="utf-8")
    for entered in (text, str(tmp_path / "c.json")):
        monkeypatch.setenv("PROCWORKS_CONNECTIONS", entered)
        assert build_connection_registry().has("erp")


@pytest.mark.parametrize(
    ("entered", "expected"),
    [
        (f'{{"dms": "{MARK}"', ["names no file and is not JSON"]),
        ([MARK], ["must be a JSON object"]),
        ({"dms": MARK}, ["'dms'", "object with a 'url'"]),
        ({"dms": {"url": f"https://u:{MARK}@[x]/{MARK}"}}, ["'dms'", "cannot be read"]),
    ],
)
def test_push_endpoints(monkeypatch: pytest.MonkeyPatch, entered: Any, expected: list[str]) -> None:
    text = entered if isinstance(entered, str) else json.dumps(entered)
    monkeypatch.setenv("PROCWORKS_PUSH_ENDPOINTS", text)
    _refused(build_push_endpoint_registry, "PROCWORKS_PUSH_ENDPOINTS", *expected)


#: Addresses nobody can take apart. What the libraries say about one of them
#: repeats its server part -- user name and password included.
UNREADABLE = [
    *(f"https://u:pa{wide}{MARK}@h.example/" for wide in "＃／＠？："),
    *(f"https://u:{MARK}{wide}h.example/" for wide in "＃／＠？"),
    f"https://u:{MARK}@[x]/",
    f"https://u:{MARK}@[::1]x/",
    f"https://[{MARK}/",
    f"https://u:{MARK}@h..example/",
    f"https://u:p@h/{MARK}\ud800",
]


@pytest.mark.parametrize("address", UNREADABLE)
def test_an_address_that_cannot_be_read_is_never_repeated(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    """At the start and for whoever enters one through the API."""

    monkeypatch.setenv("PROCWORKS_PUSH_ENDPOINTS", json.dumps({"dms": {"url": address}}))
    _refused(build_push_endpoint_registry, "PROCWORKS_PUSH_ENDPOINTS", "'dms'", "cannot be read")
    connection = {"connector_id": "erp", "kind": "SAP", "url": address}
    monkeypatch.setenv("PROCWORKS_CONNECTIONS", json.dumps([connection]))
    _refused(build_connection_registry, "PROCWORKS_CONNECTIONS", "'erp'", "cannot be read")
    for variable in ("PROCWORKS_JWT_JWKS_URL", "PROCWORKS_LICENSE_CLAIM_URL"):
        _refused(lambda v=variable: check_web_address(v, address, content="keys"), variable)  # type: ignore[misc]
    _refused(lambda: resolve_target(address), "cannot be read")
    # Whoever passes the reason on cannot pass the address on with it.
    with pytest.raises(UnreadableAddress) as unreadable:
        read_address(address)
    assert unreadable.value.__cause__ is None
    assert unreadable.value.__suppress_context__


@pytest.mark.parametrize("address", [f"https://u:{MARK}/x@h.example/", f"https://h:{MARK}/"])
def test_a_port_that_is_none_is_not_repeated(address: str) -> None:
    """An unencoded slash in a password makes the password the port."""

    _refused(lambda: resolve_target(address), "invalid port")


def test_the_address_of_a_database_connector_is_not_chained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ERP_PASSWORD", MARK)
    connection = {"connector_id": "erp", "url": "postgresql://u:p@h:${ERP_PASSWORD}/x"}
    monkeypatch.setenv("PROCWORKS_CONNECTIONS", json.dumps([connection]))
    registry = build_connection_registry()
    _refused(lambda: registry.connector("erp"), "connector 'erp'", "ValueError")


@pytest.mark.parametrize("read", [TokenAuthBackend.from_env, machine_tokens_from_env])
@pytest.mark.parametrize(
    ("entered", "expected"),
    [
        (f'{{"{MARK}":', ["is not JSON"]),
        ([MARK], ["must be a JSON object"]),
        ({"t": {"subject": "erp"}, MARK: MARK}, ["entry 2", "'subject'"]),
        ({"t": {"subject": "erp"}, MARK: {"roles": ["admin"]}}, ["entry 2", "'subject'"]),
        ({"t": {"subject": "erp", "roles": [MARK]}}, ["entry 1", "unknown role", "integration"]),
        ({"t": {"subject": "erp", "roles": MARK}}, ["entry 1", "non-list 'roles'"]),
        # Token and subject exchanged: the subject is a value like the others.
        ({"erp": {"subject": MARK, "roles": ["admn"]}}, ["entry 1", "unknown role"]),
        ({"erp": {"subject": MARK, "scopes": "x"}}, ["entry 1", "non-list 'scopes'"]),
        ({"erp": {"subject": MARK, "scopes": ["x"]}}, ["entry 1", "unknown scope"]),
        ({"erp": {"subject": MARK, "agent_id": 1}}, ["entry 1", "'agent_id'"]),
        ({"erp": {"subject": MARK, "display_name": 1}}, ["entry 1", "'display_name'"]),
    ],
)
def test_tokens(
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[], object],
    entered: Any,
    expected: list[str],
) -> None:
    monkeypatch.delenv("PROCWORKS_TOKENS", raising=False)
    text = entered if isinstance(entered, str) else json.dumps(entered)
    monkeypatch.setenv("PROCWORKS_TOKENS_JSON", text)
    _refused(read, "PROCWORKS_TOKENS_JSON", *expected)


@pytest.mark.parametrize("roles", [["admin"], [], ["integration", "viewer"]])
def test_a_token_of_a_person_beside_password_logins_names_setting_and_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, roles: list[str]
) -> None:
    machine = {"subject": "erp", "roles": ["integration"]}
    text = json.dumps({"t": machine, "u": {"subject": MARK, "roles": roles}})
    monkeypatch.delenv("PROCWORKS_TOKENS", raising=False)
    monkeypatch.setenv("PROCWORKS_TOKENS_JSON", text)
    said = ["entry 2", "exactly the role 'integration'"]
    _refused(machine_tokens_from_env, "Invalid PROCWORKS_TOKENS_JSON:", *said)
    (tmp_path / "t.json").write_text(text, encoding="utf-8")
    monkeypatch.setenv("PROCWORKS_TOKENS", str(tmp_path / "t.json"))
    _refused(machine_tokens_from_env, "Invalid PROCWORKS_TOKENS:", *said)


def test_a_token_entered_where_the_path_belongs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROCWORKS_TOKENS", f"/etc/{MARK}")
    _refused(TokenAuthBackend.from_env, "PROCWORKS_TOKENS:", "No such file")


@pytest.mark.parametrize("variable", ["PROCWORKS_JWT_JWKS_URL", "PROCWORKS_LICENSE_CLAIM_URL"])
@pytest.mark.parametrize(
    ("address", "expected"),
    [
        (f"ftp://u:{MARK}@idp.example/{MARK}?t={MARK}", ["(ftp://idp.example)", "does not begin"]),
        (f"idp.example/realms/{MARK}", ["does not begin with https://"]),
        (f"{MARK}:x", ["does not begin with https://"]),
        # A slash in the password: the "server name" is part of the credentials.
        (f"ftp://{MARK}/x@idp.example", ["does not begin with https://"]),
        (f"ftp://{MARK}:pa/ss@idp.example", ["does not begin with https://"]),
        (f"https:///{MARK}", ["names no server"]),
        (f"https://[x]/{MARK}", ["cannot be read"]),
        (f"https://idp example/{MARK}", ["cannot be read", "server name"]),
        # Readable, but nothing can ever be loaded from it.
        (f"https://idp.example:{MARK}/k", ["its port is no number from 1 to 65535"]),
        (f"https://idp.example:0/{MARK}", ["its port is no number from 1 to 65535"]),
        (f"https://idp.example:65536/{MARK}", ["its port is no number from 1 to 65535"]),
        (f"http://idp.example:80:80/{MARK}", ["its port is no number from 1 to 65535"]),
        (f"https://[::1]:80:80/{MARK}", ["its port is no number from 1 to 65535"]),
        (f"https://idp.example:\uff14\uff14\uff13/{MARK}", ["its port is no number"]),
        (f"https://u:{MARK}@idp.example/k", ["contains a user name or password"]),
        (f"http://{MARK}@idp.example:8080/k", ["contains a user name or password"]),
        (f"https://@idp.example/{MARK}", ["contains a user name or password"]),
    ],
)
def test_addresses_the_server_loads_from(
    monkeypatch: pytest.MonkeyPatch, variable: str, address: str, expected: list[str]
) -> None:
    monkeypatch.setattr("urllib.request.getproxies", dict)
    _refused(lambda: check_web_address(variable, address, content="keys"), variable, *expected)


@pytest.mark.parametrize(
    "address",
    [
        "https://idp.example",
        "https://idp.example:8443/k?x=1#y",
        "https://idp.example:/k",
        "https://idp.example:00443/k",
        "HTTPS://IDP.Example./k",
        "https://m\u00fcller.example/\u00fcber uns",
        "http://[::1]:8080/k",
        "http://127.0.0.1:1/k",
        "http://127.0.0.1:65535/k",
        "https://idp.example/realms/a@b/k",
        "https://idp.example:+443/k",  # unusual, and loaded all the same
        "  https://idp.example/k\n",
    ],
)
def test_an_address_something_can_be_loaded_from_starts(address: str) -> None:
    check_web_address("X", address, content="keys")


def test_a_proxy_may_make_something_of_a_user_name_in_a_plain_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("urllib.request.getproxies", lambda: {"http": "http://proxy:3128"})
    check_web_address("X", "http://u:p@idp.example/k", content="keys")
    with pytest.raises(ValueError, match="contains a user name or password"):
        check_web_address("X", "https://u:p@idp.example/k", content="keys")
    with pytest.raises(ValueError, match="its port is no number"):
        check_web_address("X", "http://idp.example:0/k", content="keys")


@pytest.mark.parametrize("variable", ["PROCWORKS_JWT_JWKS_URL", "PROCWORKS_LICENSE_CLAIM_URL"])
@pytest.mark.parametrize("scheme", ["ftp", "http", "https"])
@pytest.mark.parametrize(
    "place",
    [
        "{}@idp.example/k",
        "{}:x@idp.example/k",
        "u:{}@idp.example/k",
        ":{}@idp.example",
        *(f"{{}}{sign}x@idp.example/k" for sign in "/?#@:[]\\"),
        *(f"x{sign}{{}}@idp.example/k" for sign in "/?#@:[]\\"),
        *(f"u:{{}}{sign}x@idp.example/k" for sign in "/?#@:[]\\"),
        *(f"u:x{sign}{{}}@idp.example/k" for sign in "/?#@:[]\\"),
        # The sign written in another way, or cut off where a line was copied.
        "{}#x%40idp.example",
        "{}/x%2540idp.example",
        "{}?x\uff20idp.example",
        "{}#x\ufe6bidp.example",
        "idp.example/{}",
        "idp.example/k?t={}",
        "idp.example/k#{}",
        "idp.example:{}/k",
    ],
)
def test_no_part_of_an_address_that_may_be_a_password_is_shown(
    caplog: pytest.LogCaptureFixture, variable: str, scheme: str, place: str
) -> None:
    """Neither in the message of a refused address nor in the note about an
    unprotected one -- not even a piece of it."""

    secret = "Kq7wTz9RbN"  # an invented text to look for
    said = ""
    with caplog.at_level("DEBUG"):
        try:
            check_web_address(variable, f"{scheme}://{place.format(secret)}", content="keys")
        except ValueError as refused:
            said = "".join(traceback.format_exception(refused))
            assert variable in said
    said = (said + caplog.text).lower()
    pieces = {secret[i : i + 4].lower() for i in range(len(secret) - 3)}
    assert not [piece for piece in pieces if piece in said]


@pytest.mark.parametrize("behind", ["", "/", "/realms/a-b?x=1&y=2", "/keys#abschnitt"])
def test_a_server_name_beyond_doubt_is_shown(
    caplog: pytest.LogCaptureFixture, behind: str
) -> None:
    with pytest.raises(ValueError, match=r"\(ftp://idp\.example\)"):
        check_web_address("X", f"ftp://idp.example{behind}", content="keys")
    with caplog.at_level("WARNING"):
        check_web_address("X", f"http://idp.example{behind}", content="keys")
    assert "loaded from 'idp.example' without" in caplog.text


def _password_backend() -> object:
    return PasswordAuthBackend.from_env()


@pytest.mark.parametrize(
    ("variable", "read", "expected"),
    [
        ("PROCWORKS_AUTH", auth_mode_from_env, "'password'"),
        ("PROCWORKS_EGRESS_DENY", check_egress_switch, "1, true, yes, on"),
        ("PROCWORKS_EGRESS_REQUIRE_HTTPS", check_egress_switch, "1, true, yes, on"),
        ("PROCWORKS_ESCALATION_SWEEP_SECONDS", sweep_interval, "0 (off) or a number"),
        ("PROCWORKS_MAX_BODY_BYTES", api.max_body_bytes, "whole number of bytes"),
        ("PROCWORKS_DB_POOL_SIZE", db.pool_options, "from 1 to 100"),
        ("PROCWORKS_DB_POOL_TIMEOUT", db.pool_options, "number of seconds"),
        ("PROCWORKS_DB_STATEMENT_TIMEOUT", db.statement_timeout_millis, "from 1 to 3600"),
        ("PROCWORKS_SESSION_TTL_MINUTES", _password_backend, "whole number"),
    ],
)
def test_switches_and_numbers(
    monkeypatch: pytest.MonkeyPatch, variable: str, read: Callable[[], object], expected: str
) -> None:
    monkeypatch.setenv(variable, MARK)
    _refused(read, f"Invalid {variable}:", expected)
    # What is hard to see in a settings file is said, so nobody misses the value.
    monkeypatch.setenv(variable, f'"{MARK}"')
    _refused(read, f"{variable} (it is written with quotation marks)", expected)


def test_the_proxy_list_names_the_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROCWORKS_TRUSTED_PROXIES", f"private, 10.0.0.1, {MARK}")
    _refused(api.TrustedProxies.from_env, "PROCWORKS_TRUSTED_PROXIES", "entry 3")


@pytest.mark.parametrize(
    ("variable", "expected"),
    [("PROCWORKS_SMTP_PORT", "whole number"), ("PROCWORKS_SMTP_EHLO_NAME", "domain name")],
)
def test_the_mail_server(monkeypatch: pytest.MonkeyPatch, variable: str, expected: str) -> None:
    monkeypatch.setenv("PROCWORKS_SMTP_HOST", "mail.example.org")
    monkeypatch.setenv("PROCWORKS_MAIL_FROM", "pw@example.org")
    monkeypatch.setenv(variable, f"{MARK}.123" if "EHLO" in variable else MARK)
    _refused(create_mail_sender, variable, expected)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"postgresql:u:{MARK}@h/x", "expected postgresql+psycopg://"),
        (f"nodb://u:{MARK}@h/x", "this kind of database is not known"),
        # An unencoded slash or @ in the password moves part of it elsewhere.
        (f"postgresql+psycopg://u:p@h:{MARK}/x@h/x", "its port is no number"),
        (f"postgresql+psycopg://u:pa@{MARK}@h/x", "%40"),
        (f"sqlite:///a.db?timeout={MARK}", "behind the question mark"),
    ],
)
@pytest.mark.parametrize("build", [db.shared_engine, db.build_engine])
def test_the_database_address(build: Callable[[str], object], url: str, expected: str) -> None:
    _refused(lambda: build(url), "DATABASE_URL", expected)


def test_a_password_encoded_as_the_message_says_is_accepted() -> None:
    engine = db.build_engine("postgresql+psycopg://u:p%40a%2Fb@h:5432/x")
    assert (engine.url.password, engine.url.host) == ("p@a/b", "h")


@pytest.mark.parametrize(("entered", "number"), [(None, 7), ("", 7), (" 12 ", 12), ("-1", -1)])
def test_a_whole_number(
    monkeypatch: pytest.MonkeyPatch, entered: str | None, number: int
) -> None:
    monkeypatch.delenv("PROCWORKS_TEST_NUMBER", raising=False)
    if entered is not None:
        monkeypatch.setenv("PROCWORKS_TEST_NUMBER", entered)
    assert whole_number("PROCWORKS_TEST_NUMBER", 7) == number


@pytest.mark.parametrize(
    "settings",
    [
        {"PROCWORKS_CONNECTIONS": json.dumps([{"url": f"postgresql://u:{MARK}@h/x"}])},
        {"PROCWORKS_LICENSE_GRACE_DAYS": MARK},
        {"PROCWORKS_LICENSE_CLAIM_TTL": MARK},
        {"DATABASE_URL": f"postgresql+psycopg://u:p@{MARK}@127.0.0.1:1/x"},
        {"PROCWORKS_PUSH_ENDPOINTS": json.dumps({"dms": {"url": f"https://u:{MARK}＃@h/"}})},
        {
            "PROCWORKS_AUTH": "jwt",
            "PROCWORKS_JWT_ISSUER": "i",
            "PROCWORKS_JWT_AUDIENCE": "a",
            "PROCWORKS_JWT_JWKS_URL": f"idp.example/{MARK}",
        },
        {
            "PROCWORKS_AUTH": "jwt",
            "PROCWORKS_JWT_ISSUER": "i",
            "PROCWORKS_JWT_AUDIENCE": "a",
            "PROCWORKS_JWT_JWKS_URL": f"https://idp.example:{MARK}/keys",
        },
    ],
    ids=lambda settings: list(settings)[-1],
)
def test_everything_a_real_start_prints(settings: dict[str, str]) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PROCWORKS_")}
    env.pop("DATABASE_URL", None)
    env["PYTHONPATH"] = str(Path(api.__file__).parent.parent)
    done = subprocess.run(  # noqa: S603 - fixed arguments, this interpreter
        [sys.executable, "-c", "import procworks.api"],
        env={**env, **settings},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode != 0
    assert MARK not in done.stdout + done.stderr
    assert list(settings)[-1] in done.stderr.strip().splitlines()[-1]


@pytest.mark.parametrize(
    "url",
    [
        f"postgresql+psycopg://u:p@h:{MARK}/x@h/x",
        f"postgresql+psycopg://u:pa@{MARK}@127.0.0.1:1/x",
        f"postgresql+psycopg:u:{MARK}@h/x",
    ],
)
def test_the_migration_before_the_start_does_not_repeat_the_database_address(url: str) -> None:
    """A container applies the migrations first; the same check goes ahead."""

    core = Path(__file__).parent.parent
    done = subprocess.run(  # noqa: S603 - fixed arguments, this interpreter
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env={**os.environ, "PYTHONPATH": str(core / "src"), "DATABASE_URL": url},
        cwd=core,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode != 0
    assert MARK not in done.stdout + done.stderr
    assert "DATABASE_URL" in done.stderr.strip().splitlines()[-1]


def test_a_backend_built_from_the_environment_names_the_key_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROCWORKS_JWT_ISSUER", "i")
    monkeypatch.setenv("PROCWORKS_JWT_AUDIENCE", "a")
    monkeypatch.setenv("PROCWORKS_JWT_JWKS_URL", f"ftp://idp.example/{MARK}")
    _refused(JwtAuthBackend.from_env, "PROCWORKS_JWT_JWKS_URL (ftp://idp.example)")
