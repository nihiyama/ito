import pytest

from core.crud.database import one
from core.services.perspectives import invalidate_source, rebuild_search
from tests.support.database import run_db
from tests.support.mattermost import REVIEW, REVIEWER, SOURCE_A
from tests.support.perspectives import command, perspective_setup, review_case, seed


def test_source_redaction_invalidates_only_dependent_content(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        original, point = await seed(service, api, dispatcher, worker)
        second = await review_case(service, api, dispatcher, worker, SOURCE_A)
        await command(service, api, dispatcher, worker, second, "構成は良いです。回答をまとめて")
        async with db.session() as conn:
            draft = await one(conn, "SELECT * FROM reply_drafts WHERE case_id=%s", (second["id"],))
            assert draft["status"] == "awaiting_approval"
            await invalidate_source(conn, original["id"], "input_changed", True)
        await worker.perspectives.propagate()
        async with db.session() as conn:
            assert (
                await one(
                    conn,
                    "SELECT status,payload FROM perspective_versions WHERE id=%s",
                    (point["id"],),
                )
            ) == {"status": "invalid", "payload": {}}
            assert (await one(conn, "SELECT status FROM reply_drafts WHERE id=%s", (draft["id"],)))[
                "status"
            ] == "stale"
            assert (
                await one(conn, "SELECT body FROM reply_versions WHERE draft_id=%s", (draft["id"],))
            )["body"] == ""
            assert await one(conn, "SELECT id FROM cases WHERE id=%s", (second["id"],))
            assert await one(
                conn,
                "SELECT post_id FROM case_posts WHERE case_id=%s AND message<>'' AND user_id<>%s",
                (second["id"], service.bot_id),
            )
        await rebuild_search(db)
        async with db.session() as conn:
            assert not await one(conn, "SELECT * FROM perspective_search")

    run_db(scenario)


def test_final_delivery_holds_evidence_generations_until_post_finishes(tmp_path, monkeypatch):
    import asyncio

    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        original, _ = await seed(service, api, dispatcher, worker)
        second = await review_case(service, api, dispatcher, worker, SOURCE_A)
        await command(
            service, api, dispatcher, worker, second, "停止条件は必須です。回答をまとめて"
        )
        async with db.session() as conn:
            draft = await one(conn, "SELECT * FROM reply_drafts WHERE case_id=%s", (second["id"],))
        post = api.add(f"@ito #送信 A{draft['id']} v1", REVIEW, REVIEWER, second["reviewer_root"])
        await service.ingest(post, live=True)
        while await service.process_one():
            pass
        async with db.session() as conn:
            answer = await one(
                conn, "SELECT id FROM outbox WHERE case_id=%s AND kind='answer'", (second["id"],)
            )
        entered, release = asyncio.Event(), asyncio.Event()
        send = api.send

        async def held(delivery_id, *args):
            if delivery_id == answer["id"]:
                entered.set()
                await release.wait()
            return await send(delivery_id, *args)

        monkeypatch.setattr(api, "send", held)
        sending = asyncio.create_task(dispatcher.dispatch(answer["id"], second["id"]))
        await asyncio.wait_for(entered.wait(), 5)

        async def change_root():
            async with db.session() as conn:
                await invalidate_source(conn, original["id"], "input_changed", True)

        change = asyncio.create_task(change_root())
        try:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(change), 0.05)
        finally:
            release.set()
            await sending
            await change
        await worker.perspectives.propagate()
        async with db.session() as conn:
            assert (await one(conn, "SELECT status FROM outbox WHERE id=%s", (answer["id"],)))[
                "status"
            ] == "sent"
            # A POST that actually finished is never reported as a completed cancellation.
            assert (await one(conn, "SELECT status FROM reply_drafts WHERE id=%s", (draft["id"],)))[
                "status"
            ] == "delivered"

    run_db(scenario)
