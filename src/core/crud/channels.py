from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from core.infra.config import RelayError
from core.models.relay import ChannelSync, RelayConfig


async def bind_route(
    conn: AsyncConnection,
    server_url: str,
    reviewer_channel: str,
    review_channel: str,
    bot_id: str,
    reviewer_id: str,
) -> None:
    """Fail closed if a restart points at another account or another channel."""
    route = dict(
        server_url=server_url,
        reviewer_channel=reviewer_channel,
        review_channel=review_channel,
        bot_id=bot_id,
        reviewer_id=reviewer_id,
    )
    await conn.execute(insert(RelayConfig).values(**route).on_conflict_do_nothing())
    saved = (await conn.execute(select(RelayConfig).with_for_update())).mappings().one()
    if any(saved[key] != value for key, value in route.items()):
        raise RelayError(
            "保存した接続先・チャンネル・アカウントと設定が異なります。DBを確認してください。"
        )


async def find_channel(conn: AsyncConnection, channel_id: str):
    result = await conn.execute(select(ChannelSync).where(ChannelSync.channel_id == channel_id))
    return result.mappings().one_or_none()


async def activate(conn: AsyncConnection, channel_id: str, baseline: int):
    statement = (
        insert(ChannelSync)
        .values(channel_id=channel_id, cursor_ms=baseline, accept_after_ms=baseline)
        .on_conflict_do_update(index_elements=[ChannelSync.channel_id], set_={"active": True})
    )
    return (await conn.execute(statement.returning(ChannelSync))).mappings().one()


async def deactivate_others(conn: AsyncConnection, active: set[str]) -> None:
    await conn.execute(
        update(ChannelSync)
        .where(ChannelSync.channel_id.not_in(active))
        .values(active=False, complete=False, issue="membership")
    )
