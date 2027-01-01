# SPDX-License-Identifier: BUSL-1.1
"""Connection registry and secret store for real data connectors (roadmap P3).

The schema only ever carries connector *metadata* (``ConnectorDescriptor``:
``id``, ``name``, ``kind``). The actual connection details -- URL/DSN, account,
and the secret -- live **server-side** in this registry, sourced from a small
secret store. This keeps credentials out of the model and out of version
control.

A :class:`ConnectionConfig` describes one connector technically; its ``url`` may
embed ``${ENV_VAR}`` placeholders that are resolved from the process environment
at connect time, so secrets are never stored inline. The registry builds and
caches the real :class:`~procworks.dal.Connector` lazily on first use and can
expose a fully wired :class:`~procworks.dal.DataAccessLayer` for the boundary
runtime's Pre-Fetch/Post-Flush.
"""

from __future__ import annotations

import os
import re
from typing import Any

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import create_engine

from procworks.config_text import read_json
from procworks.dal import (
    Connector,
    ConnectorFailure,
    DataAccessError,
    DataAccessLayer,
    Record,
    SqlAlchemyConnector,
    external_system_errors,
    is_system_entity,
)
from procworks.model import ConnectorKind, SqlSelectBinding, SqlWriteBinding
from procworks.odata import ODataConnector
from procworks.web_address import UnreadableAddress, read_address

#: ``${ENV_VAR}`` secret reference inside a connection URL/DSN.
_SECRET_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

#: Environment variable naming the connection-config source (a JSON file path or
#: inline JSON array of :class:`ConnectionConfig`).
_CONNECTIONS_ENV = "PROCWORKS_CONNECTIONS"


#: The kinds of connector that speak OData; every other one is a database.
_ODATA_KINDS = (ConnectorKind.DYNAMICS_365, ConnectorKind.SAP)


def _env_secret(name: str) -> str:
    """Return the secret stored in environment variable ``name``.

    The one lookup behind both secret forms of a connection: ``${VAR}``
    references inside the URL (:func:`_resolve_secrets`) and the OData bearer
    token named by ``token_env``. An empty value counts as set.

    :raises DataAccessError: when the variable is not set at all.
    """

    secret = os.environ.get(name)
    if secret is None:
        raise DataAccessError(f"secret '{name}' is not set in the environment")
    return secret


def _resolve_secrets(value: str) -> str:
    """Replace ``${VAR}`` references in ``value`` with environment secrets."""

    return _SECRET_REF.sub(lambda match: _env_secret(match.group(1)), value)


def _capability(connector: Connector, connector_id: str, name: str, what: str) -> Any:
    """Return the optional SPI method ``name`` of ``connector``, or raise.

    ``select_scalar``, ``update_scalar`` and ``columns`` are not part of the
    narrow :class:`~procworks.dal.Connector` protocol; a connector offers them
    or not. (``entities`` is optional too, but a missing one yields an empty
    list instead -- see :meth:`ConnectionRegistry.entities`.)

    :param connector: the built connector.
    :param connector_id: its id, named in the error message.
    :param name: the method to look up.
    :param what: what the method does, for the message ("scalar SQL selects").
    :returns: the bound method.
    :raises DataAccessError: when the connector does not offer it.
    """

    method = getattr(connector, name, None)
    if not callable(method):
        raise DataAccessError(f"connector '{connector_id}' does not support {what}")
    return method


class ConnectionConfig(BaseModel):
    """Server-side technical configuration of one registered connector.

    ``connector_id`` matches the schema's :class:`ConnectorDescriptor`; ``url``
    is a SQLAlchemy URL whose secret parts may be ``${ENV}`` references.
    ``key_column`` is the default primary-key column used to address a record,
    with optional per-entity overrides in ``entity_key_columns``.
    """

    connector_id: str
    kind: ConnectorKind = ConnectorKind.CUSTOM
    url: str
    key_column: str = "id"
    entity_key_columns: dict[str, str] = Field(default_factory=dict)
    #: For OData connectors (Dynamics 365 / SAP Gateway): the name of the
    #: environment variable holding the bearer token (never the token itself).
    token_env: str = ""


class _LazyConnector:
    """A :class:`~procworks.dal.Connector` proxy that builds on first access.

    Registered into a :class:`~procworks.dal.DataAccessLayer` so engines are only
    created for connectors that are actually used during a request.
    """

    def __init__(self, registry: ConnectionRegistry, connector_id: str) -> None:
        self._registry = registry
        self._connector_id = connector_id

    def read(self, entity: str, key: object) -> Record:
        return self._registry.connector(self._connector_id).read(entity, key)

    def write(self, entity: str, key: object, values: Record) -> None:
        self._registry.connector(self._connector_id).write(entity, key, values)

    def query(self, entity: str, filters: Record) -> list[Record]:
        return self._registry.connector(self._connector_id).query(entity, filters)

    def select_scalar(
        self, binding: SqlSelectBinding, key_values: Record
    ) -> object:
        method = _capability(
            self._registry.connector(self._connector_id),
            self._connector_id,
            "select_scalar",
            "scalar SQL selects",
        )
        result: object = method(binding, key_values)
        return result

    def update_scalar(
        self, binding: SqlWriteBinding, value: object, key_values: Record
    ) -> int:
        method = _capability(
            self._registry.connector(self._connector_id),
            self._connector_id,
            "update_scalar",
            "scalar SQL writes",
        )
        result: int = method(binding, value, key_values)
        return result


class ConnectionRegistry:
    """Maps ``connector_id`` to a built, cached :class:`Connector`."""

    def __init__(self) -> None:
        self._configs: dict[str, ConnectionConfig] = {}
        self._cache: dict[str, Connector] = {}

    def register(self, config: ConnectionConfig) -> None:
        """Add or replace a connection config (drops any cached connector)."""

        self._configs[config.connector_id] = config
        self._cache.pop(config.connector_id, None)

    def configs(self) -> list[ConnectionConfig]:
        """Return all registered configs (no secrets are materialised here)."""

        return list(self._configs.values())

    def has(self, connector_id: str) -> bool:
        return connector_id in self._configs

    def connector(self, connector_id: str) -> Connector:
        """Return the built connector, creating and caching it on first use."""

        cached = self._cache.get(connector_id)
        if cached is not None:
            return cached
        config = self._configs.get(connector_id)
        if config is None:
            raise DataAccessError(f"connector '{connector_id}' is not configured")
        connector = self._build(config)
        self._cache[connector_id] = connector
        return connector

    @staticmethod
    def _build(config: ConnectionConfig) -> Connector:
        if config.kind in _ODATA_KINDS:
            token = _env_secret(config.token_env) if config.token_env else None
            return ODataConnector(_resolve_secrets(config.url), token=token)
        # A URL the driver cannot parse, or a driver that is not installed,
        # fails right here -- reported like any outage and without the URL
        # text, which holds the resolved secrets. The library's own error
        # quotes parts of it, so it is not chained either.
        try:
            with external_system_errors(f"connector '{config.connector_id}'"):
                engine = create_engine(_resolve_secrets(config.url))
        except ConnectorFailure as failure:
            raise failure from None
        return SqlAlchemyConnector(
            engine,
            key_column=config.key_column,
            entity_key_columns=config.entity_key_columns,
        )

    def test(self, connector_id: str) -> None:
        """Run a read-only connection check (no secrets are revealed)."""

        connector = self.connector(connector_id)
        ping = getattr(connector, "ping", None)
        if callable(ping):
            ping()

    def sample_read(self, connector_id: str, entity: str, *, limit: int = 1) -> list[Record]:
        """Return up to ``limit`` sample records for GUI mapping help.

        A connector with a ``sample`` method (SQL, OData) reads no more than
        that from the external system. One without it is asked for all records
        and the answer is cut.

        :param connector_id: id of a registered connector.
        :param entity: the table or entity set.
        :param limit: the most records to return; below 1 nothing is read.
        """

        if limit < 1:
            return []
        connector = self.connector(connector_id)
        sample = getattr(connector, "sample", None)
        rows: list[Record] = (
            sample(entity, limit) if callable(sample) else connector.query(entity, {})
        )
        return rows[:limit]

    def entities(self, connector_id: str) -> list[str]:
        """List the entities (tables/views, entity sets) a connector exposes.

        Pure metadata for the GUI: the sample read and the select builder offer
        these names instead of asking for a guessed table name. Connectors that
        cannot introspect their catalogue return an empty list rather than an
        error -- a missing offer must never block the manual entry that worked
        before.

        System catalogues (:func:`procworks.dal.is_system_entity`) are left
        out whatever the driver reports -- the offer is what a binding or the
        sample read may use, and both refuse such names. A SQL connector on
        the database ProcWorks itself stores in leaves out ProcWorks' own
        tables as well (:meth:`procworks.dal.SqlAlchemyConnector.entities`).
        """

        connector = self.connector(connector_id)
        method = getattr(connector, "entities", None)
        if not callable(method):
            return []
        result: list[str] = method()
        return [name for name in result if not is_system_entity(name)]

    def columns(self, connector_id: str, entity: str) -> list[dict[str, object]]:
        """Reflect a connector entity's columns for the GUI mapping assistant."""

        method = _capability(
            self.connector(connector_id), connector_id, "columns", "column introspection"
        )
        result: list[dict[str, object]] = method(entity)
        return result

    def data_access_layer(self) -> DataAccessLayer:
        """Return a DAL wired with a lazy connector per registered config."""

        dal = DataAccessLayer()
        for connector_id in self._configs:
            dal.register(connector_id, _LazyConnector(self, connector_id))
        return dal


def _connection_config(entry: object, position: int) -> ConnectionConfig:
    """One entry of the setting as a configuration.

    :param entry: the parsed entry.
    :param position: its number in the list, counted from 1.
    :raises DataAccessError: the entry is no valid configuration. The message
        names the entry by its number, each field and what is expected there
        -- never what was entered, which may be a password.
    """

    where = f"Invalid {_CONNECTIONS_ENV}: entry {position}"
    if not isinstance(entry, dict):
        raise DataAccessError(f"{where} must be an object with 'connector_id' and 'url'")
    try:
        return ConnectionConfig.model_validate(entry)
    except ValidationError as exc:
        # Only the field itself: what follows in the location of an error is
        # part of the entry (a key of ``entity_key_columns``).
        problems = [f"'{error['loc'][0]}': {error['msg']}" for error in exc.errors()]
        raise DataAccessError(f"{where}, {'; '.join(problems)}") from None


def _check_service_address(config: ConnectionConfig) -> None:
    """Refuse an OData service address that cannot be read, at the start.

    Judged is the address as it will be used, with its ``${VAR}`` references
    resolved; one whose variable is not set yet is left to the first use,
    which reports the missing secret. The URL of a database is the driver's to
    read and is not looked at.

    :raises DataAccessError: naming the setting, the connector and the reason
        -- never the address, which may hold resolved secrets.
    """

    if config.kind not in _ODATA_KINDS:
        return
    try:
        url = _resolve_secrets(config.url)
    except DataAccessError:
        return
    try:
        read_address(url)
    except UnreadableAddress as exc:
        raise DataAccessError(
            f"{_CONNECTIONS_ENV}: the address of connector '{config.connector_id}' "
            f"cannot be read: {exc}. Expected https://<host>/..."
        ) from None


def build_connection_registry() -> ConnectionRegistry:
    """Build the registry from ``PROCWORKS_CONNECTIONS`` (file path or JSON).

    Returns an empty registry when the variable is unset, so the kernel runs
    fully in-memory by default. The source is a JSON array of connection configs;
    secret values stay as ``${ENV}`` references and are resolved only at connect
    time.

    :raises DataAccessError: the setting is no JSON array, an entry is no
        valid configuration (:func:`_connection_config`), or the address of
        an OData service cannot be read (:func:`_check_service_address`).
    """

    registry = ConnectionRegistry()
    raw = os.environ.get(_CONNECTIONS_ENV, "").strip()
    if not raw:
        return registry
    try:
        data = read_json(_CONNECTIONS_ENV, raw)
    except ValueError as exc:
        raise DataAccessError(str(exc)) from None
    if not isinstance(data, list):
        raise DataAccessError(f"{_CONNECTIONS_ENV} must be a JSON array of connections")
    for position, entry in enumerate(data, start=1):
        config = _connection_config(entry, position)
        _check_service_address(config)
        registry.register(config)
    return registry
