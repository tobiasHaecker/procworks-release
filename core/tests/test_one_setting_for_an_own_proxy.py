# SPDX-License-Identifier: BUSL-1.1
"""One setting names an own proxy in front of the stack -- to both sides.

The login lock per address counts the address a request came from. Two places
decide whom to believe about it: the bundled web server
(``CADDY_TRUSTED_PROXIES``) and the API (``PROCWORKS_TRUSTED_PROXIES``, default:
every private address). With only the first one set, a computer in the internal
network counted as a proxy itself. So the API follows the setting of the web
server: it believes the named proxies and the container network the web server
is in, nobody else. Without an own proxy nothing changes, and an explicit
``PROCWORKS_TRUSTED_PROXIES`` always wins.

The start script of the container is run here with a made-up network table; the
value it hands over is read by the class of the API that uses it.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from operator_guides import installation_guide

from procworks.api import TrustedProxies

_REPO = Path(__file__).resolve().parents[2]
_ENTRYPOINT = _REPO / "core" / "docker-entrypoint.sh"
_DEPLOY = _REPO / "deploy"
_HELM = _DEPLOY / "helm"

#: Network table of a container in 172.18.0.0/16 (default route first), and its
#: IPv6 addresses: loopback, link-local and one of the network fd00:0:0:5::/64.
_ROUTES = """Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT
eth0\t00000000\t010012AC\t0003\t0\t0\t0\t00000000\t0\t0\t0
eth0\t000012AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0
"""
_IPV6 = """00000000000000000000000000000001 01 80 10 80       lo
fe80000000000000004200fffe120005 02 40 20 80     eth0
fd000000000000050000000000000003 02 40 00 80     eth0
"""


def _start(
    tmp_path: Path, networks: bool = True, **settings: str
) -> subprocess.CompletedProcess[str]:
    """Run the start script; the "server" prints the setting it is given.

    Args:
        tmp_path: empty folder of the test.
        networks: whether the system has a network table at all.
        settings: environment variables of the container.
    """

    table = tmp_path / "net"
    table.mkdir()
    if networks:
        (table / "route").write_text(_ROUTES, encoding="utf-8")
        (table / "if_inet6").write_text(_IPV6, encoding="utf-8")
    script = tmp_path / "docker-entrypoint.sh"
    script.write_text(
        _ENTRYPOINT.read_text(encoding="utf-8").replace("/proc/net/", f"{table}/"),
        encoding="utf-8",
    )
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "python").symlink_to(sys.executable)
    return subprocess.run(  # noqa: S603 - fixed arguments, file of this repository
        ["sh", str(script), "sh", "-c", 'echo "result=${PROCWORKS_TRUSTED_PROXIES-unset}"'],
        env={"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", **settings},
        capture_output=True, text=True, timeout=30, check=False,
    )


def _result(done: subprocess.CompletedProcess[str]) -> str:
    """The value the server was started with."""

    assert done.returncode == 0, done.stderr
    return done.stdout.splitlines()[-1].removeprefix("result=")


@pytest.mark.parametrize("named", ["10.0.0.5", "10.0.0.5 10.1.0.0/16", " 10.0.0.5  "])
def test_the_api_believes_the_named_proxies_and_the_web_server_only(
    tmp_path: Path, named: str
) -> None:
    trusted = TrustedProxies.parse(_result(_start(tmp_path, CADDY_TRUSTED_PROXIES=named)))

    assert trusted.trusts("10.0.0.5")
    assert trusted.trusts("172.18.0.4")  # the container of the web server
    assert trusted.trusts("fd00:0:0:5::4")
    assert trusted.trusts("10.1.2.3") is ("10.1.0.0/16" in named)
    # computers of the internal network are clients, not proxies
    assert not trusted.trusts("192.168.1.50")
    assert not trusted.trusts("10.0.0.6")
    assert not trusted.trusts("172.19.0.4")


@pytest.mark.parametrize(
    ("settings", "value"),
    [
        ({}, "unset"),
        ({"CADDY_TRUSTED_PROXIES": ""}, "unset"),
        ({"CADDY_TRUSTED_PROXIES": "  "}, "unset"),
        ({"PROCWORKS_TRUSTED_PROXIES": "", "CADDY_TRUSTED_PROXIES": ""}, ""),
        ({"PROCWORKS_TRUSTED_PROXIES": "none"}, "none"),
        # an explicit value wins over the one that would follow
        ({"PROCWORKS_TRUSTED_PROXIES": "10.9.9.9", "CADDY_TRUSTED_PROXIES": "10.0.0.5"},
         "10.9.9.9"),
    ],
)
def test_nothing_changes_without_an_own_proxy_or_with_an_explicit_value(
    tmp_path: Path, settings: dict[str, str], value: str
) -> None:
    assert _result(_start(tmp_path, **settings)) == value


def test_all_private_networks_stay_all_private_networks(tmp_path: Path) -> None:
    value = _result(_start(tmp_path, CADDY_TRUSTED_PROXIES="private_ranges"))

    assert TrustedProxies.parse(value).trusts("192.168.1.50")


def test_an_unreadable_entry_stops_the_start_and_names_the_setting(tmp_path: Path) -> None:
    done = _start(tmp_path, CADDY_TRUSTED_PROXIES="10.0.0.5,10.0.0.6")

    assert done.returncode != 0 and "result=" not in done.stdout
    assert "CADDY_TRUSTED_PROXIES" in done.stderr and "spaces" in done.stderr


@pytest.mark.parametrize(
    ("value", "position"),
    [("mein-passwort", 1), ("10.0.0.5  private_ranges mein-passwort 10.0.0.6", 3),
     ("10.0.0.5 10.0.0.0/99", 2)],
)
def test_an_unreadable_entry_is_named_by_its_position(
    tmp_path: Path, value: str, position: int
) -> None:
    """What stands there may be anything, a password from the line above: the log
    says where to look, as the API does for its own setting."""

    done = _start(tmp_path, CADDY_TRUSTED_PROXIES=value)

    assert done.returncode != 0 and "result=" not in done.stdout
    assert f"CADDY_TRUSTED_PROXIES: entry {position} is no IP address or network" in done.stderr
    for entry in value.split():
        assert entry not in done.stdout + done.stderr


def test_without_a_network_table_the_default_stays_and_is_named(tmp_path: Path) -> None:
    """Trusting only the proxy, but not the web server, would count all users
    as one address."""

    done = _start(tmp_path, networks=False, CADDY_TRUSTED_PROXIES="10.0.0.5")

    assert _result(done) == "unset"
    assert "PROCWORKS_TRUSTED_PROXIES" in done.stderr


# -- the setting reaches both sides ------------------------------------------


@pytest.mark.skipif(not _DEPLOY.is_dir(), reason="no deploy/")
def test_compose_gives_the_one_setting_to_both_services() -> None:
    compose = (_DEPLOY / "docker-compose.full.yml").read_text(encoding="utf-8")
    api = compose[compose.index("\n  api:\n") : compose.index("\n  web:\n")]
    web = compose[compose.index("\n  web:\n") : compose.index("\n  backup:\n")]

    line = '      CADDY_TRUSTED_PROXIES: "${CADDY_TRUSTED_PROXIES:-}"\n'
    assert line in api and line in web


@pytest.mark.skipif(not _HELM.is_dir(), reason="no Helm chart")
def test_the_chart_has_a_value_for_each_side_and_names_the_other() -> None:
    """In a cluster the API cannot tell the network of the web pods, so both
    are named; the hints after the installation say so when one is missing."""

    values = (_HELM / "values.yaml").read_text(encoding="utf-8").replace("\r\n", "\n")
    template = (_HELM / "templates" / "api-deployment.yaml").read_text(encoding="utf-8")
    notes = (_HELM / "templates" / "NOTES.txt").read_text(encoding="utf-8")

    api, web = values.split("\nweb:\n", 1)
    assert '\n  trustedProxies: ""\n' in api.split("\napi:\n", 1)[1]
    assert "api.trustedProxies" in web.split("  trustedProxies:", 1)[0].rsplit("\n\n", 1)[-1]
    # only when set: an empty entry would hide one from envFromSecret
    guarded = template.split("{{- with .Values.api.trustedProxies }}", 1)[1].split("{{- end }}")[0]
    assert "PROCWORKS_TRUSTED_PROXIES" in guarded
    assert "{{- if and .Values.web.trustedProxies (not .Values.api.trustedProxies) }}" in notes


@pytest.mark.skipif(not (_DEPLOY / ".env.example").is_file(), reason="no deploy/")
def test_no_text_recommends_trusting_every_internal_network_for_an_own_proxy() -> None:
    """The word works, but it makes each internal computer a proxy: it only
    appears together with that statement."""

    example = (_DEPLOY / ".env.example").read_text(encoding="utf-8")
    guide = installation_guide().read_text(encoding="utf-8")

    assert "private_ranges" not in example
    for paragraph in guide.split("\n\n"):
        assert "private_ranges" not in paragraph or "nicht" in paragraph
