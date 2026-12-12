import asyncio
import json
import logging
import time

from core.crud.database import all_rows
from core.infra.mattermost import ApiError
from core.schemas.posts import Post
from core.services.delivery import Dispatcher
from core.services.review import now_ms

logger = logging.getLogger("ito.relay")


class Runner:
    def __init__(self, service, *, refresh_seconds=30):
        self.service = service
        self.db, self.api = service.db, service.api
        self.dispatcher = Dispatcher(service)
        self.refresh_seconds = refresh_seconds
        self.resync = asyncio.Event()
        self.connected = asyncio.Event()

    async def sync_channel(self, channel):
        channel_id = channel["channel_id"]
        boundary = max(channel["cursor_ms"], now_ms() - 2000)
        try:
            data = await self.api.posts_since(channel_id, max(0, channel["cursor_ms"] - 2000))
            posts = data.get("posts", {})
            complete = not data.get("first_inaccessible_post_time")
            if len(posts) >= 1000:
                # The since API is capped and non-contiguous. Independently walk creation order.
                before = ""
                seen = set()
                complete = False
                for _ in range(50):
                    page = await self.api.posts_page(channel_id, before)
                    order = page.get("order", [])
                    posts.update(page.get("posts", {}))
                    if len(order) < 200 or any(
                        p["create_at"] <= channel["cursor_ms"]
                        for p in page.get("posts", {}).values()
                    ):
                        complete = not page.get("first_inaccessible_post_time")
                        break
                    if not order or order[-1] in seen:
                        break
                    before = order[-1]
                    seen.add(before)
            for data in sorted(posts.values(), key=lambda p: (p.get("create_at", 0), p["id"])):
                post = Post.from_dict(data)
                if post.channel_id != channel_id:
                    complete = False
                    continue
                kind = (
                    "post_deleted"
                    if post.delete_at
                    else "post_edited"
                    if post.edit_at
                    else "posted"
                )
                await self.service.ingest(post, kind)
            async with self.db.session() as conn:
                cases = await all_rows(
                    conn,
                    "SELECT * FROM cases WHERE source_channel=%s OR reviewer_channel=%s FOR UPDATE",
                    (channel_id, channel_id),
                )
                for case in cases:
                    complete &= await self.service.hydrate(conn, case)
                await conn.exec_driver_sql(
                    "UPDATE channel_sync SET complete=%s,issue=%s,cursor_ms=CASE WHEN %s "
                    "THEN %s ELSE cursor_ms END WHERE channel_id=%s",
                    (
                        complete,
                        "" if complete else "recovery_incomplete",
                        complete,
                        boundary,
                        channel_id,
                    ),
                )
        except ApiError as exc:
            async with self.db.session() as conn:
                await conn.exec_driver_sql(
                    "UPDATE channel_sync SET complete=false,issue=%s,active=CASE WHEN %s "
                    "THEN false ELSE active END WHERE channel_id=%s",
                    (exc.code, exc.code in {"401", "403", "404"}, channel_id),
                )
            logger.warning("recovery_pending channel=%s code=%s", channel_id, exc.code)

    async def sync_all(self, *, reset=True):
        # A real connection gap invalidates recovery. An ordinary poll preserves
        # the last confirmed position until its result is known; worker/delivery
        # preflights independently reread their bound threads and permissions.
        if reset:
            async with self.db.session() as conn:
                await conn.exec_driver_sql(
                    "UPDATE channel_sync SET complete=false,issue='resync' WHERE active"
                )
                await conn.exec_driver_sql("UPDATE cases SET context_complete=false")
        await self.service.refresh_channels()
        async with self.db.session() as conn:
            channels = await all_rows(
                conn, "SELECT * FROM channel_sync WHERE active ORDER BY channel_id"
            )
        for channel in channels:
            await self.sync_channel(channel)
        await self.service.repair_context()

    async def receive(self):
        delay = 1
        while True:
            try:
                async for event in self.api.events():
                    if event.get("event") == "hello":
                        self.connected.set()
                        self.resync.set()
                        delay = 1
                    kind = event.get("event")
                    if kind not in {"posted", "post_edited", "post_deleted"}:
                        if kind in {"user_added", "user_removed", "channel_deleted"}:
                            self.resync.set()
                        continue
                    data = event.get("data", {}).get("post")
                    if isinstance(data, str):
                        data = json.loads(data)
                    if not isinstance(data, dict):
                        raise ApiError("invalid_event")
                    await self.service.ingest(Post.from_dict(data), kind, live=kind == "posted")
                self.resync.set()
            except asyncio.CancelledError:
                self.connected.clear()
                raise
            except Exception:
                # Never serialize an exception that may contain credentials or a post.
                logger.warning("websocket_disconnected; recovery_required")
                self.resync.set()
            self.connected.clear()
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)

    async def run(self):
        async with self.db.runner_lock() as lock:
            await self.service.validate()
            await self.service.recover_sending()
            worker = None
            perspectives = None
            if self.service.automation and self.service.automation.enabled:
                await self.service.automation.recover()
                worker = asyncio.create_task(self.service.automation.loop())
                if self.service.automation.perspectives.enabled:
                    perspectives = asyncio.create_task(self.service.automation.perspectives.loop())
            receiver = asyncio.create_task(self.receive())
            next_sync = 0
            logger.info("relay_started")
            try:
                while True:
                    if perspectives and perspectives.done():
                        await perspectives
                        raise RuntimeError("perspective_worker_stopped")
                    if worker and worker.done():
                        await worker
                        raise RuntimeError("model_worker_stopped")
                    if self.resync.is_set() or time.monotonic() >= next_sync:
                        # A broken session also loses its advisory lock. Stop on disconnect.
                        await lock.exec_driver_sql("SELECT 1")
                        await lock.commit()
                        reset = self.resync.is_set() or next_sync == 0
                        self.resync.clear()
                        try:
                            await self.sync_all(reset=reset)
                            async with self.db.session() as conn:
                                unknown = await all_rows(
                                    conn, "SELECT id FROM outbox WHERE status='unknown' LIMIT 20"
                                )
                            for item in unknown:
                                try:
                                    await self.dispatcher.reconcile(item["id"])
                                except ApiError:
                                    pass
                        except ApiError as exc:
                            logger.warning("sync_pending code=%s", exc.code)
                        next_sync = time.monotonic() + self.refresh_seconds
                    for _ in range(100):
                        if not await self.service.process_one():
                            break
                    for _ in range(100):
                        if not await self.dispatcher.dispatch_one():
                            break
                    await asyncio.sleep(0.2)
            finally:
                receiver.cancel()
                await asyncio.gather(receiver, return_exceptions=True)
                if perspectives:
                    perspectives.cancel()
                    await asyncio.gather(perspectives, return_exceptions=True)
                if worker:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
                logger.info("relay_stopped")
