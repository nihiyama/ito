"""Use the same Alembic environment from the installed CLI and from source."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.engine import Connection

from core.infra.config import RelayError


def configuration(connection: Connection, schema: str) -> Config:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parent))
    config.attributes.update(connection=connection, schema=schema)
    return config


def upgrade(connection: Connection, schema: str, revision: str = "head") -> None:
    config = configuration(connection, schema)
    config.attributes["adopt_legacy"] = True
    command.upgrade(config, revision)


def check_current(connection: Connection, schema: str) -> None:
    directory = ScriptDirectory.from_config(configuration(connection, schema))
    current = MigrationContext.configure(connection, opts={"version_table_schema": schema})
    actual = current.get_current_heads()
    if not actual:
        raise RelayError("DB移行が未適用です。ito migrate を実行してください。")
    if set(actual) != set(directory.get_heads()):
        raise RelayError("DB移行の版が一致しません。ito migrate を確認してください。")
