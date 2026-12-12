"""Database-backed worker, separate from reception and outbound delivery."""

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from uuid import uuid4

from psycopg.types.json import Jsonb

from core.crud.database import all_rows, one
from core.crud.usage import service_usage_id
from core.infra.config import RelayError
from core.infra.mattermost import ApiError
from core.schemas.posts import Post, parse_operation
from core.schemas.worker import (
    CASE_CALLS,
    CASE_LIMIT,
    EVENT_CALLS,
    EVENT_SECONDS,
    MAX_OUTPUT_TOKENS,
    MAX_REQUEST_BYTES,
    PRICE_VERSION,
    ModelFailure,
    Proposal,
    ReplyProposal,
    SourceProposal,
    encode,
    managed_skills,
    request,
    reservation,
)
from core.services.presentation import has_source_citation, model_reason_text, prose_text, section

CALL_COLUMNS = ("model_calls", "edit_calls", "source_calls", "perspective_calls")
COST_COLUMNS = ("model_cost_nano", "edit_cost_nano", "source_cost_nano", "perspective_cost_nano")


def allocation(purpose):
    return {
        "general": ("model_calls", "model_cost_nano"),
        "reply_edit": ("edit_calls", "edit_cost_nano"),
        "source_prepare": ("source_calls", "source_cost_nano"),
        "perspective_extract": ("perspective_calls", "perspective_cost_nano"),
    }[purpose]


def case_limits(case):
    sourcing = bool(case.get("source_contract_version"))
    extra = bool(case.get("perspective_scope_id"))
    return (
        (32 if sourcing else 20) + (10 if extra else 0),
        (1_500_000_000 if sourcing else 500_000_000) + (CASE_LIMIT if extra else 0),
    )


class Automation:
    def __init__(
        self,
        service,
        settings,
        gateway=None,
        *,
        force_tool_once=False,
        source_settings=None,
        git=None,
    ):
        self.service, self.settings, self.gateway = service, settings, gateway
        self.db, self.api = service.db, service.api
        self.enabled = settings.enabled
        self.force_tool_once = force_tool_once
        service.automation = self
        from core.services.replies import ReplyManager

        service.replies = self.replies = ReplyManager(service, self)
        from core.services.sources import SourceService

        self.sources = SourceService(self, source_settings, git)
        from core.services.perspectives import PerspectiveService

        self.perspectives = PerspectiveService(self)

    async def validate(self):
        self.settings.require_ready()
        if self.enabled and self.settings.ito_model_evaluation_id is None:
            async with self.db.session() as conn:
                self.settings.ito_model_evaluation_id = await service_usage_id(
                    conn, self.settings.ito_model_profile, self.settings.model_name
                )
        await self.sources.validate_config()
        await self.perspectives.validate()
        async with self.db.session() as conn:
            incompatible = await one(
                conn,
                "SELECT id FROM cases WHERE response_mode='model' AND state<>'archived' "
                "AND (model_profile<>%s OR model_name<>%s) LIMIT 1",
                (self.settings.ito_model_profile, self.settings.model_name),
            )
            if incompatible:
                raise RelayError(
                    "既存のモデル案件と接続設定が異なります。停止・移行を確認してください。"
                )
            if self.enabled:
                evaluation = await one(
                    conn,
                    "SELECT * FROM evaluations WHERE id=%s",
                    (self.settings.ito_model_evaluation_id,),
                )
                if not evaluation or evaluation["profile"] != self.settings.ito_model_profile:
                    raise RelayError("作成済み評価IDとモデル接続profileを一致させてください。")

    async def initialize(self, conn, case, *, allow_sources=False):
        row = await one(
            conn,
            "UPDATE cases SET response_mode='model',model_profile=%s,model_name=%s,"
            "evaluation_id=%s,context_id=%s,state='bot_pending',waiting='bot',"
            "next_action='ITOの説明・確認を待つ' WHERE id=%s RETURNING *",
            (
                self.settings.ito_model_profile,
                self.settings.model_name,
                self.settings.ito_model_evaluation_id,
                uuid4(),
                case["id"],
            ),
        )
        case.update(row)
        if self.sources.enabled and allow_sources:
            await conn.exec_driver_sql(
                "UPDATE cases SET source_contract_version='source-review-v1' WHERE id=%s",
                (case["id"],),
            )
            case["source_contract_version"] = "source-review-v1"
        if allow_sources:
            await self.perspectives.initialize(conn, case)

    async def invalidate(self, conn, case, reason, *, changed_post=None):
        if changed_post or reason in {"source_deleted", "source_permission", "source_changed"}:
            from core.services.perspectives import invalidate_source

            await invalidate_source(conn, case["id"], reason, True, changed_post)
        if case["response_mode"] != "model":
            return
        if changed_post:
            affected = await one(
                conn,
                "SELECT id FROM worker_runs WHERE case_id=%s AND input_refs ? %s LIMIT 1",
                (case["id"], changed_post),
            )
            if not affected:
                return
        await conn.exec_driver_sql(
            "UPDATE cases SET automation_generation=automation_generation+1 WHERE id=%s",
            (case["id"],),
        )
        case["automation_generation"] += 1
        await conn.exec_driver_sql(
            "UPDATE worker_runs SET status=CASE WHEN status IN ('queued','running') THEN "
            "'stale' ELSE status END,proposal=CASE WHEN %s THEN NULL ELSE proposal END,"
            "reason=CASE WHEN status IN ('queued','running') THEN %s ELSE reason END "
            "WHERE case_id=%s AND (purpose<>'perspective_extract' OR %s)",
            (bool(changed_post), reason, case["id"], reason not in {"archived", "reopened"}),
        )
        await conn.exec_driver_sql(
            "UPDATE worker_contexts SET snapshot='{}' WHERE case_id=%s AND "
            "(purpose<>'perspective_extract' OR %s)",
            (case["id"], reason not in {"archived", "reopened"}),
        )
        await conn.exec_driver_sql(
            "UPDATE perspective_events SET status='stale' WHERE case_id=%s AND status='queued' "
            "AND run_id IN (SELECT id FROM worker_runs WHERE status='stale')",
            (case["id"],),
        )
        await conn.exec_driver_sql(
            "UPDATE outbox SET status='canceled',body='',reason=%s WHERE case_id=%s "
            "AND worker_run_id IS NOT NULL AND status IN ('ready','retry_wait')",
            (reason, case["id"]),
        )

        await self.replies.invalidate(conn, case, reason, changed_post)

    async def snapshot(self, conn, case, post):
        rows = await all_rows(
            conn,
            "SELECT p.*,o.kind AS delivery_kind FROM case_posts p LEFT JOIN outbox o "
            "ON o.external_post_id=p.post_id WHERE p.case_id=%s AND NOT p.deleted "
            "AND p.create_ms<=%s ORDER BY p.create_ms,p.post_id",
            (case["id"], post.create_at),
        )
        messages, refs = [], {}
        attachments = False
        for row in rows:
            own_answer = row["user_id"] == self.service.bot_id and row["delivery_kind"] in {
                "answer",
                "bot_answer",
                "bot_question",
            }
            if not own_answer and (
                row["channel_id"] != case["source_channel"] or row["user_id"] == self.service.bot_id
            ):
                continue
            if not own_answer and parse_operation(row["message"], self.service.username).action in {
                "status",
                "complete",
                "reject",
                "reopen",
                "withdraw",
                "send",
                "discard",
                "invalid",
            }:
                continue
            messages.append(
                {"role": "answer" if own_answer else "question", "text": row["message"]}
            )
            refs[row["post_id"]] = row["revision_ms"]
            attachments |= bool(row["file_ids"])
        value = {
            "messages": messages,
            "review_pending": case["review_pending"],
            "clarifications": case["clarification_count"],
            "unread_attachments": attachments,
        }
        prepared = await self.sources.preparation(conn, case)
        if prepared:
            prepared = dict(prepared)
            prepared["result"] = {key: prepared["result"][key] for key in ("facts", "unread")}
            value["source_preparation"] = prepared
            value["unread_attachments"] = bool(prepared["result"]["unread"])
        if not messages or len(encode(value).encode()) > MAX_REQUEST_BYTES:
            raise ModelFailure("context_limit")
        return value, refs

    async def enqueue(self, conn, case, post, event_key, *, skip_prepare=False):
        await self.invalidate(conn, case, "new_information")
        if case["model_blocked"]:
            return await self.handoff(
                conn, case, post, "利用量未確定のため追加生成を止めています。"
            )
        try:
            snapshot, refs = await self.snapshot(conn, case, post)
        except ModelFailure:
            return await self.handoff(conn, case, post, "文脈の上限または未確認範囲があります。")
        source_request = None
        if case.get("source_contract_version") and not skip_prepare:
            try:
                source_request = await self.sources.request(conn, case, post)
            except ModelFailure as exc:
                if not case["review_pending"]:
                    await self.service.change_state(
                        conn, case, "awaiting_user", "requester", "資料の指定を待つ"
                    )
                return await self.service.notice(conn, case, post, model_reason_text(exc.code))
        purpose = "source_prepare" if source_request else "general"
        _, skill = managed_skills(purpose)
        digest = hashlib.sha256(encode([snapshot, refs]).encode()).hexdigest()
        context = await one(
            conn,
            "INSERT INTO worker_contexts(id,case_id,snapshot,input_refs,input_hash,ski"
            "ll_version,purpose) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(case_id,purpose) DO UPDATE SET "
            "snapshot=EXCLUDED.snapshot,input_refs=EXCLUDED.input_refs,"
            "input_hash=EXCLUDED.input_hash,skill_version=EXCLUDED.skill_version RETURNING id",
            (uuid4(), case["id"], Jsonb(snapshot), Jsonb(refs), digest, skill, purpose),
        )
        await conn.exec_driver_sql(
            "INSERT INTO worker_runs(id,case_id,context_id,event_key,trigger_post_id,generation,"
            "epoch,input_hash,input_refs,skill_version,profile,model) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(event_key) DO NOTHING",
            (
                uuid4(),
                case["id"],
                context["id"],
                event_key,
                post.id,
                case["automation_generation"],
                case["epoch"],
                digest,
                Jsonb(refs),
                skill,
                case["model_profile"],
                case["model_name"],
            ),
        )
        await conn.exec_driver_sql(
            "UPDATE worker_runs SET purpose=%s,schema_version=%s,source"
            "_request=%s,source_generation=%s,deadline_at=CASE WHEN %s "
            "THEN now()+interval '180 seconds' ELSE NULL END WHERE even"
            "t_key=%s",
            (
                purpose,
                "source_proposal/v1" if source_request else "case_proposal/v1",
                Jsonb(source_request or {}),
                case.get("source_generation", 0),
                bool(source_request),
                event_key,
            ),
        )
        if not case["review_pending"]:
            await self.service.change_state(
                conn, case, "bot_pending", "bot", "ITOの説明・確認を待つ"
            )
        await self.service.notice(
            conn, case, post, "ITOが説明・確認を進めます。#状況 で進み具合を確認できます。"
        )

    async def fresh(self, conn, case, run):
        if run.get("purpose") == "perspective_extract":
            return await self.perspectives.fresh(conn, case, run)
        if not await self.perspectives.fresh_dependencies(conn, run):
            return False
        if (
            not case
            or case["state"] == "archived"
            or case["automation_generation"] != run["generation"]
            or case["epoch"] != run["epoch"]
        ):
            return False
        if not await self.sources.fresh(conn, case, run):
            return False
        if run.get("purpose") == "reply_edit" and not await self.replies.fresh(conn, case, run):
            return False
        for post_id, revision in run["input_refs"].items():
            saved = await one(
                conn,
                "SELECT revision_ms,deleted FROM case_posts WHERE post_id=%s AND case_id=%s",
                (post_id, case["id"]),
            )
            if not saved or saved["deleted"] or saved["revision_ms"] != revision:
                return False
        channels = await all_rows(
            conn,
            "SELECT active,complete FROM channel_sync WHERE channel_id IN (%s,%s)",
            (case["source_channel"], case["reviewer_channel"]),
        )
        return (
            case["context_complete"]
            and len(channels) == 2
            and all(c["active"] and c["complete"] for c in channels)
        )

    async def refresh(self, run):
        if not await self.perspectives.refresh_dependencies(run["case_id"]):
            return False
        if run.get("purpose") == "perspective_extract":
            return await self.perspectives.verify(run["source_request"]["evidence"])
        if not await self.sources.refresh(run["case_id"]):
            return False
        if run.get("purpose") == "reply_edit":
            await self.replies.refresh_case(run["case_id"])
            async with self.db.session() as conn:
                case = await one(conn, "SELECT * FROM cases WHERE id=%s", (run["case_id"],))
                return bool(case and await self.fresh(conn, case, run))
        # GETs outside DB locks; source edits/deletions cannot hide in a recovery gap.
        for post_id in run["input_refs"]:
            try:
                post = Post.from_dict(await self.api.post(post_id))
                await self.api.membership(post.channel_id, self.service.bot_id)
            except ApiError as exc:
                async with self.db.session() as conn:
                    case = await one(
                        conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (run["case_id"],)
                    )
                    if case:
                        if exc.code == "404":
                            await conn.exec_driver_sql(
                                "UPDATE case_posts SET message='',file_ids='[]',"
                                "deleted=true WHERE post_id=%s",
                                (post_id,),
                            )
                            await self.invalidate(conn, case, "input_changed", changed_post=post_id)
                        else:
                            await conn.exec_driver_sql(
                                "UPDATE cases SET context_complete=false WHERE id=%s", (case["id"],)
                            )
                return False
            async with self.db.session() as conn:
                case = await one(
                    conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (run["case_id"],)
                )
                if not case:
                    return False
                await self.service.save_context(conn, case, post)
        return True

    async def claim(self):
        async with self.db.session() as conn:
            candidates = await all_rows(
                conn,
                "SELECT id,case_id FROM worker_runs WHERE "
                "status='queued' AND purpose<>'perspective_extract' ORDER BY "
                "created_at,id LIMIT 20",
            )
        for candidate in candidates:
            async with self.db.session() as conn:
                case = await one(
                    conn,
                    "SELECT * FROM cases WHERE id=%s FOR UPDATE SKIP LOCKED",
                    (candidate["case_id"],),
                )
                run = await one(
                    conn,
                    "SELECT * FROM worker_runs WHERE id=%s FOR UPDATE SKIP LOCKED",
                    (candidate["id"],),
                )
                if not case or not run or run["status"] != "queued":
                    continue
                if not await self.fresh(conn, case, run):
                    if run.get("purpose") == "reply_edit":
                        await self.replies.stale_run(conn, case, run)
                    else:
                        await conn.exec_driver_sql(
                            "UPDATE worker_runs SET status='stale',reason='input_changed' "
                            "WHERE id=%s",
                            (run["id"],),
                        )
                    continue
                context = await one(
                    conn,
                    "SELECT snapshot FROM worker_contexts WHERE id=%s AND input_hash=%s",
                    (run["context_id"], run["input_hash"]),
                )
                if not context or not context["snapshot"]:
                    await conn.exec_driver_sql(
                        "UPDATE worker_runs SET status='stale',reason='context_unavailable' "
                        "WHERE id=%s",
                        (run["id"],),
                    )
                    continue
                await conn.exec_driver_sql(
                    "UPDATE worker_runs SET status='running',lease_until=now()+"
                    "interval '70 seconds' WHERE id=%s",
                    (run["id"],),
                )
                return run, context["snapshot"]
        return None

    async def reserve(self, run, value):
        upper, cost = reservation(value)
        async with self.db.session() as conn:
            case = await one(conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (run["case_id"],))
            saved = await one(
                conn, "SELECT * FROM worker_runs WHERE id=%s FOR UPDATE", (run["id"],)
            )
            if (
                not case
                or not saved
                or saved["status"] != "running"
                or not await self.fresh(conn, case, run)
            ):
                raise ModelFailure("stale_execution")
            evaluation = await one(
                conn, "SELECT * FROM evaluations WHERE id=%s FOR UPDATE", (case["evaluation_id"],)
            )
            await self.perspectives.bind_reply_inputs(conn, run)
            purpose = (
                "source_prepare"
                if run.get("source_request", {}).get("kind") == "trial"
                else run.get("purpose", "general")
            )
            counter, amount = allocation(purpose)
            calls, spent = case[counter], case[amount]
            sourcing = purpose == "source_prepare"
            total_calls, total_cost = case_limits(case)
            if (
                case["model_blocked"]
                or calls >= (12 if sourcing else CASE_CALLS)
                or saved["calls"] >= (6 if sourcing else EVENT_CALLS)
                or spent + cost > (1_000_000_000 if sourcing else CASE_LIMIT)
                or sum(case.get(c, 0) for c in CALL_COLUMNS) >= total_calls
                or sum(case.get(c, 0) for c in COST_COLUMNS) + cost > total_cost
                or not evaluation
                or (
                    evaluation["limit_nano"] is not None
                    and evaluation["spent_nano"] + cost > evaluation["limit_nano"]
                )
            ):
                raise ModelFailure("budget_limit")
            call_id = uuid4()
            await conn.exec_driver_sql(
                f"UPDATE cases SET {counter}={counter}+1,{amount}={amount}+%s WHERE id=%s",
                (cost, case["id"]),
            )
            await conn.exec_driver_sql(
                "UPDATE evaluations SET spent_nano=spent_nano+%s WHERE id=%s",
                (cost, case["evaluation_id"]),
            )
            await conn.exec_driver_sql(
                "UPDATE worker_runs SET calls=calls+1 WHERE id=%s", (run["id"],)
            )
            await conn.exec_driver_sql(
                "INSERT INTO model_calls(id,run_id,sequence,status,reserved_nano,charged_nano,"
                "input_bound,price_version) VALUES(%s,%s,%s,'sending',%s,%s,%s,%s)",
                (call_id, run["id"], saved["calls"] + 1, cost, cost, upper, PRICE_VERSION),
            )
        return call_id

    async def settle(self, run, call_id, usage):
        async with self.db.session() as conn:
            case = await one(conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (run["case_id"],))
            if not case:
                return False
            evaluation = await one(
                conn, "SELECT * FROM evaluations WHERE id=%s FOR UPDATE", (case["evaluation_id"],)
            )
            call = await one(conn, "SELECT * FROM model_calls WHERE id=%s FOR UPDATE", (call_id,))
            if not call or call["status"] != "sending":
                return False
            known = bool(
                usage
                and usage.valid()
                and usage.input_tokens <= call["input_bound"]
                and usage.output_tokens <= MAX_OUTPUT_TOKENS
            )
            charged = (
                (usage.source_cost if run.get("purpose") == "source_prepare" else usage.cost)
                if known
                else call["reserved_nano"]
            )
            if charged > call["reserved_nano"]:
                known, charged = False, call["reserved_nano"]
            await conn.exec_driver_sql(
                "UPDATE model_calls SET status=%s,charged_nano=%s,input_tokens=%s,output_tokens=%s "
                "WHERE id=%s",
                (
                    "completed" if known else "unknown",
                    charged,
                    usage.input_tokens if known else None,
                    usage.output_tokens if known else None,
                    call_id,
                ),
            )
            delta = charged - call["reserved_nano"]
            _, amount = allocation(
                "source_prepare"
                if run.get("source_request", {}).get("kind") == "trial"
                else run.get("purpose", "general")
            )
            await conn.exec_driver_sql(
                f"UPDATE cases SET {amount}={amount}+%s,"
                "model_blocked=model_blocked OR %s WHERE id=%s",
                (delta, not known, case["id"]),
            )
            await conn.exec_driver_sql(
                "UPDATE evaluations SET spent_nano=spent_nano+%s WHERE id=%s",
                (delta, evaluation["id"]),
            )
            return known

    async def handoff(self, conn, case, post, reason, *, run=None, answer=None):
        dependency = None
        if answer:
            dependency = await self.service.queue(
                conn,
                case,
                "bot_answer",
                case["source_channel"],
                case["source_root"],
                prose_text(answer) + "\n\n判断が必要な部分は、内容を確認して回答をまとめます。",
                run=run,
            )
        await self.service.ensure_reviewer(conn, case, post, dependency=dependency, run=run)
        await self.service.queue(
            conn,
            case,
            "review_note",
            case["reviewer_channel"],
            case["reviewer_root"],
            section("担当者への確認", prose_text(reason)),
            run=run,
            depends_on=dependency,
        )
        await conn.exec_driver_sql(
            "UPDATE cases SET review_pending=true WHERE id=%s", (case["id"],)
        )
        case["review_pending"] = True
        await self.service.change_state(
            conn, case, "review_pending", "reviewer", "担当者の判断を待つ"
        )
        await self.service.queue(
            conn,
            case,
            "notice",
            case["source_channel"],
            case["source_root"],
            "内容を確認しています。#状況 で進み具合を確認できます。",
            run=run,
        )

    async def accept(self, run, proposal=None, error=""):
        async with self.db.session() as conn:
            case = await one(conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (run["case_id"],))
            saved = await one(
                conn, "SELECT * FROM worker_runs WHERE id=%s FOR UPDATE", (run["id"],)
            )
            if not saved or saved["status"] != "running" or not await self.fresh(conn, case, run):
                if saved and saved["status"] == "running":
                    await conn.exec_driver_sql(
                        "UPDATE worker_runs SET status='stale',reason='stale_execution' "
                        "WHERE id=%s",
                        (run["id"],),
                    )
                    if run.get("purpose") == "reply_edit":
                        await self.replies.stale_run(conn, case, run)
                return False
            if run.get("purpose") == "reply_edit":
                return await self.replies.accept(conn, case, run, proposal, error)
            if error:
                proposal = None
            source = await one(
                conn, "SELECT * FROM case_posts WHERE post_id=%s", (run["trigger_post_id"],)
            )
            post = Post(
                id=source["post_id"],
                channel_id=source["channel_id"],
                user_id=source["user_id"],
                root_id=source["root_id"],
                message=source["message"],
                create_at=source["create_ms"],
            )
            if run.get("purpose") == "source_prepare" and proposal and not error:
                if run["source_request"].get("review_required") or (
                    case["review_pending"]
                    and run["source_request"].get("operation") in {"replace", "refresh", "exclude"}
                ):
                    proposal = proposal.model_copy(update={"action": "needs_review"})
                try:
                    report = await self.sources.report(conn, case, proposal, run)
                except ModelFailure as exc:
                    proposal, error = None, exc.code
                else:
                    await conn.exec_driver_sql(
                        "UPDATE worker_runs SET status='accepted',proposal=%s WHERE id=%s",
                        (Jsonb(proposal.model_dump()), run["id"]),
                    )
                    if proposal.action == "answer":
                        await self.enqueue(
                            conn, case, post, run["event_key"] + ":source_answer", skip_prepare=True
                        )
                        return True
                    if proposal.action == "needs_review":
                        explanation = None
                        if run["source_request"].get("mixed_explanation") and proposal.facts:
                            prepared = await self.sources.preparation(conn, case)
                            facts = "\n".join(p.text for p in proposal.facts)
                            if not has_source_citation(facts, prepared["citations"].values()):
                                explanation = facts
                        report += "\n\n" + await self.perspectives.report(conn, run)
                        await self.handoff(conn, case, post, report, run=run, answer=explanation)
                        await self.perspectives.bind_preview(conn, run)
                        return True
                    proposal = Proposal(
                        action="ask_user",
                        answer_text=None,
                        question_text=proposal.question_text,
                        review_question=None,
                        missing_facts=proposal.missing_facts,
                    )
            if proposal:
                proposal = Proposal.model_validate(proposal.model_dump())
                prepared = await self.sources.preparation(conn, case)
                if prepared:
                    try:
                        if proposal.answer_text and not proposal.citations:
                            raise ModelFailure("source_citation")
                        await self.sources.citations(conn, case, proposal.citations)
                        if has_source_citation(
                            proposal.answer_text or proposal.question_text,
                            prepared["citations"].values(),
                        ):
                            raise ModelFailure("citation_in_body")
                    except ModelFailure as exc:
                        proposal, error = None, exc.code
            if error or (
                proposal.action == "ask_user"
                and (case["clarification_count"] >= 2 or case["review_pending"])
            ):
                await self.handoff(
                    conn,
                    case,
                    post,
                    model_reason_text(error or "clarification_limit"),
                    run=run,
                )
            elif proposal.action == "needs_review":
                details = proposal.review_question
                if proposal.missing_facts:
                    details += "\n未確認: " + " / ".join(proposal.missing_facts)
                await self.handoff(conn, case, post, details, run=run, answer=proposal.answer_text)
            else:
                question = proposal.action == "ask_user"
                if question:
                    await conn.exec_driver_sql(
                        "UPDATE cases SET clarification_count=clarification_count+1 WHERE id=%s",
                        (case["id"],),
                    )
                await self.service.queue(
                    conn,
                    case,
                    "bot_question" if question else "bot_answer",
                    case["source_channel"],
                    case["source_root"],
                    prose_text(proposal.question_text if question else proposal.answer_text),
                    run=run,
                )
                if not case["review_pending"]:
                    await self.service.change_state(
                        conn, case, "reply_pending", "bot", "回答の配送"
                    )
            await conn.exec_driver_sql(
                "UPDATE worker_runs SET status=%s,proposal=%s,reason=%s WHERE id=%s",
                (
                    "failed" if error else "accepted",
                    Jsonb(proposal.model_dump()) if proposal else None,
                    error,
                    run["id"],
                ),
            )
            return True

    async def process_one(self):
        claimed = await self.claim()
        if not claimed:
            return False
        run, snapshot = claimed
        call_id = None
        error, proposal = "", None
        sourcing = run.get("purpose") == "source_prepare"
        try:
            seconds = (
                max(0, (run["deadline_at"] - datetime.now(UTC)).total_seconds())
                if sourcing and run.get("deadline_at")
                else EVENT_SECONDS
            )
            async with asyncio.timeout(seconds):
                if sourcing:
                    snapshot = await self.sources.prepare(run, snapshot)
                items = [{"role": "user", "content": encode(snapshot)}]
                private_stage = sourcing and self.perspectives.enabled
                prepare_limit = 5 if private_stage else 6
                for step in range(prepare_limit if sourcing else EVENT_CALLS):
                    if not await self.refresh(run):
                        raise ModelFailure("context_unavailable")
                    if sourcing:
                        async with self.db.session() as conn:
                            read_refs = await all_rows(
                                conn,
                                "SELECT citation,location FROM source_reads WHERE run_id=%s "
                                "AND NOT (location ? 'git_loaded')",
                                (run["id"],),
                            )
                        items.append(
                            {
                                "role": "user",
                                "content": encode({"application_read_coverage": read_refs}),
                            }
                        )
                    value = request(
                        items,
                        force_tool=self.force_tool_once,
                        model=self.settings.model_name,
                        purpose=run.get("purpose", "general"),
                    )
                    self.force_tool_once = False
                    if sourcing:
                        from core.schemas.worker import bind_citations, bind_material_tools

                        async with self.db.session() as conn:
                            budget = await one(
                                conn,
                                "SELECT source_calls FROM cases WHERE id=%s",
                                (run["case_id"],),
                            )
                        if run["source_request"].get("review_required"):
                            # This route already requires a reviewer. Match the wire contract
                            # to the application's disposition before decoding the result.
                            fields = value["text"]["format"]["schema"]["properties"]
                            fields["action"]["enum"] = ["needs_review"]
                            fields["question_text"] = {"type": "null"}
                        bind_citations(value, [r["citation"] for r in read_refs])
                        bind_material_tools(value, snapshot["materials"])
                        remaining = min(
                            prepare_limit - step,
                            (11 if private_stage else 12) - budget["source_calls"],
                        )
                        if remaining <= 0:
                            raise ModelFailure("budget_limit")
                        value["instructions"] += (
                            f"\nこの実行の残り呼出しは今回を含め{remaining}回です。"
                            "最後の呼出しでは読めた根拠と未読を構造化して返してください。"
                        )
                        if remaining <= 1:
                            value["tool_choice"] = "none"
                        elif not read_refs and value["tool_choice"] == "auto":
                            value["tool_choice"] = "required"
                    elif snapshot.get("source_preparation"):
                        from core.schemas.worker import bind_citations

                        bind_citations(value, snapshot["source_preparation"]["citations"].keys())
                    call_id = await self.reserve(run, value)
                    if sourcing or snapshot.get("source_preparation"):
                        async with self.db.session() as conn:
                            await conn.exec_driver_sql(
                                "UPDATE model_calls SET input_payload=%"
                                "s,visual_input=%s,price_version=%s WHE"
                                "RE id=%s",
                                (
                                    Jsonb(value),
                                    any(
                                        isinstance(item.get("content"), list)
                                        and any(
                                            c.get("type") == "input_image" for c in item["content"]
                                        )
                                        for item in value["input"]
                                    ),
                                    PRICE_VERSION + ("-source-upper-v1" if sourcing else ""),
                                    call_id,
                                ),
                            )
                    turn = await self.gateway.respond(value)
                    known = await self.settle(run, call_id, turn.usage)
                    call_id = None
                    if not known:
                        raise ModelFailure("usage_unknown")
                    if turn.error:
                        raise ModelFailure(turn.error)
                    if turn.proposal:
                        schema = (
                            SourceProposal
                            if sourcing
                            else ReplyProposal
                            if run.get("purpose") == "reply_edit"
                            else Proposal
                        )
                        proposal = schema.model_validate(turn.proposal.model_dump())
                        break
                    if len(turn.calls) != 1:
                        raise ModelFailure("invalid_tool")
                    tool = turn.calls[0]
                    args = json.loads(tool["arguments"])
                    images = []
                    if tool["name"] == "get_case_context" and args == {}:
                        result = snapshot
                    elif sourcing:
                        try:
                            result, images = await self.sources.tool(run, tool["name"], args)
                        except ModelFailure as exc:
                            if exc.code not in {
                                "source_unread",
                                "source_range",
                                "source_path",
                                "source_pages",
                                "source_comparison",
                                "source_pdf",
                                "source_encrypted",
                            }:
                                raise
                            result = {"unread": True, "reason": model_reason_text(exc.code)}
                    else:
                        raise ModelFailure("invalid_tool")
                    items.extend(turn.continuation)
                    items.append(
                        {
                            "type": "function_call_output",
                            "call_id": tool["call_id"],
                            "output": encode(result),
                        }
                    )
                    if images:
                        items.append(
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "input_text",
                                        "text": "Bound PDF page: " + result["reference"],
                                    },
                                    *images,
                                ],
                            }
                        )
                if proposal is None:
                    raise ModelFailure("call_limit")
                if (
                    sourcing
                    and isinstance(proposal, SourceProposal)
                    and (
                        proposal.action == "needs_review"
                        or run["source_request"].get("review_required")
                    )
                ):
                    try:
                        await self.perspectives.apply(run, proposal)
                    except ModelFailure as exc:
                        async with self.db.session() as conn:
                            case = await one(
                                conn, "SELECT * FROM cases WHERE id=%s", (run["case_id"],)
                            )
                            await self.perspectives.notice(
                                conn,
                                case,
                                section(
                                    "観点の照合は未完了",
                                    model_reason_text(exc.code)
                                    + "資料の準備結果とは区別してください。",
                                ),
                            )

        except ModelFailure as exc:
            error = exc.code
        except TimeoutError:
            error = "event_timeout"
        except asyncio.CancelledError:
            if call_id:
                await asyncio.shield(self.settle(run, call_id, None))
            raise
        except Exception:
            error = "model_invalid"
        if call_id:
            await self.settle(run, call_id, None)
        if sourcing and error:
            # Partial acquisition may have committed a new material version.
            # Failure reporting can use that generation, but a competing user
            # operation still wins through automation_generation and epoch.
            async with self.db.session() as conn:
                current = await one(conn, "SELECT * FROM cases WHERE id=%s", (run["case_id"],))
                if current and current["automation_generation"] == run["generation"]:
                    run["source_generation"] = current["source_generation"]
                    await conn.exec_driver_sql(
                        "UPDATE worker_runs SET source_generation=%s WHERE id=%s",
                        (run["source_generation"], run["id"]),
                    )
        await self.refresh(run)
        await self.accept(run, proposal, error)
        return True

    async def recover(self):
        async with self.db.session() as conn:
            ids = await all_rows(
                conn,
                "SELECT id,case_id FROM worker_runs r WHERE status='running' OR EXISTS "
                "(SELECT 1 FROM model_calls c WHERE c.run_id=r.id AND c.status='sending')",
            )
        for item in ids:
            async with self.db.session() as conn:
                case = await one(
                    conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (item["case_id"],)
                )
                run = await one(
                    conn, "SELECT * FROM worker_runs WHERE id=%s FOR UPDATE", (item["id"],)
                )
                pending = await one(
                    conn,
                    "SELECT id FROM model_calls WHERE run_id=%s AND status='sending' LIMIT 1",
                    (run["id"],),
                )
                if not pending and run["status"] == "running":
                    await conn.exec_driver_sql(
                        "UPDATE worker_runs SET status='queued',lease_until=NULL WHERE id=%s",
                        (run["id"],),
                    )
                elif pending:
                    await conn.exec_driver_sql(
                        "UPDATE model_calls SET status='unknown' WHERE run_id=%s "
                        "AND status='sending'",
                        (run["id"],),
                    )
                    await conn.exec_driver_sql(
                        "UPDATE cases SET model_blocked=true WHERE id=%s", (case["id"],)
                    )
            if pending and run["status"] == "running":
                if run["purpose"] == "perspective_extract":
                    async with self.db.session() as conn:
                        await conn.exec_driver_sql(
                            "UPDATE worker_runs SET "
                            "status='failed',reason='model_outcome_unknown' WHERE id=%s",
                            (run["id"],),
                        )
                        await conn.exec_driver_sql(
                            "UPDATE perspective_events SET status='failed' WHERE run_id=%s",
                            (run["id"],),
                        )
                else:
                    await self.accept(run, error="model_outcome_unknown")

    async def loop(self):
        while True:
            if not await self.process_one():
                await asyncio.sleep(0.2)
