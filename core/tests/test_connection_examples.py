# SPDX-License-Identifier: BUSL-1.1
"""The integration guide describes the connector settings the server reads.

Its examples are loaded exactly as an operator would enter them, its table names
every field and nothing else, and it says which database driver is included.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import procworks.connections as connections
from procworks.connections import ConnectionConfig, build_connection_registry
from procworks.model import ConnectorKind

_GUIDE = Path(__file__).resolve().parents[2] / "docs" / "Integrations-Leitfaden.md"

pytestmark = pytest.mark.skipif(not _GUIDE.is_file(), reason="no docs/ in this checkout")


def _section() -> str:
    """The part of the guide about ``PROCWORKS_CONNECTIONS``."""

    text = _GUIDE.read_text(encoding="utf-8")
    start = text.index("### Connectoren einrichten (`PROCWORKS_CONNECTIONS`)")
    return text[start : text.index("\n## ", start)]


def _examples() -> list[str]:
    """Both ways to write the setting: the JSON block and the line in ``.env``."""

    block = re.search(r"```json\n(.*?)```", _section(), re.S)
    line = re.search(r"(?m)^PROCWORKS_CONNECTIONS='(.*)'$", _section())
    assert block and line
    return [block.group(1), line.group(1)]


def test_the_examples_are_accepted_and_cover_every_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    block, line = _examples()
    monkeypatch.setenv("PROCWORKS_CONNECTIONS", line)
    assert [config.connector_id for config in build_connection_registry().configs()] == ["lager"]

    file = tmp_path / "connections.json"
    file.write_text(block, encoding="utf-8")
    monkeypatch.setenv("PROCWORKS_CONNECTIONS", str(file))
    configs = build_connection_registry().configs()

    assert sorted(config.kind for config in configs) == sorted(ConnectorKind)
    # no field the server would ignore, and no secret in the setting itself
    for entry in [*json.loads(block), *json.loads(line)]:
        assert set(entry) <= set(ConnectionConfig.model_fields), entry
        account = re.search(r"//([^@/]*)@", entry["url"])
        assert account is None or re.fullmatch(r"\w+:\$\{\w+\}", account.group(1)), entry


def test_the_table_names_every_field_and_whether_it_is_required() -> None:
    rows = re.findall(r"(?m)^\| `(\w+)` \| (ja|nein)", _section())

    assert dict(rows) == {
        name: "ja" if field.is_required() else "nein"
        for name, field in ConnectionConfig.model_fields.items()
    }


def test_the_included_driver_of_the_guide_is_the_one_in_the_image() -> None:
    """Only the PostgreSQL driver ships; the guide says so for the others."""

    shipped = (Path(__file__).resolve().parents[1] / "requirements-image.txt").read_text(
        encoding="utf-8"
    )
    drivers = {"psycopg", "pymssql", "pyodbc", "pymysql", "mysqlclient"}
    included = {one for one in drivers if re.search(rf"(?mi)^{one}==", shipped)}

    assert included == {"psycopg"}
    assert "enthält nur den Treiber für PostgreSQL" in _section()


@pytest.mark.parametrize("value", ["{}", '[{"url": "x://"}]', '[{"connector_id": "a"}]',
                                   '[{"connector_id": "a", "url": "x://", "kind": "ERP"}]', "[{"])
def test_a_wrong_setting_stops_the_start(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """As the guide says; the registry is built while the server starts."""

    monkeypatch.setenv("PROCWORKS_CONNECTIONS", value)
    with pytest.raises((ValueError, connections.DataAccessError), match=(
        "JSON array|connector_id|url|kind|Expecting"
    )):
        build_connection_registry()
