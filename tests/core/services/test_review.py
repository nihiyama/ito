import pytest

from core.crud.database import all_rows, one
from core.infra.config import RelayError
from core.schemas.posts import Post
from tests.support.database import run_db
from tests.support.mattermost import (
    ITO,
    OTHER,
    REQUESTER,
    REVIEW,
    REVIEWER,
    SOURCE_A,
    cases,
    confirmation,
    drain,
    open_case,
    setup,
)


def test_startup_rejects_wrong_reviewer_and_bot_roles():
    async def scenario(db):
        service, api, _ = await setup(db)
        service.reviewer_id = ITO
        with pytest.raises(RelayError, match="担当者"):
            await service.validate()
        service.reviewer_id = REVIEWER
        api.users[ITO]["roles"] = "system_admin"
        with pytest.raises(RelayError, match="非管理者"):
            await service.validate()
        api.users[ITO]["roles"] = "system_user"
        api.channel_data[REVIEW]["type"] = "D"
        with pytest.raises(RelayError, match="通常チャンネル"):
            await service.validate()

    run_db(scenario)


def test_wrong_bot_account_is_rejected():
    async def scenario(db):
        service, _, _ = await setup(db)
        service.bot_username = "not-ito"
        with pytest.raises(RelayError, match="MATTERMOST_BOT_USERNAME"):
            await service.validate()

    run_db(scenario)


@pytest.mark.parametrize("unavailable", [False, True])
def test_author_identity_in_relay_and_replay(unavailable):
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        api.users[REQUESTER]["nickname"] = "架空の質問者"
        api.users[OTHER]["nickname"] = "架空の関係者"
        api.profile_unavailable = unavailable
        post = api.add("@ito 原文は**加工しない**")
        await service.ingest(post, live=True)
        await service.process_one()
        assert api.profile_reads == [REQUESTER]
        # Dispatch uses the persisted label, even if the profile changes meanwhile.
        api.users[REQUESTER]["nickname"] = "変更後の名前"
        await drain(service, dispatcher)
        case = (await cases(db))[0]
        texts = [p["message"] for p in api.posts.values() if p["user_id"] == ITO]
        label = f"名前取得不可（ID: {REQUESTER}）" if unavailable else "架空の質問者（requester）"
        assert sum(label in text for text in texts) == 2
        assert any(text.endswith("\n\n" + post.message) for text in texts)
        followup = api.add("@ito 関係者の補足", SOURCE_A, OTHER, post.id)
        await service.ingest(followup, live=True)
        await drain(service, dispatcher)
        assert api.profile_reads == [REQUESTER, OTHER]
        text = next(
            p["message"]
            for p in api.posts.values()
            if p["user_id"] == ITO and p["message"].endswith("\n\n" + followup.message)
        )
        assert (f"名前取得不可（ID: {OTHER}）" if unavailable else "架空の関係者（other）") in text
        assert (await cases(db))[0]["requester_id"] == REQUESTER
        count = len(api.sent)
        await service.ingest(post, live=True)
        await service.ingest(followup, live=True)
        await drain(service, dispatcher)
        assert len(api.sent) == count and api.profile_reads == [REQUESTER, OTHER]
        assert (await cases(db))[0]["id"] == case["id"]

    run_db(scenario)


@pytest.mark.parametrize("reviewer_side", [False, True])
@pytest.mark.parametrize("has_case", [False, True])
def test_side_specific_notices(reviewer_side, has_case):
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        case = await open_case(service, api, dispatcher) if has_case else None
        channel = REVIEW if reviewer_side else SOURCE_A
        root = (case["reviewer_root"] if reviewer_side else case["source_root"]) if case else ""
        forbidden = (
            ["#取下", "#取り下げ"] if reviewer_side else ["#送信", "#完了", "#却下", "#再開"]
        )
        for message in [
            "@ito #不明",
            "@ito #状況 #状況",
            "@ito #送信",
            "@ito",
            "@ito #取下げ",
            "@ito #状況",
        ]:
            start = len(api.sent)
            post = api.add(message, channel, OTHER, root)
            await service.ingest(post, live=True)
            await drain(service, dispatcher)
            notices = api.sent[start:]
            assert notices
            for _, target, _, text in notices:
                assert target == channel
                assert not any(tag in text for tag in forbidden)
            if case:
                assert (await cases(db))[0]["version"] == case["version"]
            else:
                assert not await cases(db)

    run_db(scenario)


def test_status_preserves_database_progress_with_side_specific_next_actions():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        case = await open_case(service, api, dispatcher)
        states = [
            ("review_pending", "reviewer", "確認・レビュー・送信指示", "担当者待ち"),
            ("review_pending", "reviewer", "指示が変わったため、新しい投稿で #送信", "担当者待ち"),
            ("review_pending", "reviewer", "配送失敗の理由を確認し、新しい #送信", "担当者待ち"),
            (
                "review_pending",
                "reviewer",
                "照合が完了しました。状況を確認してください。",
                "担当者待ち",
            ),
            ("reply_pending", "bot", "回答の配送", "送信待ち"),
            ("answered", "requester", "内容確認・必要ならメンションで補足", "回答済み"),
            ("delivery_blocked", "reviewer", "READMEの配送照合手順を確認", "照合待ち"),
            ("archived", "none", "必要なら担当者が #再開", "アーカイブ"),
        ]
        async with db.session() as conn:
            delivery_id = await service.queue(
                conn, case, "answer", SOURCE_A, case["source_root"], "架空回答"
            )
            for state, waiting, action, label in states:
                current = await one(
                    conn,
                    "UPDATE cases SET state=%s,waiting=%s,next_action=%s WHERE id=%s RETURNING *",
                    (state, waiting, action, case["id"]),
                )
                for delivery in [
                    "ready",
                    "sending",
                    "sent",
                    "retry_wait",
                    "failed",
                    "unknown",
                    "canceled",
                ]:
                    await conn.exec_driver_sql(
                        "UPDATE outbox SET status=%s WHERE id=%s", (delivery, delivery_id)
                    )
                    source = await service.status_text(conn, current, reviewer_side=False)
                    review = await service.status_text(conn, current, reviewer_side=True)
                    assert f"状態: {label}" in review
                    assert "担当者待ち" not in source and "囲み本文" not in source
                    assert "配送:" in review and "次の行動:" in source
                    assert not any(tag in source for tag in ["#送信", "#完了", "#却下", "#再開"])
                    assert "#取下" not in review
                    if state == "archived":
                        assert "担当者へ再開を依頼" in source and "@ito #再開" in review
                    if "指示が変わった" in action:
                        assert "指示が変更" in review
                    if "配送失敗" in action:
                        assert "配送失敗" in source and "配送失敗" in review
                assert await one(conn, "SELECT * FROM cases WHERE id=%s", (case["id"],)) == current

    run_db(scenario)


def test_reviewer_lifecycle_on_source_side_remains_authorized():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        case = await open_case(service, api, dispatcher)
        for tag, expected in [
            ("完了", "archived"),
            ("再開", "review_pending"),
            ("却下", "archived"),
        ]:
            await service.ingest(
                api.add(f"@ito #{tag}", SOURCE_A, REVIEWER, case["source_root"]), live=True
            )
            await drain(service, dispatcher)
            assert (await cases(db))[0]["state"] == expected
        for _, channel, _, text in api.sent:
            if channel == SOURCE_A:
                assert "#再開" not in text

    run_db(scenario)


def test_multiple_threads_replies_and_private_memos():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        a = await open_case(service, api, dispatcher)
        b = await open_case(service, api, dispatcher, SOURCE_A)
        assert a["id"] != b["id"] and a["reviewer_root"] != b["reviewer_root"]
        post = await confirmation(service, api, dispatcher, a, "良い点。留保と感謝。")
        await service.ingest(post, live=True)
        await drain(service, dispatcher)
        answer = [
            p
            for p in api.posts.values()
            if p["user_id"] == ITO and p["message"] == "良い点。留保と感謝。"
        ]
        assert len(answer) == 1
        assert answer[0]["channel_id"] == SOURCE_A and answer[0]["root_id"] == a["source_root"]
        assert next(c for c in await cases(db) if c["id"] == a["id"])["state"] == "answered"
        # Bot posts can contain mentions, but cannot recursively create requests.
        await service.ingest(Post.from_dict(answer[0]), live=True)
        await drain(service, dispatcher)
        assert len(await cases(db)) == 2

    run_db(scenario)


def test_followups_before_dispatch_preserve_all_request_originals():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        first = api.add("@ito まだ配送していない最初の架空依頼")
        posts = [first]
        await service.ingest(first, live=True)
        await service.process_one()
        for message in ["@ito 続けて送った架空補足1", "@ito 続けて送った架空補足2"]:
            post = api.add(message, root=first.id)
            posts.append(post)
            await service.ingest(post, live=True)
            await service.process_one()
        await drain(service, dispatcher)
        current = await cases(db)
        assert len(current) == 1
        case = current[0]
        originals = [sent for sent in api.sent if any(sent[3].endswith(p.message) for p in posts)]
        assert len(originals) == 3
        assert all(s[1] == REVIEW and s[2] == case["reviewer_root"] for s in originals)
        assert all(originals[i][3].endswith(posts[i].message) for i in range(3))
        async with db.session() as conn:
            states = await all_rows(conn, "SELECT status FROM outbox WHERE kind='request'")
        assert len(states) == 3 and all(row["status"] == "sent" for row in states)

    run_db(scenario)


def test_archive_and_reopen_do_not_revive_pending_request_originals():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        first = api.add("@ito 終了前の未配送の架空依頼")
        await service.ingest(first, live=True)
        await service.process_one()
        for tag in ["完了", "再開"]:
            await service.ingest(api.add("@ito #" + tag, user=REVIEWER, root=first.id), live=True)
            await service.process_one()
        followup = api.add("@ito 再開後の新しい架空補足", root=first.id)
        await service.ingest(followup, live=True)
        await service.process_one()
        await drain(service, dispatcher)
        assert len(await cases(db)) == 1
        assert not any(s[3].endswith(first.message) for s in api.sent)
        assert sum(s[3].endswith(followup.message) for s in api.sent) == 1

    run_db(scenario)


def test_passive_context_edits_deletion_and_late_mentions_do_not_act():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        case = await open_case(service, api, dispatcher)
        count = len(api.sent)
        note = api.add("非メンションの補足", root=case["source_root"])
        await service.ingest(note, live=True)
        await drain(service, dispatcher)
        assert len(api.sent) == count
        assert (await cases(db))[0]["version"] == case["version"]
        updated = dict(
            api.posts[note.id],
            message="@ito #完了",
            edit_at=note.create_at + 20,
            update_at=note.create_at + 20,
        )
        api.posts[note.id] = updated
        await service.ingest(Post.from_dict(updated), "post_edited")
        await drain(service, dispatcher)
        assert len(api.sent) == count and (await cases(db))[0]["state"] == "review_pending"
        updated.update(delete_at=note.create_at + 30, update_at=note.create_at + 30)
        await service.ingest(Post.from_dict(updated), "post_deleted")
        await drain(service, dispatcher)
        async with db.session() as conn:
            saved = await one(conn, "SELECT * FROM case_posts WHERE post_id=%s", (note.id,))
            assert saved["message"] == "" and saved["deleted"]
            assert not await all_rows(
                conn, "SELECT * FROM inbox WHERE processed AND payload<>'{}'::jsonb"
            )

    run_db(scenario)


def test_system_notifications_never_become_requests_or_lifecycle_commands():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        await service.ingest(api.add("@ito が参加しました", type="system_join_channel"), live=True)
        await drain(service, dispatcher)
        assert not await cases(db) and not api.sent
        case = await open_case(service, api, dispatcher)
        count = len(api.sent)
        await service.ingest(
            api.add("@ito #完了", user=REVIEWER, root=case["source_root"], type="system_custom"),
            live=True,
        )
        await drain(service, dispatcher)
        assert len(api.sent) == count and (await cases(db))[0]["version"] == case["version"]

    run_db(scenario)


@pytest.mark.parametrize("withdraw_tag", ["取り下げ", "取下げ", "取下"])
def test_authorization_archive_reopen_and_cancel_queued_answer(withdraw_tag):
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        case = await open_case(service, api, dispatcher)
        for action, user, channel, root in [
            ("#完了", OTHER, SOURCE_A, case["source_root"]),
            (f"#{withdraw_tag}", OTHER, SOURCE_A, case["source_root"]),
        ]:
            await service.ingest(api.add("@ito " + action, channel, user, root), live=True)
            await drain(service, dispatcher)
            assert (await cases(db))[0]["state"] == "review_pending"
        await service.ingest(
            await confirmation(service, api, dispatcher, case, "未送信回答"),
            live=True,
        )
        await service.process_one()
        await service.ingest(
            api.add("@ito #却下", REVIEW, REVIEWER, case["reviewer_root"]), live=True
        )
        await service.process_one()
        await drain(service, dispatcher)
        assert (await cases(db))[0]["state"] == "archived"
        assert not any(sent[3] == "未送信回答" for sent in api.sent)
        await service.ingest(api.add("@ito 追加です", root=case["source_root"]), live=True)
        await drain(service, dispatcher)
        assert (await cases(db))[0]["state"] == "archived"
        await service.ingest(
            api.add("@ito #再開", REVIEW, REVIEWER, case["reviewer_root"]), live=True
        )
        await drain(service, dispatcher)
        assert (await cases(db))[0]["state"] == "review_pending"
        assert not any(sent[3] == "未送信回答" for sent in api.sent)
        await service.ingest(
            api.add(f"@ito #{withdraw_tag}", SOURCE_A, REQUESTER, case["source_root"]), live=True
        )
        await drain(service, dispatcher)
        assert (await cases(db))[0]["end_reason"] == "withdraw"

    run_db(scenario)


@pytest.mark.parametrize("tag", ["取り下げ", "取下げ", "取下"])
@pytest.mark.parametrize("unknown", [False, True])
def test_withdrawal_aliases_share_delivery_and_location_constraints(tag, unknown):
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        case = await open_case(service, api, dispatcher)
        for message, channel, user, root in [
            (f"@ito #{tag}", REVIEW, REQUESTER, case["reviewer_root"]),
            (f"@ito #{tag}", SOURCE_A, OTHER, case["source_root"]),
            (f"#{tag}", SOURCE_A, REQUESTER, case["source_root"]),
        ]:
            count = len(api.sent)
            await service.ingest(api.add(message, channel, user, root), live=True)
            await drain(service, dispatcher)
            assert (await cases(db))[0]["version"] == case["version"]
            if not message.startswith("@ito"):
                assert len(api.sent) == count
        answer = await confirmation(service, api, dispatcher, case, "架空回答")
        await service.ingest(answer, live=True)
        await service.process_one()
        if unknown:
            api.error_body = "架空回答"
            await drain(service, dispatcher)
        withdrawal = api.add(f"@ito #{tag}", SOURCE_A, REQUESTER, case["source_root"])
        await service.ingest(withdrawal, live=True)
        await drain(service, dispatcher)
        current = (await cases(db))[0]
        async with db.session() as conn:
            item = await one(conn, "SELECT * FROM outbox WHERE kind='answer'")
        assert current["state"] == ("delivery_blocked" if unknown else "archived")
        assert current["end_reason"] == (None if unknown else "withdraw")
        assert item["status"] == ("unknown" if unknown else "canceled")
        count = len(api.sent)
        await service.ingest(withdrawal, live=True)
        await drain(service, dispatcher)
        assert len(api.sent) == count

    run_db(scenario)


def test_edited_pending_instruction_event_resets_waiting_state():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        case = await open_case(service, api, dispatcher)
        post = await confirmation(service, api, dispatcher, case, "キャンセル対象")
        await service.ingest(post, live=True)
        await service.process_one()
        api.posts[post.id].update(
            message="変更しました", edit_at=post.create_at + 10, update_at=post.create_at + 10
        )
        await service.ingest(Post.from_dict(api.posts[post.id]), "post_edited")
        await drain(service, dispatcher)
        assert (await cases(db))[0]["state"] == "review_pending"
        assert not any(sent[3] == "キャンセル対象" for sent in api.sent)

    run_db(scenario)


def test_deleted_pending_instruction_has_recovery_guidance_without_delete_event():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        case = await open_case(service, api, dispatcher)
        post = await confirmation(service, api, dispatcher, case, "削除する架空回答")
        await service.ingest(post, live=True)
        await service.process_one()
        api.posts[post.id]["delete_at"] = post.create_at + 10
        # The preflight GET sees 404 before a WebSocket deletion event arrives.
        await drain(service, dispatcher)
        assert not any(s[3] == "削除する架空回答" for s in api.sent)
        assert (await cases(db))[0]["state"] == "review_pending"
        assert any("新しい投稿で指示してください" in s[3] for s in api.sent)

    run_db(scenario)
