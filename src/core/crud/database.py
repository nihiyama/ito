from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy.ext.asyncio import AsyncConnection

from core.infra.config import RelayError
from core.infra.database import check_identity, create_engine
from migrations.runtime import check_current, upgrade


async def one(conn: AsyncConnection, query: str, params: tuple = ()) -> dict[str, Any] | None:
    row = (await conn.exec_driver_sql(query, params)).mappings().first()
    return dict(row) if row is not None else None


async def all_rows(conn: AsyncConnection, query: str, params: tuple = ()) -> list[dict[str, Any]]:
    return [dict(row) for row in (await conn.exec_driver_sql(query, params)).mappings()]


class Database:
    def __init__(self, dsn: str, schema: str = "ito_relay"):
        self.dsn = dsn
        self.schema = schema
        self.engine = create_engine(dsn, schema)

    async def open(self):
        async with self.session() as conn:
            await conn.run_sync(check_identity)

    async def close(self):
        await self.engine.dispose()

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncConnection]:
        async with self.engine.begin() as conn:
            yield conn

    async def migrate(self, revision: str = "head") -> None:
        async with self.session() as conn:
            await conn.run_sync(upgrade, self.schema, revision)

    async def check_migrations(self) -> None:
        async with self.session() as conn:
            await conn.run_sync(check_current, self.schema)

    @asynccontextmanager
    async def runner_lock(self):
        # A session lock survives commits. Never return a locked socket to the pool.
        async with self.engine.connect() as conn:
            key = self.schema + ":runner"
            result = await one(
                conn, "SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS locked", (key,)
            )
            if not result["locked"]:
                raise RelayError("仲介がすでに稼働しています。停止後に実行してください。")
            try:
                await conn.commit()
                yield conn
            finally:
                await conn.invalidate()

    async def case_for_thread(self, conn, channel, root, *, lock=False):
        return await one(
            conn,
            "SELECT * FROM cases WHERE (source_channel=%s AND source_root=%s) OR "
            "(reviewer_channel=%s AND reviewer_root=%s)" + (" FOR UPDATE" if lock else ""),
            (channel, root, channel, root),
        )

    async def delete_case(self, case_id, confirm_id, *, prepare):
        if not case_id or case_id != confirm_id:
            raise RelayError("対象案件IDと確認用案件IDを一致させてください。")
        async with self.session() as conn:
            case = await one(conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (case_id,))
            if not case:
                raise RelayError("対象案件が存在しません。")
            unsafe = await one(
                conn,
                "SELECT id FROM outbox WHERE case_id=%s AND status IN "
                "('sending','unknown') LIMIT 1",
                (case_id,),
            )
            incomplete = await one(
                conn,
                "SELECT channel_id FROM channel_sync WHERE channel_id IN (%s,%s) AND "
                "(NOT complete OR NOT active) LIMIT 1",
                (case["source_channel"], case["reviewer_channel"]),
            )
            if unsafe or incomplete:
                raise RelayError(
                    "配送結果または回収が未確定です。先に照合・回収を完了してください。"
                )
            running = await one(
                conn,
                "SELECT id FROM worker_runs WHERE case_id=%s AND status='running' "
                "UNION ALL SELECT c.id FROM model_calls c JOIN worker_runs r ON r.id=c.run_id "
                "WHERE r.case_id=%s AND c.status='sending' LIMIT 1",
                (case_id, case_id),
            )
            if running:
                raise RelayError("Workerの実行が未確定です。停止・復旧を確認してください。")
            beyond_cursor = await one(
                conn,
                "SELECT p.post_id FROM case_posts p JOIN channel_sync s "
                "USING(channel_id) WHERE p.case_id=%s AND p.create_ms>s.cursor_ms LIMIT 1",
                (case_id,),
            )
            if beyond_cursor:
                raise RelayError(
                    "最新の投稿まで回収が確定していません。再同期後に停止して削除してください。"
                )
            if prepare:
                await conn.exec_driver_sql(
                    "UPDATE cases SET source_deleting=true WHERE id=%s", (case_id,)
                )
                await conn.exec_driver_sql(
                    "INSERT INTO source_deletions(case_id) VALUES(%s) ON CONFLICT DO NOTHING",
                    (case_id,),
                )
                return case
            # Boundaries describe channel ingestion, never a deleted case or its text.
            await conn.exec_driver_sql(
                "UPDATE channel_sync SET accept_after_ms=GREATEST(accept_after_ms,cursor_"
                "ms), context_after_ms=GREATEST(context_after_ms,cursor_ms) WHERE "
                "channel_id IN (%s,%s)",
                (case["source_channel"], case["reviewer_channel"]),
            )
            await conn.exec_driver_sql(
                "DELETE FROM inbox WHERE (channel_id=%s AND root_id=%s) "
                "OR (channel_id=%s AND root_id=%s)",
                (
                    case["source_channel"],
                    case["source_root"],
                    case["reviewer_channel"],
                    case["reviewer_root"],
                ),
            )
            await conn.exec_driver_sql("DELETE FROM cases WHERE id=%s", (case_id,))
            await conn.exec_driver_sql("DELETE FROM source_deletions WHERE case_id=%s", (case_id,))
            await conn.exec_driver_sql(
                "DELETE FROM perspective_deletions WHERE case_id=%s", (case_id,)
            )
