# SPDX-License-Identifier: BUSL-1.1
"""The web client words a refused secret reference in plain German.

A secret reference that may not be used is refused by the core with the code
``WH.secret-ref`` -- when a subscription is created or previewed, and as the
reason of a delivery that was not sent. Wherever a person sees it (the
message after the refusal, the test delivery, the delivery log), the text
comes from the message catalogue and says what to do; and the preview says
that the shown signature is a placeholder.
"""

from __future__ import annotations

from pathlib import Path

from web_vm import needs_node, run_app_js

from procworks.outbox import SECRET_REF_DELIVERY_ERROR, SECRET_REF_REFUSED, SIGNATURE_PLACEHOLDER


@needs_node
def test_a_refused_reference_is_worded_from_the_catalogue(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const refused = describeError({ status: 422,
  detail: { message: REFUSED, code: "WH.secret-ref", params: {} } });
return {
  title: refused.title,
  log: deliveryDetailText({ status_code: null, error: DELIVERY_ERROR }),
  plain: deliveryDetailText({ status_code: null, error: "connection refused" }),
  unknownCode: deliveryDetailText({ status_code: null, error: "XX.nope: text" }),
  http: deliveryDetailText({ status_code: 500, error: "HTTP 500" }),
  none: deliveryDetailText({ status_code: null, error: null }),
};
""".replace("REFUSED", repr(SECRET_REF_REFUSED)).replace(
            "DELIVERY_ERROR", repr(SECRET_REF_DELIVERY_ERROR)
        ),
        tmp_path,
    )
    for text in (res["title"], res["log"]):
        assert text.startswith("Diese Secret-Referenz ist nicht zulässig.")
        assert "_SECRET" in text and "PROCWORKS_SECRET_REFS" in text  # what to do
        assert "secret reference" not in text  # no raw English sentence
    # Everything else in the delivery log stays as the receiver reported it.
    assert res["plain"] == "connection refused"
    assert res["unknownCode"] == "XX.nope: text"
    assert res["http"] == "HTTP 500"
    assert res["none"] == ""


@needs_node
def test_the_preview_says_that_the_signature_is_a_placeholder(tmp_path: Path) -> None:
    res = run_app_js(
        r"""
const box = el("div");
renderWebhookPreview(box, { allowed: true, resolved_address: "93.184.216.34",
  resolved_port: 443, egress_locked: false, would_send: true, signed: true,
  secret_ref: "WH_SECRET", secret_known: true,
  headers: { "X-ProcWorks-Signature": PLACEHOLDER }, body: "{}" });
return { text: textOf(box) };
""".replace("PLACEHOLDER", repr(SIGNATURE_PLACEHOLDER)),
        tmp_path,
    )
    assert "Wird signiert" in res["text"]
    assert "nur einen Platzhalter" in res["text"]
    assert "Testzustellung" in res["text"]
    # The placeholder itself reads like the rest of the page. Compared with
    # the core's constant: if that changes, the client's wording is due, too.
    assert "X-ProcWorks-Signature: sha256=<wird bei der Zustellung berechnet>" in res["text"]
    assert SIGNATURE_PLACEHOLDER not in res["text"]
