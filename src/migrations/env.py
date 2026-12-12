"""Alembic migrations for ito's dedicated PostgreSQL schema."""

import asyncio

import sqlalchemy as sa
from alembic import command, context
from sqlalchemy.engine import Connection

from core.infra.config import RelayError, RelaySettings
from core.infra.database import check_identity, create_engine
from core.models import Base
from migrations.legacy import adopt_legacy

config = context.config
schema = config.attributes.get("schema", "ito_relay")


def include_name(name, type_, parent_names):
    # Keep the pre-Alembic ledger as an audit record on upgraded installations.
    return type_ != "table" or name not in {"schema_migrations", "alembic_version"}


def run_online(connection: Connection) -> None:
    check_identity(connection)
    locked = connection.scalar(
        sa.text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": schema + ":runner"},
    )
    if not locked:
        raise RelayError("仲介を停止してからDB移行してください。")
    connection.execute(sa.schema.CreateSchema(schema, if_not_exists=True))
    if connection.scalar(sa.text("SELECT current_schema()")) != schema:
        raise RelayError("ITO の DB スキーマを確認してください。")
    context.configure(
        connection=connection,
        version_table_schema=schema,
        target_metadata=Base.metadata,
        include_name=include_name,
        compare_type=True,
    )
    with context.begin_transaction():
        cli = getattr(config.cmd_opts, "cmd", None)
        if config.attributes.get("adopt_legacy") or (cli and cli[0] is command.upgrade):
            adopt_legacy(connection, context.get_context(), schema)
        context.run_migrations()


async def run_async() -> None:
    engine = create_engine(RelaySettings().ito_database_url, schema)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(run_online)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    context.configure(
        url="postgresql+psycopg://",
        version_table_schema=schema,
        target_metadata=Base.metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.execute(sa.schema.CreateSchema(schema, if_not_exists=True))
        context.execute(f'SET LOCAL search_path TO "{schema}", pg_catalog')
        context.run_migrations()
elif "connection" in config.attributes:
    run_online(config.attributes["connection"])
else:
    asyncio.run(run_async())
