"""Durable queues. Transaction boundaries belong to the calling service."""

from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from core.models.queue import Inbox, Outbox
from core.models.relay import ChannelSync
from core.schemas.posts import Post


async def receive(
    conn: AsyncConnection, key: str, post: Post, kind: str, case_id: UUID | None, floor: int
) -> None:
    await conn.execute(
        insert(Inbox)
        .values(
            event_key=key,
            post_id=post.id,
            kind=kind,
            revision_ms=post.revision,
            channel_id=post.channel_id,
            root_id=post.root,
            case_id=case_id,
            payload=post.record(),
            context_floor_ms=floor,
        )
        .on_conflict_do_nothing()
    )


async def next_event(conn: AsyncConnection, channel_ids: set[str]):
    statement = (
        select(Inbox)
        .join(ChannelSync, ChannelSync.channel_id == Inbox.channel_id)
        .where(~Inbox.processed, ChannelSync.active, Inbox.channel_id.in_(channel_ids))
        .order_by(Inbox.received_at, Inbox.event_key)
        .limit(1)
        .with_for_update(of=Inbox, skip_locked=True)
    )
    return (await conn.execute(statement)).mappings().first()


async def acknowledge(conn: AsyncConnection, key: str, case_id: UUID | None) -> None:
    await conn.execute(
        update(Inbox)
        .where(Inbox.event_key == key)
        .values(processed=True, payload={}, case_id=case_id)
    )


async def enqueue(
    conn: AsyncConnection,
    case: dict | None,
    kind: str,
    channel_id: str,
    root_id: str | None,
    body: str,
    *,
    source: Post | None,
    run: dict | None,
    depends_on: UUID | None,
) -> UUID:
    delivery_id = uuid4()
    await conn.execute(
        insert(Outbox).values(
            id=delivery_id,
            case_id=case["id"] if case else None,
            kind=kind,
            channel_id=channel_id,
            root_id=root_id,
            body=body,
            source_post_id=source.id if source else None,
            source_revision=source.edit_at if source else None,
            epoch=case["epoch"] if case else None,
            worker_run_id=run["id"] if run else None,
            automation_generation=run["generation"] if run else None,
            depends_on=depends_on,
        )
    )
    return delivery_id


async def ready_deliveries(conn: AsyncConnection):
    statement = (
        select(Outbox.id, Outbox.case_id)
        .where(Outbox.status.in_(["ready", "retry_wait"]), Outbox.available_at <= func.now())
        .order_by(Outbox.created_at, Outbox.id)
        .limit(100)
    )
    return (await conn.execute(statement)).mappings().all()


async def mark_interrupted(conn: AsyncConnection):
    statement = (
        update(Outbox)
        .where(Outbox.status == "sending")
        .values(status="unknown", reason="interrupted")
        .returning(Outbox.case_id)
    )
    return (await conn.execute(statement)).mappings().all()
