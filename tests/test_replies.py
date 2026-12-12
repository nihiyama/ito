import asyncio
from uuid import uuid4

import pytest
from relay_fakes import REQUESTER, REVIEW, REVIEWER, SOURCE_A, cases, drain, open_case, setup
from relay_support import run_db
from sqlalchemy import exc as sa_exc
from test_worker_gateway import proposal
from test_worker_relay import model_setup, submit, tick

from core.crud.database import all_rows, one
from core.infra.config import RelayError
from core.infra.gateway import MockGateway
from core.schemas.posts import Post
from core.schemas.worker import ReplyProposal, Turn, Usage, encode
from core.services.purge import purge_case


def reply(text="構成は良いです。再試行の上限が必要です。ありがとうございます。", **values):
    return ReplyProposal(
        **(
            {
                "action": "draft",
                "reply_text": text,
                "review_questions": [],
                "incorporated_points": [],
            }
            | values
        )
    )


async def reviewed_setup(db, responses=None):
    service, api, dispatcher, worker = await model_setup(
        db, [proposal("needs_review"), *(responses or [reply()])]
    )
    root = await submit(service, api, dispatcher, "@ito 架空の設計をレビューしてください")
    await tick(worker, service, dispatcher)
    case = (await cases(db))[0]
    return service, api, dispatcher, worker, root, case


async def edit(
    service,
    api,
    dispatcher,
    case,
    text="@ito 回答をまとめて。構成は良い。再試行の上限が必要。ありがとう。",
):
    return await submit(
        service, api, dispatcher, text, channel=REVIEW, user=REVIEWER, root=case["reviewer_root"]
    )


async def draft(db):
    async with db.session() as conn:
        return await one(conn, "SELECT * FROM reply_drafts ORDER BY id DESC LIMIT 1")


def test_draft_requires_visible_current_version_and_sends_only_confirmed_body():
    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(db)
        await edit(service, api, dispatcher, case)
        await tick(worker, service, dispatcher)
        d = await draft(db)
        assert d["status"] == "awaiting_approval"
        assert not any("構成は良いです" in p[3] and p[1] == SOURCE_A for p in api.sent)
        await edit(service, api, dispatcher, case, f"@ito #送信 A{d['id']} v{d['version']}")
        d = await draft(db)
        assert d["status"] == "delivered"
        async with db.session() as conn:
            rows = await all_rows(conn, "SELECT * FROM outbox WHERE reply_approval_id IS NOT NULL")
            version = await one(conn, "SELECT * FROM reply_versions")
            assert len(rows) == 1 and rows[0]["status"] == "sent"
            assert rows[0]["body"] == version["body"]
        assert (await cases(db))[0]["state"] == "answered"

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


def test_database_rejects_duplicate_active_drafts_and_versions():
    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(db)
        await edit(service, api, dispatcher, case)
        await tick(worker, service, dispatcher)
        d = await draft(db)
        with pytest.raises(sa_exc.IntegrityError):
            async with db.session() as conn:
                await conn.exec_driver_sql(
                    "INSERT INTO reply_drafts(case_id) VALUES(%s)", (case["id"],)
                )
        with pytest.raises(sa_exc.IntegrityError):
            async with db.session() as conn:
                await conn.exec_driver_sql(
                    "INSERT INTO reply_versions SELECT * FROM reply_versions WHERE draft_id=%s",
                    (d["id"],),
                )

    run_db(scenario)


@pytest.mark.parametrize("fault", ["revoked", "incomplete"])
def test_unavailable_material_never_delivers_confirmed_draft(fault):
    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(db)
        await edit(service, api, dispatcher, case)
        await tick(worker, service, dispatcher)
        await confirm(service, api, dispatcher, case, await draft(db), process=False)
        await service.process_one()
        if fault == "revoked":
            api.denied.add(SOURCE_A)
        else:
            api.incomplete_roots.add(root.id)
        await drain(service, dispatcher)
        assert (await draft(db))["status"] == "stale"
        assert not any(p[1] == SOURCE_A and p[3].startswith("構成は良いです") for p in api.sent)

    run_db(scenario)


def test_restart_after_confirmation_and_duplicate_operation_delivers_once():
    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(db)
        await edit(service, api, dispatcher, case)
        await tick(worker, service, dispatcher)
        d = await draft(db)
        post = await confirm(service, api, dispatcher, case, d, process=False)
        await service.process_one()
        await worker.recover()
        await service.ingest(post, live=True)
        await drain(service, dispatcher)
        await confirm(service, api, dispatcher, case, d)
        async with db.session() as conn:
            assert len(await all_rows(conn, "SELECT id FROM reply_approvals")) == 1
            assert len(await all_rows(conn, "SELECT id FROM outbox WHERE kind='answer'")) == 1
        assert (await draft(db))["status"] == "delivered"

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


def test_changed_note_removes_derived_database_bodies_without_reimport():
    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(db)
        note = await edit(service, api, dispatcher, case, "確定した元メモ")
        await edit(service, api, dispatcher, case)
        await tick(worker, service, dispatcher)
        await confirm(service, api, dispatcher, case, await draft(db))
        api.posts[note.id].update(
            message="改訂後のメモ", edit_at=note.create_at + 100, update_at=note.create_at + 100
        )
        await worker.replies.refresh_case(case["id"])
        await worker.replies.refresh_case(case["id"])
        async with db.session() as conn:
            v = await one(conn, "SELECT * FROM reply_versions")
            assert v["body"] == v["preview_body"] == ""
            assert all(
                not r["body"]
                for r in await all_rows(
                    conn, "SELECT body FROM outbox WHERE kind IN ('reply_preview','answer')"
                )
            )
            assert not await one(
                conn,
                "SELECT post_id FROM case_posts WHERE case_id=%s AND user_id=%s "
                "AND message LIKE '構成は良いです%%'",
                (case["id"], service.bot_id),
            )
            assert all(
                not r["snapshot"]
                for r in await all_rows(conn, "SELECT snapshot FROM worker_contexts")
            )

    run_db(scenario)


def test_passive_edit_keeps_case_state_but_status_guides_recomposition():
    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(db)
        note = await edit(service, api, dispatcher, case, "確定メモ")
        await edit(service, api, dispatcher, case)
        await tick(worker, service, dispatcher)
        await confirm(service, api, dispatcher, case, await draft(db), process=False)
        await service.process_one()
        api.posts[note.id].update(
            message="変更したメモ", edit_at=note.create_at + 100, update_at=note.create_at + 100
        )
        await service.ingest(Post.from_dict(api.posts[note.id]), "post_edited")
        await service.process_one()
        async with db.session() as conn:
            current = await one(conn, "SELECT * FROM cases WHERE id=%s", (case["id"],))
            assert current["state"] == "reply_pending"
            private = await service.status_text(conn, current, reviewer_side=True)
            public = await service.status_text(conn, current)
        assert "新しい回答案を依頼" in private
        assert "回答の準備が止まっています" in public
        assert "ITOによる回答の配送を待って" not in private

    run_db(scenario)


async def confirm(service, api, dispatcher, case, d, *, process=True):
    post = api.add(
        f"@ito #送信 A{d['id']} v{d['version']}", REVIEW, REVIEWER, case["reviewer_root"]
    )
    await service.ingest(post, live=True)
    if process:
        await drain(service, dispatcher)
    return post


@pytest.mark.parametrize(
    "actor,side,mention",
    [("other", "review", True), ("reviewer", "source", True), ("reviewer", "review", False)],
)
def test_confirmation_requires_reviewer_private_thread_and_mention(actor, side, mention):
    from relay_fakes import OTHER

    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(db)
        await edit(service, api, dispatcher, case)
        await tick(worker, service, dispatcher)
        d = await draft(db)
        text = ("@ito " if mention else "") + f"#送信 A{d['id']} v{d['version']}"
        await submit(
            service,
            api,
            dispatcher,
            text,
            root=case["reviewer_root"] if side == "review" else root.id,
            channel=REVIEW if side == "review" else SOURCE_A,
            user=OTHER if actor == "other" else REVIEWER,
        )
        async with db.session() as conn:
            assert not await one(conn, "SELECT * FROM reply_approvals")
        assert (await draft(db))["status"] == "awaiting_approval"

    run_db(scenario)


@pytest.mark.parametrize("change", ["source_add", "note_add", "note_edit", "note_delete"])
def test_changed_material_rebuilds_only_on_explicit_operation(change):
    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(
            db, [reply(), reply("更新後です。")]
        )
        note = await edit(service, api, dispatcher, case, "確定メモ")
        await edit(service, api, dispatcher, case)
        await tick(worker, service, dispatcher)
        old = await draft(db)
        count = len(api.sent)
        if change.endswith("add"):
            channel, user, thread = (
                (SOURCE_A, REQUESTER, root.id)
                if change == "source_add"
                else (REVIEW, REVIEWER, case["reviewer_root"])
            )
            changed = api.add("新しい条件です", channel, user, thread)
        else:
            api.posts[note.id].update(
                message="変更後", edit_at=note.create_at + 100, update_at=note.create_at + 100
            )
            if change == "note_delete":
                api.posts[note.id]["delete_at"] = note.create_at + 100
            changed = Post.from_dict(api.posts[note.id])
        await service.ingest(
            changed,
            "post_deleted"
            if change == "note_delete"
            else "post_edited"
            if change == "note_edit"
            else "posted",
            live=True,
        )
        await drain(service, dispatcher)
        assert len(api.sent) == count
        async with db.session() as conn:
            assert not await one(conn, "SELECT id FROM worker_runs WHERE status='queued'")
            if change in {"note_edit", "note_delete"}:
                assert (await one(conn, "SELECT * FROM reply_versions"))["body"] == ""
        await confirm(service, api, dispatcher, case, old)
        assert (await draft(db))["status"] == "composing"
        await tick(worker, service, dispatcher)
        current = await draft(db)
        assert current["version"] == old["version"] + 1 and current["revisions"] == 1
        assert not any(p[1] == SOURCE_A and p[3] == "更新後です。" for p in api.sent)
        await confirm(service, api, dispatcher, case, old)
        assert (await draft(db))["status"] == "awaiting_approval"
        await confirm(service, api, dispatcher, case, current)
        assert (await draft(db))["status"] == "delivered"

    run_db(scenario)


@pytest.mark.parametrize("fault", ["edited", "deleted", "ready", "unknown"])
def test_preview_must_be_delivered_unchanged_and_requires_new_confirmation(fault):
    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(db)
        await edit(service, api, dispatcher, case)
        await tick(worker, service, dispatcher)
        d = await draft(db)
        async with db.session() as conn:
            preview = await one(conn, "SELECT * FROM outbox WHERE kind='reply_preview'")
            if fault in {"ready", "unknown"}:
                await conn.exec_driver_sql(
                    "UPDATE outbox SET status=%s WHERE id=%s", (fault, preview["id"])
                )
        if fault == "edited":
            api.posts[preview["external_post_id"]]["message"] = "差し替え"
        if fault == "deleted":
            api.posts[preview["external_post_id"]]["delete_at"] = 1
        await confirm(service, api, dispatcher, case, d)
        async with db.session() as conn:
            assert not await one(conn, "SELECT id FROM reply_approvals")
        if fault == "unknown":
            assert await dispatcher.reconcile(preview["id"]) == "sent"
        await confirm(service, api, dispatcher, case, d)
        assert (await draft(db))["status"] == "delivered"

    run_db(scenario)


def test_notes_roles_profile_boundary_and_general_input_separation():
    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(db)
        await edit(service, api, dispatcher, case, "秘密の内部注記")
        await edit(service, api, dispatcher, case)
        async with db.session() as conn:
            edit_context = await one(
                conn, "SELECT * FROM worker_contexts WHERE purpose='reply_edit'"
            )
            general_context = await one(
                conn, "SELECT * FROM worker_contexts WHERE purpose='general'"
            )
            value = encode(edit_context["snapshot"])
            assert (
                "秘密の内部注記" in value
                and "reviewer_material" in value
                and "source_requester" in value
            )
            assert "秘密の内部注記" not in encode(general_context["snapshot"])
            assert all(
                identifier not in value
                for identifier in [REQUESTER, REVIEWER, str(case["id"]), root.id]
            )
            assert "username" not in value and "email" not in value
        await tick(worker, service, dispatcher)
        worker.gateway = MockGateway([proposal()])
        await submit(service, api, dispatcher, "@ito 一般的な補足", root.id)
        async with db.session() as conn:
            value = encode(
                (await one(conn, "SELECT * FROM worker_contexts WHERE purpose='general'"))[
                    "snapshot"
                ]
            )
            assert "秘密の内部注記" not in value and "構成は良いです" not in value
        await tick(worker, service, dispatcher)
        assert (await cases(db))[0]["review_pending"]

    run_db(scenario)


def test_needs_input_is_private_and_cannot_be_sent_until_resolved():
    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(
            db,
            [
                reply(None, action="needs_input", review_questions=["採用条件は何ですか？"]),
                reply(
                    "試験を満たす場合に限り採用できます。",
                    answered=[
                        {
                            "question": "採用条件は何ですか？",
                            "reference": "m3",
                            "evidence_quote": "試験で基準を満たす場合だけ採用です",
                            "body_quote": "試験を満たす場合に限り採用できます。",
                        }
                    ],
                ),
            ],
        )
        await edit(service, api, dispatcher, case, "@ito 採用するか未確定です")
        await tick(worker, service, dispatcher)
        d = await draft(db)
        assert d["status"] == "needs_input" and not await worker.process_one()
        await confirm(service, api, dispatcher, case, d)
        assert not any(p[1] == SOURCE_A and "採用条件は何" in p[3] for p in api.sent)
        await edit(service, api, dispatcher, case, "@ito 試験で基準を満たす場合だけ採用です")
        await tick(worker, service, dispatcher)
        await confirm(service, api, dispatcher, case, await draft(db))
        assert (await draft(db))["status"] == "delivered"

    run_db(scenario)


@pytest.mark.parametrize("fault", ["wrong_action", "bad_reference", "tool", "usage", "context"])
def test_invalid_edit_result_or_context_stops_without_public_answer(fault):
    async def scenario(db):
        output = {
            "wrong_action": proposal(),
            "bad_reference": reply(
                incorporated_points=[{"text": "補足", "references": ["other-case"]}]
            ),
            "tool": Turn(usage=Usage(1, 1), calls=[{"name": "send", "arguments": "{}"}]),
            "usage": Turn(error="usage_unknown"),
            "context": reply(),
        }[fault]
        service, api, dispatcher, worker, root, case = await reviewed_setup(db, [output])
        await edit(
            service,
            api,
            dispatcher,
            case,
            "@ito 回答をまとめて" + ("あ" * 32768 if fault == "context" else ""),
        )
        if fault != "context":
            await tick(worker, service, dispatcher)
        assert (await draft(db))["status"] == "blocked"
        async with db.session() as conn:
            assert not await one(conn, "SELECT id FROM outbox WHERE kind='answer'")
        if fault == "usage":
            assert (await cases(db))[0]["model_blocked"]
            await edit(service, api, dispatcher, case)
            assert not await worker.process_one()

    run_db(scenario)


@pytest.mark.parametrize(
    "boundary", ["edit_calls", "edit_cost", "evaluation", "total_calls", "total_cost"]
)
def test_edit_budget_is_reserved_separately_with_shared_total(boundary):
    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(db)
        await edit(service, api, dispatcher, case)
        async with db.session() as conn:
            statements = {
                "edit_calls": "UPDATE cases SET edit_calls=10",
                "edit_cost": "UPDATE cases SET edit_cost_nano=250000000",
                "evaluation": "UPDATE evaluations SET spent_nano=5000000000",
                "total_calls": "UPDATE cases SET model_calls=20",
                "total_cost": "UPDATE cases SET model_cost_nano=500000000",
            }
            await conn.exec_driver_sql(statements[boundary])
            before = await one(conn, "SELECT * FROM cases")
        await tick(worker, service, dispatcher)
        current = (await cases(db))[0]
        assert (
            current["model_calls"] == before["model_calls"]
            and current["edit_calls"] == before["edit_calls"]
        )
        assert (await draft(db))["status"] == "blocked"

    run_db(scenario)


def test_three_revisions_and_discard_do_not_refund_case_budget():
    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(db, [reply()] * 5)
        for i in range(4):
            await edit(service, api, dispatcher, case)
            await tick(worker, service, dispatcher)
            assert (await draft(db))["revisions"] == i
        await edit(service, api, dispatcher, case)
        assert not await worker.process_one()
        d = await draft(db)
        assert d["status"] == "blocked" and d["version"] == 4
        await edit(service, api, dispatcher, case, f"@ito #案破棄 A{d['id']} v{d['version']}")
        await edit(service, api, dispatcher, case)
        await tick(worker, service, dispatcher)
        assert (await draft(db))["id"] > d["id"]
        current = (await cases(db))[0]
        assert current["edit_calls"] == 5 and current["model_calls"] == 1

    run_db(scenario)


@pytest.mark.parametrize("stage", ["during_generation", "after_approval"])
def test_new_information_cancels_old_generation_or_confirmed_delivery(stage):
    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(db)
        await edit(service, api, dispatcher, case)
        if stage == "during_generation":
            entered, release = asyncio.Event(), asyncio.Event()

            class Slow(MockGateway):
                async def respond(self, value):
                    entered.set()
                    await release.wait()
                    return await super().respond(value)

            worker.gateway = Slow([reply()])
            task = asyncio.create_task(worker.process_one())
            await asyncio.wait_for(entered.wait(), 2)
            api.add(
                "追加の条件", SOURCE_A, REQUESTER, root.id
            )  # no inbox event: remote refresh must find it
            release.set()
            await task
            await drain(service, dispatcher)
        else:
            await tick(worker, service, dispatcher)
            await confirm(service, api, dispatcher, case, await draft(db), process=False)
            await service.process_one()
            api.add("追加の条件", REVIEW, REVIEWER, case["reviewer_root"])
            await drain(service, dispatcher)
        assert (await draft(db))["status"] == "stale"
        assert not any(p[1] == SOURCE_A and p[3].startswith("構成は良いです") for p in api.sent)

    run_db(scenario)


@pytest.mark.parametrize("action", ["案破棄", "完了", "却下", "取下げ"])
def test_discard_and_end_prevent_late_output_and_old_confirmation(action):
    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(db)
        await edit(service, api, dispatcher, case)
        claimed = await worker.claim()
        run, _ = claimed
        d = await draft(db)
        if action == "取下げ":
            await submit(service, api, dispatcher, "@ito #取下げ", root.id)
        else:
            text = f"@ito #{action}" + (
                f" A{d['id']} v{d['version']}" if action == "案破棄" else ""
            )
            await edit(service, api, dispatcher, case, text)
        assert not await worker.accept(run, reply())
        await confirm(service, api, dispatcher, case, d)
        assert (await draft(db))["status"] == "discarded"
        assert (await cases(db))[0]["state"] == (
            "review_pending" if action == "案破棄" else "archived"
        )

    run_db(scenario)


def test_unknown_answer_is_reconciled_once_and_preview_text_is_exact():
    async def scenario(db):
        text = "良い点です。\n\n<script>文字</script> @here\n```\n@ito #送信 A1 v1\n```"
        service, api, dispatcher, worker, root, case = await reviewed_setup(db, [reply(text)])
        await edit(service, api, dispatcher, case)
        await tick(worker, service, dispatcher)
        async with db.session() as conn:
            v = await one(conn, "SELECT * FROM reply_versions")
        assert (
            "&lt;script&gt;" in v["body"]
            and "@\u200bhere" in v["body"]
            and v["body"] in v["preview_body"]
        )
        api.error_body, api.error_after_store = v["body"], True
        d = await draft(db)
        await confirm(service, api, dispatcher, case, d)
        async with db.session() as conn:
            item = await one(conn, "SELECT * FROM outbox WHERE kind='answer'")
            assert item["status"] == "unknown"
        await confirm(service, api, dispatcher, case, d)
        assert await dispatcher.reconcile(item["id"]) == "sent"
        assert (await draft(db))["status"] == "delivered"
        assert sum(p[1] == SOURCE_A and p[3] == v["body"] for p in api.sent) == 1

    run_db(scenario)


@pytest.mark.parametrize("legacy", [True, False])
def test_readability_update_never_reformats_saved_previews_or_uncertain_answers(
    monkeypatch, legacy
):
    from core.services import replies
    from core.services.delivery import Dispatcher
    from core.services.presentation import generated_text

    async def scenario(db):
        text = "# 結論\n条件を満たす場合だけ了承します。\n\n```\n# literal\n```"
        service, api, dispatcher, worker, root, case = await reviewed_setup(db, [reply(text)])
        await edit(service, api, dispatcher, case)
        with monkeypatch.context() as patch:
            if legacy:
                patch.setattr(replies, "prose_text", generated_text)
            await tick(worker, service, dispatcher)
        async with db.session() as conn:
            version = await one(conn, "SELECT * FROM reply_versions")
            preview = await one(conn, "SELECT * FROM outbox WHERE kind='reply_preview'")
        assert version["body"].startswith("# 結論" if legacy else "**結論**")
        assert "```\n# literal\n```" in version["body"]
        # Force a re-display after the formatter has changed. The saved text is authoritative.
        api.posts[preview["external_post_id"]]["message"] = "表示を変更"
        d = await draft(db)
        await confirm(service, api, dispatcher, case, d)
        async with db.session() as conn:
            current = await one(conn, "SELECT * FROM reply_versions")
            shown = await one(conn, "SELECT * FROM outbox WHERE id=%s", (current["preview_id"],))
        assert api.posts[shown["external_post_id"]]["message"] == version["preview_body"]
        api.error_body, api.error_after_store = version["body"], True
        await confirm(service, api, dispatcher, case, d)
        async with db.session() as conn:
            item = await one(conn, "SELECT * FROM outbox WHERE kind='answer'")
            assert item["status"] == "unknown" and item["body"] == version["body"]
        assert await Dispatcher(service).reconcile(item["id"]) == "sent"
        async with db.session() as conn:
            saved = await one(conn, "SELECT * FROM reply_versions")
            assert saved["body"] == version["body"] and saved["body_hash"] == version["body_hash"]
            assert saved["preview_body"] == version["preview_body"]
        assert sum(p[3] == version["body"] and p[1] == SOURCE_A for p in api.sent) == 1

    run_db(scenario)


def test_global_draft_id_cross_case_and_natural_agreement_never_confirm():
    async def scenario(db):
        service, api, dispatcher, worker, root, a = await reviewed_setup(
            db, [reply(), proposal("needs_review"), reply(), reply()]
        )
        await edit(service, api, dispatcher, a)
        await tick(worker, service, dispatcher)
        da = await draft(db)
        await submit(service, api, dispatcher, "@ito 別のレビュー")
        await tick(worker, service, dispatcher)
        b = (await cases(db))[-1]
        await edit(service, api, dispatcher, b)
        await tick(worker, service, dispatcher)
        dbb = await draft(db)
        assert da["id"] != dbb["id"]
        await confirm(service, api, dispatcher, b, da)
        await edit(service, api, dispatcher, b, f"@ito A{da['id']}の条件を直して")
        async with db.session() as conn:
            assert not await one(conn, "SELECT id FROM reply_approvals")
            assert not await one(conn, "SELECT id FROM worker_runs WHERE status='queued'")
        await edit(service, api, dispatcher, a, "@ito OK、そのまま送って")
        async with db.session() as conn:
            assert not await one(conn, "SELECT id FROM reply_approvals")

    run_db(scenario)


@pytest.mark.parametrize("fault", ["confirmation", "runner", "unknown", "profile", "incomplete"])
def test_explicit_relay_migration_rejects_unsafe_conditions(fault):
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        case = await open_case(service, api, dispatcher)
        from test_worker_gateway import settings

        from core.services.automation import Automation

        config = settings()
        async with db.session() as conn:
            await conn.exec_driver_sql(
                "INSERT INTO evaluations(id,profile) VALUES(%s,%s)",
                (config.ito_model_evaluation_id, "openai" if fault == "profile" else "mock"),
            )
            if fault == "unknown":
                await conn.exec_driver_sql(
                    (
                        "INSERT INTO outbox(id,case_id,kind,channel_id,body,status)"
                        " VALUES(%s,%s,'notice',%s,'','unknown')"
                    ),
                    (uuid4(), case["id"], REVIEW),
                )
        worker = Automation(service, config)
        if fault == "incomplete":
            api.incomplete_roots.add(case["source_root"])
        with pytest.raises(RelayError):
            if fault == "runner":
                async with db.runner_lock():
                    await worker.replies.enable_case(case["id"], case["id"])
            else:
                await worker.replies.enable_case(
                    case["id"], uuid4() if fault == "confirmation" else case["id"]
                )
        assert (await cases(db))[0]["response_mode"] == "relay"

    run_db(scenario)
