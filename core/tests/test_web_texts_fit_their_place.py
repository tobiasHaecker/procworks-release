# SPDX-License-Identifier: BUSL-1.1
"""Eine Meldung sagt, was zu tun ist -- passend zu dem Ort, an dem sie steht.

Eine zu grosse Anfrage ist auf der Anmeldemaske etwas anderes als beim Import
einer Datei, und eine Webhook-Adresse ohne Anfang hat keinen, den man zitieren
koennte.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from web_vm import needs_node, run_app_js

_REFUSALS = {
    "mit-code": '{ status: 413, body: { detail: { message: "x", code: "REQ.too-large", '
                "params: { limit_bytes: 1048576 } } } }",
    "nur-text": '{ status: 413, body: { detail: "Request Entity Too Large" } }',
}


@needs_node
@pytest.mark.parametrize("refusal", list(_REFUSALS))
@pytest.mark.parametrize("mask", ["showLoginOverlay()", "showChangePasswordOverlay(false)"])
def test_a_request_too_large_on_a_credential_mask_names_its_fields(
    tmp_path: Path, mask: str, refusal: str
) -> None:
    text = run_app_js(
        f"respond(() => ({_REFUSALS[refusal]}));\n{mask};\n"
        + r"""
const root = byId("auth-overlay");
root.querySelectorAll("input").forEach((i) => { i.value = "x"; });
await root.querySelector("form").dispatch("submit", { preventDefault() {} });
await new Promise((r) => setTimeout(r, 5));
return textOf(root.querySelector(".auth-err"));
""",
        tmp_path,
    )
    assert "BPMN" not in text and "Teilprozess" not in text
    assert "zu groß" in text
    assert "Felder" in text


@needs_node
def test_a_request_too_large_elsewhere_keeps_its_advice(tmp_path: Path) -> None:
    text = run_app_js(
        'return describeError({ status: 413, detail: { code: "REQ.too-large",'
        " params: { limit_bytes: 1048576 } } }).title;",
        tmp_path,
    )
    assert "1 MiB" in text and "BPMN-Datei" in text


@needs_node
@pytest.mark.parametrize(
    ("scheme", "starts"),
    [("", "Der Adresse fehlt der Anfang"), ("ftp", "Die Adresse beginnt mit „ftp“")],
)
def test_a_webhook_address_with_the_wrong_beginning(
    tmp_path: Path, scheme: str, starts: str
) -> None:
    """Der Rat gilt auch dort, wo nur verschluesselt gesendet wird: https
    immer, http nur mit Vorbehalt."""

    text = run_app_js(
        f"const params = {{ scheme: {scheme!r} }};\n"
        'return findingText({ code: "WH.scheme", message: "x", params }, { withHint: true });',
        tmp_path,
    )
    assert text.startswith(starts)
    assert "„“" not in text
    assert "https://" in text
    assert "nur http und https" not in text
    assert "http:// nur, wenn" in text
