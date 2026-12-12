from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from core.infra.config import RelayError


async def service_usage_id(conn: AsyncConnection, profile: str, model: str) -> UUID:
    """Keep normal usage and confirmed perspectives scoped to one profile/model."""
    key = uuid5(NAMESPACE_URL, f"ito:usage:{profile}:{model}")
    await conn.execute(
        text(
            "INSERT INTO evaluations(id,profile,contract_version,limit_nano) "
            "VALUES (:id,:profile,'review-perspectives-v1',NULL) ON CONFLICT DO NOTHING"
        ),
        {"id": key, "profile": profile},
    )
    return key


async def create_evaluation(conn: AsyncConnection, profile: str, contract: str) -> dict:
    limit = 5_000_000_000 if contract == "legacy-v1" else 10_000_000_000
    evaluation_id = uuid4()
    await conn.execute(
        text(
            "INSERT INTO evaluations(id,profile,contract_version,limit_nano) "
            "VALUES (:id,:profile,:contract,:value)"
        ),
        {"id": evaluation_id, "profile": profile, "contract": contract, "value": limit},
    )
    return {
        "evaluation_id": str(evaluation_id),
        "profile": profile,
        "contract": contract,
        "limit_nano": limit,
    }


async def close_evaluation(conn: AsyncConnection, evaluation_id: UUID) -> None:
    record = await conn.execute(
        text("SELECT limit_nano FROM evaluations WHERE id=:id FOR UPDATE"), {"id": evaluation_id}
    )
    if record.scalar_one_or_none() is None:
        raise RelayError("上限を指定して作成した評価のIDを確認してください。")
    if await conn.scalar(
        text("SELECT 1 FROM cases WHERE evaluation_id=:id LIMIT 1"), {"id": evaluation_id}
    ):
        raise RelayError("評価の案件を先に対象IDで削除してください。")
    await conn.execute(text("DELETE FROM evaluations WHERE id=:id"), {"id": evaluation_id})
