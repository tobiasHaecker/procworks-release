# SPDX-License-Identifier: BUSL-1.1
"""Input checks on mask fields.

Masks had no minimum, maximum or pattern; a wrong value was only noticed later,
if at all. ``FormField`` carries optional ``min_value``/``max_value`` (number
fields) and ``pattern``/``max_length`` (text fields). U2 checks at modelling
time that they fit the field; U4 enforces them on every completion at the
boundary -- the web form marks the field first, but the API cannot be used
around the rule. Each test pins the rule code.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from staffing import staff_via_api

import procworks.api as api_module
from procworks import AccessMode, Form, FormField, ProcessSchema, WidgetKind
from procworks.api import app
from procworks.validator import element_value_findings, form_value_findings

client = TestClient(app)


def _schema(name: str) -> tuple[str, str]:
    """Draft: start → "Erfassen" (writes betrag FLOAT, kennzeichen STRING) → end."""

    sid = client.post("/schemas", json={"name": name}).json()["id"]
    schema = client.post(
        f"/schemas/{sid}/serial-insert", json={"label": "Erfassen", "after_node_id": "start"}
    ).json()
    node = next(n["id"] for n in schema["nodes"].values() if n["label"] == "Erfassen")
    for elem, dtype in (("betrag", "FLOAT"), ("kennzeichen", "STRING")):
        client.post(
            f"/schemas/{sid}/data-elements",
            json={"name": elem, "data_type": dtype, "element_id": elem},
        )
    return sid, node


def _form(sid: str, node: str, *fields: dict[str, Any]) -> Any:
    return client.post(f"/schemas/{sid}/nodes/{node}/form", json={"fields": list(fields)})


def _codes(resp: Any) -> set[str]:
    return {f["code"] for f in resp.json()["detail"]["findings"]}


# --- U2: the rules must fit the field -----------------------------------------


def test_bounds_on_a_text_field_are_rejected() -> None:
    sid, node = _schema("Regeln – Grenzen am Text")
    resp = _form(sid, node, {"element_id": "kennzeichen", "widget": "TEXT", "min_value": 1})
    assert resp.status_code == 422
    assert "U2.bounds-not-number" in _codes(resp)


def test_crossed_bounds_are_rejected() -> None:
    sid, node = _schema("Regeln – Grenzen vertauscht")
    resp = _form(
        sid, node, {"element_id": "betrag", "widget": "NUMBER", "min_value": 10, "max_value": 1}
    )
    assert resp.status_code == 422
    assert "U2.bounds-order" in _codes(resp)


def test_pattern_on_a_number_field_and_an_invalid_pattern_are_rejected() -> None:
    sid, node = _schema("Regeln – Muster")
    on_number = _form(sid, node, {"element_id": "betrag", "widget": "NUMBER", "pattern": "\\d+"})
    broken = _form(sid, node, {"element_id": "kennzeichen", "widget": "TEXT", "pattern": "(["})
    assert "U2.text-rule-not-text" in _codes(on_number)
    assert "U2.pattern-invalid" in _codes(broken)


def test_fitting_rules_are_stored() -> None:
    sid, node = _schema("Regeln – passend")
    resp = _form(
        sid,
        node,
        {"element_id": "betrag", "widget": "NUMBER", "min_value": 0, "max_value": 10000},
        {"element_id": "kennzeichen", "widget": "TEXT", "pattern": "[A-Z]{2}-\\d{4}",
         "max_length": 7},
    )
    assert resp.status_code == 200, resp.text
    fields = {f["element_id"]: f for f in resp.json()["forms"][node]["fields"]}
    assert (fields["betrag"]["min_value"], fields["betrag"]["max_value"]) == (0, 10000)
    assert fields["kennzeichen"]["pattern"] == "[A-Z]{2}-\\d{4}"


# --- U4: every completion is checked --------------------------------------------


def _running(name: str) -> tuple[str, str]:
    sid, node = _schema(name)
    assert _form(
        sid,
        node,
        {"element_id": "betrag", "widget": "NUMBER", "min_value": 0, "max_value": 10000},
        {"element_id": "kennzeichen", "widget": "TEXT", "pattern": "[A-Z]{2}-\\d{4}",
         "max_length": 7},
    ).status_code == 200
    staff_via_api(client, sid)
    assert client.post(f"/schemas/{sid}/release").status_code == 200
    return client.post(f"/schemas/{sid}/instances").json()["id"], node


def test_completion_outside_the_bounds_is_rejected() -> None:
    iid, node = _running("Regeln – Abschluss zu hoch")
    resp = client.post(
        f"/instances/{iid}/complete",
        json={"node_id": node, "data": {"betrag": 5_000_000, "kennzeichen": "AB-1234"}},
    )
    assert resp.status_code == 422
    assert _codes(resp) == {"U4.above-max"}
    assert client.get(f"/instances/{iid}").json()["state"] == "RUNNING"


def test_completion_with_a_wrong_format_is_rejected_also_via_v1() -> None:
    iid, node = _running("Regeln – Format über v1")
    resp = client.post(
        f"/v1/instances/{iid}/nodes/{node}/complete",
        json={"data": {"betrag": 10.0, "kennzeichen": "ab1234"}},
    )
    assert resp.status_code == 422
    assert _codes(resp) == {"U4.pattern"}


def test_completion_within_the_rules_passes() -> None:
    iid, node = _running("Regeln – Abschluss passend")
    resp = client.post(
        f"/instances/{iid}/complete",
        json={"node_id": node, "data": {"betrag": 499.99, "kennzeichen": "AB-1234"}},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["state"] == "COMPLETED"


def _form_raw(sid: str, node: str, field_json: str) -> Any:
    """POST a mask whose single field is given as raw JSON text.

    The test client's ``json=`` encoder refuses NaN/Infinity, other clients
    send these literals, and the API's JSON parser accepts them.
    """

    return client.post(
        f"/schemas/{sid}/nodes/{node}/form",
        content=f'{{"fields": [{field_json}]}}',
        headers={"content-type": "application/json"},
    )


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_bounds_are_rejected_for_that_reason(literal: str) -> None:
    """A NaN bound compares false with every value: stored, never enforced."""

    sid, node = _schema(f"Regeln – Grenze {literal}")
    resp = _form_raw(
        sid,
        node,
        f'{{"element_id": "betrag", "widget": "NUMBER", "min_value": 1, "max_value": {literal}}}',
    )
    assert resp.status_code == 422
    assert _codes(resp) == {"U2.bounds-not-finite"}


# --- U4: a dropdown takes only its options ------------------------------------
#
# The options of a dropdown are a modelled value range: branches, loops and
# connected systems rest on it. The web form offers nothing else; the boundary
# must hold the same line for every way a value enters a case.


def _risk_case(name: str, *, required: bool = True) -> tuple[str, str, str]:
    """Running case: "Einstufen" enters ``risiko`` from the list hoch/niedrig.

    The same mask holds the free text field ``kennzeichen``. A second step
    "Auszahlen" only *shows* ``risiko`` -- it keeps the case running and
    stands for every later reader.

    :param required: whether the dropdown is a mandatory field.
    :returns: ``(instance id, node "Einstufen", node "Auszahlen")``.
    """

    sid, node = _schema(name)
    client.post(
        f"/schemas/{sid}/data-elements",
        json={"name": "Risiko", "data_type": "STRING", "element_id": "risiko"},
    )
    schema = client.post(
        f"/schemas/{sid}/serial-insert", json={"label": "Auszahlen", "after_node_id": node}
    ).json()
    later = next(n["id"] for n in schema["nodes"].values() if n["label"] == "Auszahlen")
    assert _form(
        sid,
        node,
        {"element_id": "risiko", "widget": "DROPDOWN", "label": "Risiko",
         "options": ["hoch", "niedrig"], "required": required},
        {"element_id": "kennzeichen", "widget": "TEXT", "required": False},
    ).status_code == 200
    if required:
        assert _form(
            sid, later, {"element_id": "risiko", "widget": "TEXT", "mode": "READ"}
        ).status_code == 200
    staff_via_api(client, sid)
    released = client.post(f"/schemas/{sid}/release")
    assert released.status_code == 200, released.text
    return client.post(f"/schemas/{sid}/instances").json()["id"], node, later


def _complete(iid: str, node: str, data: dict[str, Any]) -> Any:
    return client.post(f"/instances/{iid}/complete", json={"node_id": node, "data": data})


def _not_an_option(resp: Any) -> dict[str, Any]:
    """Assert the refusal for a value outside the list and return the finding."""

    assert resp.status_code == 422, resp.text
    [finding] = resp.json()["detail"]["findings"]
    assert finding["code"] == "U4.not-an-option", finding
    assert finding["rule"] == "U4"
    return finding  # type: ignore[no-any-return]


@pytest.mark.parametrize("value", ["mittel", "Hoch", "niedrig ", " hoch", "hoch\n", "hoch,niedrig"])
def test_a_dropdown_value_outside_its_options_is_refused(value: str) -> None:
    iid, node, _later = _risk_case(f"Regeln – Auswahl {value!r}")

    finding = _not_an_option(_complete(iid, node, {"risiko": value}))

    assert finding["params"] == {"field": "Risiko", "options": "hoch, niedrig"}
    assert finding["node_id"] == node
    inst = client.get(f"/instances/{iid}").json()
    assert inst["node_states"][node] != "COMPLETED"
    assert "risiko" not in inst["data_values"]


@pytest.mark.parametrize("value", ["hoch", "niedrig"])
def test_a_listed_dropdown_option_passes(value: str) -> None:
    iid, node, _later = _risk_case(f"Regeln – Auswahl gültig {value}")

    resp = _complete(iid, node, {"risiko": value, "kennzeichen": "frei wählbarer Text"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["node_states"][node] == "COMPLETED"
    # The field without options in the same mask stays free.
    assert resp.json()["data_values"] == {"risiko": value, "kennzeichen": "frei wählbarer Text"}


def test_a_dropdown_is_bound_on_every_way_a_value_enters() -> None:
    """Completion over ``/v1`` and the direct data write, old and ``/v1`` path."""

    iid, node, _later = _risk_case("Regeln – Auswahl alle Wege")

    v1_complete = client.post(
        f"/v1/instances/{iid}/nodes/{node}/complete", json={"data": {"risiko": "mittel"}}
    )
    put = client.put(f"/instances/{iid}/data", json={"values": {"risiko": "mittel"}})
    v1_put = client.put(f"/v1/instances/{iid}/data", json={"values": {"risiko": "mittel"}})

    for resp in (v1_complete, put, v1_put):
        _not_an_option(resp)
    assert "risiko" not in client.get(f"/instances/{iid}").json()["data_values"]
    listed = client.put(f"/instances/{iid}/data", json={"values": {"risiko": "niedrig"}})
    assert listed.status_code == 200, listed.text
    assert listed.json()["risiko"] == "niedrig"


@pytest.mark.parametrize("empty", [None, "", "   "], ids=["omitted", "empty", "blank"])
def test_an_optional_dropdown_may_stay_without_a_selection(empty: str | None) -> None:
    """No selection is no value -- only a value has to be one of the options."""

    iid, node, _later = _risk_case(f"Regeln – Auswahl optional {empty!r}", required=False)

    refused = _complete(iid, node, {"risiko": "mittel"})
    passed = _complete(iid, node, {} if empty is None else {"risiko": empty})

    _not_an_option(refused)
    assert passed.status_code == 200, passed.text
    assert passed.json()["node_states"][node] == "COMPLETED"


def test_a_mandatory_dropdown_without_a_selection_is_a_missing_value() -> None:
    """The reason stays the missing mandatory write, not the option rule."""

    iid, node, _later = _risk_case("Regeln – Auswahl Pflicht leer")

    resp = _complete(iid, node, {"risiko": "  "})

    assert resp.status_code == 422
    assert _codes(resp) == {"D1.write-missing"}


def _plant(iid: str, value: str) -> None:
    """Put a value into the stored case as if it had been there for long."""

    stored = api_module._instances.get(iid)
    assert stored is not None
    stored.data_values["risiko"] = value
    api_module._instances.put(stored)


def test_a_stored_value_outside_the_list_does_not_lock_a_running_case() -> None:
    """Only a value that is being written is judged against the list.

    A value the case already carries stays readable, the step that enters
    the field completes without touching it, and a later step that shows it
    completes as before.
    """

    iid, node, later = _risk_case("Regeln – Auswahl Altwert")
    _plant(iid, "mittel")

    assert client.get(f"/instances/{iid}").json()["data_values"]["risiko"] == "mittel"
    assert _complete(iid, node, {}).status_code == 200
    done = _complete(iid, later, {})
    assert done.status_code == 200, done.text
    assert done.json()["state"] == "COMPLETED"
    assert done.json()["data_values"]["risiko"] == "mittel"


def test_writing_the_stored_value_again_is_judged_like_any_write() -> None:
    iid, node, _later = _risk_case("Regeln – Auswahl Altwert erneut")
    _plant(iid, "mittel")

    _not_an_option(_complete(iid, node, {"risiko": "mittel"}))
    _not_an_option(client.put(f"/instances/{iid}/data", json={"values": {"risiko": "mittel"}}))
    assert _complete(iid, node, {"risiko": "hoch"}).status_code == 200


def _two_list_case(name: str, later_field: dict[str, Any]) -> tuple[str, str]:
    """Running case whose element ``risiko`` two steps enter.

    "Einstufen" enters it from the list hoch/niedrig; the later step
    "Nachstufen" enters it through ``later_field``.

    :returns: ``(instance id, node "Einstufen")``.
    """

    sid, node = _schema(name)
    client.post(
        f"/schemas/{sid}/data-elements",
        json={"name": "Risiko", "data_type": "STRING", "element_id": "risiko"},
    )
    schema = client.post(
        f"/schemas/{sid}/serial-insert", json={"label": "Nachstufen", "after_node_id": node}
    ).json()
    later = next(n["id"] for n in schema["nodes"].values() if n["label"] == "Nachstufen")
    assert _form(
        sid, node,
        {"element_id": "risiko", "widget": "DROPDOWN", "label": "Risiko",
         "options": ["hoch", "niedrig"]},
    ).status_code == 200
    assert _form(sid, later, {"element_id": "risiko", "label": "Risiko neu", **later_field}
                 ).status_code == 200
    staff_via_api(client, sid)
    released = client.post(f"/schemas/{sid}/release")
    assert released.status_code == 200, released.text
    return client.post(f"/schemas/{sid}/instances").json()["id"], node


def test_a_direct_write_takes_an_option_of_any_list_that_enters_the_element() -> None:
    """A status several steps set, each from its own list, stays correctable."""

    iid, _node = _two_list_case(
        "Regeln – Auswahl zwei Listen",
        {"widget": "DROPDOWN", "options": ["mittel", "niedrig", "ohne"]},
    )

    refused = client.put(f"/instances/{iid}/data", json={"values": {"risiko": "egal"}})
    other_list = client.put(f"/instances/{iid}/data", json={"values": {"risiko": "ohne"}})

    finding = _not_an_option(refused)
    assert finding["params"] == {"field": "Risiko", "options": "hoch, niedrig, mittel, ohne"}
    assert other_list.status_code == 200, other_list.text


def test_a_step_ends_with_an_option_of_its_own_list_for_what_it_supplies() -> None:
    """What is set while the step is open counts as supplied by the step."""

    iid, node = _two_list_case(
        "Regeln – Auswahl eigene Liste",
        {"widget": "DROPDOWN", "options": ["mittel", "ohne"]},
    )
    assert client.put(
        f"/instances/{iid}/data", json={"values": {"risiko": "mittel"}}
    ).status_code == 200

    finding = _not_an_option(_complete(iid, node, {}))

    assert finding["params"] == {"field": "Risiko", "options": "hoch, niedrig"}
    assert _complete(iid, node, {"risiko": "niedrig"}).status_code == 200


def test_an_element_with_a_free_text_field_is_not_bound_to_lists_when_set_directly() -> None:
    iid, node = _two_list_case("Regeln – Auswahl und Freitext", {"widget": "TEXT"})

    direct = client.put(f"/instances/{iid}/data", json={"values": {"risiko": "Sonderfall"}})

    assert direct.status_code == 200, direct.text
    # The step with the list still ends with one of its options.
    _not_an_option(_complete(iid, node, {}))
    _not_an_option(_complete(iid, node, {"risiko": "Sonderfall"}))
    assert _complete(iid, node, {"risiko": "hoch"}).status_code == 200


def _mask_schema(field: FormField) -> ProcessSchema:
    """A schema that carries one mask field on step ``a`` (built directly:
    shapes U2 refuses today can only come from the stored stock)."""

    return ProcessSchema(
        id="s", name="Altbestand",
        forms={"a": Form(node_id="a", fields=[field])},
    )


def test_fields_without_usable_options_are_not_bound() -> None:
    """Stored stock U2 would refuse today must not start refusing values."""

    def field(widget: WidgetKind, options: list[str]) -> FormField:
        return FormField(id="f", element_id="x", widget=widget, label="X", options=options)

    empty_list = _mask_schema(field(WidgetKind.DROPDOWN, []))
    not_a_dropdown = _mask_schema(field(WidgetKind.TEXT, ["hoch", "niedrig"]))
    dropdown = _mask_schema(field(WidgetKind.DROPDOWN, ["hoch", "niedrig"]))

    assert form_value_findings(empty_list, "a", {"x": "irgendetwas"}) == []
    assert form_value_findings(not_a_dropdown, "a", {"x": "mittel"}) == []
    # A value of another type is the type check's matter (D3), not this rule's.
    assert form_value_findings(dropdown, "a", {"x": 7}) == []
    assert form_value_findings(dropdown, "a", {"x": True}) == []
    # ... and the direct data write asks the same function for every mask.
    [finding] = element_value_findings(dropdown, {"x": "mittel"})
    assert finding.code == "U4.not-an-option"
    assert element_value_findings(dropdown, {"x": "hoch"}) == []


def test_a_display_field_does_not_bind_the_value() -> None:
    """Only a field that *enters* the value checks it (as for every U4 rule)."""

    shown = FormField(
        id="f", element_id="x", widget=WidgetKind.DROPDOWN, label="X",
        mode=AccessMode.READ, options=["hoch", "niedrig"],
    )

    assert form_value_findings(_mask_schema(shown), "a", {"x": "mittel"}) == []
