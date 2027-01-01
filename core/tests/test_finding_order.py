# SPDX-License-Identifier: BUSL-1.1
"""The same model gives the same findings in the same order, in every process.

Python orders sets of texts by a value drawn at the start of a process. No
list of findings may show that: two servers, or one before and after a
restart, would answer the same request differently.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import procworks

_SCRIPT = """
import json
from procworks.model import ProcessSchema
from procworks.validator import validate

def model(kinds, way, **more):
    return ProcessSchema.model_validate({
        "id": "m", "name": "m",
        "nodes": {n: {"id": n, "type": kind} for n, kind in kinds.items()},
        "edges": [{"source": a, "target": b, "type": "CONTROL"} for a, b in way], **more})

names = ["birne", "apfel", "zitrone", "dattel", "feige", "mango", "kiwi", "olive"]
kinds, way, last = {"s": "START"}, [], "s"
for n in names:  # decisions without a decision, ends of loops without a beginning
    kinds |= {f"x_{n}": "XOR_SPLIT", f"a_{n}": "ACTIVITY", f"b_{n}": "ACTIVITY",
              f"j_{n}": "XOR_JOIN", f"l_{n}": "LOOP_END"}
    way += [(last, f"x_{n}"), (f"x_{n}", f"a_{n}"), (f"x_{n}", f"b_{n}"),
            (f"a_{n}", f"j_{n}"), (f"b_{n}", f"j_{n}"), (f"j_{n}", f"l_{n}")]
    last = f"l_{n}"
undecided = model(kinds | {"e": "END"}, [*way, (last, "e")])

agents = {n: {"id": n, "name": n} for n in ("p", "q")}
later = model(  # a step that refers to the performers of steps behind it
    {"s": "START", "w": "ACTIVITY", **{n: "ACTIVITY" for n in names}, "e": "END"},
    list(zip(["s", "w", *names], ["w", *names, "e"])),
    org_model={"agents": agents},
    staff_rules={"w": {"kind": "OR", "operands": [
        {"kind": "NODE_PERFORMING_AGENT", "ref": n} for n in names]}})

racing = model(  # two sub-processes beside each other write the same elements
    {"s": "START", "g": "AND_SPLIT", "u": "SUBPROCESS", "v": "SUBPROCESS",
     "j": "AND_JOIN", "e": "END"},
    [("s", "g"), ("g", "u"), ("g", "v"), ("u", "j"), ("v", "j"), ("j", "e")],
    data_elements={n: {"id": n, "name": n, "data_type": "STRING"} for n in names},
    sub_process_bindings={u: {"node_id": u, "target_schema_id": "t", "target_version": 1,
                              "output_mapping": {n: n for n in names}} for u in ("u", "v")})

print(json.dumps([[f.model_dump() for f in validate(m)] for m in (undecided, later, racing)]))
"""


def _answers(seed: int) -> list[list[dict[str, object]]]:
    source = str(Path(procworks.__file__).parents[1])
    done = subprocess.run(
        [sys.executable, "-c", _SCRIPT],
        env={**os.environ, "PYTHONHASHSEED": str(seed), "PYTHONPATH": source},
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    answers: list[list[dict[str, object]]] = json.loads(done.stdout)
    return answers


def test_findings_come_in_the_same_order_in_every_process() -> None:
    first, second = _answers(1), _answers(2)
    codes = [{str(f["code"]) for f in findings} for findings in first]
    # Each of the rules concerned has several findings to put in order.
    assert {"K7.no-decision", "K6.end-unpaired"} <= codes[0]
    assert "Z3.reference-not-before" in codes[1] and "D2.parallel-writes" in codes[2]
    for number, (one, other) in enumerate(zip(first, second, strict=True)):
        assert one == other, number


def test_findings_on_the_structure_follow_the_nodes_of_the_model() -> None:
    [undecided, *_] = _answers(3)
    named = [str(f["node_id"]) for f in undecided if f["code"] == "K6.end-unpaired"]
    assert named == [
        f"l_{n}"
        for n in ("birne", "apfel", "zitrone", "dattel", "feige", "mango", "kiwi", "olive")
    ]
