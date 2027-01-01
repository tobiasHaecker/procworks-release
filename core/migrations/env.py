# SPDX-License-Identifier: BUSL-1.1
"""Alembic migration environment for procworks."""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from procworks.db import Base, check_database_url

config = context.config

# Read the DB URL from the environment (never hard-code credentials).
# The option is stored in the parser of the .ini file, which reads "%" as the
# start of a placeholder: a percent-encoded character in the URL (an "@" in a
# password is "%40") would stop the migration with an interpolation error.
# Doubling it is that parser's own escape; reading the option back yields the
# URL unchanged.
# An address nothing can be connected to is refused with its reason: what the
# library says about it would repeat parts of the password in the log.
_db_url = os.environ.get("DATABASE_URL")
if _db_url:
    check_database_url(_db_url)
    config.set_main_option("sqlalchemy.url", _db_url.replace("%", "%%"))

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode (emit SQL without a live connection)."""

    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode (against a live database connection)."""

    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
