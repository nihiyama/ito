import asyncio

import pytest

from core.crud.database import one
from core.infra.config import RelayError
from core.infra.mattermost import ApiError
from core.schemas.posts import Post, parse_operation
from core.services.purge import purge_case
from tests.support.automation import latest, model_setup, submit
from tests.support.database import run_db
from tests.support.gateway import proposal
from tests.support.mattermost import (
    REVIEW,
    REVIEWER,
    SOURCE_A,
    cases,
    confirmation,
    drain,
    open_case,
    setup,
)


@pytest.mark.parametrize("stored", [False, True])
def test_uncertain_delivery_is_reconciled_without_a_second_post(stored):
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        case = await open_case(service, api, dispatcher)
        api.error_body, api.error_after_store = "回答", stored
        await service.ingest(
            await confirmation(service, api, dispatcher, case, "回答"),
            live=True,
        )
        await drain(service, dispatcher)
        async with db.session() as conn:
            item = await one(conn, "SELECT * FROM outbox WHERE kind='answer'")
        assert item["status"] == "unknown"
        assert (await cases(db))[0]["state"] == "delivery_blocked"
        async with db.session() as conn:
            text = await service.status_text(conn, (await cases(db))[0], reviewer_side=True)
        assert "状態: 照合待ち" in text and "配送: 結果不明・照合待ち" in text
        assert "待ち先: レビュー担当者" in text and "READMEの配送照合手順" in text
        assert await dispatcher.reconcile(item["id"]) == ("sent" if stored else "unknown")
        await drain(service, dispatcher)
        assert sum(s[3] == "回答" for s in api.sent) == 1
        if not stored:
            with pytest.raises(RelayError):
                await dispatcher.resolve_not_sent(item["id"], "wrong", "administrator_confirmed")
            await dispatcher.resolve_not_sent(item["id"], item["id"], "administrator_confirmed")
            assert (await cases(db))[0]["state"] == "review_pending"

    run_db(scenario)


def test_edit_before_dispatch_and_after_delivery_never_resends():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        case = await open_case(service, api, dispatcher)
        post = await confirmation(service, api, dispatcher, case, "古い回答")
        await service.ingest(post, live=True)
        await service.process_one()
        api.posts[post.id].update(
            message="changed", edit_at=post.create_at + 10, update_at=post.create_at + 10
        )
        await drain(service, dispatcher)
        assert not any(s[3] == "古い回答" for s in api.sent)
        assert (await cases(db))[0]["state"] == "review_pending"
        fresh = await confirmation(service, api, dispatcher, case, "新しい回答")
        await service.ingest(fresh, live=True)
        await drain(service, dispatcher)
        api.posts[fresh.id].update(
            message="edited", edit_at=fresh.create_at + 20, update_at=fresh.create_at + 20
        )
        await service.ingest(Post.from_dict(api.posts[fresh.id]), "post_edited")
        await drain(service, dispatcher)
        assert sum(s[3] == "新しい回答" for s in api.sent) == 1
        assert (await cases(db))[0]["state"] == "answered"

    run_db(scenario)


def test_crash_marker_and_archive_are_held_until_reconciliation():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        case = await open_case(service, api, dispatcher)
        await service.ingest(
            await confirmation(service, api, dispatcher, case, "中断回答"),
            live=True,
        )
        await service.process_one()
        async with db.session() as conn:
            await conn.exec_driver_sql("UPDATE outbox SET status='sending' WHERE kind='answer'")
        await service.recover_sending()
        await service.ingest(
            api.add("@ito #完了", REVIEW, REVIEWER, case["reviewer_root"]), live=True
        )
        await drain(service, dispatcher)
        assert (await cases(db))[0]["state"] == "delivery_blocked"
        assert not any(sent[3] == "中断回答" for sent in api.sent)
        with pytest.raises(RelayError, match="未確定"):
            await purge_case(db, case["id"], case["id"])

    run_db(scenario)


def test_initial_request_body_is_revalidated_after_root_creation():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        post = api.add("@ito 送信前に変更する架空依頼")
        await service.ingest(post, live=True)
        await service.process_one()
        api.posts[post.id].update(
            message="改訂済み", edit_at=post.create_at + 10, update_at=post.create_at + 10
        )
        await drain(service, dispatcher)
        assert not any("送信前に変更する架空依頼" in sent[3] for sent in api.sent)
        assert (await cases(db))[0]["reviewer_root"]

    run_db(scenario)


def test_other_case_can_progress_while_one_case_delivery_is_locked():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        a = await open_case(service, api, dispatcher)
        b = await open_case(service, api, dispatcher, SOURCE_A)
        await service.ingest(
            await confirmation(service, api, dispatcher, a, "並行回答"),
            live=True,
        )
        await service.process_one()
        async with db.session() as conn:
            item = await one(conn, "SELECT * FROM outbox WHERE kind='answer'")
        started, release = asyncio.Event(), asyncio.Event()
        original = api.send

        async def slow_send(*args):
            if args[3] == "並行回答":
                started.set()
                await release.wait()
            return await original(*args)

        api.send = slow_send
        sending = asyncio.create_task(dispatcher.dispatch(item["id"], a["id"]))
        await asyncio.wait_for(started.wait(), 2)

        async def archive_after_delivery():
            await service.ingest(
                api.add("@ito #完了", REVIEW, REVIEWER, a["reviewer_root"]), live=True
            )
            await service.process_one()

        ending = asyncio.create_task(archive_after_delivery())

        async def update_other():
            post = api.add("@ito 別案件の追加", SOURCE_A, root=b["source_root"])
            async with db.session() as conn:
                other = await db.case_for_thread(conn, SOURCE_A, b["source_root"], lock=True)
                await service.save_context(conn, other, post)
                await service.apply_operation(conn, other, post, parse_operation(post.message))

        try:
            await asyncio.wait_for(update_other(), 2)
        finally:
            release.set()
        await asyncio.wait_for(asyncio.gather(sending, ending), 2)
        await drain(service, dispatcher)
        current = {c["id"]: c for c in await cases(db)}
        assert current[a["id"]]["state"] == "archived"
        assert current[b["id"]]["state"] == "review_pending"
        assert sum(sent[3] == "並行回答" for sent in api.sent) == 1

    run_db(scenario)


def test_post_retries_are_bounded_after_definite_rejection():
    from core.infra.mattermost import ApiError

    async def scenario(db):
        service, api, dispatcher = await setup(db)
        case = await open_case(service, api, dispatcher)
        await service.ingest(
            await confirmation(service, api, dispatcher, case, "再試行対象"),
            live=True,
        )
        await service.process_one()
        original = api.send
        calls = []

        async def reject(*args):
            if args[3] == "再試行対象":
                calls.append(args[0])
                raise ApiError("429", retryable=True)
            return await original(*args)

        api.send = reject
        for _ in range(4):
            async with db.session() as conn:
                await conn.exec_driver_sql(
                    "UPDATE outbox SET available_at=now() WHERE kind='answer'"
                )
            await drain(service, dispatcher)
        async with db.session() as conn:
            item = await one(conn, "SELECT * FROM outbox WHERE kind='answer'")
        assert item["status"] == "failed" and item["attempts"] == len(calls) == 3

    run_db(scenario)


def test_partial_delivery_unknown_is_reconciled_before_reviewer_handoff():
    async def scenario(db):
        service, api, dispatcher, worker = await model_setup(
            db, [proposal("needs_review", answer_text="先行説明")]
        )
        await submit(service, api, dispatcher)
        assert await worker.process_one()
        async with db.session() as conn:
            item = await one(conn, "SELECT * FROM outbox WHERE kind='bot_answer'")
        api.error_body = item["body"]
        api.error_after_store = True
        await drain(service, dispatcher)
        assert not [s for s in api.sent if s[1] == REVIEW]
        assert (await latest(db))["state"] == "delivery_blocked"
        assert await dispatcher.reconcile(item["id"]) == "sent"
        await drain(service, dispatcher)
        assert (await latest(db))["reviewer_root"]
        assert sum(s[3] == item["body"] for s in api.sent) == 1

    run_db(scenario)


@pytest.mark.parametrize("partial", [False, True])
def test_definitive_bot_delivery_failure_is_reported_to_the_human(partial):
    async def scenario(db):
        planned = proposal("needs_review", answer_text="先行説明") if partial else proposal()
        service, api, dispatcher, worker = await model_setup(db, [planned])
        await submit(service, api, dispatcher)
        await worker.process_one()
        async with db.session() as conn:
            item = await one(conn, "SELECT * FROM outbox WHERE kind='bot_answer'")
        original = api.send

        async def rejected(delivery_id, channel_id, root_id, body):
            if delivery_id == item["id"]:
                raise ApiError("400")
            return await original(delivery_id, channel_id, root_id, body)

        api.send = rejected
        await drain(service, dispatcher)
        case = await latest(db)
        assert case["review_pending"] and case["reviewer_root"]
        if partial:
            assert any("一般説明は配送できませんでした。" in s[3] for s in api.sent)
        else:
            assert any("回答を配送できませんでした" in s[3] for s in api.sent)
        assert not any(s[3] == item["body"] for s in api.sent)

    run_db(scenario)
