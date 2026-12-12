from core.crud import queue
from core.crud.database import all_rows, one
from core.infra.config import RelayError
from core.infra.mattermost import ApiError
from core.schemas.posts import Post
from core.services.presentation import has_source_citation


class Dispatcher:
    def __init__(self, service):
        self.service = service
        self.db, self.api = service.db, service.api

    async def dispatch_one(self):
        async with self.db.session() as conn:
            candidates = await queue.ready_deliveries(conn)
        for row in candidates:
            if await self.dispatch(row["id"], row["case_id"]):
                return True
        return False

    async def dispatch(self, delivery_id, case_id):
        run = None
        replies = getattr(self.service, "replies", None)
        preview_valid = await replies.refresh_delivery(delivery_id) if replies else False
        async with self.db.session() as conn:
            run = await one(
                conn,
                "SELECT r.* FROM worker_runs r JOIN outbox o ON o.worker_run_id=r.id WHERE o.id=%s",
                (delivery_id,),
            )
        if run and self.service.automation:
            await self.service.automation.refresh(run)
        # Lock order is case -> outbox in every writer, including lifecycle commands.
        async with self.db.session() as conn:
            from core.services.retention import lock_delivery_roots

            await lock_delivery_roots(conn, case_id, run, delivery_id)
            case = (
                await one(conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (case_id,))
                if case_id
                else None
            )
            item = await one(conn, "SELECT * FROM outbox WHERE id=%s FOR UPDATE", (delivery_id,))
            if not item or item["status"] not in {"ready", "retry_wait"}:
                return False
            if item["channel_id"] not in self.service.channel_ids:
                await self.cancel(conn, item, "channel_out_of_scope")
                return True
            if case:
                if item["kind"] == "answer" and (
                    not item["reply_approval_id"]
                    or not replies
                    or not preview_valid
                    or not await replies.delivery_current(conn, case, item)
                ):
                    await self.cancel(conn, item, "reply_confirmation_stale")
                    await self.service.change_state(
                        conn, case, "review_pending", "reviewer", "回答案を再作成・再確認"
                    )
                    if replies:
                        await replies.invalidate(conn, case, "delivery_context_changed")
                        await replies.notice(
                            conn,
                            case,
                            "入力または確認用表示を確認できないため配送を止めました。新しい回答案を依頼し、再確認してください。",
                        )
                    return True
                if item["worker_run_id"]:
                    if (
                        not self.service.automation
                        or not run
                        or not await self.service.automation.fresh(conn, case, run)
                    ):
                        await self.cancel(conn, item, "stale_execution")
                        return True
                if (
                    case.get("source_contract_version")
                    and item["kind"] in {"bot_question", "bot_answer"}
                    and has_source_citation(item["body"])
                ):
                    # Queued before the requester/reviewer presentation was separated.
                    await self.cancel(conn, item, "citation_in_body")
                    await self.failed_bot_delivery(conn, item, case)
                    return True
                if item["depends_on"]:
                    dependency = await one(
                        conn, "SELECT status FROM outbox WHERE id=%s", (item["depends_on"],)
                    )
                    if not dependency or dependency["status"] not in {"sent", "failed", "canceled"}:
                        return False
                    if dependency["status"] != "sent" and item["reason"] != "partial_failed":
                        item["body"] = "一般説明は配送できませんでした。\n" + item["body"]
                        await conn.exec_driver_sql(
                            "UPDATE outbox SET body=%s,reason='partial_failed' WHERE id=%s",
                            (item["body"], item["id"]),
                        )
                if (
                    case["response_mode"] == "model"
                    and case["state"] == "archived"
                    and item["kind"] != "notice"
                ):
                    await self.cancel(conn, item, "archived")
                    return True
                # New information invalidates answers, but every accepted request
                # still needs to reach the reviewer. Archiving cancels both kinds.
                if (item["kind"] in {"answer", "request"} and case["state"] == "archived") or (
                    item["kind"] == "answer" and item["epoch"] != case["epoch"]
                ):
                    await self.cancel(conn, item, "stale_case")
                    return True
                if item["kind"] != "notice":
                    channels = await all_rows(
                        conn,
                        "SELECT * FROM channel_sync WHERE channel_id IN (%s,%s)",
                        (case["source_channel"], case["reviewer_channel"]),
                    )
                    if (
                        not case["context_complete"]
                        or len(channels) != 2
                        or not all(c["active"] and c["complete"] for c in channels)
                    ):
                        return False
                if item["channel_id"] == case["reviewer_channel"] and item["kind"] != "review_root":
                    if not case["reviewer_root"]:
                        return False
                    item["root_id"] = case["reviewer_root"]
                    await conn.exec_driver_sql(
                        "UPDATE outbox SET root_id=%s WHERE id=%s", (item["root_id"], delivery_id)
                    )
                if item["kind"] == "review_root" and case["state"] == "archived":
                    item["body"] = f"案件 {case['id']} はアーカイブ済みです。"
                    await conn.exec_driver_sql(
                        "UPDATE outbox SET body=%s,source_post_id=NULL WHERE id=%s",
                        (item["body"], delivery_id),
                    )
                    item["source_post_id"] = None
            await conn.exec_driver_sql(
                "UPDATE outbox SET status='sending',attempts=attempts+1 WHERE id=%s", (delivery_id,)
            )
        # The sending marker commits before the external effect. A crash is
        # reconciled, never retried blindly.
        async with self.db.session() as conn:
            await lock_delivery_roots(conn, case_id, run, delivery_id)
            case = (
                await one(conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (case_id,))
                if case_id
                else None
            )
            item = await one(conn, "SELECT * FROM outbox WHERE id=%s FOR UPDATE", (delivery_id,))
            if not item or item["status"] != "sending":
                return False
            if item["reply_approval_id"] and (
                not replies or not await replies.delivery_current(conn, case, item)
            ):
                await self.cancel(conn, item, "reply_confirmation_stale")
                return True
            if item["worker_run_id"] and (
                not run
                or not self.service.automation
                or not await self.service.automation.fresh(conn, case, run)
            ):
                await self.cancel(conn, item, "stale_execution")
                return True
            try:
                await self.api.membership(item["channel_id"], self.service.bot_id)
                await self.api.channel(item["channel_id"])
                if item["source_post_id"]:
                    source = Post.from_dict(await self.api.post(item["source_post_id"]))
                    await self.api.membership(source.channel_id, source.user_id)
                    saved = await one(
                        conn, "SELECT * FROM case_posts WHERE post_id=%s", (source.id,)
                    )
                    if (
                        not saved
                        or source.delete_at
                        or source.edit_at != item["source_revision"]
                        or source.channel_id != saved["channel_id"]
                        or source.root != saved["root_id"]
                        or source.user_id != saved["user_id"]
                    ):
                        await self.cancel(conn, item, "instruction_changed")
                        if case and item["kind"] == "answer":
                            await self.service.change_state(
                                conn,
                                case,
                                "review_pending",
                                "reviewer",
                                "指示が変わったため、新しい投稿で #送信",
                            )
                            await self.service.notify_both(
                                conn,
                                case,
                                "未送信の指示が編集・削除されたため配送を止めました。新し"
                                "い投稿で指示してください。",
                            )
                        return True
            except ApiError as exc:
                if exc.code == "404" and item["source_post_id"]:
                    await self.cancel(conn, item, "source_unavailable")
                    if case and item["kind"] == "answer":
                        await self.service.change_state(
                            conn,
                            case,
                            "review_pending",
                            "reviewer",
                            "元の指示を確認し、新しい投稿で #送信",
                        )
                        await self.service.notify_both(
                            conn,
                            case,
                            "元の指示を確認できないため配送を止めました。新しい投稿で指示してください。",
                        )
                else:
                    # All these calls are GETs: the POST hasn't started.
                    await self.fail(conn, item, case, exc, posted=False)
                return True
            try:
                result = await self.api.send(
                    item["id"], item["channel_id"], item["root_id"], item["body"]
                )
            except ApiError as exc:
                await self.fail(conn, item, case, exc, posted=True)
                return True
            if not self.matches(item, result):
                await self.fail(
                    conn, item, case, ApiError("invalid_response", unknown=True), posted=True
                )
            else:
                await self.mark_sent(conn, item, case, result)
        return True

    def matches(self, item, post):
        return (
            bool(post.get("id"))
            and post.get("channel_id") == item["channel_id"]
            and post.get("root_id", "") == (item["root_id"] or "")
            and post.get("user_id") == self.service.bot_id
            and post.get("props", {}).get("ito_delivery_id") == str(item["id"])
        )

    async def stop_reply(self, conn, item, state, reason):
        if item.get("reply_approval_id"):
            await conn.exec_driver_sql(
                "UPDATE reply_drafts d SET status=%s,reason=%s FROM reply_approvals a "
                "WHERE a.id=%s AND d.id=a.draft_id AND d.version=a.version "
                "AND d.status='delivery_pending'",
                (state, reason, item["reply_approval_id"]),
            )

    async def cancel(self, conn, item, reason):
        await self.stop_reply(conn, item, "stale", reason)
        await conn.exec_driver_sql(
            "UPDATE outbox SET status='canceled',body='',reason=%s WHERE id=%s",
            (reason, item["id"]),
        )

    async def fail(self, conn, item, case, error, *, posted):
        if posted and error.unknown:
            status = "unknown"
        elif error.retryable and item["attempts"] < 3:
            status = "retry_wait"
        else:
            status = "failed"
        delay = min(60, max(error.delay, 2 ** max(0, item["attempts"] - 1)))
        await conn.exec_driver_sql(
            "UPDATE outbox SET status=%s,reason=%s,available_at=now()+(%s * interval '1 "
            "second') WHERE id=%s",
            (status, error.code, delay, item["id"]),
        )
        if case and error.code in {"401", "403", "404"}:
            await conn.exec_driver_sql(
                "UPDATE cases SET context_complete=false WHERE id=%s", (case["id"],)
            )
            case["context_complete"] = False
        if case and status == "unknown":
            await self.service.change_state(
                conn, case, "delivery_blocked", "reviewer", "READMEの配送照合手順を確認"
            )
        elif case and item["kind"] == "answer" and status == "failed":
            await self.stop_reply(conn, item, "blocked", "delivery_failed")
            await self.service.change_state(
                conn, case, "review_pending", "reviewer", "配送失敗を確認し、新しい回答案を依頼"
            )
        elif case and item["kind"] in {"bot_answer", "bot_question"} and status == "failed":
            await self.failed_bot_delivery(conn, item, case)

    async def failed_bot_delivery(self, conn, item, case):
        if case["review_pending"] or not self.service.automation:
            return
        run = await one(conn, "SELECT * FROM worker_runs WHERE id=%s", (item["worker_run_id"],))
        if run:
            saved = await one(
                conn, "SELECT * FROM case_posts WHERE post_id=%s", (run["trigger_post_id"],)
            )
            source = Post(
                id=saved["post_id"],
                channel_id=saved["channel_id"],
                root_id=saved["root_id"],
                user_id=saved["user_id"],
                message=saved["message"],
                create_at=saved["create_ms"],
            )
            await self.service.automation.handoff(
                conn,
                case,
                source,
                "ITOの回答を配送できませんでした。確認をお願いします。",
                run=run,
            )

    async def mark_sent(self, conn, item, case, post):
        await conn.exec_driver_sql(
            "UPDATE outbox SET status='sent',external_post_id=%s,reason='' WHERE id=%s",
            (post["id"], item["id"]),
        )
        if not case:
            return
        if item["kind"] == "review_root":
            await conn.exec_driver_sql(
                "UPDATE cases SET reviewer_root=%s WHERE id=%s", (post["id"], case["id"])
            )
            case["reviewer_root"] = post["id"]
        elif item["kind"] == "answer":
            if item["reply_approval_id"]:
                await conn.exec_driver_sql(
                    (
                        "UPDATE reply_drafts SET status='delivered' WHERE id=(SELEC"
                        "T draft_id FROM reply_approvals WHERE id=%s)"
                    ),
                    (item["reply_approval_id"],),
                )
            await conn.exec_driver_sql(
                "UPDATE cases SET review_pending=false WHERE id=%s", (case["id"],)
            )
            case["review_pending"] = False
            await self.service.change_state(
                conn, case, "answered", "requester", "内容確認・必要ならメンションで補足"
            )
            if self.service.automation:
                try:
                    async with conn.begin_nested():
                        await self.service.automation.perspectives.delivered(
                            conn, case, dict(item, external_post_id=post["id"])
                        )
                except Exception:
                    # The durable sent approval is independently reconciled into an event.
                    # Never turn a successful reply into an unknown delivery for extraction.
                    pass
            await self.service.queue(
                conn,
                case,
                "notice",
                case["reviewer_channel"],
                case["reviewer_root"],
                f"案件 {case['id']} の回答を元スレッドへ配送しました。案件は未アーカイブです。",
            )
        elif item["kind"] in {"bot_answer", "bot_question"}:
            if case["review_pending"]:
                await self.service.change_state(
                    conn, case, "review_pending", "reviewer", "担当者の判断を待つ"
                )
            else:
                question = item["kind"] == "bot_question"
                await self.service.change_state(
                    conn,
                    case,
                    "awaiting_user" if question else "answered",
                    "requester",
                    "追加確認への返答" if question else "内容確認・必要ならメンションで補足",
                )
        elif case["state"] == "delivery_blocked":
            remaining = await one(
                conn,
                "SELECT id FROM outbox WHERE case_id=%s AND status IN "
                "('unknown','sending') LIMIT 1",
                (case["id"],),
            )
            if not remaining:
                await self.service.change_state(
                    conn,
                    case,
                    "review_pending",
                    "reviewer",
                    "照合が完了しました。状況を確認してください。",
                )
        await self.service.save_context(conn, case, Post.from_dict(post))

    async def reconcile(self, delivery_id):
        async with self.db.session() as conn:
            item = await one(conn, "SELECT case_id FROM outbox WHERE id=%s", (delivery_id,))
        if not item:
            raise RelayError("指定した配送が存在しません。")
        async with self.db.session() as conn:
            case = (
                await one(conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (item["case_id"],))
                if item["case_id"]
                else None
            )
            item = await one(conn, "SELECT * FROM outbox WHERE id=%s FOR UPDATE", (delivery_id,))
            if item["status"] != "unknown":
                return item["status"]
            found = await self.api.lookup_delivery(
                item["id"], self.service.bot_id, item["channel_id"], item["root_id"]
            )
            if found and self.matches(item, found):
                await self.mark_sent(conn, item, case, found)
                return "sent"
            return "unknown"

    async def resolve_not_sent(self, delivery_id, confirm_id, reason):
        if delivery_id != confirm_id or reason not in {
            "server_confirmed",
            "administrator_confirmed",
        }:
            raise RelayError("配送IDの確認と、未送信を確認した理由コードが必要です。")
        async with self.db.runner_lock(), self.db.session() as conn:
            initial = await one(conn, "SELECT case_id FROM outbox WHERE id=%s", (delivery_id,))
            if not initial:
                raise RelayError("指定した配送が存在しません。")
            case = (
                await one(conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (initial["case_id"],))
                if initial["case_id"]
                else None
            )
            item = await one(conn, "SELECT * FROM outbox WHERE id=%s FOR UPDATE", (delivery_id,))
            if item["status"] != "unknown":
                raise RelayError("結果不明の配送だけを解除できます。")
            await conn.exec_driver_sql(
                "UPDATE outbox SET status='failed',reason=%s WHERE id=%s", (reason, delivery_id)
            )
            await self.stop_reply(conn, item, "blocked", "delivery_not_sent")
            if case and item["kind"] in {"bot_answer", "bot_question"}:
                await self.failed_bot_delivery(conn, item, case)
            if case:
                remaining = await self.service.pending_unknown(conn, case)
                if not remaining:
                    await self.service.change_state(
                        conn,
                        case,
                        "review_pending",
                        "reviewer",
                        "未送信を確認しました。新しい投稿で指示してください。",
                    )
