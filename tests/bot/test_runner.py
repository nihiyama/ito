import asyncio

from bot.runner import Runner
from core.crud.database import one
from tests.support.database import run_db
from tests.support.mattermost import SOURCE_A, cases, confirmation, drain, open_case, setup
from tests.support.replies import edit, reviewed_setup


def test_outside_invitation_is_ignored_and_configured_channel_recovers_context():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        new_channel = "n" * 26
        api.channel_data[new_channel] = {
            "id": new_channel,
            "type": "P",
            "name": "new",
            "team_id": "other-team",
        }
        first = api.add("@ito 新しいチャンネルから依頼", new_channel)
        await service.ingest(first, live=True)
        runner = Runner(service)
        await runner.sync_all()
        await drain(service, dispatcher)
        assert not await cases(db)
        assert not api.sent
        async with db.session() as conn:
            for table in ["channel_sync", "inbox", "case_posts", "outbox"]:
                assert not await one(
                    conn, f"SELECT * FROM {table} WHERE channel_id=%s", (new_channel,)
                )
        first = api.add("@ito レビューをお願いします", SOURCE_A)
        await service.ingest(first, live=True)
        await drain(service, dispatcher)
        (new_case,) = await cases(db)
        assert new_case["reviewer_root"]
        note = api.add("切断中のメモ", SOURCE_A, root=first.id)
        await runner.sync_all()
        await drain(service, dispatcher)
        async with db.session() as conn:
            assert await one(conn, "SELECT * FROM case_posts WHERE post_id=%s", (note.id,))
        assert len(await cases(db)) == 1

    run_db(scenario)


def test_recovery_incomplete_keeps_cursor_and_holds_delivery():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        case = await open_case(service, api, dispatcher)
        confirmation_post = await confirmation(service, api, dispatcher, case, "保留回答")
        api.incomplete_roots.add(case["source_root"])
        runner = Runner(service)
        await runner.sync_all()
        async with db.session() as conn:
            channel = await one(conn, "SELECT * FROM channel_sync WHERE channel_id=%s", (SOURCE_A,))
            assert not channel["complete"] and channel["cursor_ms"] == 0
        await service.ingest(
            confirmation_post,
            live=True,
        )
        await drain(service, dispatcher)
        assert not any(s[3] == "保留回答" for s in api.sent)

    run_db(scenario)


def test_lost_permissions_hold_the_original_destination():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        case = await open_case(service, api, dispatcher)
        await service.ingest(
            await confirmation(service, api, dispatcher, case, "権限なし回答"),
            live=True,
        )
        await service.process_one()
        api.denied.add(SOURCE_A)
        await Runner(service).sync_all()
        await drain(service, dispatcher)
        assert not any(sent[3] == "権限なし回答" for sent in api.sent)
        assert len(await cases(db)) == 1

    run_db(scenario)


def test_recovery_cap_walks_pages_and_rechecks_known_context():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        await open_case(service, api, dispatcher)
        for i in range(1001):
            api.add(f"非案件の雑談 {i}")
        await Runner(service).sync_all()
        await drain(service, dispatcher)
        async with db.session() as conn:
            channel = await one(conn, "SELECT * FROM channel_sync WHERE channel_id=%s", (SOURCE_A,))
            assert channel["complete"]
            assert not await one(
                conn, "SELECT * FROM case_posts WHERE message LIKE '非案件の雑談%%'"
            )
        assert len(await cases(db)) == 1

    run_db(scenario)


def test_periodic_history_poll_does_not_invalidate_a_healthy_edit():
    from bot.runner import Runner

    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(db)
        await edit(service, api, dispatcher, case)
        run, _ = await worker.claim()
        entered, release = asyncio.Event(), asyncio.Event()
        original = api.posts_since

        async def slow(*args):
            entered.set()
            await release.wait()
            return await original(*args)

        api.posts_since = slow
        task = asyncio.create_task(Runner(service).sync_all(reset=False))
        await asyncio.wait_for(entered.wait(), 2)
        async with db.session() as conn:
            current = await one(conn, "SELECT * FROM cases WHERE id=%s", (case["id"],))
            assert await worker.fresh(conn, current, run)
        release.set()
        await task
        assert await worker.refresh(run)

    run_db(scenario)
