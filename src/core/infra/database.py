"""PostgreSQL connections. Each operation uses the schema of its own engine."""

import re

from sqlalchemy import text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from core.infra.config import RelayError


def create_engine(dsn: str, schema: str) -> AsyncEngine:
    if not re.fullmatch(r"ito_relay(?:_test_[a-f0-9]+)?", schema):
        raise RelayError("許可されていないDBスキーマです。")
    url = make_url(dsn)
    if url.drivername not in {"postgresql", "postgresql+psycopg"}:
        raise RelayError("ITO_DATABASE_URL には PostgreSQL の URL を指定してください。")
    return create_async_engine(
        url.set(drivername="postgresql+psycopg"),
        connect_args={"options": f"-csearch_path={schema},pg_catalog", "connect_timeout": 10},
        pool_size=8,
        max_overflow=0,
        pool_timeout=10,
        pool_pre_ping=True,
        hide_parameters=True,
    )


def check_identity(connection: Connection) -> None:
    row = connection.execute(text("SELECT current_database(), current_user")).one()
    if tuple(row) != ("ito", "ito_app"):
        raise RelayError("接続先はITO用DB ito / ito_appである必要があります。")
