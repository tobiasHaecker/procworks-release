# SPDX-License-Identifier: BUSL-1.1
"""A simulation reads: it holds up no writer and leaves nothing behind.

It is a ``POST`` only because it carries start values. As a unit of work it
would hold the write lock of the process (in memory) or of the database file
(SQLite) for the whole walk, and everybody who saves something would wait.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sql_backed_api import use_sql_backend
from sqlalchemy import event
from sqlalchemy.engine import Engine
from test_write_lock_scope import _PROMPT_SECONDS, _Hold, _new_schema, _writer_time_beside

import procworks.api as api_module
from procworks import simulation
from procworks.api import app

client = TestClient(app)


def _model_with_a_step() -> str:
    schema_id = str(client.post("/schemas", json={"name": "Probe"}).json()["id"])
    step = {"label": "Prüfen", "after_node_id": "start"}
    assert client.post(f"/schemas/{schema_id}/serial-insert", json=step).status_code == 200
    return schema_id


@pytest.mark.parametrize("backend", ["memory", "sql"])
def test_a_simulation_does_not_hold_up_a_model_change(
    backend: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    if backend == "sql":
        use_sql_backend(monkeypatch, tmp_path)
    schema_id = _model_with_a_step()
    hold, simulate = _Hold(), simulation.simulate

    def slow(*args: Any, **kwargs: Any) -> simulation.SimulationResult:
        hold.wait()
        return simulate(*args, **kwargs)

    monkeypatch.setattr(simulation, "simulate", slow)
    elapsed, written, result = _writer_time_beside(
        lambda: client.post(f"/schemas/{schema_id}/simulate", json={}), hold, _new_schema
    )
    assert written.status_code == 201, written.text
    assert result.status_code == 200 and result.json()["completed"] is True
    assert elapsed < _PROMPT_SECONDS, f"POST /schemas waited {elapsed:.2f} s for a simulation"


def test_a_simulation_only_reads_from_the_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Neither the walk nor a refused one stores, locks or reserves anything.

    Also with an ``Idempotency-Key``: the route does not know the header, so
    there is no reservation to store either.
    """

    use_sql_backend(monkeypatch, tmp_path)
    schema_id = _model_with_a_step()
    statements: list[str] = []

    def note(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        statements.append(statement.strip().split()[0].upper())

    path, before = f"/schemas/{schema_id}/simulate", len(api_module._audit.list_all())
    event.listen(Engine, "before_cursor_execute", note)
    try:
        for _ in range(2):
            walked = client.post(path, json={}, headers={"Idempotency-Key": "k"})
            assert walked.status_code == 200, walked.text
        refused = client.post(path, json={"data": {"fremd": 1}})
        assert refused.status_code == 422, refused.text
    finally:
        event.remove(Engine, "before_cursor_execute", note)
    assert statements and set(statements) <= {"SELECT", "PRAGMA"}
    assert len(api_module._audit.list_all()) == before
    assert api_module._instances.list_instances() == []
