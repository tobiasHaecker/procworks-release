# SPDX-License-Identifier: BUSL-1.1
"""The bundled web server takes no request larger than the server does.

Everything from outside reaches the server through this proxy. The server
refuses a body above its limit itself; the proxy refuses it one step earlier,
so that such a request is not even passed on. Both read **one** setting, so
that an operator changes one number and both layers name the same limit:

* the Caddyfile limits the body of **every** request (one ``request_body``
  for the whole site, not per path) to ``PROCWORKS_MAX_BODY_BYTES``, with the
  server's own default when the operator sets nothing,
* the Compose file hands that one setting to the web container and to the
  API container; the Helm chart does the same from one value,
* a request above the limit is answered ``413`` in the form the server uses
  for the same refusal (``detail.code`` ``REQ.too-large`` with the limit in
  bytes), so the web client shows the same sentence whichever layer refused.
  A bare ``413`` would reach the screen as the single word "Fehler".

The Caddyfile is checked as text (no Caddy in the test environment); what the
client shows is run for real in Node with the answer taken from the Caddyfile.
A body of exactly the limit passes; one byte more is refused, whether the
request announces its length or is sent in chunks.

A request also has a limited time to arrive at the proxy. For the larger
bodies the server holds, its own shorter time decides, so that the person gets
its answer with a code; and the proxy collects no bodies, because only the
server bounds them together.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from web_vm import needs_node, run_app_js

from procworks.api import DEFAULT_MAX_BODY_BYTES, MAX_BODY_BYTES_VARIABLE
from procworks.request_load import arrival_seconds

_REPO = Path(__file__).resolve().parents[2]
_CADDYFILE = _REPO / "deploy" / "Caddyfile"
_COMPOSE = _REPO / "deploy" / "docker-compose.full.yml"
_ENV_TEMPLATE = _REPO / "deploy" / ".env.example"
_HELM = _REPO / "deploy" / "helm"

_needs_deploy = pytest.mark.skipif(not _CADDYFILE.is_file(), reason="no deploy/")

#: The setting as the Caddyfile reads it: the operator's value, else the
#: default of the server -- taken from the server, so the two cannot drift.
_LIMIT = "{$" + MAX_BODY_BYTES_VARIABLE + ":" + str(DEFAULT_MAX_BODY_BYTES) + "}"

#: The setting the proxy had of its own before both layers shared one.
_FORMER_SETTING = "CADDY_MAX_REQUEST_BODY"


def _code_lines(caddyfile: str) -> list[str]:
    """The Caddyfile without comment lines and blank lines (tabs kept)."""

    return [line for line in caddyfile.splitlines()
            if line.strip() and not line.lstrip().startswith("#")]


def body_limit_problems(caddyfile: str) -> list[str]:
    """Why the Caddyfile does not limit every request body (empty = fine).

    Looks for exactly one ``request_body`` block directly in the site block
    (one tab deep -- inside a ``handle`` it would cover that path only) whose
    ``max_size`` is the shared operator setting with the server's default.

    :param caddyfile: the Caddyfile text.
    :returns: one sentence per problem.
    """

    lines = _code_lines(caddyfile)
    blocks = [i for i, line in enumerate(lines) if line.strip() == "request_body {"]
    if len(blocks) != 1:
        return [f"expected exactly one request_body block, found {len(blocks)}"]
    start = blocks[0]
    if lines[start] != "\trequest_body {":
        return ["request_body is not directly in the site block (it would not cover every path)"]
    if start + 2 >= len(lines) or lines[start + 2] != "\t}":
        return ["request_body holds more than the one max_size line"]
    if lines[start + 1].strip() != f"max_size {_LIMIT}":
        return [f"max_size is not the shared setting: {lines[start + 1].strip()}"]
    return []


def resolved(text: str, value: str | None = None) -> str:
    """The text as the web server reads it: the setting replaced by its value.

    Caddy replaces ``{$NAME:default}`` when it reads the file -- by the value
    of the variable, or by the default written there when it is not set.

    :param text: Caddyfile text (or a part of it).
    :param value: what the operator set; ``None`` for "nothing set".
    :returns: the text with every occurrence of the shared setting replaced.
        Other variables stay as they are.
    """

    pattern = re.compile(r"\{\$" + re.escape(MAX_BODY_BYTES_VARIABLE) + r":([^}]*)\}")
    return pattern.sub(lambda found: found.group(1) if value is None else value, text)


def too_large_answer(caddyfile: str, value: str | None = None) -> tuple[str, object] | None:
    """What the Caddyfile answers to a request above the limit.

    :param caddyfile: the Caddyfile text.
    :param value: the operator's setting (see :func:`resolved`).
    :returns: ``(content type, JSON body)`` of the ``handle_errors 413``
        block, or ``None`` when there is no such block or its body is not
        JSON in backticks answered with status 413.
    """

    block = re.search(r"(?m)^\thandle_errors 413 \{\n(.*?)^\t\}", caddyfile, re.DOTALL)
    if block is None:
        return None
    content_type = re.search(r"(?m)^\t\theader Content-Type (\S+)$", block.group(1))
    answer = re.search(r"(?m)^\t\trespond `(.*)` 413$", block.group(1))
    if content_type is None or answer is None:
        return None
    try:
        body = json.loads(resolved(answer.group(1), value))
    except ValueError:
        return None
    return content_type.group(1), body


def answer_problems(body: object, limit: int) -> list[str]:
    """Why a 413 body is not the refusal the server itself sends (empty = fine).

    The server answers ``{"detail": {"message": ..., "code": "REQ.too-large",
    "params": {"limit_bytes": <limit>}}}``. The web client words the refusal
    from ``code`` and ``params``; ``message`` is what a client without that
    catalogue entry shows, so it has to be a German sentence with the limit.

    :param body: the parsed JSON body of the answer.
    :param limit: the limit in bytes the answer has to name.
    :returns: one sentence per difference.
    """

    if not isinstance(body, dict) or set(body) != {"detail"}:
        return ["the body is not an object with exactly a detail"]
    detail = body["detail"]
    if not isinstance(detail, dict):
        return ["detail is a plain value, not code and params"]
    problems: list[str] = []
    if detail.get("code") != "REQ.too-large":
        problems.append(f"code is {detail.get('code')!r}, not the server's REQ.too-large")
    params = detail.get("params")
    named = params.get("limit_bytes") if isinstance(params, dict) else None
    if params != {"limit_bytes": limit} or type(named) is not int:
        problems.append(f"params do not name the limit as a number of bytes: {params!r}")
    message = detail.get("message")
    if not isinstance(message, str) or "zu groß" not in message or str(limit) not in message:
        problems.append("message is no German sentence that names the limit")
    if set(detail) - {"message", "code", "params"}:
        problems.append("detail carries more than message, code and params")
    return problems


@_needs_deploy
def test_the_web_server_limits_every_request_body() -> None:
    assert body_limit_problems(_CADDYFILE.read_text(encoding="utf-8")) == []


def _site(top: str = "", in_api: str = "") -> str:
    """A small site block with ``top`` directly in it and ``in_api`` inside
    the ``handle`` of the API path."""

    return ("{$SITE_ADDRESS::80} {\n" + top + "\thandle /api/* {\n" + in_api
            + "\t\treverse_proxy api:8000\n\t}\n}\n")


def _block(size: str, indent: str = "\t") -> str:
    """A ``request_body`` block with ``max_size size``, each line after ``indent``."""

    return f"{indent}request_body {{\n{indent}\tmax_size {size}\n{indent}}}\n"


@pytest.mark.parametrize(
    ("site", "reason"),
    [
        (_site(), "expected exactly one request_body block, found 0"),
        (_site(in_api=_block(_LIMIT, "\t\t")), "request_body is not directly in the site block"),
        (_site(_block("1048576")), "max_size is not the shared setting: max_size 1048576"),
        # a default of its own: the proxy would let through what the server refuses
        (_site(_block("{$" + MAX_BODY_BYTES_VARIABLE + ":16MiB}")),
         "max_size is not the shared setting"),
        # a setting of its own: two numbers to keep equal by hand
        (_site(_block("{$" + _FORMER_SETTING + ":1048576}")), "max_size is not the shared setting"),
        (_site(_block(_LIMIT, "\t# ")), "expected exactly one request_body block, found 0"),
    ],
)
def test_the_limit_check_names_what_is_wrong(site: str, reason: str) -> None:
    problems = body_limit_problems(site)

    assert len(problems) == 1
    assert problems[0].startswith(reason)


def test_the_limit_check_accepts_the_site_wide_setting() -> None:
    assert body_limit_problems(_site(_block(_LIMIT))) == []


def test_the_default_of_the_web_server_is_the_default_of_the_server() -> None:
    assert _LIMIT == "{$PROCWORKS_MAX_BODY_BYTES:1048576}"
    assert resolved(f"max_size {_LIMIT}") == "max_size 1048576"
    assert resolved(f"max_size {_LIMIT}", "2097152") == "max_size 2097152"
    # another variable is none of this setting's business
    assert resolved("{$SITE_ADDRESS::80}", "2097152") == "{$SITE_ADDRESS::80}"


@_needs_deploy
def test_web_server_and_server_get_the_one_setting_from_the_compose_file() -> None:
    compose = _COMPOSE.read_text(encoding="utf-8")
    api = compose[compose.index("\n  api:\n"):compose.index("\n  web:\n")]
    web = compose[compose.index("\n  web:\n"):compose.index("\n  backup:\n")]
    name = MAX_BODY_BYTES_VARIABLE

    # The server takes "nothing set" as its default; the web server needs the
    # number itself -- an empty value would leave its directive without a size.
    assert f'      {name}: "${{{name}:-}}"\n' in api
    assert f'      {name}: "${{{name}:-{DEFAULT_MAX_BODY_BYTES}}}"\n' in web
    assert compose.count(name + ":") == 4  # one line per container, each naming it twice


@_needs_deploy
def test_there_is_no_second_setting_for_the_web_server_alone() -> None:
    for path in (_CADDYFILE, _COMPOSE, _ENV_TEMPLATE):
        assert _FORMER_SETTING not in path.read_text(encoding="utf-8"), path.name
    template = _ENV_TEMPLATE.read_text(encoding="utf-8")
    assert re.search(rf"(?m)^# {MAX_BODY_BYTES_VARIABLE}=\d+$", template)


@pytest.mark.skipif(not _HELM.is_dir(), reason="no deploy/helm")
def test_the_helm_chart_hands_one_value_to_both_pods() -> None:
    values = (_HELM / "values.yaml").read_text(encoding="utf-8")
    assert re.search(rf'(?m)^maxBodyBytes: "{DEFAULT_MAX_BODY_BYTES}"\r?$', values)

    for template in ("api-deployment.yaml", "web-deployment.yaml"):
        text = (_HELM / "templates" / template).read_text(encoding="utf-8")
        entry = re.search(
            rf"- name: {MAX_BODY_BYTES_VARIABLE}\r?\n\s+value: (.+?)\r?\n", text
        )
        assert entry is not None, template
        # as a whole number in quotes: a bare number from a values file would
        # otherwise be written in exponent form, which neither layer reads;
        # with the default repeated for an upgrade that reuses the values of
        # an earlier chart version (`--reuse-values`), where the key is missing
        assert entry.group(1) == (
            f"{{{{ .Values.maxBodyBytes | default {DEFAULT_MAX_BODY_BYTES} | int64 | quote }}}}"
        ), template


@_needs_deploy
@pytest.mark.parametrize("value", [None, "2097152", "65536"])
def test_a_request_above_the_limit_is_refused_like_the_server_refuses_it(
    value: str | None,
) -> None:
    answer = too_large_answer(_CADDYFILE.read_text(encoding="utf-8"), value)

    assert answer is not None, "no handle_errors 413 block with a JSON body"
    content_type, body = answer
    assert content_type == "application/json"
    limit = DEFAULT_MAX_BODY_BYTES if value is None else int(value)
    assert answer_problems(body, limit) == []


def _refusal(**changes: object) -> dict[str, object]:
    """The server's refusal for a limit of 1 MiB, with ``changes`` to its detail
    (a value of ``None`` removes the key)."""

    detail: dict[str, object] = {
        "message": "Die Anfrage ist zu groß: höchstens 1048576 Bytes je Anfrage.",
        "code": "REQ.too-large",
        "params": {"limit_bytes": 1048576},
    }
    detail.update(changes)
    return {"detail": {key: value for key, value in detail.items() if value is not None}}


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ({"detail": "Die Anfrage ist zu groß."}, "detail is a plain value, not code and params"),
        ({"error": "too large"}, "the body is not an object with exactly a detail"),
        ("too large", "the body is not an object with exactly a detail"),
        (_refusal(code=None), "code is None, not the server's REQ.too-large"),
        (_refusal(code="REQ.invalid-encoding"), "code is 'REQ.invalid-encoding'"),
        (_refusal(params=None), "params do not name the limit as a number of bytes: None"),
        (_refusal(params={"limit_bytes": "1048576"}), "params do not name the limit as a number"),
        (_refusal(params={"limit_bytes": 16777216}), "params do not name the limit as a number"),
        (_refusal(params={"limit_bytes": 1048576, "unit": "MiB"}), "params do not name the limit"),
        (_refusal(params={"limit_bytes": True}), "params do not name the limit as a number"),
        (_refusal(message=None), "message is no German sentence that names the limit"),
        (_refusal(message="the request body is larger than the permitted 1048576 bytes"),
         "message is no German sentence that names the limit"),
        (_refusal(message="Die Anfrage ist zu groß."), "message is no German sentence that names"),
        (_refusal(hint="x"), "detail carries more than message, code and params"),
    ],
)
def test_the_answer_check_names_what_differs_from_the_servers_refusal(
    body: object, reason: str
) -> None:
    problems = answer_problems(body, 1048576)

    assert len(problems) == 1
    assert problems[0].startswith(reason)


def test_the_answer_check_accepts_the_servers_refusal() -> None:
    assert answer_problems(_refusal(), 1048576) == []


def test_the_answer_is_read_as_json_with_status_413() -> None:
    plain = "\thandle_errors 413 {\n\t\trespond `too large` 413\n\t}\n"
    other_status = ("\thandle_errors 413 {\n\t\theader Content-Type application/json\n"
                    '\t\trespond `{"detail":"x"}` 400\n\t}\n')
    fine = ("\thandle_errors 413 {\n\t\theader Content-Type application/json\n"
            '\t\trespond `{"detail":{"n":' + _LIMIT + "}}` 413\n\t}\n")

    assert too_large_answer("") is None
    assert too_large_answer(plain) is None
    assert too_large_answer(other_status) is None
    assert too_large_answer(fine) == ("application/json", {"detail": {"n": 1048576}})
    assert too_large_answer(fine, "65536") == ("application/json", {"detail": {"n": 65536}})
    # a value that is no number leaves no JSON -- the server does not start with it either
    assert too_large_answer(fine, "10MB") is None


_SHOWN = """
const shown = [];
for (const answer of ANSWERS) {
  respond(() => answer);
  let err = null;
  try { await api.post("/bpmn-import", { xml: "<x/>", name: null }); } catch (e) { err = e; }
  const said = describeError(err);
  shown.push({ status: err && err.status, title: said.title, lines: said.lines,
               unreachable: !!(err && err.unreachable) });
}
return shown;
"""


def _server_refusal(limit: int) -> dict[str, object]:
    """The 413 body of the server itself for ``limit`` bytes."""

    return {"detail": {
        "message": f"the request body is larger than the permitted {limit} bytes",
        "code": "REQ.too-large",
        "params": {"limit_bytes": limit},
    }}


@_needs_deploy
@needs_node
@pytest.mark.parametrize(
    ("value", "limit", "named"),
    [(None, DEFAULT_MAX_BODY_BYTES, "1 MiB"), ("2097152", 2097152, "2 MiB")],
)
def test_the_client_words_the_proxy_refusal_like_the_servers(
    tmp_path: Path, value: str | None, limit: int, named: str
) -> None:
    """Whichever layer refuses, the person reads the same sentence with the
    same limit -- and the client does not take the refusal for an outage."""

    answer = too_large_answer(_CADDYFILE.read_text(encoding="utf-8"), value)
    assert answer is not None
    answers = [{"status": 413, "body": answer[1]}, {"status": 413, "body": _server_refusal(limit)}]

    from_proxy, from_server = run_app_js(_SHOWN.replace("ANSWERS", json.dumps(answers)), tmp_path)

    assert from_proxy == from_server
    assert from_proxy["status"] == 413
    assert from_proxy["unreachable"] is False
    assert from_proxy["title"].startswith(
        f"Die Anfrage ist zu groß – der Server nimmt höchstens {named} je Anfrage an. "
        "Gespeichert wurde nichts."
    )
    assert MAX_BODY_BYTES_VARIABLE in from_proxy["title"]  # what the operator can change
    assert from_proxy["lines"] == []


@needs_node
def test_a_bare_413_would_reach_the_screen_as_one_word(tmp_path: Path) -> None:
    """Counter-check for the test above: without a body the client has
    nothing to say -- which is why the proxy sends one."""

    (shown,) = run_app_js(_SHOWN.replace("ANSWERS", json.dumps([{"status": 413}])), tmp_path)

    assert shown["status"] == 413
    assert shown["title"] == "Fehler"


@_needs_deploy
def test_a_request_has_a_limited_time_to_arrive_and_the_server_answers_first() -> None:
    lines = _code_lines(_CADDYFILE.read_text(encoding="utf-8"))
    start = lines.index("\t\ttimeouts {")
    assert "\tservers {" in lines[:start]  # global: for every site and path
    found = re.fullmatch(r"\t\t\tread_body (\d+)m", lines[start + 1])
    assert found is not None, lines[start + 1]

    assert int(found.group(1)) * 60 > arrival_seconds(DEFAULT_MAX_BODY_BYTES)


@_needs_deploy
def test_the_proxy_collects_no_bodies() -> None:
    """Collected here, the bodies of many slow senders had no common bound."""

    assert not [
        line for line in _code_lines(_CADDYFILE.read_text(encoding="utf-8"))
        if line.strip().startswith("request_buffers")
    ]
