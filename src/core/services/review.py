import logging
import time
from uuid import uuid4

from psycopg.types.json import Jsonb

from core.crud import channels, queue
from core.crud.database import all_rows, one
from core.infra.config import RelayError
from core.infra.mattermost import ApiError
from core.schemas.posts import Post
from core.services.presentation import (
    author_label,
    bullet_list,
    generated_text,
    input_error,
    model_reason_text,
    next_action_text,
    operation_help,
    section,
)

logger = logging.getLogger("ito.relay")


def now_ms():
    return int(time.time() * 1000)


class ReviewService:
    def __init__(
        self,
        db,
        api,
        reviewer_channel,
        reviewer_id,
        *,
        review_channel,
        bot_username=None,
        public_url=None,
    ):
        self.db, self.api = db, api
        self.review_channel = review_channel
        self.bot_username = bot_username
        self.reviewer_channel, self.reviewer_id = reviewer_channel, reviewer_id
        self.bot_id, self.username = "", "ito"
        self.reviewer_username = ""
        self.public_url = public_url or (api.url if api else "")
        self.automation = None

    @property
    def channel_ids(self) -> set[str]:
        return {self.review_channel, self.reviewer_channel}

    async def validate(self):
        if not self.review_channel or not self.reviewer_channel or len(self.channel_ids) != 2:
            raise RelayError("レビュー専用とレビュアー専用に別々のチャンネルを指定してください。")
        await self.db.check_migrations()
        me = await self.api.me()
        if (
            not me.get("is_bot")
            or me.get("delete_at")
            or "system_admin" in me.get("roles", "").split()
        ):
            raise RelayError("ITOには有効な非管理者Botを設定してください。")
        self.bot_id, self.username = me["id"], me["username"]
        if self.bot_username and self.username != self.bot_username:
            raise RelayError("トークンと MATTERMOST_BOT_USERNAME が一致しません。")
        reviewer = await self.api.user(self.reviewer_id)
        if reviewer.get("delete_at") or reviewer.get("id") == self.bot_id:
            raise RelayError("担当者にはITO以外の有効なアカウントを設定してください。")
        self.reviewer_username = reviewer["username"]
        for channel_id in self.channel_ids:
            channel = await self.api.channel(channel_id)
            if channel.get("type") not in {"O", "P"} or channel.get("delete_at"):
                raise RelayError("有効な通常チャンネルを設定してください。")
            await self.api.membership(channel_id, self.bot_id)
        await self.api.membership(self.reviewer_channel, self.reviewer_id)
        if self.automation:
            await self.automation.validate()
        async with self.db.session() as conn:
            await channels.bind_route(
                conn,
                self.public_url,
                self.reviewer_channel,
                self.review_channel,
                self.bot_id,
                self.reviewer_id,
            )

    async def ensure_channel(self, channel_id, *, live_post=None):
        if channel_id not in self.channel_ids:
            return None
        async with self.db.session() as conn:
            existing = await channels.find_channel(conn, channel_id)
        if existing and existing["active"]:
            return existing
        channel = await self.api.channel(channel_id)
        if channel.get("type") not in {"O", "P"} or channel.get("delete_at"):
            return None
        await self.api.membership(channel_id, self.bot_id)
        baseline = now_ms()
        if live_post:
            baseline = min(baseline, live_post.create_at - 1)
        async with self.db.session() as conn:
            return await channels.activate(conn, channel_id, baseline)

    async def refresh_channels(self):
        joined = await self.api.channels(self.bot_id)
        active = {
            c["id"]
            for c in joined
            if c["id"] in self.channel_ids
            and c.get("type") in {"O", "P"}
            and not c.get("delete_at")
        }
        for channel_id in active:
            await self.ensure_channel(channel_id)
        async with self.db.session() as conn:
            await channels.deactivate_others(conn, active)
        if self.reviewer_channel not in active:
            raise RelayError("担当者専用チャンネルの参加状態を回復してください。")

    async def ingest(self, post, kind="posted", *, live=False):
        channel = await self.ensure_channel(post.channel_id, live_post=post if live else None)
        if not channel:
            return
        async with self.db.session() as conn:
            case = await self.db.case_for_thread(conn, post.channel_id, post.root)
            op = post.operation(self.username)
            if not case and (post.user_id == self.bot_id or op.action == "none"):
                return
            if not case and kind == "posted" and post.create_at <= channel["accept_after_ms"]:
                return
            if kind == "posted" and (post.edit_at or post.delete_at):
                kind = "post_deleted" if post.delete_at else "post_edited"
            key = post.id + (":posted" if kind == "posted" else f":{kind}:{post.revision}")
            await queue.receive(
                conn, key, post, kind, case["id"] if case else None, channel["context_after_ms"]
            )

    async def save_context(self, conn, case, post):
        if post.channel_id not in {case["source_channel"], case["reviewer_channel"]}:
            return
        expected_root = (
            case["source_root"]
            if post.channel_id == case["source_channel"]
            else case["reviewer_root"]
        )
        if post.root != expected_root or post.create_at <= case["context_floor_ms"]:
            return
        if self.automation:
            await self.automation.sources.invalidate_post(conn, case, post)
        if post.user_id == self.bot_id:
            # Private previews/notices are delivery records, never input material.
            if post.channel_id == case["reviewer_channel"]:
                return
            redacted = await one(
                conn,
                "SELECT id FROM outbox WHERE external_post_id=%s AND reason='input_redacted'",
                (post.id,),
            )
            if redacted:
                await conn.exec_driver_sql(
                    "UPDATE case_posts SET message='',file_ids='[]',deleted=true WHERE post_id=%s",
                    (post.id,),
                )
                return
        if self.automation and case["response_mode"] == "model":
            prior = await one(
                conn,
                "SELECT revision_ms,deleted,message,file_ids FROM case_posts WHERE post_id=%s",
                (post.id,),
            )
            if (
                prior
                and post.revision >= prior["revision_ms"]
                and (
                    ("" if post.delete_at else post.message) != prior["message"]
                    or ([] if post.delete_at else post.file_ids) != prior["file_ids"]
                    or bool(post.delete_at) != prior["deleted"]
                )
            ):
                await self.automation.invalidate(conn, case, "input_changed", changed_post=post.id)
        await conn.exec_driver_sql(
            "INSERT INTO case_posts(post_id,case_id,channel_id,root_id,user_id,message,cr"
            "eate_ms,revision_ms,deleted,file_ids) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT(post_id) DO UPDATE SET message=EXCLUDED.message,revision_ms=CASE "
            "WHEN case_posts.message IS DISTINCT FROM EXCLUDED.message OR "
            "case_posts.file_ids IS DISTINCT FROM EXCLUDED.file_ids OR "
            "case_posts.deleted IS DISTINCT FROM EXCLUDED.deleted THEN EXCLUDED.revision_ms "
            "ELSE case_posts.revision_ms END,deleted=EXCLUDED.deleted,"
            "file_ids=EXCLUDED.file_ids WHERE "
            "EXCLUDED.revision_ms>=case_posts.revision_ms",
            (
                post.id,
                case["id"],
                post.channel_id,
                post.root,
                post.user_id,
                "" if post.delete_at else post.message,
                post.create_at,
                post.revision,
                bool(post.delete_at),
                Jsonb([] if post.delete_at else post.file_ids),
            ),
        )

    async def hydrate(self, conn, case):
        complete = True
        for channel_id, root in [
            (case["source_channel"], case["source_root"]),
            (case["reviewer_channel"], case["reviewer_root"]),
        ]:
            if not root:
                continue
            try:
                posts, done = await self.api.thread(root)
                complete &= done
                if not done:
                    logger.warning("context_incomplete case=%s posts=%s", case["id"], len(posts))
                returned = set()
                for data in posts:
                    post = Post.from_dict(data)
                    if post.channel_id != channel_id or post.root != root:
                        logger.warning("context_route_mismatch case=%s", case["id"])
                        complete = False
                        continue
                    returned.add(post.id)
                    await self.save_context(conn, case, post)
                # Ordinary APIs may omit deleted posts. Confirm missing known posts individually.
                known = await all_rows(
                    conn,
                    "SELECT post_id FROM case_posts WHERE case_id=%s AND channel_id=%s "
                    "AND NOT deleted",
                    (case["id"], channel_id),
                )
                for row in known:
                    if row["post_id"] in returned:
                        continue
                    try:
                        post = Post.from_dict(await self.api.post(row["post_id"]))
                    except ApiError as exc:
                        if exc.code == "404":
                            if self.automation:
                                await self.automation.invalidate(
                                    conn, case, "input_changed", changed_post=row["post_id"]
                                )
                            await conn.exec_driver_sql(
                                "UPDATE case_posts SET message='',file_ids='[]',deleted=t"
                                "rue WHERE post_id=%s",
                                (row["post_id"],),
                            )
                        else:
                            logger.warning(
                                "context_post_pending case=%s code=%s", case["id"], exc.code
                            )
                            complete = False
                    else:
                        await self.save_context(conn, case, post)
            except ApiError as exc:
                logger.warning("context_pending case=%s code=%s", case["id"], exc.code)
                complete = False
        await conn.exec_driver_sql(
            "UPDATE cases SET context_complete=%s WHERE id=%s", (complete, case["id"])
        )
        case["context_complete"] = complete
        return complete

    async def queue(
        self, conn, case, kind, channel_id, root_id, body, *, source=None, run=None, depends_on=None
    ):
        if channel_id not in self.channel_ids:
            raise RelayError("設定外のチャンネルに配送できません。")
        return await queue.enqueue(
            conn,
            case,
            kind,
            channel_id,
            root_id,
            body,
            source=source,
            run=run,
            depends_on=depends_on,
        )

    async def ensure_reviewer(self, conn, case, post, *, dependency=None, run=None):
        author = author_label(post.user_id, await self.api.optional_user(post.user_id))
        if not case["reviewer_root"]:
            pending = await one(
                conn,
                "SELECT id FROM outbox WHERE case_id=%s AND kind='review_root' "
                "AND status NOT IN ('failed','canceled') LIMIT 1",
                (case["id"],),
            )
            if not pending:
                requester = (
                    author
                    if post.user_id == case["requester_id"]
                    else author_label(
                        case["requester_id"], await self.api.optional_user(case["requester_id"])
                    )
                )
                body = (
                    f"@{self.reviewer_username}\n案件: {case['id']}\n依頼者: {requester}\n"
                    f"元スレッド: {self.public_url}/_redirect/pl/{case['source_root']}\n"
                    "依頼原文と判断が必要な点をこのスレッドへ配送します。"
                )
                await self.queue(
                    conn,
                    case,
                    "review_root",
                    self.reviewer_channel,
                    None,
                    body,
                    run=run,
                    depends_on=dependency,
                )
        already = await one(
            conn,
            "SELECT id FROM outbox WHERE case_id=%s AND kind='request' "
            "AND source_post_id=%s AND status NOT IN ('canceled','failed') LIMIT 1",
            (case["id"], post.id),
        )
        if not already:
            await self.queue(
                conn,
                case,
                "request",
                self.reviewer_channel,
                case["reviewer_root"],
                f"依頼原文（発信者: {author}）\n\n{post.message}",
                source=post,
                depends_on=dependency,
            )

    async def notice(self, conn, case, post, body):
        await self.queue(conn, case, "notice", post.channel_id, post.root, body)

    async def change_state(
        self, conn, case, state, waiting, next_action, *, epoch=False, reason=None
    ):
        updated = await one(
            conn,
            "UPDATE cases SET state=%s,waiting=%s,next_action=%s,version=version+1, "
            "epoch=epoch+%s,end_reason=%s,updated_at=now() WHERE id=%s RETURNING *",
            (state, waiting, next_action, int(epoch), reason, case["id"]),
        )
        case.update(updated)

    async def pending_unknown(self, conn, case):
        return await one(
            conn,
            "SELECT id FROM outbox WHERE case_id=%s AND status IN ('sending','unknown') LIMIT 1",
            (case["id"],),
        )

    async def status_text(self, conn, case, *, reviewer_side=False):
        source_text = ""
        if self.automation and case.get("source_contract_version"):
            catalog = await self.automation.sources.catalog(conn, case["id"])
            source_text = "\n\n" + section(
                "資料",
                (
                    bullet_list(
                        f"S{m['number']} v{m['version']} "
                        + generated_text(m["name"].replace("\n", " "))
                        for m in catalog
                    )
                    or "参照中の資料なし"
                ),
            )
        delivery = await one(
            conn,
            "SELECT status FROM outbox WHERE case_id=%s AND kind IN ('answer','bot_answer',"
            "'bot_question') ORDER BY "
            "created_at DESC LIMIT 1",
            (case["id"],),
        )
        labels = {
            "review_pending": "担当者待ち",
            "reply_pending": "送信待ち",
            "answered": "回答済み",
            "delivery_blocked": "照合待ち",
            "archived": "アーカイブ",
            "bot_pending": "ITO対応中",
            "awaiting_user": "追加確認・質問者待ち",
        }
        waits = {"reviewer": "レビュー担当者", "requester": "質問者", "bot": "ITO", "none": "なし"}
        delivery_labels = {
            "ready": "送信待ち",
            "sending": "送信中",
            "sent": "配送完了",
            "retry_wait": "再試行待ち",
            "failed": "未送信・指示のやり直しが必要",
            "unknown": "結果不明・照合待ち",
            "canceled": "取り消し済み",
        }
        execution = None
        if case["response_mode"] == "model":
            execution = await one(
                conn,
                "SELECT status,reason FROM worker_runs WHERE case_id=%s "
                "ORDER BY created_at DESC,id DESC LIMIT 1",
                (case["id"],),
            )
        run_text = ""
        if execution:
            states = {
                "queued": "実行待ち",
                "running": "ITO対応中",
                "accepted": "提案検証済み",
                "failed": "生成を停止・担当者への確認",
                "stale": "入力/操作の変更で旧結果を停止",
            }
            run_text = "\nITO処理: " + states[execution["status"]]
            if execution["status"] == "stale":
                run_text += "。必要なら新しいメンションで依頼してください。"
            elif execution["status"] == "failed":
                run_text += "\n" + model_reason_text(execution["reason"])
        latest_draft = await one(
            conn,
            "SELECT status FROM reply_drafts WHERE case_id=%s ORDER BY id DESC LIMIT 1",
            (case["id"],),
        )
        if not reviewer_side:
            progress = {
                "review_pending": "内容を確認しています。",
                "reply_pending": "回答を配送しています。",
                "answered": "回答を届けました。",
                "delivery_blocked": "回答の配送を確認しています。",
                "archived": "この案件の対応を終了しました。",
                "bot_pending": "説明・確認を進めています。",
                "awaiting_user": "追加の確認への回答をお待ちしています。",
            }[case["state"]]
            halted = (
                not case["context_complete"]
                or (execution and execution["status"] in {"failed", "stale"})
                or (latest_draft and latest_draft["status"] in {"blocked", "stale"})
            )
            if (halted) and case["state"] not in {"archived", "answered", "delivery_blocked"}:
                progress = "回答の準備が止まっています。"
                return (
                    section("状況", progress)
                    + source_text
                    + "\n\n"
                    + section(
                        "次の行動:", f"補足があれば `@{self.username}` と一緒に投稿してください。"
                    )
                )
            if latest_draft and latest_draft["status"] == "composing":
                progress = "回答をまとめています。"
            return (
                section("状況", progress)
                + source_text
                + "\n\n"
                + section("次の行動:", next_action_text(case, False, self.username))
            )
        draft_text = ""
        if getattr(self, "replies", None):
            draft_text = "\n" + await self.replies.status(conn, case)
            if self.automation:
                draft_text += "\n" + await self.automation.perspectives.status(conn, case)
        action = next_action_text(case, True, self.username)
        if latest_draft and case["state"] not in {"archived", "delivery_blocked"}:
            if latest_draft["status"] in {"stale", "blocked"}:
                action = (
                    "停止理由と文脈・利用量を確認し、"
                    f"@{self.username} と普通の文章で新しい回答案を依頼してください。"
                )
            elif latest_draft["status"] == "composing":
                action = "回答案を作成中です。#状況 で進み具合を確認できます。"
        return (
            section(
                "状況",
                f"案件: {case['id']}\n状態: {labels[case['state']]}\n"
                f"待ち先: {waits[case['waiting']]}",
            )
            + "\n\n"
            + section("次の行動:", action)
            + "\n\n"
            + section(
                "配送・確認",
                f"配送: {delivery_labels[delivery['status']] if delivery else '回答送信なし'}\n"
                f"文脈: {'取得済み' if case['context_complete'] else '未確認範囲あり・配送保留'}"
                + run_text
                + draft_text,
            )
            + source_text
        )

    async def process_one(self):
        if self.automation:
            await self.automation.sources.cleanup()
            await self.automation.perspectives.propagate()
            await self.automation.perspectives.preflight()
        if getattr(self, "replies", None):
            await self.replies.preflight()
        async with self.db.session() as conn:
            event = await queue.next_event(conn, self.channel_ids)
            if not event:
                return False
            post = Post.from_dict(event["payload"])
            await conn.exec_driver_sql(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (post.channel_id + ":" + post.root,),
            )
            case = await self.db.case_for_thread(conn, post.channel_id, post.root, lock=True)
            op = post.operation(self.username)
            if not case and event["kind"] == "posted" and post.user_id != self.bot_id:
                channel = await one(
                    conn, "SELECT * FROM channel_sync WHERE channel_id=%s", (post.channel_id,)
                )
                # Admission was checked when this Inbox row was durably accepted.
                # A purge cannot discard unrelated requests that are already in flight.
                if channel["active"]:
                    if op.action == "request" and post.channel_id == self.review_channel:
                        case = await one(
                            conn,
                            "INSERT INTO cases(id,requester_id,reviewer_id,source_channel"
                            ",source_root,reviewer_channel,context_floor_ms) "
                            "VALUES(%s,%s,%s,%s,%s,%s,%s) RETURNING *",
                            (
                                uuid4(),
                                post.user_id,
                                self.reviewer_id,
                                post.channel_id,
                                post.root,
                                self.reviewer_channel,
                                event["context_floor_ms"],
                            ),
                        )
                        await self.hydrate(conn, case)
                        if self.automation and self.automation.enabled:
                            await self.automation.initialize(conn, case, allow_sources=True)
                            await self.automation.enqueue(conn, case, post, event["event_key"])
                        else:
                            author = author_label(
                                post.user_id, await self.api.optional_user(post.user_id)
                            )
                            link = self.public_url + "/_redirect/pl/" + post.root
                            body = (
                                f"@{self.reviewer_username}\n案件: {case['id']}\n"
                                f"依頼者: {author}\n"
                                f"元スレッド: {link}\n依頼原文はこのスレッドへ配送します。"
                            )
                            await self.queue(
                                conn, case, "review_root", self.reviewer_channel, None, body
                            )
                            await self.queue(
                                conn,
                                case,
                                "request",
                                self.reviewer_channel,
                                None,
                                f"依頼原文（発信者: {author}）\n\n{post.message}",
                                source=post,
                            )
                            await self.notice(
                                conn,
                                case,
                                post,
                                f"案件 {case['id']} を受け付けました。"
                                "内容を確認しています。\n"
                                f"状況は @{self.username} #状況 で確認できます。",
                            )
                    elif op.action != "none":
                        await self.notice(
                            conn,
                            None,
                            post,
                            input_error(
                                op.error_code,
                                post.channel_id == self.reviewer_channel,
                                self.username,
                            )
                            if op.action == "invalid"
                            else "対応する案件がありません。"
                            + (
                                "担当者側の対象案件スレッドで操作してください。"
                                if post.channel_id == self.reviewer_channel
                                else ""
                            )
                            + operation_help(
                                post.channel_id == self.reviewer_channel, self.username
                            ),
                        )
            elif case:
                await self.save_context(conn, case, post)
                if event["kind"] != "posted":
                    canceled = await all_rows(
                        conn,
                        "UPDATE outbox SET status='canceled',body='',reason='instruction_"
                        "changed' WHERE source_post_id=%s AND status IN "
                        "('ready','retry_wait') RETURNING kind",
                        (post.id,),
                    )
                    if any(item["kind"] == "answer" for item in canceled):
                        await self.change_state(
                            conn,
                            case,
                            "review_pending",
                            "reviewer",
                            "指示が変わったため、新しい投稿で #送信",
                        )
                        await self.notice(
                            conn,
                            case,
                            post,
                            "未送信の指示が変更されたため止めました。新しい投稿で指示してください。",
                        )
                elif post.user_id != self.bot_id and op.action != "none":
                    await self.apply_operation(conn, case, post, op)
            if case:
                await self.save_context(conn, case, post)
            if getattr(self, "replies", None):
                self.replies.preview_checks.pop(post.id, None)
            await queue.acknowledge(conn, event["event_key"], case["id"] if case else None)
        return True

    async def apply_operation(self, conn, case, post, op):
        reviewer_side = post.channel_id == self.reviewer_channel
        if op.action.startswith("perspective_"):
            if not self.automation:
                return await self.notice(conn, case, post, "観点対応は有効になっていません。")
            return await self.automation.perspectives.handle(conn, case, post, op)
        if op.action == "invalid":
            return await self.notice(
                conn, case, post, input_error(op.error_code, reviewer_side, self.username)
            )
        if op.action == "status":
            return await self.notice(
                conn, case, post, await self.status_text(conn, case, reviewer_side=reviewer_side)
            )
        source_side = post.channel_id == case["source_channel"]
        if (
            op.action in {"send", "discard", "complete", "reject", "reopen"}
            and post.user_id != case["reviewer_id"]
        ):
            return await self.notice(
                conn, case, post, "この操作は案件のレビュー担当者だけが実行できます。"
            )
        if op.action == "withdraw" and (not source_side or post.user_id != case["requester_id"]):
            return await self.notice(
                conn, case, post, "取り下げは利用者側スレッドで質問者本人が指示してください。"
            )
        if op.action in {"send", "discard"} and source_side:
            return await self.notice(
                conn,
                case,
                post,
                "送信指示は担当者専用チャンネルの対象案件スレッドへ投稿してください。",
            )
        if await self.pending_unknown(conn, case):
            return await self.notice(
                conn,
                case,
                post,
                "送信中または結果の照合待ちです。#状況 とREADMEの配送照合手順を確認してください。",
            )
        if op.action == "reopen":
            if case["state"] != "archived":
                return await self.notice(
                    conn, case, post, "この案件は開いています。再開は不要です。"
                )
            if self.automation:
                await self.automation.invalidate(conn, case, "reopened")
            await self.change_state(
                conn, case, "review_pending", "reviewer", "確認・レビュー・送信指示", epoch=True
            )
            if case["response_mode"] == "model":
                await conn.exec_driver_sql(
                    "UPDATE cases SET review_pending=true WHERE id=%s", (case["id"],)
                )
                await self.ensure_reviewer(conn, case, post)
            return await self.notify_both(conn, case, "案件を再開しました。内容を確認します。")
        if case["state"] == "archived":
            return await self.notice(
                conn,
                case,
                post,
                "案件はアーカイブ済みです。" + next_action_text(case, reviewer_side, self.username),
            )
        if op.action in {"complete", "reject", "withdraw"}:
            if self.automation:
                await self.automation.invalidate(conn, case, "archived")
            await self.change_state(
                conn,
                case,
                "archived",
                "none",
                "必要なら担当者が #再開",
                epoch=True,
                reason=op.action,
            )
            await conn.exec_driver_sql(
                "UPDATE outbox SET status='canceled',body='',reason='archived' WHERE "
                "case_id=%s AND kind IN ('answer','request') AND status IN "
                "('ready','retry_wait')",
                (case["id"],),
            )
            reason = {"complete": "完了", "reject": "却下", "withdraw": "取り下げ"}[op.action]
            return await self.notify_both(
                conn,
                case,
                f"案件をアーカイブしました。終了理由: {reason}",
            )
        if op.action in {"send", "discard"} or (op.action == "request" and not source_side):
            if post.user_id != case["reviewer_id"]:
                return await self.notice(
                    conn, case, post, "回答編集・確認は案件の担当者だけが操作できます。"
                )
            if not getattr(self, "replies", None):
                return await self.notice(
                    conn,
                    case,
                    post,
                    "回答編集はモデル接続の有効化が必要です。原文送信は利用できません。",
                )
            return await self.replies.handle(conn, case, post, op)
        if op.action == "request":
            if case["response_mode"] == "model":
                if not self.automation or not self.automation.enabled:
                    raise RelayError("モデル案件の接続設定を復元してください。")
                await self.hydrate(conn, case)
                await self.automation.enqueue(conn, case, post, post.id + ":posted")
                if case["review_pending"]:
                    await self.ensure_reviewer(conn, case, post)
                return
            await self.change_state(
                conn, case, "review_pending", "reviewer", "追加連絡の確認・レビュー", epoch=True
            )
            await conn.exec_driver_sql(
                "UPDATE outbox SET status='canceled',body='',reason='new_information' "
                "WHERE case_id=%s AND kind='answer' AND status IN ('ready','retry_wait')",
                (case["id"],),
            )
            author = author_label(post.user_id, await self.api.optional_user(post.user_id))
            await self.queue(
                conn,
                case,
                "request",
                self.reviewer_channel,
                case["reviewer_root"],
                f"追加連絡（発信者: {author}）\n\n{post.message}",
                source=post,
            )

    async def notify_both(self, conn, case, body):
        for channel_id, root in [
            (case["source_channel"], case["source_root"]),
            (case["reviewer_channel"], case["reviewer_root"]),
        ]:
            if not root and case["response_mode"] == "model":
                continue
            guidance = (
                "\n" + next_action_text(case, channel_id == self.reviewer_channel, self.username)
                if case["state"] == "archived"
                else ""
            )
            await self.queue(
                conn, case, "notice", channel_id, root, f"案件 {case['id']}\n{body}{guidance}"
            )

    async def repair_context(self):
        async with self.db.session() as conn:
            cases = await all_rows(
                conn,
                "SELECT * FROM cases WHERE NOT context_complete ORDER BY created_at "
                "LIMIT 10 FOR UPDATE SKIP LOCKED",
            )
            for case in cases:
                await self.hydrate(conn, case)

    async def recover_sending(self):
        async with self.db.session() as conn:
            rows = await queue.mark_interrupted(conn)
            for row in rows:
                if row["case_id"]:
                    await conn.exec_driver_sql(
                        "UPDATE cases SET state='delivery_blocked',waiting='reviewer',nex"
                        "t_action='READMEの配送照合手順を確認' WHERE id=%s",
                        (row["case_id"],),
                    )
