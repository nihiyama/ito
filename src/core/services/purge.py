"""Coordinate knowledge invalidation, document deletion and case removal."""

from uuid import UUID

from core.crud.database import Database, one
from core.infra.config import RelayError
from core.infra.source_config import SourceSettings
from core.infra.storage import SourceStore
from core.services.retention import purge_knowledge


async def purge_case(db: Database, case_id: UUID, confirm_id: UUID) -> None:
    async with db.runner_lock():
        if not case_id or case_id != confirm_id:
            raise RelayError("対象案件IDと確認用案件IDを一致させてください。")
        async with db.session() as conn:
            exists = await one(conn, "SELECT id FROM cases WHERE id=%s", (case_id,))
        if not exists:
            raise RelayError("対象案件が存在しません。")

        if not await purge_knowledge(db, case_id):
            raise RelayError(
                "観点の派生先で配送・実行が未確定です。利用停止中のまま照合後に同じIDで再実行してください。"
            )
        case = await db.delete_case(case_id, confirm_id, prepare=True)
        if case.get("source_storage_id"):
            store = getattr(db, "source_store", None) or SourceStore(
                SourceSettings().ito_source_storage_dir
            )
            if store.identity != case["source_storage_id"]:
                raise RelayError(
                    "資料保存先が元の保存領域と異なります。削除未完了として停止しました。"
                )
            try:
                store.purge(case_id)
            except OSError:
                raise RelayError(
                    "資料ファイルの削除が未完了です。同じ案件IDで再実行してください。"
                ) from None
        await db.delete_case(case_id, confirm_id, prepare=False)
