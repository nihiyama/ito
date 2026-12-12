from uuid import uuid4

import pytest

from core.crud.database import all_rows, one
from core.infra.config import RelayError
from core.schemas.posts import Post
from core.services.perspectives import rebuild_search
from core.services.purge import purge_case
from tests.support.automation import latest, model_setup, submit, tick
from tests.support.database import run_db
from tests.support.gateway import proposal
from tests.support.mattermost import REVIEW, SOURCE_A, cases, drain, open_case, setup
from tests.support.perspectives import command, perspective_setup, review_case, seed
from tests.support.replies import confirm, draft, edit, reviewed_setup
from tests.support.sources import source_setup, work


def test_purge_waits_for_dependent_delivery_and_removes_all_derived_copies(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        original, point = await seed(service, api, dispatcher, worker)
        second = await review_case(service, api, dispatcher, worker, SOURCE_A)
        await command(
            service, api, dispatcher, worker, second, "独立した良い点です。回答をまとめて"
        )
        async with db.session() as conn:
            await conn.exec_driver_sql("UPDATE channel_sync SET cursor_ms=9999999999999")
            preview = await one(
                conn,
                "SELECT * FROM outbox WHERE perspective_application_id IS NOT NULL "
                "ORDER BY created_at DESC LIMIT 1",
            )
            assert preview
            await conn.exec_driver_sql(
                "UPDATE outbox SET status='unknown' WHERE id=%s", (preview["id"],)
            )
            before = await one(conn, "SELECT spent_nano FROM evaluations")
        with pytest.raises(RelayError, match="派生先"):
            await purge_case(db, original["id"], original["id"])
        async with db.session() as conn:
            assert (await one(conn, "SELECT status FROM perspective_versions"))[
                "status"
            ] == "invalid"
            await conn.exec_driver_sql(
                "UPDATE outbox SET status='sent' WHERE id=%s", (preview["id"],)
            )
        await purge_case(db, original["id"], original["id"])
        async with db.session() as conn:
            assert await one(conn, "SELECT id FROM cases WHERE id=%s", (second["id"],))
            assert not await one(conn, "SELECT * FROM perspective_versions")
            assert not await one(
                conn,
                "SELECT * FROM perspective_candidates WHERE roots ? %s",
                (str(original["id"]),),
            )
            assert not await one(conn, "SELECT * FROM perspective_search")
            assert not await one(conn, "SELECT * FROM perspective_nodes WHERE kind='candidate'")
            assert not await one(
                conn, "SELECT * FROM outbox WHERE id=%s AND body<>''", (preview["id"],)
            )
            assert not await one(
                conn, "SELECT * FROM perspective_applications WHERE snapshot<>'{}' OR result<>'{}'"
            )
            assert not await one(
                conn,
                "SELECT * FROM model_calls WHERE run_id IN (SELECT run_id FROM "
                "perspective_applications) AND input_payload<>'{}'",
            )
            assert await one(
                conn,
                "SELECT post_id FROM case_posts WHERE case_id=%s AND message LIKE "
                "'%%独立した良い点%%'",
                (second["id"],),
            )
            assert (await one(conn, "SELECT spent_nano FROM evaluations")) == before
        await rebuild_search(db)
        assert not worker.sources.store.case(original["id"]).exists()

    run_db(scenario)


def test_dependent_answer_unknown_blocks_purge_until_reconciled(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        original, _ = await seed(service, api, dispatcher, worker)
        second = await review_case(service, api, dispatcher, worker, SOURCE_A)
        await command(
            service, api, dispatcher, worker, second, "停止条件は必須です。回答をまとめて"
        )
        async with db.session() as conn:
            draft = await one(conn, "SELECT * FROM reply_drafts WHERE case_id=%s", (second["id"],))
            version = await one(
                conn, "SELECT * FROM reply_versions WHERE draft_id=%s", (draft["id"],)
            )
        api.error_body, api.error_after_store = version["body"], True
        await command(service, api, dispatcher, worker, second, f"#送信 A{draft['id']} v1")
        async with db.session() as conn:
            answer = await one(
                conn, "SELECT * FROM outbox WHERE case_id=%s AND kind='answer'", (second["id"],)
            )
            assert answer["status"] == "unknown" and answer["worker_run_id"] is None
            await conn.exec_driver_sql("UPDATE channel_sync SET cursor_ms=9999999999999")
        with pytest.raises(RelayError, match="派生先"):
            await purge_case(db, original["id"], original["id"])
        async with db.session() as conn:
            assert (await one(conn, "SELECT body FROM outbox WHERE id=%s", (answer["id"],)))[
                "body"
            ] == version["body"]
        assert await dispatcher.reconcile(answer["id"]) == "sent"
        await purge_case(db, original["id"], original["id"])
        async with db.session() as conn:
            assert (await one(conn, "SELECT body FROM outbox WHERE id=%s", (answer["id"],)))[
                "body"
            ] == ""
            assert await one(conn, "SELECT id FROM cases WHERE id=%s", (second["id"],))

    run_db(scenario)


def test_purge_is_scoped_and_retains_channel_boundaries():
    async def scenario(db):
        a, b = uuid4(), uuid4()
        async with db.session() as conn:
            await conn.exec_driver_sql(
                "INSERT INTO channel_sync VALUES('source',true,true,50,1,0,''),('review',"
                "true,true,60,1,0,'')"
            )
            for case_id, root in [(a, "a"), (b, "b")]:
                await conn.exec_driver_sql(
                    "INSERT INTO cases(id,requester_id,reviewer_id,source_channel,source_"
                    "root,reviewer_channel) VALUES(%s,'requester','reviewer','source',%s,"
                    "'review')",
                    (case_id, root),
                )
            await conn.exec_driver_sql(
                "INSERT INTO case_posts VALUES('pa',%s,'source','a','u','synthetic',1,1,f"
                "alse,'[]')",
                (a,),
            )
        with pytest.raises(RelayError):
            await purge_case(db, a, b)
        await purge_case(db, a, a)
        async with db.session() as conn:
            assert not await one(conn, "SELECT * FROM cases WHERE id=%s", (a,))
            assert await one(conn, "SELECT * FROM cases WHERE id=%s", (b,))
            assert not await all_rows(conn, "SELECT * FROM case_posts")
            assert (await one(conn, "SELECT * FROM channel_sync WHERE channel_id='source'"))[
                "context_after_ms"
            ] == 50

    run_db(scenario)


def test_purge_prevents_replay_and_old_context_reimport_but_keeps_other_cases():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        a = await open_case(service, api, dispatcher)
        b = await open_case(service, api, dispatcher, SOURCE_A)
        async with db.session() as conn:
            await conn.exec_driver_sql(
                "UPDATE channel_sync SET cursor_ms=%s",
                (max(p["create_at"] for p in api.posts.values()),),
            )
        await purge_case(db, a["id"], a["id"])
        await service.ingest(Post.from_dict(api.posts[a["source_root"]]))
        await drain(service, dispatcher)
        assert [c["id"] for c in await cases(db)] == [b["id"]]
        post = api.add("@ito 削除後の新しい明示依頼", root=a["source_root"])
        await service.ingest(post, live=True)
        await drain(service, dispatcher)
        async with db.session() as conn:
            assert not await one(
                conn, "SELECT * FROM case_posts WHERE post_id=%s", (a["source_root"],)
            )
            assert await one(conn, "SELECT * FROM case_posts WHERE post_id=%s", (post.id,))
            assert await one(conn, "SELECT * FROM cases WHERE id=%s", (b["id"],))

    run_db(scenario)


def test_purge_does_not_drop_another_already_accepted_new_request():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        a = await open_case(service, api, dispatcher)
        pending = api.add("@ito まだ処理していない別案件")
        await service.ingest(pending, live=True)
        async with db.session() as conn:
            await conn.exec_driver_sql("UPDATE channel_sync SET cursor_ms=%s", (pending.create_at,))
        await purge_case(db, a["id"], a["id"])
        await drain(service, dispatcher)
        current = await cases(db)
        assert len(current) == 1 and current[0]["source_root"] == pending.id
        assert any("まだ処理していない別案件" in sent[3] for sent in api.sent)
        async with db.session() as conn:
            assert await one(conn, "SELECT * FROM case_posts WHERE post_id=%s", (pending.id,))

    run_db(scenario)


def test_reply_purge_cascades_without_refund_and_never_reuses_display_id():
    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(db)
        await edit(service, api, dispatcher, case)
        await tick(worker, service, dispatcher)
        d = await draft(db)
        await confirm(service, api, dispatcher, case, d)
        async with db.session() as conn:
            spent = (await one(conn, "SELECT spent_nano FROM evaluations"))["spent_nano"]
            await conn.exec_driver_sql("UPDATE channel_sync SET cursor_ms=9999999999999")
        await purge_case(db, case["id"], case["id"])
        async with db.session() as conn:
            for table in [
                "reply_drafts",
                "reply_versions",
                "reply_approvals",
                "worker_contexts",
                "worker_runs",
                "model_calls",
            ]:
                assert not await one(conn, f"SELECT * FROM {table}")
            assert (await one(conn, "SELECT spent_nano FROM evaluations"))["spent_nano"] == spent
            new_case = uuid4()
            await conn.exec_driver_sql(
                (
                    "INSERT INTO cases(id,requester_id,reviewer_id,source_chann"
                    "el,source_root,reviewer_channel) VALUES(%s,'q','r',%s,'new"
                    "',%s)"
                ),
                (new_case, SOURCE_A, REVIEW),
            )
            new = await one(
                conn, "INSERT INTO reply_drafts(case_id) VALUES(%s) RETURNING *", (new_case,)
            )
            assert new["id"] > d["id"]
        await service.ingest(root, live=True)
        await drain(service, dispatcher)
        assert not any(c["id"] == case["id"] for c in await cases(db))

    run_db(scenario)


def test_purge_filesystem_failure_is_durable_and_scoped(tmp_path, monkeypatch):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path / "store")
        post = api.attach(api.add("@ito この資料の値を教えて"), "design.md", b"# Design")
        await service.ingest(post, live=True)
        await work(service, dispatcher, worker)
        case = (await cases(db))[0]
        async with db.session() as conn:
            await conn.exec_driver_sql("UPDATE channel_sync SET cursor_ms=9999999999999")
        original = worker.sources.store.purge
        monkeypatch.setattr(
            worker.sources.store, "purge", lambda case_id: (_ for _ in ()).throw(OSError())
        )
        with pytest.raises(RelayError, match="未完了"):
            await purge_case(db, case["id"], case["id"])
        async with db.session() as conn:
            assert (await one(conn, "SELECT * FROM cases"))["source_deleting"]
            assert await one(conn, "SELECT * FROM source_deletions")
        monkeypatch.setattr(worker.sources.store, "purge", original)
        other = worker.sources.store.stage(uuid4())
        await purge_case(db, case["id"], case["id"])
        assert other.exists() and not worker.sources.store.case(case["id"]).exists()
        async with db.session() as conn:
            assert not await one(conn, "SELECT * FROM cases")
            assert not await one(conn, "SELECT * FROM source_deletions")
            assert (await one(conn, "SELECT * FROM evaluations"))["spent_nano"] > 0

    run_db(scenario)


def test_purge_removes_failed_staging_without_any_committed_version(tmp_path, monkeypatch):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        store = worker.sources.store
        original = store.remove
        monkeypatch.setattr(store, "remove", lambda key: (_ for _ in ()).throw(OSError()))
        root = api.attach(api.add("@ito PDFをレビューして"), "broken.pdf", b"%PDF-broken")
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        case = (await cases(db))[0]
        assert store.case(case["id"]).exists()
        async with db.session() as conn:
            assert not await one(conn, "SELECT id FROM source_versions")
            assert (await one(conn, "SELECT source_storage_id FROM cases"))[
                "source_storage_id"
            ] == store.identity
            await conn.exec_driver_sql("UPDATE channel_sync SET cursor_ms=9999999999999")
        monkeypatch.setattr(store, "remove", original)
        await purge_case(db, case["id"], case["id"])
        assert not store.case(case["id"]).exists()

    run_db(scenario)


def test_purge_cascades_worker_bodies_and_does_not_refund_shared_spend():
    async def scenario(db):
        service, api, dispatcher, worker = await model_setup(db, [proposal()])
        await submit(service, api, dispatcher)
        await tick(worker, service, dispatcher)
        case = await latest(db)
        async with db.session() as conn:
            amount = (await one(conn, "SELECT spent_nano FROM evaluations"))["spent_nano"]
            await conn.exec_driver_sql(
                "UPDATE channel_sync SET cursor_ms=9999999999999,complete=true"
            )
        await purge_case(db, case["id"], case["id"])
        async with db.session() as conn:
            for table in ["cases", "worker_contexts", "worker_runs", "model_calls", "outbox"]:
                assert not await all_rows(conn, "SELECT * FROM " + table)
            assert (await one(conn, "SELECT spent_nano FROM evaluations"))["spent_nano"] == amount
        assert amount > 0

    run_db(scenario)
