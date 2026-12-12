"""Human-confirmed replies. Private material never enters the automatic answer path."""

import hashlib
import re
from uuid import uuid4

from psycopg.types.json import Jsonb
from pydantic import ValidationError

from core.crud.database import all_rows, one
from core.infra.config import RelayError
from core.infra.mattermost import ApiError
from core.schemas.posts import Post, control_text
from core.schemas.worker import (
    MAX_REQUEST_BYTES,
    ModelFailure,
    ReplyProposal,
    encode,
    managed_skills,
)
from core.services.presentation import (
    bullet_list,
    generated_text,
    has_source_citation,
    model_reason_text,
    prose_text,
    section,
)
from core.services.reply_checks import bind_reply_decisions, validate_reply


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


class ReplyManager:
    def __init__(self, service, worker):
        self.service, self.worker = service, worker
        self.db, self.api = service.db, service.api
        self.preview_checks = {}

    async def enable_case(self, case_id, confirm_id):
        if case_id != confirm_id:
            raise RelayError("対象案件IDと確認用案件IDを一致させてください。")
        if not self.worker.enabled:
            raise RelayError("有効なモデルprofileと評価IDを設定してください。")
        async with self.db.runner_lock():
            await self.service.validate()
            if not await self.refresh_case(case_id):
                raise RelayError("案件の権限・文脈を回復してから移行してください。")
            async with self.db.session() as conn:
                case = await one(conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (case_id,))
                if not case or case["state"] == "archived":
                    raise RelayError("開いている対象案件を指定してください。")
                if case["response_mode"] == "model":
                    if (
                        case["model_profile"] != self.worker.settings.ito_model_profile
                        or case["evaluation_id"] != self.worker.settings.ito_model_evaluation_id
                    ):
                        raise RelayError("既存案件とprofile・評価IDが異なります。")
                    return
                pending = await one(
                    conn,
                    (
                        "SELECT id FROM outbox WHERE case_id=%s AND status "
                        "IN ('ready','retry_wait','sending','unknown') UNIO"
                        "N ALL SELECT id FROM worker_runs WHERE case_id=%s "
                        "AND status IN ('queued','running') LIMIT 1"
                    ),
                    (case_id, case_id),
                )
                channels = await all_rows(
                    conn,
                    "SELECT active,complete FROM channel_sync WHERE channel_id IN (%s,%s)",
                    (case["source_channel"], case["reviewer_channel"]),
                )
                if (
                    pending
                    or len(channels) != 2
                    or not all(c["active"] and c["complete"] for c in channels)
                ):
                    raise RelayError(
                        "未完の配送・実行または回収があります。照合・回収後に移行してください。"
                    )
                await self.worker.initialize(conn, case)
                await conn.exec_driver_sql(
                    "UPDATE cases SET review_pending=true WHERE id=%s", (case_id,)
                )
                await self.service.change_state(
                    conn, case, "review_pending", "reviewer", "回答案を作成・確認"
                )

    async def notice(self, conn, case, body):
        return await self.service.queue(
            conn, case, "notice", case["reviewer_channel"], case["reviewer_root"], body
        )

    async def material(self, conn, case):
        rows = await all_rows(
            conn,
            "SELECT p.*,o.kind AS delivery_kind FROM case_posts p LEFT JOIN outbox o "
            "ON o.external_post_id=p.post_id WHERE p.case_id=%s AND NOT p.deleted "
            "ORDER BY p.create_ms,p.post_id",
            (case["id"],),
        )
        messages, refs = [], {}
        for row in rows:
            own = row["user_id"] == self.service.bot_id
            if own and not (
                row["channel_id"] == case["source_channel"]
                and row["delivery_kind"] in {"answer", "bot_answer", "bot_question"}
            ):
                continue
            post = Post(
                id=row["post_id"],
                channel_id=row["channel_id"],
                user_id=row["user_id"],
                message=row["message"],
            )
            if not own and post.operation(self.service.username).action not in {"none", "request"}:
                continue
            if row["channel_id"] == case["reviewer_channel"]:
                role = (
                    "reviewer_material"
                    if row["user_id"] == case["reviewer_id"]
                    else "reviewer_colleague"
                )
            else:
                role = (
                    "delivered_answer"
                    if own
                    else "source_requester"
                    if row["user_id"] == case["requester_id"]
                    else "source_colleague"
                )
            messages.append(
                {
                    "reference": f"m{len(messages) + 1}",
                    "role": role,
                    "text": row["message"],
                    "unread_attachments": bool(row["file_ids"]),
                }
            )
            refs[row["post_id"]] = row["revision_ms"]
        value = {"messages": messages}
        private = await self.worker.perspectives.private_preparation(conn, case)
        if private:
            value["perspective_preparation"] = private
        if case.get("source_contract_version"):
            value["source_generation"] = case["source_generation"]
            prepared = await self.worker.sources.preparation(conn, case)
            if prepared and "topics" in prepared["result"]:
                result = prepared["result"]
                prepared["result"] = {
                    "facts": result["facts"],
                    "topics": result["topics"],
                    "concerns": [
                        point for point in result["concerns"] if point.get("for_reply", True)
                    ],
                    "unread": result["unread"],
                }
            value["source_preparation"] = prepared
            if case.get("perspective_scope_id") and prepared and "topics" in prepared["result"]:
                value["grounded_sections"] = True
            if (
                await self.worker.sources.records(conn, case["id"])
                and not value["source_preparation"]
            ):
                raise ModelFailure("source_preparation_required")
        if not messages or len(encode(value).encode()) > MAX_REQUEST_BYTES:
            raise ModelFailure("context_limit")
        return value, refs, digest([value, refs])

    async def refresh_case(self, case_id):
        source_ok = await self.worker.sources.refresh(case_id)
        source_ok = await self.worker.perspectives.refresh_dependencies(case_id) and source_ok
        # All remote reads precede the case lock. Include additions, not just old refs.
        async with self.db.session() as conn:
            case = await one(conn, "SELECT * FROM cases WHERE id=%s", (case_id,))
            known = await all_rows(
                conn, "SELECT * FROM case_posts WHERE case_id=%s AND NOT deleted", (case_id,)
            )
        if not case:
            return False
        fetched, returned, complete = [], set(), True
        try:
            for channel, root in [
                (case["source_channel"], case["source_root"]),
                (case["reviewer_channel"], case["reviewer_root"]),
            ]:
                if not root:
                    continue
                await self.api.membership(channel, self.service.bot_id)
                posts, done = await self.api.thread(root)
                complete &= done
                for data in posts:
                    post = Post.from_dict(data)
                    if post.channel_id != channel or post.root != root:
                        complete = False
                        continue
                    fetched.append(post)
                    returned.add(post.id)
            missing = []
            for row in known:
                if row["post_id"] in returned:
                    continue
                try:
                    post = Post.from_dict(await self.api.post(row["post_id"]))
                    if (
                        post.id != row["post_id"]
                        or post.channel_id != row["channel_id"]
                        or post.root != row["root_id"]
                    ):
                        complete = False
                    else:
                        fetched.append(post)
                except ApiError as exc:
                    if exc.code == "404":
                        missing.append(row["post_id"])
                    else:
                        complete = False
        except ApiError:
            complete, missing = False, []
        async with self.db.session() as conn:
            current = await one(conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (case_id,))
            if not current:
                return False
            if any(
                current[k] != case[k]
                for k in ("source_channel", "source_root", "reviewer_channel", "reviewer_root")
            ):
                return False
            for post in fetched:
                await self.service.save_context(conn, current, post)
            for post_id in missing:
                await self.worker.invalidate(conn, current, "input_changed", changed_post=post_id)
                await conn.exec_driver_sql(
                    (
                        "UPDATE case_posts SET message='',file_ids='[]',deleted=tru"
                        "e WHERE post_id=%s AND case_id=%s"
                    ),
                    (post_id, case_id),
                )
            await conn.exec_driver_sql(
                "UPDATE cases SET context_complete=%s WHERE id=%s", (complete, case_id)
            )
        return complete and source_ok

    async def preflight(self):
        async with self.db.session() as conn:
            event = await one(
                conn,
                (
                    "SELECT i.* FROM inbox i JOIN channel_sync s USING(channel_"
                    "id) WHERE NOT i.processed AND s.active ORDER BY received_a"
                    "t,event_key LIMIT 1"
                ),
            )
            if not event:
                return
            post = Post.from_dict(event["payload"])
            case = await self.db.case_for_thread(conn, post.channel_id, post.root)
        op = post.operation(self.service.username)
        if not case or op.action in {"none", "status", "invalid"}:
            return
        await self.refresh_case(case["id"])
        if (
            op.action == "send"
            and post.user_id == case["reviewer_id"]
            and post.channel_id == case["reviewer_channel"]
        ):
            async with self.db.session() as conn:
                version = await self.version(conn, case, op.draft_id, op.draft_version)
            self.preview_checks[post.id] = bool(version and await self.live_preview(version, case))

    async def version(self, conn, case, draft_id, version):
        return await one(
            conn,
            (
                "SELECT v.*,d.status,d.case_id,d.version AS current_version"
                " FROM reply_versions v JOIN reply_drafts d ON d.id=v.draft"
                "_id WHERE d.id=%s AND d.case_id=%s AND v.version=%s"
            ),
            (draft_id, case["id"], version),
        )

    async def live_preview(self, version, case):
        async with self.db.session() as conn:
            item = await one(conn, "SELECT * FROM outbox WHERE id=%s", (version["preview_id"],))
        if not item or item["status"] != "sent":
            return False
        try:
            await self.api.membership(case["reviewer_channel"], case["reviewer_id"])
            post = await self.api.post(item["external_post_id"])
        except ApiError:
            return False
        return (
            post.get("message") == version["preview_body"]
            and post.get("user_id") == self.service.bot_id
            and post.get("channel_id") == case["reviewer_channel"]
            and post.get("root_id") == case["reviewer_root"]
            and not post.get("delete_at")
        )

    async def invalidate(self, conn, case, reason, changed_post=None):
        terminal = reason in {"archived", "reopened"}
        await conn.exec_driver_sql(
            (
                "UPDATE reply_drafts SET status=%s,reason=%s WHERE case_id="
                "%s AND status NOT IN ('delivered','discarded')"
            ),
            ("discarded" if terminal else "stale", reason, case["id"]),
        )
        await conn.exec_driver_sql(
            (
                "UPDATE outbox SET status='canceled',body='',reason=%s WHER"
                "E case_id=%s AND reply_approval_id IS NOT NULL AND status "
                "IN ('ready','retry_wait')"
            ),
            (reason, case["id"]),
        )
        if changed_post:
            await conn.exec_driver_sql(
                "UPDATE outbox o SET body='',reason='input_redacted' WHERE o.worker_run_id IN "
                "(SELECT run_id FROM reply_versions v JOIN reply_drafts d ON d.id=v.draft_id "
                "WHERE d.case_id=%s AND v.input_refs ? %s) OR o.reply_approval_id IN "
                "(SELECT a.id FROM reply_approvals a JOIN reply_versions v USING(draft_id,version) "
                "JOIN reply_drafts d ON d.id=v.draft_id WHERE d.case_id=%s AND v.input_refs ? %s)",
                (case["id"], changed_post, case["id"], changed_post),
            )
            await conn.exec_driver_sql(
                "UPDATE outbox o SET body='',reason='input_redacted' WHERE o.id IN "
                "(SELECT preview_id FROM reply_versions v JOIN reply_drafts d ON d.id=v.draft_id "
                "WHERE d.case_id=%s AND v.input_refs ? %s)",
                (case["id"], changed_post),
            )
            await conn.exec_driver_sql(
                "UPDATE case_posts p SET message='',file_ids='[]',deleted=true WHERE p.case_id=%s "
                "AND p.post_id IN (SELECT external_post_id FROM outbox "
                "WHERE case_id=%s AND reason='input_redacted')",
                (case["id"], case["id"]),
            )
            await conn.exec_driver_sql(
                (
                    "UPDATE reply_versions v SET body='',preview_body='',questi"
                    "ons='[]',points='[]' FROM reply_drafts d WHERE v.draft_id="
                    "d.id AND d.case_id=%s AND v.input_refs ? %s"
                ),
                (case["id"], changed_post),
            )

    async def enqueue(self, conn, case, post):
        if not self.worker.enabled or case["response_mode"] != "model":
            return await self.notice(
                conn,
                case,
                "回答編集は有効なモデル接続と案件の明示移行が必要です。READMEの設定・移行手順を確認してください。",
            )
        if case["model_blocked"]:
            return await self.notice(
                conn,
                case,
                "利用量未確定のため追加生成を止めています。上流の利用量を確認してください。",
            )
        draft = await one(
            conn,
            (
                "SELECT * FROM reply_drafts WHERE case_id=%s AND status NOT"
                " IN ('discarded','delivered') FOR UPDATE"
            ),
            (case["id"],),
        )
        mentioned = re.findall(
            r"(?<![A-Za-z0-9])A([1-9][0-9]*)(?![0-9])", control_text(post.message)
        )
        if mentioned and (not draft or any(int(i) != draft["id"] for i in mentioned)):
            return await self.notice(
                conn, case, "この案件の現在の案IDを指定してください。別の案は編集しません。"
            )
        if draft:
            if draft["revisions"] >= 3:
                await conn.exec_driver_sql(
                    "UPDATE reply_drafts SET status='blocked',reason='revision_limit' WHERE id=%s",
                    (draft["id"],),
                )
                return await self.notice(
                    conn,
                    case,
                    "修正は3回までです。追加生成を止めました。案の破棄または案件への対応を検討してください。",
                )
        await self.worker.invalidate(conn, case, "reply_edit")
        if not draft:
            draft = await one(
                conn, "INSERT INTO reply_drafts(case_id) VALUES(%s) RETURNING *", (case["id"],)
            )
        old = await one(
            conn,
            "SELECT v.body,v.questions,v.input_refs,v.preview_body,"
            "r.source_generation AS generation,"
            "r.proposal->'review_basis' AS basis,r.proposal->'decisions' AS decisions "
            "FROM reply_versions v "
            "JOIN worker_runs r ON r.id=v.run_id WHERE v.draft_id=%s "
            "ORDER BY v.version DESC LIMIT 1",
            (draft["id"],),
        )
        version = draft["version"] + 1
        await conn.exec_driver_sql(
            (
                "UPDATE reply_drafts SET version=%s,revisions=revisions+%s,"
                "status='composing',reason='' WHERE id=%s"
            ),
            (version, int(draft["version"] > 0), draft["id"]),
        )
        try:
            snapshot, refs, input_hash = await self.material(conn, case)
        except ModelFailure as exc:
            await conn.exec_driver_sql(
                "UPDATE reply_drafts SET status='blocked',reason=%s WHERE id=%s",
                (exc.code, draft["id"]),
            )
            return await self.notice(
                conn,
                case,
                model_reason_text(exc.code),
            )
        snapshot["review_basis"] = bind_reply_decisions(
            snapshot, refs, old if old and old["preview_body"] else None
        )
        _, skill = managed_skills("reply_edit")
        context = await one(
            conn,
            (
                "INSERT INTO worker_contexts(id,case_id,purpose,snapshot,in"
                "put_refs,input_hash,skill_version) VALUES(%s,%s,'reply_edi"
                "t',%s,%s,%s,%s) ON CONFLICT(case_id,purpose) DO UPDATE SET"
                " snapshot=EXCLUDED.snapshot,input_refs=EXCLUDED.input_refs"
                ",input_hash=EXCLUDED.input_hash,skill_version=EXCLUDED.ski"
                "ll_version RETURNING id"
            ),
            (uuid4(), case["id"], Jsonb(snapshot), Jsonb(refs), input_hash, skill),
        )
        await conn.exec_driver_sql(
            (
                "INSERT INTO worker_runs(id,case_id,context_id,event_key,tr"
                "igger_post_id,generation,epoch,input_hash,input_refs,skill"
                "_version,profile,model,purpose,reply_draft_id,reply_versio"
                "n,schema_version) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,"
                "%s,'reply_edit',%s,%s,'reply_proposal/v1')"
            ),
            (
                uuid4(),
                case["id"],
                context["id"],
                post.id + ":reply",
                post.id,
                case["automation_generation"],
                case["epoch"],
                input_hash,
                Jsonb(refs),
                skill,
                case["model_profile"],
                case["model_name"],
                draft["id"],
                version,
            ),
        )
        await conn.exec_driver_sql(
            "UPDATE cases SET review_pending=true WHERE id=%s", (case["id"],)
        )
        await conn.exec_driver_sql(
            "UPDATE worker_runs SET source_generation=%s WHERE case_id="
            "%s AND purpose='reply_edit' AND status='queued'",
            (case.get("source_generation", 0), case["id"]),
        )
        case["review_pending"] = True
        await self.service.change_state(conn, case, "review_pending", "bot", "回答案を作成中")
        await self.notice(
            conn,
            case,
            f"回答案 A{draft['id']} v{version} を作成しています。生成だけでは送信しません。",
        )

    async def fresh(self, conn, case, run):
        draft = await one(
            conn,
            "SELECT * FROM reply_drafts WHERE id=%s AND case_id=%s",
            (run["reply_draft_id"], case["id"]),
        )
        if (
            not draft
            or draft["version"] != run["reply_version"]
            or draft["status"] not in {"composing", "needs_input", "awaiting_approval"}
        ):
            return False
        try:
            _, _, current = await self.material(conn, case)
        except ModelFailure:
            return False
        return current == run["input_hash"]

    async def stale_run(self, conn, case, run):
        await conn.exec_driver_sql(
            (
                "UPDATE worker_runs SET status='stale',reason='input_change"
                "d' WHERE id=%s AND status IN ('queued','running')"
            ),
            (run["id"],),
        )
        row = await one(
            conn,
            (
                "UPDATE reply_drafts SET status='stale',reason='input_chang"
                "ed' WHERE id=%s AND version=%s AND status='composing' RETU"
                "RNING id"
            ),
            (run["reply_draft_id"], run["reply_version"]),
        )
        if row:
            await self.notice(
                conn,
                case,
                "新しい補足・メモ変更があるため案を保留しました。"
                f"@{self.service.username} と一緒に改めて回答案を依頼してください。",
            )

    async def accept(self, conn, case, run, proposal, error):
        source_refs = {}
        if not error:
            try:
                proposal = ReplyProposal.model_validate(proposal.model_dump())
                context = await one(
                    conn, "SELECT snapshot FROM worker_contexts WHERE id=%s", (run["context_id"],)
                )
                decisions = validate_reply(context["snapshot"], proposal)
                labels = {m["reference"] for m in context["snapshot"]["messages"]}
                if any(
                    ref not in labels for p in proposal.incorporated_points for ref in p.references
                ):
                    raise ValueError("invalid_reference")
                if case.get("source_contract_version"):
                    prepared = context["snapshot"].get("source_preparation") or {}
                    if prepared.get("citations") and proposal.reply_text and not proposal.citations:
                        raise ValueError("missing_source_reference")
                    private = context["snapshot"].get("perspective_preparation") or {}
                    allowed = set(prepared.get("citations", {}))
                    allowed.update(c for d in private.get("decisions", []) for c in d["citations"])
                    if set(proposal.citations) - allowed:
                        raise ModelFailure("source_citation")
                    source_refs = await self.worker.sources.citations(
                        conn, case, proposal.citations
                    )
                    if has_source_citation(
                        proposal.reply_text, prepared.get("citations", {}).values()
                    ):
                        raise ModelFailure("citation_in_body")
            except ModelFailure as exc:
                error = exc.code
            except (ValidationError, ValueError, AttributeError, TypeError):
                error = "model_invalid"
        if error:
            await conn.exec_driver_sql(
                "UPDATE reply_drafts SET status='blocked',reason=%s WHERE id=%s AND version=%s",
                (error, run["reply_draft_id"], run["reply_version"]),
            )
            await self.notice(conn, case, section("回答案の準備を停止", model_reason_text(error)))
        else:
            body = prose_text(proposal.reply_text or "")
            status = "awaiting_approval" if proposal.action == "draft" else "needs_input"
            label = f"A{run['reply_draft_id']} v{run['reply_version']}"
            heading = "確認待ち" if status == "awaiting_approval" else "確認事項あり"
            preview = f"回答案 {label} — {heading}\n\n**送信予定本文**\n\n" + (
                body or "（結論の確認後に作成します）"
            )
            if source_refs:
                preview += "\n\n" + section(
                    "出典（担当者のみ・送信対象外）",
                    bullet_list(generated_text(ref) for ref in source_refs.values()),
                )
            if proposal.incorporated_points:
                preview += "\n\n" + section(
                    "補った要点（送信対象外）",
                    bullet_list(prose_text(p.text) for p in proposal.incorporated_points),
                )
            if proposal.review_questions:
                preview += "\n\n" + section(
                    "確認事項（解消まで送信できません）",
                    bullet_list(prose_text(q) for q in proposal.review_questions),
                )
            preview += (
                f"\n\n**次の操作**\n\n- 修正・確認への回答: `@{self.service.username}`"
                " と普通の文章で依頼してください。"
            )
            if status == "awaiting_approval":
                preview += f"\n- 確認して送信: `@{self.service.username} #送信 {label}`"
            preview += f"\n- 案だけを破棄: `@{self.service.username} #案破棄 {label}`"
            preview_id = await self.service.queue(
                conn,
                case,
                "reply_preview",
                case["reviewer_channel"],
                case["reviewer_root"],
                preview,
                run=run,
            )
            await conn.exec_driver_sql(
                (
                    "INSERT INTO reply_versions(draft_id,version,body,body_hash"
                    ",questions,points,input_refs,input_hash,epoch,generation,r"
                    "un_id,preview_id,preview_body) VALUES(%s,%s,%s,%s,%s,%s,%s"
                    ",%s,%s,%s,%s,%s,%s)"
                ),
                (
                    run["reply_draft_id"],
                    run["reply_version"],
                    body,
                    digest(body),
                    Jsonb(proposal.review_questions),
                    Jsonb([p.model_dump() for p in proposal.incorporated_points]),
                    Jsonb(run["input_refs"]),
                    run["input_hash"],
                    run["epoch"],
                    run["generation"],
                    run["id"],
                    preview_id,
                    preview,
                ),
            )
            await conn.exec_driver_sql(
                "UPDATE reply_drafts SET status=%s WHERE id=%s AND version=%s",
                (status, run["reply_draft_id"], run["reply_version"]),
            )
        await self.service.change_state(
            conn, case, "review_pending", "reviewer", "回答案・確認事項を確認"
        )
        await conn.exec_driver_sql(
            "UPDATE worker_runs SET status=%s,proposal=%s,reason=%s WHERE id=%s",
            (
                "failed" if error else "accepted",
                Jsonb(
                    dict(
                        proposal.model_dump(),
                        review_basis=context["snapshot"].get("review_basis"),
                        decisions=decisions,
                    )
                )
                if proposal and not error
                else None,
                error,
                run["id"],
            ),
        )
        return True

    async def handle(self, conn, case, post, op):
        if op.action == "request":
            return await self.enqueue(conn, case, post)
        draft = await one(
            conn,
            "SELECT * FROM reply_drafts WHERE id=%s AND case_id=%s FOR UPDATE",
            (op.draft_id, case["id"]),
        )
        preview_ok = self.preview_checks.pop(post.id, False)
        if not draft or draft["version"] != op.draft_version:
            return await self.notice(
                conn, case, "案ID・版が現在の案と一致しません。#状況 で確認してください。"
            )
        if draft["status"] in {"discarded", "delivered", "delivery_pending"}:
            return await self.notice(
                conn,
                case,
                "この案は破棄済み、配送済み、または配送待ちです。#状況 で確認してください。",
            )
        if op.action == "send" and draft["reason"] in {"delivery_failed", "delivery_not_sent"}:
            return await self.notice(
                conn,
                case,
                "配送を停止した案です。原因を確認し、"
                f"@{self.service.username} と普通の文章で新しい回答案を依頼してください。",
            )
        if op.action == "discard":
            await self.worker.invalidate(conn, case, "draft_discarded")
            await conn.exec_driver_sql(
                (
                    "UPDATE reply_drafts SET status='discarded',reason='reviewe"
                    "r_discarded' WHERE id=%s"
                ),
                (draft["id"],),
            )
            await self.service.change_state(
                conn, case, "review_pending", "reviewer", "新しい回答案を依頼"
            )
            return await self.notice(
                conn,
                case,
                "案だけを破棄しました。案件は開いたままです。新しい回答案を依頼できます。",
            )
        version = await self.version(conn, case, draft["id"], draft["version"])
        if not version:
            return await self.notice(
                conn, case, "回答案を作成中、または作成できていません。#状況 で確認してください。"
            )
        try:
            _, _, current = await self.material(conn, case)
        except ModelFailure:
            current = None
        if case.get("source_contract_version") and has_source_citation(version["body"]):
            await self.notice(
                conn, case, "出典を送信本文から外した新版を作成します。新版を確認してください。"
            )
            return await self.enqueue(conn, case, post)
        if current != version["input_hash"] or draft["status"] == "stale":
            await self.notice(
                conn,
                case,
                "補足・メモが更新されています。案を作り直すので、新しい版を再確認してください。",
            )
            return await self.enqueue(conn, case, post)
        if (
            draft["status"] != "awaiting_approval"
            or version["questions"]
            or not case["context_complete"]
        ):
            return await self.notice(
                conn,
                case,
                "確認事項または文脈の不足があります。解消後に新しい案を確認してください。",
            )
        if not preview_ok:
            preview_id = await self.service.queue(
                conn,
                case,
                "reply_preview",
                case["reviewer_channel"],
                case["reviewer_root"],
                version["preview_body"],
            )
            # Bind a new preview, and require a fresh confirmation after it is delivered.
            await conn.exec_driver_sql(
                "UPDATE reply_versions SET preview_id=%s WHERE draft_id=%s AND version=%s",
                (preview_id, draft["id"], draft["version"]),
            )
            return await self.notice(
                conn,
                case,
                "確認用表示を確認できないため再表示しました。配送後に内容を再確認し、新しい送信指示をお願いします。",
            )
        approval_id = uuid4()
        await conn.exec_driver_sql(
            (
                "INSERT INTO reply_approvals(id,draft_id,version,reviewer_i"
                "d,post_id,post_revision,body_hash,input_hash) VALUES(%s,%s"
                ",%s,%s,%s,%s,%s,%s)"
            ),
            (
                approval_id,
                draft["id"],
                draft["version"],
                post.user_id,
                post.id,
                post.edit_at,
                version["body_hash"],
                current,
            ),
        )
        delivery = await self.service.queue(
            conn,
            case,
            "answer",
            case["source_channel"],
            case["source_root"],
            version["body"],
            source=post,
        )
        await conn.exec_driver_sql(
            "UPDATE outbox SET reply_approval_id=%s WHERE id=%s", (approval_id, delivery)
        )
        await conn.exec_driver_sql(
            "UPDATE reply_drafts SET status='delivery_pending' WHERE id=%s", (draft["id"],)
        )
        await self.service.change_state(conn, case, "reply_pending", "bot", "回答を配送中")
        await self.notice(
            conn, case, "確認した版を配送待ちにしました。配送結果は #状況 で確認できます。"
        )

    async def refresh_delivery(self, delivery_id):
        async with self.db.session() as conn:
            item = await one(
                conn,
                (
                    "SELECT o.*,a.draft_id,a.version FROM outbox o JOIN reply_a"
                    "pprovals a ON a.id=o.reply_approval_id WHERE o.id=%s"
                ),
                (delivery_id,),
            )
            if not item:
                return True
            case = await one(conn, "SELECT * FROM cases WHERE id=%s", (item["case_id"],))
            version = await self.version(conn, case, item["draft_id"], item["version"])
        return bool(
            await self.refresh_case(case["id"])
            and version
            and await self.live_preview(version, case)
        )

    async def delivery_current(self, conn, case, item):
        approval = await one(
            conn, "SELECT * FROM reply_approvals WHERE id=%s", (item["reply_approval_id"],)
        )
        if not approval or approval["reviewer_id"] != case["reviewer_id"]:
            return False
        version = await self.version(conn, case, approval["draft_id"], approval["version"])
        if (
            not version
            or version["status"] != "delivery_pending"
            or version["current_version"] != approval["version"]
            or case["state"] == "archived"
            or not case["context_complete"]
            or (case.get("source_contract_version") and has_source_citation(version["body"]))
        ):
            return False
        try:
            _, _, current = await self.material(conn, case)
        except ModelFailure:
            return False
        return (
            current == approval["input_hash"] == version["input_hash"]
            and digest(item["body"]) == approval["body_hash"] == version["body_hash"]
            and case["epoch"] == version["epoch"]
            and case["automation_generation"] == version["generation"]
        )

    async def status(self, conn, case):
        draft = await one(
            conn,
            "SELECT * FROM reply_drafts WHERE case_id=%s ORDER BY id DESC LIMIT 1",
            (case["id"],),
        )
        if not draft:
            return f"回答案はありません。@{self.service.username} と下書きを投稿してください。"
        labels = {
            "composing": "作成中",
            "needs_input": "確認事項あり",
            "awaiting_approval": "確認待ち",
            "delivery_pending": "配送待ち",
            "delivered": "配送済み",
            "discarded": "案を破棄済み",
            "stale": "入力更新・再作成が必要",
            "blocked": "作成を停止",
            "delivery_unknown": "配送結果不明・照合待ち",
        }
        state = draft["status"]
        if state == "delivery_pending" and case["state"] == "delivery_blocked":
            state = "delivery_unknown"
        if state in {"awaiting_approval", "needs_input"}:
            version = await self.version(conn, case, draft["id"], draft["version"])
            try:
                _, _, current = await self.material(conn, case)
                if not version or current != version["input_hash"]:
                    state = "stale"
            except ModelFailure:
                state = "blocked"
        return (
            f"回答案: A{draft['id']} v{draft['version']} / {labels[state]}"
            f" / 修正 {draft['revisions']}/3"
        )
