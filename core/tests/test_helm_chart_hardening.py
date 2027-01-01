# SPDX-License-Identifier: BUSL-1.1
"""Every pod of the Helm chart runs with the rights it needs, no more.

Pinned here, for ``deploy/helm/``:

* no pod gets the token of its service account mounted,
* every container drops **all** capabilities and adds back exactly the ones
  reviewed for it -- the same sets the bundled Compose stack uses --, cannot
  gain privileges, runs on a read-only file system (with ``emptyDir`` volumes
  for the paths it writes) and under the default seccomp profile,
* the API runs as the unprivileged user of its image,
* a workload nobody reviewed fails the check, and so does any host access,
* the web server is told which proxies in front of it to believe
  (``web.trustedProxies``), and by default believes none,
* an optional NetworkPolicy lets only the web pods reach the API,
* the install notes speak up about an Ingress without TLS and about the
  publicly known account of a local test database.

There is no ``helm`` in the test environment: the defaults are read from
``values.yaml`` and the templates are checked as text to take them from
there.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

import pytest

yaml = pytest.importorskip("yaml")

_REPO = Path(__file__).resolve().parents[2]
_HELM_DIR = _REPO / "deploy" / "helm"
_TEMPLATES = _HELM_DIR / "templates"
_COMPOSE = _REPO / "deploy" / "docker-compose.full.yml"
_API_DOCKERFILE = _REPO / "core" / "Dockerfile"

pytestmark = pytest.mark.skipif(not _HELM_DIR.is_dir(), reason="Helm chart not present")

#: Template file of every workload -> the values section that holds its
#: rights. A template that starts pods and is not listed here is a problem.
_WORKLOADS = {
    "api-deployment.yaml": "api",
    "web-deployment.yaml": "web",
    "backup-cronjob.yaml": "backup",
    "backup-restore-job.yaml": "backup",
}

#: Capabilities each container gets back after dropping all of them.
_CAPABILITIES: dict[str, set[str]] = {
    "api": set(),
    "web": {"NET_BIND_SERVICE"},
    "backup": {"CHOWN", "DAC_OVERRIDE", "FOWNER"},
}

#: Paths each container writes to; each one is an ``emptyDir`` because the
#: root file system is read-only.
_WRITABLE: dict[str, tuple[str, ...]] = {
    "api": ("/tmp",),
    "web": ("/data", "/config", "/tmp"),
    "backup": ("/tmp",),
}

#: Values sections whose container runs as an unprivileged user by default.
_NON_ROOT = {"api"}

_STARTS_PODS = re.compile(
    r"^kind:\s*(Deployment|StatefulSet|DaemonSet|ReplicaSet|CronJob|Job|Pod)\s*$", re.MULTILINE
)
_HOST_ACCESS = re.compile(
    r"\b(privileged:\s*true|hostNetwork:\s*true|hostPID:\s*true|hostIPC:\s*true|hostPath:)"
)


def _values() -> dict[str, Any]:
    """The parsed default values of the chart."""

    data = yaml.safe_load((_HELM_DIR / "values.yaml").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _templates() -> dict[str, str]:
    """File name -> text of every template of the chart (line ends as ``\\n``)."""

    return {
        path.name: path.read_text(encoding="utf-8").replace("\r\n", "\n")
        for path in sorted(_TEMPLATES.iterdir())
        if path.is_file()
    }


def pod_rights_problems(values: dict[str, Any], templates: dict[str, str]) -> list[str]:
    """Why a chart does not start its pods with least rights.

    Args:
        values: parsed default values of the chart.
        templates: file name -> template text.

    Returns:
        One sentence per problem, each beginning with the template or values
        section it is about; empty when

        * ``automountServiceAccountToken`` is ``false`` by default and every
          workload template sets it from the values (falling back to
          ``false``),
        * every template that starts pods is listed in :data:`_WORKLOADS`,
        * the values section of every workload drops exactly ``ALL``, adds
          back exactly its set of :data:`_CAPABILITIES`, forbids privilege
          escalation, makes the root file system read-only and asks for the
          ``RuntimeDefault`` seccomp profile,
        * the sections of :data:`_NON_ROOT` name an unprivileged user,
        * every workload template takes both security contexts from its
          section and mounts an ``emptyDir`` at each path of
          :data:`_WRITABLE`,
        * no template or value asks for host access.
    """

    problems: list[str] = []
    if values.get("automountServiceAccountToken") is not False:
        problems.append("values: the service-account token is mounted by default")

    for name, text in templates.items():
        if _STARTS_PODS.search(text) and name not in _WORKLOADS:
            problems.append(f"{name}: starts pods, but nobody reviewed its rights")
        if _HOST_ACCESS.search(text):
            problems.append(f"{name}: asks for host access")

    for section in sorted(set(_WORKLOADS.values())):
        settings = values.get(section) or {}
        container = settings.get("securityContext") or {}
        pod = settings.get("podSecurityContext") or {}
        capabilities = container.get("capabilities") or {}
        if capabilities.get("drop") != ["ALL"]:
            problems.append(f"{section}: does not drop all capabilities")
        added = set(capabilities.get("add") or [])
        if added != _CAPABILITIES[section]:
            unexpected = ", ".join(sorted(added - _CAPABILITIES[section])) or "-"
            missing = ", ".join(sorted(_CAPABILITIES[section] - added)) or "-"
            problems.append(
                f"{section}: capabilities differ from the reviewed set "
                f"(unexpected: {unexpected}; missing: {missing})"
            )
        if container.get("allowPrivilegeEscalation") is not False:
            problems.append(f"{section}: may gain new privileges")
        if container.get("readOnlyRootFilesystem") is not True:
            problems.append(f"{section}: root file system is writable")
        if container.get("privileged"):
            problems.append(f"{section}: asks for host access")
        if (pod.get("seccompProfile") or {}).get("type") != "RuntimeDefault":
            problems.append(f"{section}: no default seccomp profile")
        if section in _NON_ROOT:
            user = pod.get("runAsUser")
            if pod.get("runAsNonRoot") is not True or not isinstance(user, int) or user == 0:
                problems.append(f"{section}: does not run as an unprivileged user")

    for name, section in _WORKLOADS.items():
        text = templates.get(name)
        if text is None:
            problems.append(f"{name}: template is missing")
            continue
        if ("automountServiceAccountToken: "
                "{{ .Values.automountServiceAccountToken | default false }}") not in text:
            problems.append(f"{name}: does not take the token setting from the values")
        for key in ("podSecurityContext", "securityContext"):
            takes = re.search(
                r"\{\{- with \.Values\." + section + r"\." + key + r" \}\}\n\s*securityContext:\n"
                r"\s*\{\{- toYaml \. \| nindent \d+ \}\}",
                text,
            )
            if not takes:
                problems.append(f"{name}: does not take {key} from the values of {section}")
        for path in _WRITABLE[section]:
            mount = re.search(r"- name: (\w+)\n\s*mountPath: " + re.escape(path) + r"\n", text)
            if not mount:
                problems.append(f"{name}: no writable volume at {path}")
            elif not re.search(r"- name: " + mount.group(1) + r"\n\s*emptyDir: \{\}", text):
                problems.append(f"{name}: the volume at {path} is no emptyDir")
    return problems


def _mutated(section: str, changes: dict[str, Any]) -> dict[str, Any]:
    """The default values with ``changes`` applied to ``<section>.securityContext``.

    Args:
        section: values section of a workload (``api``, ``web``, ``backup``).
        changes: keys of the container security context and their new values.

    Returns:
        A copy of the default values; the chart's own values stay untouched.
    """

    values = copy.deepcopy(_values())
    values[section].setdefault("securityContext", {}).update(changes)
    return values


# -- the chart as delivered ---------------------------------------------------


def test_every_pod_of_the_chart_runs_with_least_rights() -> None:
    assert pod_rights_problems(_values(), _templates()) == []


def test_the_chart_and_the_compose_stack_grant_the_same_capabilities() -> None:
    """One review for both ways to run the product."""

    compose = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))

    for section, reviewed in _CAPABILITIES.items():
        assert set(compose["services"][section].get("cap_add") or []) == reviewed, section


def test_the_api_runs_as_the_user_its_image_creates() -> None:
    """Kubernetes cannot tell from a user *name* that it is not root, so the
    chart names the number -- the one the image is built with."""

    created = re.search(
        r"useradd [^\n]*--uid (\d+) (\w+)\nUSER (\w+)", _API_DOCKERFILE.read_text("utf-8")
    )
    assert created and created.group(2) == created.group(3)

    pod = _values()["api"]["podSecurityContext"]
    assert pod["runAsUser"] == int(created.group(1))
    assert pod["runAsGroup"] == int(created.group(1))


# -- what the check refuses, and why ------------------------------------------


@pytest.mark.parametrize(
    ("section", "changes", "problem"),
    [
        ("api", {"capabilities": {"drop": []}}, "api: does not drop all capabilities"),
        (
            "web",
            {"capabilities": {"drop": ["ALL"], "add": ["NET_BIND_SERVICE", "SYS_ADMIN"]}},
            "web: capabilities differ from the reviewed set (unexpected: SYS_ADMIN; missing: -)",
        ),
        (
            "backup",
            {"capabilities": {"drop": ["ALL"]}},
            "backup: capabilities differ from the reviewed set "
            "(unexpected: -; missing: CHOWN, DAC_OVERRIDE, FOWNER)",
        ),
        ("api", {"allowPrivilegeEscalation": True}, "api: may gain new privileges"),
        ("web", {"readOnlyRootFilesystem": False}, "web: root file system is writable"),
        ("backup", {"privileged": True}, "backup: asks for host access"),
    ],
)
def test_a_container_with_more_rights_is_a_problem(
    section: str, changes: dict[str, Any], problem: str
) -> None:
    assert pod_rights_problems(_mutated(section, changes), _templates()) == [problem]


def test_a_missing_setting_is_a_problem_too() -> None:
    """Not set is not the same as safe: Kubernetes then applies its defaults
    (privilege escalation allowed, the runtime's capabilities)."""

    values = copy.deepcopy(_values())
    del values["api"]["securityContext"]
    del values["web"]["podSecurityContext"]
    del values["automountServiceAccountToken"]

    assert pod_rights_problems(values, _templates()) == [
        "values: the service-account token is mounted by default",
        "api: does not drop all capabilities",
        "api: may gain new privileges",
        "api: root file system is writable",
        "web: no default seccomp profile",
    ]


def test_the_api_as_root_is_a_problem() -> None:
    values = copy.deepcopy(_values())
    values["api"]["podSecurityContext"]["runAsUser"] = 0

    assert pod_rights_problems(values, _templates()) == [
        "api: does not run as an unprivileged user"
    ]


def test_a_workload_nobody_reviewed_is_a_problem() -> None:
    templates = _templates()
    templates["worker-statefulset.yaml"] = "apiVersion: apps/v1\nkind: StatefulSet\nspec: {}\n"

    assert pod_rights_problems(_values(), templates) == [
        "worker-statefulset.yaml: starts pods, but nobody reviewed its rights"
    ]


def test_a_template_that_ignores_the_values_is_a_problem() -> None:
    """The defaults are only worth something if the templates apply them."""

    templates = _templates()
    templates["api-deployment.yaml"] = templates["api-deployment.yaml"].replace(
        "{{- with .Values.api.securityContext }}", "{{- with .Values.api.unused }}"
    )
    templates["backup-cronjob.yaml"] = templates["backup-cronjob.yaml"].replace(
        "automountServiceAccountToken: {{", "automountServiceAccountToken: true  # {{"
    )

    assert pod_rights_problems(_values(), templates) == [
        "api-deployment.yaml: does not take securityContext from the values of api",
        "backup-cronjob.yaml: does not take the token setting from the values",
    ]


def test_a_read_only_container_without_its_writable_paths_is_a_problem() -> None:
    """Read-only without the volume stops the container at its first write."""

    templates = _templates()
    templates["web-deployment.yaml"] = templates["web-deployment.yaml"].replace(
        "              mountPath: /data\n", "              mountPath: /srv/data\n"
    )
    templates["backup-restore-job.yaml"] = templates["backup-restore-job.yaml"].replace(
        "        - name: tmp\n          emptyDir: {}\n",
        "        - name: tmp\n          hostPath:\n            path: /tmp\n",
    )

    assert pod_rights_problems(_values(), templates) == [
        "backup-restore-job.yaml: asks for host access",
        "web-deployment.yaml: no writable volume at /data",
        "backup-restore-job.yaml: the volume at /tmp is no emptyDir",
    ]


# -- the web server and the proxies in front of it ----------------------------


def test_the_web_server_believes_no_proxy_unless_the_operator_names_one() -> None:
    values = _values()
    template = _templates()["web-deployment.yaml"]

    assert values["web"]["trustedProxies"] == ""
    assert re.search(
        r"- name: CADDY_TRUSTED_PROXIES\n\s*value: \{\{ \.Values\.web\.trustedProxies "
        r'\| default "" \| quote \}\}',
        template,
    )


def test_the_service_port_stays_when_the_web_server_listens_elsewhere() -> None:
    """``web.containerPort`` lets the web server listen on an unprivileged
    port; Service, Ingress and port-forward keep ``web.port``."""

    values = _values()
    templates = _templates()
    listens = "{{ .Values.web.containerPort | default .Values.web.port }}"

    # empty = the Service port, so an installation that chose its own
    # `web.port` keeps the port inside the pod it has had
    assert values["web"]["containerPort"] == "" and values["web"]["port"] == 80
    assert f"containerPort: {listens}" in templates["web-deployment.yaml"]
    assert f'value: ":{listens}"' in templates["web-deployment.yaml"]
    service = templates["web-service.yaml"]
    assert "port: {{ .Values.web.port }}" in service and "targetPort: http" in service
    assert "number: {{ .Values.web.port }}" in templates["ingress.yaml"]


# -- the optional network policy ----------------------------------------------


def test_the_network_policy_is_optional_and_off_by_default() -> None:
    """Without a network plugin that enforces policies it does nothing, and
    with one it must not cut off an installation that never asked for it."""

    policy = _templates()["networkpolicy.yaml"]
    body = policy[policy.index("*/ -}}") + len("*/ -}}"):].strip()

    assert _values()["networkPolicy"] == {"enabled": False, "webFrom": [], "apiFrom": []}
    # also without the values block, as an upgrade that reuses the values of
    # an earlier chart version has it
    assert body.startswith(
        "{{- $policy := .Values.networkPolicy | default dict }}\n{{- if $policy.enabled }}"
    )
    assert body.endswith("{{- end }}")
    assert ".Values.networkPolicy." not in body


def test_the_network_policy_lets_only_the_web_pods_reach_the_api() -> None:
    policy = _templates()["networkpolicy.yaml"]
    api, web, backup = policy.split("\n---\n")

    assert "app.kubernetes.io/component: api" in api.split("policyTypes:")[0]
    admitted = api.split("ingress:")[1]
    assert admitted.count("podSelector:") == 1
    assert "app.kubernetes.io/component: web" in admitted
    assert "{{- with $policy.apiFrom }}" in admitted
    assert "{{- with $policy.webFrom }}" in web
    assert backup.rstrip().endswith("ingress: []\n{{- end }}".rstrip())
    # incoming connections only: the database, the mail server and webhook
    # targets are the operator's, the chart does not know them
    assert policy.count("- Ingress") == 3 and "Egress" not in policy


# -- the install notes --------------------------------------------------------


def test_the_notes_speak_up_about_an_ingress_without_tls() -> None:
    notes = _templates()["NOTES.txt"]

    condition = "{{- if and .Values.ingress.enabled (not .Values.ingress.tls.enabled) }}"
    block = notes[notes.index(condition):]
    block = block[: block.index("{{- end }}")]
    assert "WARNING" in block and "unencrypted" in block and "ingress.tls.enabled=true" in block


def test_the_notes_speak_up_about_the_account_of_a_test_database() -> None:
    """The default URL names an account everybody knows. It stays, so that an
    installation that runs on it keeps starting -- but never without a word."""

    values = _values()
    notes = _templates()["NOTES.txt"]

    marker = "://process:process@"
    assert marker in values["database"]["url"]
    block = notes[notes.index('{{- if contains "' + marker + '" .Values.database.url }}'):]
    block = block[: block.index("{{- else }}")]
    assert "WARNING" in block and "publicly known" in block
    assert "database.existingSecret" in block


def test_the_notes_name_the_setting_for_the_proxy_in_front() -> None:
    notes = _templates()["NOTES.txt"]

    condition = "{{- if and .Values.ingress.enabled (not .Values.web.trustedProxies) }}"
    block = notes[notes.index(condition):]
    block = block[: block.index("{{- end }}")]
    assert "web.trustedProxies" in block
