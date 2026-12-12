"""One-time adoption of the pre-Alembic ledger, without replaying its DDL."""

from alembic.migration import MigrationContext
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection

from core.infra.config import RelayError

# The original nine checksums are immutable. New revisions belong in versions/ only.
LEGACY = (
    (
        "001_initial.sql",
        "579492b962b3756a8fd3b91913008778bb91cb34b6982e1cf7601cde9efe2a11",
        "46e27f3c1cfe",
    ),
    (
        "002_inbox_context.sql",
        "d1aea1e4b91dc4e7359e987b03953b45964a622951b575b8c04e0058f0e09e82",
        "28496560e29c",
    ),
    (
        "003_model_worker.sql",
        "aae9a2a26120a5201aa043b9f05d11db467176decb5a6a9a55b4a24804861668",
        "1dd67d3fc36c",
    ),
    (
        "004_reviewed_replies.sql",
        "2840aff4aecbabf50cc0cae74f9cb063c4aa0ddf6beac4b2ac0854fa365065c5",
        "cdcc80785083",
    ),
    (
        "005_source_materials.sql",
        "5cacf32ffc4cab7fcc2a60035cc3ac272be57abf2b950e4b7cb8630f64258b24",
        "c2ffcf1020c7",
    ),
    (
        "006_review_perspectives.sql",
        "2020d8cdc76c96cf87832ce06f012e808c8a8ec0c08dd0519acaaa2cd1386427",
        "2207fa620bf2",
    ),
    (
        "007_finding_evidence.sql",
        "6a3c49f6066d020db8e257742d1b14d09616cd9df2da7db4b7c27e46e69afc04",
        "d9cf357c8173",
    ),
    (
        "008_fixed_channels.sql",
        "38c49778b2d34711ee2f710f889a6b018301a2269206e5d60b60d3749522f352",
        "2e221737ffcb",
    ),
    (
        "009_service_usage.sql",
        "801328a9c6577add7f4e747467cec42fd1e436d244c385befaa620dc16dd863c",
        "2ae47bdc66e2",
    ),
)


def adopt_legacy(connection: Connection, context: MigrationContext, schema: str) -> None:
    inspector = inspect(connection)
    if inspector.has_table("alembic_version", schema=schema):
        return
    if not inspector.has_table("schema_migrations", schema=schema):
        return
    rows = connection.execute(
        text("SELECT name, checksum FROM schema_migrations ORDER BY name")
    ).all()
    expected = [(name, digest) for name, digest, _ in LEGACY[: len(rows)]]
    if not rows or rows != expected:
        raise RelayError("旧DB移行の順序か checksum が一致しないため、移行を中止しました。")
    context.stamp(context.script, LEGACY[len(rows) - 1][2])
