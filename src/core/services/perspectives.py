"""Scoped, human-confirmed knowledge. Models propose; transactions adopt and route."""

import asyncio
import hashlib
import json
import re
from collections import Counter
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from core.crud.database import all_rows, one
from core.infra.config import RelayError
from core.infra.mattermost import ApiError
from core.schemas.perspectives import (
    CandidatePoint,
    PerspectiveApplicationProposal,
    PerspectiveProposal,
    application_schema,
)
from core.schemas.posts import Post
from core.schemas.worker import ModelFailure, encode, managed_skills, request
from core.services.perspective_text import (
    application_text,
    candidate_diff,
    candidate_text,
    evidence_text,
    point_text,
)
from core.services.presentation import model_reason_text, prose_text, section
from core.services.retention import (
    _invalidate_source_graph,
    evidence_fresh,
    graph_lock,
    invalidate_point,
    invalidate_source,
    redact_dependencies,
)
from core.services.retention import (
    purge_knowledge as purge_knowledge,
)
from core.services.retention import (
    rebuild_search as rebuild_search,
)

CONTRACT = "review-perspectives-v1"


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":")
        ).encode()
    ).hexdigest()


def label(row):
    return f"K{row['number']}v{row['version']}"


def finding_evidence(point, messages, evidence, *, require_attribution):
    explicit = {m["reference"]: m for m in messages if m["role"] == "reviewer"}
    sources = {m["reference"] for m in messages if m["role"] == "source"}
    allowed = set(explicit) | sources
    cited = set(point.references)
    contrary = set(point.counter_references)
    if contrary - allowed:
        raise ModelFailure("perspective_evidence")
    if require_attribution:
        statements = [explicit[k] for k in cited & explicit.keys()]
        if not point.finding_quote or not any(point.finding_quote in m["text"] for m in statements):
            raise ModelFailure("perspective_evidence")
        if not point.reason_quote or not any(point.reason_quote in m["text"] for m in statements):
            issue = "担当者が明示した理由を確認してください。"
            if issue not in point.unresolved:
                point.unresolved = [*point.unresolved[:5], issue]
            point.reason = "担当者の理由は未確認です。"
            point.reason_quote = None
        else:
            # The first reply that used each statement is *after* the reviewer spoke.
            # It can attest to retention, never to the bot having raised it first.
            versions = [
                m["first_reply_version"]
                for m in statements
                if m.get("first_reply_version")
                and (point.finding_quote in m["text"] or point.reason_quote in m["text"])
            ]
            first_version = min(versions, default=0)
            if any(
                m["role"] == "previous_draft"
                and m.get("reply_version", first_version) < first_version
                and point.finding_quote in m["text"]
                and point.reason_quote in m["text"]
                for m in messages
            ):
                return None
    classified = []
    for ref in evidence:
        key = ref["reference"]
        if key in contrary and key in cited:
            basis = "both"
        elif key in contrary:
            basis = "counter"
        elif key in allowed and key in cited:
            basis = "support"
        else:
            basis = "context"
        classified.append(dict(ref, basis=basis))
    return classified


def search_terms(text):
    return {
        word[i : i + 2]
        for word in re.findall(r"[^\W_]+", text.casefold())
        for i in range(max(1, len(word) - 1))
    }


class PerspectiveService:
    def __init__(self, worker):
        self.worker, self.service = worker, worker.service
        self.db, self.api = worker.db, worker.api
        self.enabled = worker.settings.ito_perspectives_enabled
        # Only an isolated evaluation worker restricts its own visible knowledge further.
        self.excluded_versions = frozenset()
        self.checks = {}
        self.db.perspectives = self

    async def validate(self):
        if self.enabled:
            async with self.db.session() as conn:
                evaluation = await one(
                    conn,
                    "SELECT * FROM evaluations WHERE id=%s",
                    (self.worker.settings.ito_model_evaluation_id,),
                )
                if not evaluation or evaluation["contract_version"] != CONTRACT:
                    raise RelayError("観点対応にはreview-perspectives-v1の評価IDが必要です。")

    async def initialize(self, conn, case):
        if not self.enabled:
            return
        evaluation = await one(
            conn, "SELECT contract_version FROM evaluations WHERE id=%s", (case["evaluation_id"],)
        )
        if not evaluation or evaluation["contract_version"] != CONTRACT:
            raise ModelFailure("perspective_activation")
        scope = await one(
            conn,
            "INSERT INTO perspective_scopes(id,evaluation_id,reviewer_id,corpus) "
            "VALUES(%s,%s,%s,%s) ON CONFLICT(evaluation_id,reviewer_id,corpus) "
            "DO UPDATE SET corpus=EXCLUDED.corpus RETURNING id",
            (
                uuid4(),
                case["evaluation_id"],
                case["reviewer_id"],
                self.worker.settings.ito_perspectives_corpus,
            ),
        )
        case["perspective_scope_id"] = scope["id"]
        await conn.exec_driver_sql(
            "UPDATE cases SET perspective_scope_id=%s WHERE id=%s", (scope["id"], case["id"])
        )

    async def notice(self, conn, case, text):
        return await self.service.queue(
            conn, case, "notice", case["reviewer_channel"], case["reviewer_root"], text
        )

    async def event(
        self, conn, case, key, kind, post_id, *, approval=None, candidate=None, instruction=""
    ):
        if not self.enabled or not case.get("perspective_scope_id"):
            return
        await conn.exec_driver_sql(
            "INSERT INTO perspective_events(event_key,case_id,approval_id,candidate_id,"
            "kind,trigger_post,instruction) VALUES(%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT(event_key) DO NOTHING",
            (key, case["id"], approval, candidate, kind, post_id, instruction),
        )

    async def delivered(self, conn, case, item):
        if item["kind"] == "answer" and item["reply_approval_id"]:
            await self.event(
                conn,
                case,
                "perspective:delivery:" + str(item["reply_approval_id"]),
                "extract",
                str(item["external_post_id"] or ""),
                approval=item["reply_approval_id"],
            )

    async def recover_events(self):
        if not self.enabled:
            return
        async with self.db.session() as conn:
            await conn.exec_driver_sql(
                "INSERT INTO perspective_events(event_key,case_id,approval_id,kind,trigger_post) "
                "SELECT 'perspective:delivery:'||o.reply_approval_id::text,o.case_i"
                "d,o.reply_approval_id,'extract',o.external_post_id "
                "FROM outbox o JOIN cases c ON c.id=o.case_id WHERE "
                "o.kind='answer' AND o.status='sent' "
                "AND o.reply_approval_id IS NOT NULL AND c.perspective_scope_id IS "
                "NOT NULL AND NOT c.source_deleting "
                "ON CONFLICT(event_key) DO NOTHING"
            )

    async def node(
        self, conn, scope, key, case_id, kind, version=1, metadata=None, confirmation="observed"
    ):
        await conn.exec_driver_sql(
            "INSERT INTO perspective_nodes(scope_id,id,case_id,kind,version,metadata,confirmation) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(scope_id,id) DO NOTHING",
            (scope, key, case_id, kind, version, Jsonb(metadata or {}), confirmation),
        )
        saved = await one(
            conn,
            "SELECT kind,version FROM perspective_nodes WHERE scope_id=%s AND id=%s",
            (scope, key),
        )
        if saved != {"kind": kind, "version": version}:
            raise ModelFailure("perspective_relation")

    async def relation(
        self,
        conn,
        scope,
        source,
        target,
        kind,
        *,
        evidence=None,
        confirmation="confirmed",
        reason="",
    ):
        if source == target:
            raise ModelFailure("perspective_relation")
        endpoint_types = {
            "supports": ({"evidence"}, {"candidate", "perspective", "application"}),
            "counters": ({"evidence"}, {"candidate", "perspective"}),
            "requires-condition": ({"perspective"}, {"condition"}),
            "has-exception": ({"perspective"}, {"exception"}),
            "supersedes": ({"perspective"}, {"perspective"}),
            "applied-in": ({"perspective", "candidate"}, {"application"}),
            "evaluated-by": ({"application"}, {"evaluation"}),
            "proposes-change": ({"evaluation"}, {"candidate"}),
            "depends-on": ({"run", "application"}, {"perspective", "application"}),
        }
        endpoints = await all_rows(
            conn,
            "SELECT id,kind FROM perspective_nodes WHERE scope_id=%s AND id=ANY(%s)",
            (scope, [source, target]),
        )
        kinds = {r["id"]: r["kind"] for r in endpoints}
        allowed_source, allowed_target = endpoint_types.get(kind, (set(), set()))
        if kinds.get(source) not in allowed_source or kinds.get(target) not in allowed_target:
            raise ModelFailure("perspective_relation")

        if kind == "applied-in" and kinds[source] == "candidate":
            trial_app = await one(
                conn,
                "SELECT a.id FROM perspective_applications a, jsonb_each_text(a.bindings) b "
                "WHERE a.scope_id=%s AND a.trial_candidate_id IS NOT NULL "
                "AND 'R'||a.id||'v'||a.version=%s AND b.value=%s",
                (scope, target, "trial:" + source),
            )
            if not trial_app:
                raise ModelFailure("perspective_relation")
        if kind in {"supersedes", "depends-on"}:
            cycle = await one(
                conn,
                "WITH RECURSIVE walk(id) AS (SELECT target FROM perspective_relations "
                "WHERE scope_id=%s AND source=%s AND kind=%s UNION SELECT r.target "
                "FROM perspective_relations r JOIN walk w ON r.source=w.id "
                "WHERE r.scope_id=%s AND r.kind=%s) SELECT id FROM walk WHERE id=%s LIMIT 1",
                (scope, target, kind, scope, kind, source),
            )
            if cycle:
                raise ModelFailure("perspective_relation")
        await conn.exec_driver_sql(
            "INSERT INTO perspective_relations(id,scope_id,source,target,kind,evidence,"
            "confirmation,reason) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT(scope_id,source,target,kind) DO NOTHING",
            (uuid4(), scope, source, target, kind, Jsonb(evidence or []), confirmation, reason),
        )

    async def evidence_status(self, evidence):
        """Remote reads are outside application transactions. No source body is returned."""
        for ref in evidence:
            case_id = ref["case_id"]
            async with self.db.session() as conn:
                case = await one(conn, "SELECT * FROM cases WHERE id=%s", (case_id,))
            if (
                not case
                or case["source_deleting"]
                or case["perspective_evidence_generation"] != ref.get("generation", 0)
            ):
                return "invalid", case_id
            try:
                for channel in {case["source_channel"], case["reviewer_channel"]}:
                    await self.api.membership(channel, self.service.bot_id)
                    await self.api.membership(channel, case["reviewer_id"])
                if ref["kind"] == "post":
                    post = Post.from_dict(await self.api.post(ref["post_id"]))
                    if (
                        post.delete_at
                        or digest(post.message) != ref["hash"]
                        or post.channel_id != ref["channel_id"]
                    ):
                        return "invalid", case_id
                elif ref["kind"] == "material":
                    if not await self.worker.sources.refresh(UUID(case_id)):
                        async with self.db.session() as conn:
                            material = await one(
                                conn,
                                "SELECT status FROM source_materials WHERE id=%s",
                                (ref["material_id"],),
                            )
                        return (
                            "invalid"
                            if not material or material["status"] == "unavailable"
                            else "unknown"
                        ), case_id
                    async with self.db.session() as conn:
                        material = await one(
                            conn,
                            "SELECT m.status,m.current_version,v.content_hash FROM "
                            "source_materials m "
                            "JOIN source_versions v ON v.material_id=m.id AND v.version=%s "
                            "WHERE m.id=%s",
                            (ref["version"], ref["material_id"]),
                        )
                    if not material or (
                        material["status"] != "active"
                        or material["current_version"] != ref["version"]
                        or material["content_hash"] != ref["hash"]
                    ):
                        return "invalid", case_id
                else:
                    return "invalid", case_id
            except ApiError as exc:
                return ("invalid" if exc.code in {"401", "403", "404"} else "unknown"), case_id
        return "valid", None

    async def verify(self, evidence):
        state, root = await self.evidence_status(evidence)
        if state == "invalid" and root:
            async with self.db.session() as conn:
                saved = await one(
                    conn, "SELECT perspective_evidence_generation FROM cases WHERE id=%s", (root,)
                )
                prior = [r.get("generation", 0) for r in evidence if r["case_id"] == root]
                await invalidate_source(
                    conn,
                    UUID(root),
                    "perspective_evidence",
                    redacted=True,
                    advance=bool(
                        saved and all(g == saved["perspective_evidence_generation"] for g in prior)
                    ),
                )
        return state == "valid"

    async def fresh(self, conn, case, run):
        if (
            not self.enabled
            or not case
            or case["source_deleting"]
            or not case.get("perspective_scope_id")
        ):
            return False
        event = await one(
            conn, "SELECT status FROM perspective_events WHERE run_id=%s", (run["id"],)
        )
        if not event or event["status"] != "queued":
            return False
        for post_id, revision in run["input_refs"].items():
            row = await one(
                conn,
                "SELECT revision_ms,deleted FROM case_posts WHERE post_id=%s AND case_id=%s",
                (post_id, case["id"]),
            )
            if not row or row["deleted"] or row["revision_ms"] != revision:
                return False
        return await evidence_fresh(conn, run["source_request"].get("evidence", []))

    async def snapshot(self, event):
        async with self.db.session() as conn:
            case = await one(conn, "SELECT * FROM cases WHERE id=%s", (event["case_id"],))
            if not case or case["source_deleting"] or not case.get("perspective_scope_id"):
                raise ModelFailure("perspective_unavailable")
            posts = await all_rows(
                conn,
                "SELECT * FROM case_posts WHERE case_id=%s AND NOT deleted "
                "ORDER BY create_ms,post_id",
                (case["id"],),
            )
            candidate = (
                await one(
                    conn,
                    "SELECT * FROM perspective_candidates WHERE id=%s",
                    (event["candidate_id"],),
                )
                if event["candidate_id"]
                else None
            )
            approval = (
                await one(
                    conn,
                    "SELECT v.draft_id,v.version,v.run_id,v.body,v.input_refs,a.created_at,"
                    "o.external_post_id FROM reply_approvals a "
                    "JOIN reply_versions v USING(draft_id,version) JOIN outbox o ON "
                    "o.reply_approval_id=a.id "
                    "WHERE a.id=%s AND o.status='sent'",
                    (event["approval_id"],),
                )
                if event["approval_id"]
                else None
            )
            bases, drafts = [], []
            if approval:
                bases = await all_rows(
                    conn,
                    "SELECT p.* FROM perspective_dependencies d JOIN perspective_versions p "
                    "ON p.id=d.perspective_id WHERE d.run_id=%s AND p.scope_id=%s "
                    "ORDER BY p.number",
                    (approval["run_id"], case["perspective_scope_id"]),
                )
                if any(p["status"] != "active" for p in bases):
                    raise ModelFailure("perspective_stale")
                drafts = await all_rows(
                    conn,
                    "SELECT v.version,v.body,v.input_refs,v.preview_body,o.external_post_id "
                    "FROM reply_versions v JOIN outbox o ON o.id=v.preview_id "
                    "WHERE v.draft_id=%s AND v.version<%s AND o.status='sent' ORDER BY v.version",
                    (approval["draft_id"], approval["version"]),
                )
        messages, evidence, refs = [], [], {}
        for row in posts:
            if approval:
                if row["post_id"] not in approval["input_refs"]:
                    continue
                if row["revision_ms"] != approval["input_refs"][row["post_id"]]:
                    raise ModelFailure("perspective_evidence")
            op = Post(
                message=row["message"],
                id=row["post_id"],
                channel_id=row["channel_id"],
                user_id=row["user_id"],
            ).operation(self.service.username)
            explicit = (
                op.action == "request"
                and row["user_id"] == case["reviewer_id"]
                and row["channel_id"] == case["reviewer_channel"]
            )
            visible = (
                row["user_id"] != self.service.bot_id
                and (row["channel_id"] != case["reviewer_channel"] or explicit)
                and op.action in {"request", "none"}
            )
            if not visible and not approval:
                continue
            key = f"e{len(evidence) + 1}"
            if visible:
                messages.append(
                    {
                        "reference": key,
                        "role": "reviewer" if explicit else "question",
                        "text": row["message"],
                        "first_reply_version": next(
                            (d["version"] for d in drafts if row["post_id"] in d["input_refs"]),
                            approval["version"] if approval else None,
                        ),
                    }
                )
            refs[row["post_id"]] = row["revision_ms"]
            evidence.append(
                {
                    "reference": key,
                    "kind": "post",
                    "case_id": str(case["id"]),
                    "generation": case["perspective_evidence_generation"],
                    "post_id": row["post_id"],
                    "channel_id": row["channel_id"],
                    "hash": digest(row["message"]),
                }
            )
        if approval and set(approval["input_refs"]) != set(refs):
            raise ModelFailure("perspective_evidence")
        for draft in drafts:
            reference = f"A{approval['draft_id']}v{draft['version']}"
            messages.append(
                {
                    "reference": reference,
                    "role": "previous_draft",
                    "text": draft["body"],
                    "reply_version": draft["version"],
                }
            )
            evidence.append(
                {
                    "reference": reference,
                    "stage": "previous_draft",
                    "reply_version": reference,
                    "kind": "post",
                    "case_id": str(case["id"]),
                    "generation": case["perspective_evidence_generation"],
                    "post_id": draft["external_post_id"],
                    "channel_id": case["reviewer_channel"],
                    "hash": digest(draft["preview_body"]),
                }
            )
        if approval:
            post = Post.from_dict(await self.api.post(approval["external_post_id"]))
            if digest(post.message) != digest(approval["body"]):
                raise ModelFailure("perspective_evidence")
            key = f"e{len(evidence) + 1}"
            messages.append(
                {
                    "reference": key,
                    "role": "confirmed_answer",
                    "text": approval["body"],
                    "version": f"A{approval['draft_id']}v{approval['version']}",
                }
            )
            evidence.append(
                {
                    "reference": key,
                    "kind": "post",
                    "case_id": str(case["id"]),
                    "generation": case["perspective_evidence_generation"],
                    "post_id": post.id,
                    "channel_id": post.channel_id,
                    "hash": digest(post.message),
                    "stage": "confirmed_answer",
                    "reply_version": f"A{approval['draft_id']}v{approval['version']}",
                }
            )
        async with self.db.session() as conn:
            reads = await all_rows(
                conn,
                "SELECT DISTINCT r.citation,r.location,r.excerpt,m.id AS material_id,"
                "m.current_version,v.content_hash FROM source_reads r JOIN "
                "source_materials m ON m.id=r.material_id "
                "JOIN source_versions v ON v.material_id=m.id AND v.version=r.version "
                "JOIN worker_runs w ON w.id=r.run_id "
                "WHERE r.case_id=%s AND r.version=m.current_version AND m.status='active' "
                "AND (%s::timestamptz IS NULL OR w.created_at<=%s) "
                "AND NOT(r.location ? 'git_loaded') ORDER BY r.citation LIMIT 12",
                (
                    case["id"],
                    approval["created_at"] if approval else None,
                    approval["created_at"] if approval else None,
                ),
            )
            displayed = (
                await self.worker.sources.citations(conn, case, [r["citation"] for r in reads])
                if reads
                else {}
            )
        for read in reads:
            evidence.append(
                {
                    "reference": read["citation"],
                    "kind": "material",
                    "case_id": str(case["id"]),
                    "generation": case["perspective_evidence_generation"],
                    "material_id": str(read["material_id"]),
                    "version": read["current_version"],
                    "hash": read["content_hash"],
                    "location": read["location"],
                    "display": displayed[read["citation"]],
                }
            )
            messages.append(
                {"reference": read["citation"], "role": "source", "text": read["excerpt"][:500]}
            )
        base = None
        if candidate:
            if candidate["status"] in {"invalid", "rejected", "adopted"}:
                raise ModelFailure("perspective_stale")
            if candidate["base_id"]:
                async with self.db.session() as conn:
                    base = await one(
                        conn,
                        "SELECT * FROM perspective_versions WHERE id=%s",
                        (candidate["base_id"],),
                    )
        if base and base["status"] != "active":
            raise ModelFailure("perspective_stale")

        # A normalized base also contributes input dependencies. Its raw evidence is never
        # included in the model messages. Prefix its private keys to avoid cross-case e1 aliases.
        def identity_of(ref):
            return digest({k: v for k, v in ref.items() if k not in {"basis", "reference"}})

        inherited = {identity_of(ref) for ref in evidence}
        for used in [*bases, *([candidate] if candidate else [])]:
            for ref in used["evidence"]:
                identity = identity_of(ref)
                if identity not in inherited:
                    evidence.append(dict(ref, reference=f"prior:{identity}", basis="context"))
                    inherited.add(identity)
        if candidate and not base:
            base_value = None
        else:
            base_value = {"reference": label(base), "payload": base["payload"]} if base else None
        value = {
            "messages": messages,
            "base": base_value,
            "applied_bases": [{"reference": label(p), "payload": p["payload"]} for p in bases],
            "instruction": event["instruction"],
            "candidate": candidate["payload"] if candidate else None,
            "candidate_version": candidate["version"] if candidate else None,
        }
        if event["kind"] == "improve":
            async with self.db.session() as conn:
                feedback = await one(
                    conn,
                    "SELECT e.outcome,e.reason,a.result FROM perspective_evaluations e "
                    "JOIN perspective_applications a ON a.id=e.application_id "
                    "WHERE e.post_id=%s AND a.case_id=%s",
                    (event["trigger_post"], case["id"]),
                )
            value["feedback"] = feedback
        if event["kind"] != "extract":
            trigger = Post.from_dict(await self.api.post(event["trigger_post"]))
            command = trigger.operation(self.service.username)
            if (
                candidate
                and command.target_kind == "C"
                and (
                    command.draft_id != candidate["id"]
                    or command.draft_version != candidate["version"]
                )
            ):
                raise ModelFailure("perspective_stale")
            messages.append(
                {"reference": "instruction", "role": "reviewer", "text": event["instruction"]}
            )
            evidence.append(
                {
                    "reference": "instruction",
                    "kind": "post",
                    "case_id": str(case["id"]),
                    "generation": case["perspective_evidence_generation"],
                    "post_id": trigger.id,
                    "channel_id": trigger.channel_id,
                    "hash": digest(trigger.message),
                }
            )
        if not await self.verify(evidence):
            raise ModelFailure("perspective_evidence")
        if len(encode(value).encode()) > 24_000:
            raise ModelFailure("context_limit")
        return case, value, refs, evidence

    async def create_candidate(
        self, conn, case, point, evidence, *, base=None, series=None, rounds=0, existing=None
    ):
        await graph_lock(conn, case["perspective_scope_id"])
        if base and not existing and not series:
            previous = await one(
                conn,
                "SELECT c.series_id,c.rounds FROM perspective_candidates c "
                "JOIN perspective_versions p ON p.id=c.base_id WHERE c.case_id=%s "
                "AND p.number=%s ORDER BY c.rounds DESC,c.id DESC LIMIT 1",
                (case["id"], base["number"]),
            )
            if previous:
                series, rounds = previous["series_id"], previous["rounds"]
        fields = (
            Jsonb(point.model_dump()),
            Jsonb(evidence),
            Jsonb(sorted({r["case_id"] for r in evidence})),
        )
        if existing:
            row = await one(
                conn,
                "UPDATE perspective_candidates SET "
                "version=version+1,payload=%s,evidence=%s,roots=%s,"
                "status=%s,trial='{}',trial_body='',trial_preview_id=NULL,rounds=%s"
                " WHERE id=%s RETURNING *",
                (*fields, "needs_input" if point.unresolved else "pending", rounds, existing["id"]),
            )
        else:
            row = await one(
                conn,
                "INSERT INTO perspective_candidates(case_id,scope_id,kind,base_id,series_id,rounds,"
                "status,payload,evidence,roots) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
                (
                    case["id"],
                    case["perspective_scope_id"],
                    "revise" if base else "new",
                    base["id"] if base else None,
                    series or uuid4(),
                    rounds,
                    "needs_input" if point.unresolved else "pending",
                    *fields,
                ),
            )
        key = f"C{row['id']}v{row['version']}"
        await self.node(
            conn,
            row["scope_id"],
            key,
            case["id"],
            "candidate",
            row["version"],
            confirmation="candidate",
        )
        await self.record_finding_evidence(conn, row, key, "candidate")
        active = None
        if base:
            active = await one(
                conn,
                "SELECT * FROM perspective_versions WHERE scope_id=%s AND number=%s "
                "AND status='active' AND valid_to IS NULL",
                (row["scope_id"], base["number"]),
            )
        text = candidate_text(row, self.service.username, self.service.public_url, base, active)
        preview = await self.notice(conn, case, text)
        await conn.exec_driver_sql(
            "UPDATE outbox SET perspective_candidate_id=%s WHERE id=%s", (row["id"], preview)
        )
        await conn.exec_driver_sql(
            "UPDATE perspective_candidates SET preview_id=%s,preview_body=%s WHERE id=%s",
            (preview, text, row["id"]),
        )
        return row

    async def record_finding_evidence(self, conn, row, key, confirmation):
        for ref in row["evidence"]:
            basis = ref.get("basis")
            kinds = {
                "support": ["supports"],
                "counter": ["counters"],
                "both": ["supports", "counters"],
            }.get(basis, [])
            if not kinds:
                continue
            identity = {k: v for k, v in ref.items() if k != "basis"}
            source = "E:" + digest(identity)
            await self.node(
                conn,
                row["scope_id"],
                source,
                UUID(ref["case_id"]),
                "evidence",
                metadata={k: v for k, v in identity.items() if k != "hash"},
            )
            for kind in kinds:
                await self.relation(
                    conn,
                    row["scope_id"],
                    source,
                    key,
                    kind,
                    evidence=[ref],
                    confirmation=confirmation,
                )

    async def enqueue_one(self):
        if not self.enabled:
            return None
        async with self.db.session() as conn:
            event = await one(
                conn,
                "SELECT e.* FROM perspective_events e JOIN cases c ON c.id=e.case_id "
                "WHERE e.status='pending' AND NOT c.source_deleting AND NOT EXISTS "
                "(SELECT 1 FROM worker_runs r WHERE r.case_id=c.id AND r.status IN "
                "('queued','running')) "
                "ORDER BY e.created_at,e.event_key LIMIT 1",
            )
        if not event:
            return None
        try:
            case, snapshot, refs, evidence = await self.snapshot(event)
        except (ModelFailure, ApiError) as exc:
            code = exc.code if isinstance(exc, ModelFailure) else "context_unavailable"
            async with self.db.session() as conn:
                failed = await one(
                    conn,
                    "UPDATE perspective_events SET status='failed',instruction='' "
                    "WHERE event_key=%s AND status='pending' RETURNING event_key",
                    (event["event_key"],),
                )
                case = await one(conn, "SELECT * FROM cases WHERE id=%s", (event["case_id"],))
                if case and failed:
                    await self.notice(
                        conn,
                        case,
                        section("観点抽出を停止", model_reason_text(code)),
                    )
            return None
        async with self.db.session() as conn:
            current = await one(conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (case["id"],))
            saved = await one(
                conn,
                "SELECT * FROM perspective_events WHERE event_key=%s FOR UPDATE",
                (event["event_key"],),
            )
            busy = await one(
                conn,
                "SELECT id FROM worker_runs WHERE case_id=%s AND status IN ('queued','running')",
                (case["id"],),
            )
            if not current or not saved or saved["status"] != "pending" or busy:
                return None
            skill = managed_skills("perspective_extract")[1]
            context = await one(
                conn,
                "INSERT INTO worker_contexts(id,case_id,purpose,snapshot,input_refs"
                ",input_hash,skill_version) "
                "VALUES(%s,%s,'perspective_extract',%s,%s,%s,%s) ON "
                "CONFLICT(case_id,purpose) DO UPDATE "
                "SET snapshot=EXCLUDED.snapshot,input_refs=EXCLUDED.input_refs,inpu"
                "t_hash=EXCLUDED.input_hash,"
                "skill_version=EXCLUDED.skill_version RETURNING id",
                (uuid4(), case["id"], Jsonb(snapshot), Jsonb(refs), digest(snapshot), skill),
            )
            run = await one(
                conn,
                "INSERT INTO worker_runs(id,case_id,context_id,event_key,trigger_po"
                "st_id,generation,epoch,"
                "input_hash,input_refs,skill_version,profile,model,purpose,schema_v"
                "ersion,source_request) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'perspective_extract',"
                "'perspective_proposal/v1',%s) RETURNING *",
                (
                    uuid4(),
                    case["id"],
                    context["id"],
                    event["event_key"],
                    event["trigger_post"],
                    current["automation_generation"],
                    current["epoch"],
                    digest(snapshot),
                    Jsonb(refs),
                    skill,
                    case["model_profile"],
                    case["model_name"],
                    Jsonb({"evidence": evidence, "kind": event["kind"]}),
                ),
            )
            await conn.exec_driver_sql(
                "UPDATE perspective_events SET status='queued',run_id=%s WHERE event_key=%s",
                (run["id"], event["event_key"]),
            )
            return run, snapshot, event

    async def process_one(self):
        await self.recover_events()
        await self.propagate()
        async with self.db.session() as conn:
            ready = await one(
                conn,
                "SELECT r.*,c.snapshot FROM worker_runs r JOIN worker_contexts c "
                "ON c.id=r.context_id "
                "WHERE r.purpose='perspective_extract' AND r.status='queued' "
                "AND NOT EXISTS(SELECT 1 FROM worker_runs f WHERE f.case_id=r.case_id "
                "AND f.purpose<>'perspective_extract' AND f.status IN ('queued','running')) "
                "ORDER BY r.created_at LIMIT 1",
            )
            event = (
                await one(conn, "SELECT * FROM perspective_events WHERE run_id=%s", (ready["id"],))
                if ready
                else None
            )
        claimed = (ready, ready["snapshot"], event) if ready else await self.enqueue_one()
        if not claimed:
            return False
        run, snapshot, event = claimed
        async with self.db.session() as conn:
            saved = await one(
                conn, "SELECT status FROM worker_runs WHERE id=%s FOR UPDATE", (run["id"],)
            )
            if not saved or saved["status"] != "queued":
                return True
            await conn.exec_driver_sql(
                "UPDATE worker_runs SET "
                "status='running',lease_until=now()+interval '70 seconds' WHERE "
                "id=%s",
                (run["id"],),
            )
        call_id = None
        error = ""
        proposal = None
        try:
            async with asyncio.timeout(60):
                if event["kind"] == "trial":
                    await self.trial(run, event)
                else:
                    items = [{"role": "user", "content": encode(snapshot)}]
                    for _ in range(3):
                        if not await self.verify(run["source_request"]["evidence"]):
                            raise ModelFailure("perspective_evidence")
                        value = request(
                            items,
                            model=self.worker.settings.model_name,
                            purpose="perspective_extract",
                        )
                        call_id = await self.worker.reserve(run, value)
                        turn = await self.worker.gateway.respond(value)
                        known = await self.worker.settle(run, call_id, turn.usage)
                        call_id = None
                        if not known or turn.error:
                            raise ModelFailure(turn.error or "usage_unknown")
                        if turn.proposal:
                            proposal = PerspectiveProposal.model_validate(
                                turn.proposal.model_dump()
                            )
                            break
                        if (
                            len(turn.calls) != 1
                            or turn.calls[0]["name"] != "get_case_context"
                            or json.loads(turn.calls[0]["arguments"]) != {}
                        ):
                            raise ModelFailure("invalid_tool")
                        items.extend(turn.continuation)
                        items.append(
                            {
                                "type": "function_call_output",
                                "call_id": turn.calls[0]["call_id"],
                                "output": encode(snapshot),
                            }
                        )
                    if proposal is None:
                        raise ModelFailure("call_limit")
                    if not await self.verify(run["source_request"]["evidence"]):
                        raise ModelFailure("perspective_evidence")
                    async with self.db.session() as conn:
                        case = await one(
                            conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (run["case_id"],)
                        )
                        if not await self.fresh(conn, case, run):
                            raise ModelFailure("stale_execution")
                        used_bases = {p["reference"] for p in snapshot.get("applied_bases", [])}
                        allowed = {m["reference"] for m in snapshot["messages"]} | used_bases
                        if snapshot.get("base"):
                            allowed.add(snapshot["base"]["reference"])
                        if any(set(p.references) - allowed for p in proposal.candidates):
                            raise ModelFailure("perspective_evidence")
                        candidate = (
                            await one(
                                conn,
                                "SELECT * FROM perspective_candidates WHERE id=%s FOR UPDATE",
                                (event["candidate_id"],),
                            )
                            if event["candidate_id"]
                            else None
                        )
                        if candidate and candidate["status"] not in {
                            "pending",
                            "needs_input",
                            "reevaluated",
                        }:
                            raise ModelFailure("perspective_stale")
                        await graph_lock(conn, case["perspective_scope_id"])
                        bound = {}
                        if used_bases:
                            versions = await all_rows(
                                conn,
                                "SELECT p.* FROM reply_approvals a JOIN reply_versions v "
                                "USING(draft_id,version) JOIN perspective_dependencies d "
                                "ON d.run_id=v.run_id JOIN perspective_versions p "
                                "ON p.id=d.perspective_id WHERE a.id=%s AND p.scope_id=%s "
                                "AND p.status='active'",
                                (event["approval_id"], case["perspective_scope_id"]),
                            )
                            bound = {label(p): p for p in versions}
                            if set(bound) != used_bases:
                                raise ModelFailure("perspective_stale")
                        base = (
                            await one(
                                conn,
                                "SELECT * FROM perspective_versions WHERE id=%s",
                                (candidate["base_id"],),
                            )
                            if candidate and candidate["base_id"]
                            else None
                        )
                        if candidate and candidate["rounds"] >= 3:
                            raise ModelFailure("perspective_limit")
                        if candidate and snapshot.get("candidate_version") not in {
                            None,
                            candidate["version"],
                        }:
                            raise ModelFailure("perspective_stale")
                        if base and base["status"] != "active":
                            raise ModelFailure("perspective_stale")
                        for point in proposal.candidates:
                            target = bound.get(point.target) if event["kind"] == "extract" else base
                            if point.target and (not target or point.target != label(target)):
                                raise ModelFailure("perspective_stale")
                            evidence = finding_evidence(
                                point,
                                snapshot["messages"],
                                run["source_request"]["evidence"],
                                require_attribution=event["kind"] == "extract"
                                or bool(
                                    candidate
                                    and candidate["kind"] == "new"
                                    and candidate["payload"].get("finding_quote")
                                ),
                            )
                            if evidence is None:
                                await self.notice(
                                    conn,
                                    case,
                                    section(
                                        "ITOの前案にある指摘と理由です。新規候補から除きました。",
                                        prose_text(point.text),
                                    ),
                                )
                                continue
                            if point.case_only:
                                if candidate:
                                    await conn.exec_driver_sql(
                                        "UPDATE perspective_candidates SET status='rejected' "
                                        "WHERE id=%s",
                                        (candidate["id"],),
                                    )
                                    candidate = None
                                await self.notice(
                                    conn, case, section("この案件限りの指摘", point.text)
                                )
                                continue
                            await self.create_candidate(
                                conn,
                                case,
                                point,
                                evidence,
                                base=target,
                                series=candidate["series_id"] if candidate else None,
                                rounds=candidate["rounds"] if candidate else 0,
                                existing=candidate,
                            )
                            candidate = None
                        if proposal.more_findings:
                            await self.notice(
                                conn,
                                case,
                                "観点候補の件数上限に達しました。残りの指摘は未処理です。",
                            )
                        if proposal.action == "none":
                            if event["candidate_id"]:
                                await conn.exec_driver_sql(
                                    "UPDATE perspective_candidates SET status='rejected' "
                                    "WHERE id=%s AND status IN ('pending','needs_input')",
                                    (event["candidate_id"],),
                                )
                            await self.notice(
                                conn,
                                case,
                                "再利用する観点候補はありません。回答の配送は完了しています。",
                            )
                        elif proposal.action == "procedure":
                            point = CandidatePoint(
                                text="実行手順の改善提案",
                                importance="確認",
                                scope="管理した実行手順",
                                conditions=["開発者の検証が必要"],
                                reason=proposal.procedure_reason,
                                exceptions=[],
                                references=list(allowed)[:1],
                                unresolved=["開発の変更・評価・本人承認へ渡す"],
                                target=None,
                            )
                            row = await self.create_candidate(
                                conn, case, point, run["source_request"]["evidence"]
                            )
                            await conn.exec_driver_sql(
                                "UPDATE perspective_candidates SET kind='procedure' WHERE id=%s",
                                (row["id"],),
                            )
                        # Publish each candidate and mark this delivery processed atomically.
                        await conn.exec_driver_sql(
                            "UPDATE worker_runs SET status='accepted',proposal=%s,reason='' "
                            "WHERE id=%s",
                            (Jsonb(proposal.model_dump()), run["id"]),
                        )
                        await conn.exec_driver_sql(
                            "UPDATE perspective_events SET status='done',instruction='' "
                            "WHERE run_id=%s",
                            (run["id"],),
                        )
        except ModelFailure as exc:
            error = exc.code
        except (TimeoutError, ApiError):
            error = "context_unavailable"
        except asyncio.CancelledError:
            if call_id:
                await asyncio.shield(self.worker.settle(run, call_id, None))
            raise
        except Exception:
            error = "model_invalid"
        if call_id:
            await self.worker.settle(run, call_id, None)
        async with self.db.session() as conn:
            case = await one(conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (run["case_id"],))
            saved = await one(
                conn, "SELECT status FROM worker_runs WHERE id=%s FOR UPDATE", (run["id"],)
            )
            if saved and saved["status"] == "running":
                await conn.exec_driver_sql(
                    "UPDATE worker_runs SET status=%s,proposal=%s,reason=%s WHERE id=%s",
                    (
                        "failed" if error else "accepted",
                        Jsonb(proposal.model_dump()) if proposal else None,
                        error,
                        run["id"],
                    ),
                )
                await conn.exec_driver_sql(
                    "UPDATE perspective_events SET status=%s,instruction='' WHERE run_id=%s",
                    ("failed" if error else "done", run["id"]),
                )
                if error and case:
                    await self.notice(
                        conn,
                        case,
                        section("観点処理を停止", model_reason_text(error)),
                    )
        return True

    async def loop(self):
        while True:
            if not await self.process_one():
                await asyncio.sleep(0.2)

    async def preflight(self):
        async with self.db.session() as conn:
            event = await one(
                conn,
                "SELECT i.* FROM inbox i JOIN channel_sync s USING(channel_id) "
                "WHERE NOT i.processed AND s.active ORDER BY received_at,event_key LIMIT 1",
            )
            if not event:
                return
            post = Post.from_dict(event["payload"])
            case = await self.db.case_for_thread(conn, post.channel_id, post.root)
            op = post.operation(self.service.username)
            if not case or not op.action.startswith("perspective_"):
                return
            target = await self.target(conn, case, op)
        valid = bool(
            self.enabled
            and target
            and post.user_id == case["reviewer_id"]
            and post.channel_id == case["reviewer_channel"]
        )
        if valid:
            try:
                actual = Post.from_dict(await self.api.post(post.id))
                valid = (
                    not actual.delete_at
                    and actual.message == post.message
                    and actual.user_id == post.user_id
                    and actual.revision == post.revision
                    and actual.channel_id == post.channel_id
                    and actual.root == post.root
                )
            except ApiError:
                valid = False
        if valid:
            valid = await self.verify(target["evidence"])
            if valid and target.get("restore"):
                valid = await self.verify(target["restore"]["evidence"])
            if valid:
                preview_id = (
                    target.get("trial_preview_id")
                    if target.get("status") == "reevaluated"
                    else target.get("preview_id")
                )
                preview_body = (
                    target.get("trial_body")
                    if target.get("status") == "reevaluated"
                    else target.get("preview_body")
                )
                valid = await self.preview_valid(preview_id, preview_body)
        self.checks[post.id] = (digest(target) if target else "", valid)

    async def preview_valid(self, preview_id, body):
        if not preview_id or not body:
            return False
        async with self.db.session() as conn:
            outbox = await one(
                conn, "SELECT * FROM outbox WHERE id=%s AND status='sent'", (preview_id,)
            )
        if not outbox or outbox["body"] != body:
            return False
        try:
            remote = await self.api.post(outbox["external_post_id"])
            return (
                remote["message"] == body
                and remote["channel_id"] == outbox["channel_id"]
                and remote["user_id"] == self.service.bot_id
                and remote.get("root_id", "") == (outbox["root_id"] or "")
            )
        except ApiError:
            return False

    async def target(self, conn, case, op):
        if not case.get("perspective_scope_id"):
            return None
        if op.target_kind == "C":
            return await one(
                conn,
                "SELECT * FROM perspective_candidates WHERE id=%s AND case_id=%s AND version=%s",
                (op.draft_id, case["id"], op.draft_version),
            )
        if op.target_kind == "R":
            return await one(
                conn,
                "SELECT * FROM perspective_applications WHERE id=%s AND case_id=%s AND version=%s",
                (op.draft_id, case["id"], op.draft_version),
            )
        point = await one(
            conn,
            "SELECT * FROM perspective_versions WHERE number=%s AND version=%s AND scope_id=%s",
            (op.draft_id, op.draft_version, case["perspective_scope_id"]),
        )
        if point and point["case_id"] != case["id"]:
            app = await one(
                conn,
                "SELECT * FROM perspective_applications WHERE case_id=%s AND status='active' "
                "AND bindings ? %s ORDER BY id DESC LIMIT 1",
                (case["id"], str(point["id"])),
            )
            if not app:
                return None
            point = dict(point, preview_id=app["preview_id"], preview_body=app["preview_body"])
        if point and op.action == "perspective_revise":
            restore = re.fullmatch(r"戻し先 v([1-9][0-9]{0,8})", op.body)
            if restore:
                if int(restore[1]) >= point["version"]:
                    return None
                previous = await one(
                    conn,
                    "SELECT * FROM perspective_versions WHERE number=%s AND version=%s "
                    "AND scope_id=%s AND payload<>'{}' AND status<>'invalid'",
                    (point["number"], int(restore[1]), point["scope_id"]),
                )
                if not previous:
                    return None
                point = dict(point, restore=previous)
        return point

    async def handle(self, conn, case, post, op):
        row = await self.target(conn, case, op)
        cached, valid = self.checks.pop(post.id, ("", False))
        if (
            not row
            or not valid
            or cached != digest(row)
            or not self.enabled
            or post.user_id != case["reviewer_id"]
            or post.channel_id != case["reviewer_channel"]
        ):
            return await self.service.notice(
                conn,
                case,
                post,
                "観点の現在版・表示・根拠・操作場所を確認できません。担当者側の対象スレッドで、現在のID・版を指定してください。",
            )
        if op.action == "perspective_adopt":
            return await self.adopt(conn, case, row, post)
        if op.action == "perspective_reject" and row["status"] in {
            "pending",
            "needs_input",
            "reevaluated",
        }:
            await conn.exec_driver_sql(
                "UPDATE perspective_candidates SET status='rejected' WHERE id=%s", (row["id"],)
            )
            return await self.notice(
                conn, case, f"C{row['id']} v{row['version']} を却下しました。再利用しません。"
            )
        if op.action == "perspective_retire" and row["status"] == "active":
            await graph_lock(conn, case["perspective_scope_id"])
            await invalidate_point(
                conn, row["id"], "perspective_retired", redacted=False, status="retired"
            )
            return await self.notice(
                conn,
                case,
                f"K{row['number']} v{row['version']} を廃止しました。"
                "依存する未送信案は再確認してください。",
            )
        if op.action == "perspective_evaluate" and row["status"] == "active":
            return await self.evaluate(conn, case, row, post, op.body)
        if op.action in {"perspective_revise", "perspective_trial"}:
            if op.target_kind == "K":
                if row["status"] != "active":
                    return await self.notice(conn, case, "現在有効な観点版を指定してください。")
                if row.get("restore"):
                    previous = row["restore"]
                    if not await evidence_fresh(conn, previous["evidence"]):
                        return await self.notice(
                            conn, case, "差戻し先の根拠が失効しています。復元できません。"
                        )
                    restored = CandidatePoint(
                        **previous["payload"],
                        references=[r["reference"] for r in previous["evidence"]][:12],
                        unresolved=[],
                        target=label(row),
                    )
                    return await self.create_candidate(
                        conn, case, restored, previous["evidence"], base=row
                    )
                point = CandidatePoint(
                    **row["payload"],
                    references=[r["reference"] for r in row["evidence"]][:12],
                    unresolved=["明示指示に基づく改善案を準備中"],
                    target=label(row),
                )
                candidate = await self.create_candidate(
                    conn, case, point, row["evidence"], base=row
                )
            else:
                candidate = row
            if (
                candidate["status"] not in {"pending", "needs_input", "reevaluated"}
                or candidate["rounds"] >= 3
            ):
                return await self.notice(
                    conn,
                    case,
                    "候補は旧版・処理中・確定済み、または改善上限です。現在の候補を確認してください。",
                )
            if op.action == "perspective_trial":
                if candidate["payload"].get("unresolved"):
                    return await self.notice(
                        conn,
                        case,
                        "改善案の生成・条件確認が未完了です。現在版の未確定事項を解消してから試行してください。",
                    )
                if not candidate["base_id"] or not case.get("source_contract_version"):
                    return await self.notice(
                        conn, case, "試行は資料対応案件の改善候補で行ってください。"
                    )
                await conn.exec_driver_sql(
                    "UPDATE perspective_candidates SET status='trial',rounds=rounds+1 WHERE id=%s",
                    (candidate["id"],),
                )
            await self.event(
                conn,
                case,
                "perspective:" + post.id,
                "trial" if op.action == "perspective_trial" else "revise",
                post.id,
                candidate=candidate["id"],
                instruction=op.body,
            )
            return await self.notice(
                conn, case, "観点の試行／修正を受け付けました。案件の待ち先は変わりません。"
            )
        return await self.notice(
            conn,
            case,
            "その状態では操作できません。現在の候補・観点・適用のIDと版を確認してください。",
        )

    async def adopt(self, conn, case, candidate, post):
        await graph_lock(conn, case["perspective_scope_id"])
        if not await evidence_fresh(conn, candidate["evidence"]):
            return await self.notice(
                conn, case, "根拠が変わっています。新しい根拠から候補を作成してください。"
            )
        point = CandidatePoint.model_validate(candidate["payload"])
        if (
            candidate["status"] not in {"pending", "reevaluated"}
            or point.unresolved
            or candidate["kind"] == "procedure"
        ):
            return await self.notice(
                conn,
                case,
                "未確定事項または未完了の試行があります。修正・再評価後に現在版を採用してください。",
            )
        base = None
        if candidate["base_id"]:
            base = await one(
                conn,
                "SELECT * FROM perspective_versions WHERE id=%s FOR UPDATE",
                (candidate["base_id"],),
            )
            if (
                not base
                or base["status"] != "active"
                or candidate["status"] != "reevaluated"
                or not candidate["trial"]
            ):
                active = await one(
                    conn,
                    "SELECT number,version FROM perspective_versions WHERE scope_id=%s "
                    "AND number=%s AND status='active' AND valid_to IS NULL",
                    (candidate["scope_id"], base["number"] if base else None),
                )
                if active and base["status"] != "active":
                    return await self.notice(
                        conn,
                        case,
                        f"基底観点が変わりました。現在有効な {label(active)} を確認し、"
                        "その版を指定して #観点修正 を依頼してください。",
                    )
                return await self.notice(
                    conn,
                    case,
                    "基底版・再評価結果を確認できません。#状況 で現在版を確認してください。",
                )
            if candidate["trial"].get("human_outcome") != "有用":
                return await self.notice(
                    conn,
                    case,
                    "試行結果への担当者評価が必要です。"
                    "表示されたRのID・版で #観点評価 を指示してください。",
                )
            await invalidate_point(
                conn, base["id"], "perspective_superseded", redacted=False, status="superseded"
            )
        evidence = list(candidate["evidence"])
        evidence.append(
            {
                "reference": "confirmation",
                "basis": "confirmation",
                "kind": "post",
                "case_id": str(case["id"]),
                "generation": case["perspective_evidence_generation"],
                "post_id": post.id,
                "channel_id": post.channel_id,
                "hash": digest(post.message),
            }
        )
        fields = (
            uuid4(),
            case["perspective_scope_id"],
            case["id"],
            Jsonb(point.normalized()),
            Jsonb(evidence),
            Jsonb(sorted({r["case_id"] for r in evidence})),
            post.user_id,
            post.id,
        )
        if base:
            row = await one(
                conn,
                "INSERT INTO perspective_versions(id,scope_id,case_id,payload,evide"
                "nce,roots,reviewer_id,confirmation_post,"
                "status,number,version) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'active',%s,%s) RETURNING *",
                (*fields, base["number"], base["version"] + 1),
            )
        else:
            row = await one(
                conn,
                "INSERT INTO perspective_versions(id,scope_id,case_id,payload,evide"
                "nce,roots,reviewer_id,confirmation_post,"
                "status,version) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'active',1) RETURNING *",
                fields,
            )
        key = label(row)
        await self.node(
            conn,
            row["scope_id"],
            key,
            case["id"],
            "perspective",
            row["version"],
            confirmation="confirmed",
        )
        for i, value in enumerate(point.conditions):
            node = key + ":condition:" + str(i)
            await self.node(
                conn,
                row["scope_id"],
                node,
                case["id"],
                "condition",
                metadata={"text": value},
                confirmation="confirmed",
            )
            await self.relation(conn, row["scope_id"], key, node, "requires-condition")
        for i, value in enumerate(point.exceptions):
            node = key + ":exception:" + str(i)
            await self.node(
                conn,
                row["scope_id"],
                node,
                case["id"],
                "exception",
                metadata={"text": value},
                confirmation="confirmed",
            )
            await self.relation(conn, row["scope_id"], key, node, "has-exception")
        await self.record_finding_evidence(conn, row, key, "confirmed")
        if base:
            await self.relation(conn, row["scope_id"], key, label(base), "supersedes")
        await conn.exec_driver_sql(
            "INSERT INTO perspective_search(perspective_id,search_text) VALUES(%s,%s)",
            (row["id"], encode(point.normalized())),
        )
        await conn.exec_driver_sql(
            "UPDATE perspective_candidates SET status='adopted' WHERE id=%s", (candidate["id"],)
        )
        text = section(
            f"確認済み観点 K{row['number']} v{row['version']}", point_text(point.normalized())
        )
        if base:
            text += f"\n\nK{base['number']} v{base['version']} を置換しました。"
            text += "旧版は通常利用しません。"
        text += "\n\n有効開始: " + row["valid_from"].isoformat(timespec="seconds")
        text += "\n\n記録時点: " + row["recorded_at"].isoformat(timespec="seconds")
        text += "\n\n" + evidence_text(row["evidence"], self.service.public_url)
        key = f"K{row['number']} v{row['version']}"
        text += f"\n\n修正: `@{self.service.username} #観点修正 {key} 修正内容`"
        text += f"\n廃止: `@{self.service.username} #観点廃止 K{row['number']} v{row['version']}`"
        preview = await self.notice(conn, case, text)
        await conn.exec_driver_sql(
            "UPDATE outbox SET perspective_version_id=%s WHERE id=%s", (row["id"], preview)
        )
        await conn.exec_driver_sql(
            "UPDATE perspective_versions SET preview_id=%s,preview_body=%s WHERE id=%s",
            (preview, text, row["id"]),
        )
        await conn.exec_driver_sql(
            "UPDATE perspective_scopes SET generation=generation+1 WHERE id=%s", (row["scope_id"],)
        )
        return row

    async def search(self, case, *, trial=None, query=""):
        async with self.db.session() as conn:
            rows = await all_rows(
                conn,
                "SELECT p.* FROM perspective_versions p JOIN perspective_scopes s "
                "ON s.id=p.scope_id "
                "WHERE p.scope_id=%s AND s.evaluation_id=%s AND s.reviewer_id=%s "
                "AND p.status='active' "
                "AND p.valid_to IS NULL AND NOT (p.id = ANY(%s::uuid[])) "
                "ORDER BY p.number LIMIT 1001",
                (
                    case["perspective_scope_id"],
                    case["evaluation_id"],
                    case["reviewer_id"],
                    list(self.excluded_versions),
                ),
            )

        # Common wording in many perspectives is less informative than a condition
        # supported by the actual request or the material the worker has read.
        limited = len(rows) > 10
        rows = rows[:1000]
        wanted = search_terms(query)
        matches = {}
        frequency = Counter()
        for row in rows:
            point = row["payload"]
            fields = [point["text"], point["reason"], point["scope"]]
            terms = search_terms(" ".join([*fields, *point["conditions"], *point["exceptions"]]))
            matches[row["id"]] = terms & wanted
            frequency.update(matches[row["id"]])
        scores = {key: sum(10000 // frequency[t] for t in terms) for key, terms in matches.items()}
        rows.sort(
            key=lambda row: (
                bool(trial and row["id"] != trial["base_id"]),
                -scores[row["id"]],
                row["number"],
            ),
        )
        selected = []
        size = 0
        for row in rows[:10]:
            if not await self.verify(row["evidence"]):
                limited = True
                continue
            row["reference"] = label(row)
            if trial and trial["base_id"] == row["id"]:
                row["payload"] = CandidatePoint.model_validate(trial["payload"]).normalized()
                row["reference"] = f"trial:C{trial['id']}v{trial['version']}"
            size += len(encode(row["payload"]).encode())
            if size > 16384:
                limited = True
                break
            selected.append(row)
        return selected, limited

    async def apply(self, run, proposal, *, trial=None):
        """Second, private stage. SourceProposal itself never acquires historical knowledge."""
        async with self.db.session() as conn:
            case = await one(conn, "SELECT * FROM cases WHERE id=%s", (run["case_id"],))
        if not self.enabled or not case.get("perspective_scope_id"):
            return None
        async with self.db.session() as conn:
            read_run = run.get("read_run_id", run["id"])
            context = await one(
                conn,
                "SELECT c.snapshot->'messages' AS messages FROM worker_runs r "
                "JOIN worker_contexts c ON c.id=r.context_id AND c.input_hash=r.input_hash "
                "WHERE r.id=%s AND r.case_id=%s",
                (read_run, case["id"]),
            )
            reads = await all_rows(
                conn,
                "SELECT r.citation,r.excerpt,r.location,m.id AS "
                "material_id,m.number,m.current_version,"
                "v.content_hash FROM source_reads r JOIN source_materials m ON m.id=r.material_id "
                "JOIN source_versions v ON v.material_id=m.id AND v.version=r.version "
                "WHERE r.run_id=%s AND r.version=m.current_version AND m.status='active' "
                "AND NOT (r.location ? 'git_loaded') ORDER BY m.number,r.citation",
                (read_run,),
            )
        questions = [
            m["text"] for m in (context or {}).get("messages") or [] if m["role"] == "question"
        ]
        current = {r["citation"]: r["excerpt"][:1500] for r in reads}
        query = "\n".join(
            [*questions, *current.values(), *(p.text for p in proposal.facts + proposal.concerns)]
        )
        selected, limited = await self.search(case, trial=trial, query=query)
        async with self.db.session() as conn:
            for row in selected:
                await conn.exec_driver_sql(
                    "INSERT INTO perspective_dependencies(case_id,perspective_id,run_id) "
                    "VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
                    (case["id"], row["id"], run["id"]),
                )
        snapshot = {
            "current_questions": questions,
            "current_preparation": proposal.model_dump(),
            "current_citations": current,
            "perspectives": [{"reference": r["reference"], **r["payload"]} for r in selected],
            "coverage_limited": limited,
        }
        if len(encode(snapshot).encode()) > 24000:
            raise ModelFailure("context_limit")
        if selected:
            items = [{"role": "user", "content": encode(snapshot)}]
            result = None
            for _ in range(3):
                if any([not await self.verify(row["evidence"]) for row in selected]):
                    raise ModelFailure("perspective_evidence")
                value = request(
                    items, model=self.worker.settings.model_name, purpose="perspective_apply"
                )
                # All allowed normalized points and current reads are already supplied.
                # Duplicating them through tools would consume the shared six-call budget.
                value["tool_choice"] = "none"
                fmt = value["text"]["format"]
                fmt["schema"] = application_schema(
                    fmt["schema"],
                    snapshot["perspectives"],
                    [t.subject for t in proposal.topics],
                    current,
                )
                call = await self.worker.reserve(run, value)
                async with self.db.session() as conn:
                    await conn.exec_driver_sql(
                        "UPDATE model_calls SET input_payload=%s WHERE id=%s", (Jsonb(value), call)
                    )
                try:
                    turn = await self.worker.gateway.respond(value)
                except BaseException:
                    await asyncio.shield(self.worker.settle(run, call, None))
                    raise
                if not await self.worker.settle(run, call, turn.usage):
                    raise ModelFailure("usage_unknown")
                if turn.error:
                    raise ModelFailure(turn.error)
                if turn.proposal:
                    result = PerspectiveApplicationProposal.model_validate(
                        turn.proposal.model_dump()
                    )
                    break
                raise ModelFailure("invalid_tool")
            if result is None:
                raise ModelFailure("call_limit")
        else:
            result = PerspectiveApplicationProposal(
                action="reviewer_preparation",
                matches=[],
                unread=[
                    "観点の根拠・照合範囲を確認できません。"
                    if limited
                    else "確認済みの有効観点はありません。"
                ],
            )
        allowed = {r["reference"]: r for r in selected}
        if len({m.reference for m in result.matches}) != len(result.matches):
            raise ModelFailure("perspective_evidence")
        if {m.reference for m in result.matches} != set(allowed):
            raise ModelFailure("perspective_evidence")
        supplied = {p["reference"]: p for p in snapshot["perspectives"]}
        try:
            matches = [
                m.checked(
                    supplied[m.reference],
                    current.keys(),
                    {t.subject: t.question for t in proposal.topics},
                    {t.subject for t in proposal.topics if t.settled},
                )
                for m in result.matches
            ]
        except ValueError as exc:
            raise ModelFailure("perspective_evidence") from exc
        checked_result = dict(
            result.model_dump(exclude={"matches"}), format_version=2, matches=matches
        )
        if any([not await self.verify(r["evidence"]) for r in selected]):
            raise ModelFailure("perspective_evidence")
        evidence = [ref for row in selected for ref in row["evidence"]]
        if trial:
            evidence.extend(r for r in trial["evidence"] if r not in evidence)
        evidence.extend(
            {
                "reference": r["citation"],
                "kind": "material",
                "case_id": str(case["id"]),
                "generation": case["perspective_evidence_generation"],
                "material_id": str(r["material_id"]),
                "version": r["current_version"],
                "hash": r["content_hash"],
                "location": r["location"],
            }
            for r in reads
        )
        async with self.db.session() as conn:
            case = await one(conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (run["case_id"],))
            saved = await one(
                conn, "SELECT * FROM worker_runs WHERE id=%s FOR UPDATE", (run["id"],)
            )
            if (
                not saved
                or saved["status"] != "running"
                or not await self.worker.fresh(conn, case, run)
            ):
                raise ModelFailure("stale_execution")
            if not await self.fresh_dependencies(conn, run):
                raise ModelFailure("perspective_stale")
            stored_snapshot = dict(
                snapshot,
                display_sources={
                    r["reference"]: [
                        dict(e, url=self.service.public_url + "/_redirect/pl/" + e["post_id"])
                        if e["kind"] == "post"
                        else e
                        for e in r["evidence"]
                        if e.get("basis") not in {"context", "confirmation"}
                    ]
                    for r in selected
                },
            )
            app = await one(
                conn,
                "INSERT INTO perspective_applications(case_id,scope_id,run_id,bindi"
                "ngs,result,evidence,snapshot,"
                "skill_version,trial_candidate_id) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
                (
                    case["id"],
                    case["perspective_scope_id"],
                    run["id"],
                    Jsonb({str(r["id"]): r["reference"] for r in selected}),
                    Jsonb(checked_result),
                    Jsonb(evidence),
                    Jsonb(stored_snapshot),
                    managed_skills("perspective_apply")[1],
                    trial["id"] if trial else None,
                ),
            )
            appkey = f"R{app['id']}v1"
            await self.node(conn, app["scope_id"], appkey, case["id"], "application")
            matched_citations = {key for match in matches for key in match["citations"]}
            for ref in evidence:
                if (
                    ref["kind"] == "material"
                    and ref["case_id"] == str(case["id"])
                    and ref["reference"] in matched_citations
                ):
                    source = "E:" + digest(ref)
                    await self.node(
                        conn,
                        app["scope_id"],
                        source,
                        case["id"],
                        "evidence",
                        metadata={k: v for k, v in ref.items() if k != "hash"},
                    )
                    await self.relation(
                        conn,
                        app["scope_id"],
                        source,
                        appkey,
                        "supports",
                        evidence=[ref],
                        confirmation="candidate",
                    )
            runkey = "run:" + str(run["id"])
            await self.node(conn, app["scope_id"], runkey, case["id"], "run")
            for row in selected:
                await self.relation(
                    conn,
                    app["scope_id"],
                    row["reference"].removeprefix("trial:"),
                    appkey,
                    "applied-in",
                    confirmation="observed",
                    reason="生成された適用結果。内容の正しさの採点とは別。",
                )
                await self.relation(
                    conn, app["scope_id"], runkey, label(row), "depends-on", confirmation="observed"
                )
        return app

    async def fresh_dependencies(self, conn, run):
        rows = await all_rows(
            conn,
            "SELECT p.status,p.evidence FROM perspective_dependencies d JOIN "
            "perspective_versions p "
            "ON p.id=d.perspective_id WHERE d.run_id=%s",
            (run["id"],),
        )
        return (not rows or self.enabled) and all(
            [r["status"] == "active" and await evidence_fresh(conn, r["evidence"]) for r in rows]
        )

    async def refresh_dependencies(self, case_id):
        async with self.db.session() as conn:
            rows = await all_rows(
                conn,
                "SELECT DISTINCT p.id,p.evidence,p.status FROM perspective_dependencies d "
                "JOIN perspective_versions p ON p.id=d.perspective_id WHERE d.case_id=%s",
                (case_id,),
            )
        for row in rows:
            if row["status"] == "active" and not await self.verify(row["evidence"]):
                return False
        return True

    async def private_preparation(self, conn, case):
        if not self.enabled or not case.get("perspective_scope_id"):
            return None
        app = await one(
            conn,
            "SELECT a.* FROM perspective_applications a JOIN source_preparations s "
            "ON s.run_id=a.run_id AND s.case_id=a.case_id AND s.generation=%s "
            "WHERE a.case_id=%s AND a.status='active' AND a.trial_candidate_id IS NULL "
            "ORDER BY a.id DESC LIMIT 1",
            (case["source_generation"], case["id"]),
        )
        if not app:
            return None
        if not await self.fresh_dependencies(conn, {"id": app["run_id"]}):
            raise ModelFailure("perspective_stale")
        if app["result"].get("matches") and app["result"].get("format_version") != 2:
            raise ModelFailure("perspective_prepare_again")
        return {
            "application": f"R{app['id']}v{app['version']}",
            "bindings": app["bindings"],
            "decisions": [
                dict(
                    key=d["key"],
                    decision=d["decision"],
                    status=d["status"],
                    reason=d["reason"],
                    citations=d["citations"],
                    question=d["question"],
                )
                for m in app["result"]["matches"]
                for d in m["details"]
                if d["relevant"] and (d["status"] == "適用" or d["question"])
            ],
        }

    async def report(self, conn, run):
        app = await one(
            conn,
            "SELECT * FROM perspective_applications WHERE run_id=%s AND status='active' "
            "AND trial_candidate_id IS NULL ORDER BY id DESC LIMIT 1",
            (run["id"],),
        )
        if not app:
            return ""
        topics = app["snapshot"].get("current_preparation", {}).get("topics", [])
        return application_text(
            app, self.service.username, shown_questions=[t["question"] for t in topics]
        )

    async def bind_preview(self, conn, run):
        box = await one(
            conn,
            "SELECT id,body FROM outbox WHERE worker_run_id=%s AND kind='review_note'",
            (run["id"],),
        )
        if box:
            app = await one(
                conn,
                "UPDATE perspective_applications SET preview_id=%s,preview_body=%s "
                "WHERE run_id=%s AND trial_candidate_id IS NULL RETURNING id",
                (box["id"], box["body"], run["id"]),
            )
            if app:
                await conn.exec_driver_sql(
                    "UPDATE outbox SET perspective_application_id=%s WHERE id=%s",
                    (app["id"], box["id"]),
                )

    async def trial(self, run, event):
        async with self.db.session() as conn:
            candidate = await one(
                conn, "SELECT * FROM perspective_candidates WHERE id=%s", (event["candidate_id"],)
            )
            prepared = await one(
                conn, "SELECT * FROM source_preparations WHERE case_id=%s", (event["case_id"],)
            )
            case = await one(conn, "SELECT * FROM cases WHERE id=%s", (event["case_id"],))
            base = (
                await one(
                    conn, "SELECT * FROM perspective_versions WHERE id=%s", (candidate["base_id"],)
                )
                if candidate
                else None
            )
        if (
            not candidate
            or candidate["status"] != "trial"
            or not prepared
            or not base
            or base["status"] != "active"
        ):
            raise ModelFailure("perspective_trial")
        if not await self.worker.sources.refresh(case["id"]):
            raise ModelFailure("source_unavailable")
        from core.schemas.worker import SourceProposal

        run = dict(run, read_run_id=prepared["run_id"])
        app = await self.apply(
            run, SourceProposal.model_validate(prepared["result"]), trial=candidate
        )
        if not app or not any(
            m["reference"].startswith("trial:") for m in app["result"]["matches"]
        ):
            raise ModelFailure("perspective_trial")
        text = section(
            f"改善候補 C{candidate['id']} v{candidate['version']} の再評価",
            point_text(CandidatePoint.model_validate(candidate["payload"]).normalized()),
        )
        text += "\n\n" + candidate_diff(candidate, base, base)
        text += "\n\n" + prose_text(application_text(app, self.service.username))
        text += "\n\n生成結果への担当者評価が必要です。モデルの自己採点ではありません。"
        async with self.db.session() as conn:
            current = await one(conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (case["id"],))
            if not await self.fresh(conn, current, run):
                raise ModelFailure("stale_execution")
            preview = await self.notice(conn, current, text)
            await conn.exec_driver_sql(
                "UPDATE outbox SET perspective_candidate_id=%s,perspective_applicat"
                "ion_id=%s WHERE id=%s",
                (candidate["id"], app["id"], preview),
            )
            await conn.exec_driver_sql(
                "UPDATE perspective_candidates SET "
                "status='reevaluated',trial=%s,trial_preview_id=%s,"
                "trial_body=%s WHERE id=%s AND version=%s",
                (
                    Jsonb(
                        {
                            "application_id": app["id"],
                            "result": app["result"],
                            "skill_version": app["skill_version"],
                            "base_id": str(base["id"]),
                        }
                    ),
                    preview,
                    text,
                    candidate["id"],
                    candidate["version"],
                ),
            )
            await conn.exec_driver_sql(
                "UPDATE perspective_applications SET preview_id=%s,preview_body=%s WHERE id=%s",
                (preview, text, app["id"]),
            )

    async def evaluate(self, conn, case, app, post, body):
        outcome, _, reason = body.partition(" ")
        if outcome not in {"有用", "不要", "条件違い"} or not reason.strip():
            return await self.notice(
                conn, case, "評価は「有用／不要／条件違い」と理由を指定してください。"
            )
        candidate = None
        if app["trial_candidate_id"]:
            candidate = await one(
                conn,
                "SELECT * FROM perspective_candidates WHERE id=%s FOR UPDATE",
                (app["trial_candidate_id"],),
            )
            if (
                not candidate
                or candidate["status"] != "reevaluated"
                or candidate["trial"].get("application_id") != app["id"]
                or f"trial:C{candidate['id']}v{candidate['version']}"
                not in app["bindings"].values()
            ):
                return await self.notice(
                    conn, case, "試行候補が変わっています。現在の版から再評価してください。"
                )
        eid = uuid4()
        await conn.exec_driver_sql(
            "INSERT INTO perspective_evaluations(id,application_id,version,reviewer_id,post_id,"
            "post_revision,outcome,reason) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON "
            "CONFLICT(post_id) DO NOTHING",
            (eid, app["id"], app["version"], post.user_id, post.id, post.revision, outcome, reason),
        )
        evalkey = "evaluation:" + str(eid)
        await self.node(
            conn, app["scope_id"], evalkey, case["id"], "evaluation", confirmation="confirmed"
        )
        await self.relation(
            conn, app["scope_id"], f"R{app['id']}v{app['version']}", evalkey, "evaluated-by"
        )
        await conn.exec_driver_sql(
            "UPDATE perspective_applications SET version=version+1 WHERE id=%s", (app["id"],)
        )
        await self.node(
            conn,
            app["scope_id"],
            f"R{app['id']}v{app['version'] + 1}",
            case["id"],
            "application",
            app["version"] + 1,
        )
        await self.relation(
            conn,
            app["scope_id"],
            f"R{app['id']}v{app['version'] + 1}",
            f"R{app['id']}v{app['version']}",
            "depends-on",
            confirmation="observed",
        )
        if candidate:
            trial_evidence = list(candidate["evidence"])
            trial_evidence.append(
                {
                    "reference": "trial-evaluation",
                    "kind": "post",
                    "case_id": str(case["id"]),
                    "generation": case["perspective_evidence_generation"],
                    "post_id": post.id,
                    "channel_id": post.channel_id,
                    "hash": digest(post.message),
                }
            )
            await conn.exec_driver_sql(
                "UPDATE perspective_candidates SET evidence=%s WHERE id=%s",
                (Jsonb(trial_evidence), candidate["id"]),
            )
            trial = dict(
                candidate["trial"],
                human_outcome=outcome,
                evaluation_id=str(eid),
                evaluator=post.user_id,
            )
            text = (
                candidate["trial_body"]
                + "\n\n"
                + section("担当者評価", prose_text(outcome + ": " + reason))
            )
            if outcome == "有用":
                key = f"C{candidate['id']} v{candidate['version']}"
                text += f"\n採用: `@{self.service.username} #観点採用 {key}`"
            else:
                text += "\n改善を通常利用へ反映せず、修正・却下してください。"
            preview = await self.notice(conn, case, text)
            await conn.exec_driver_sql(
                "UPDATE outbox SET perspective_candidate_id=%s,perspective_applicat"
                "ion_id=%s WHERE id=%s",
                (candidate["id"], app["id"], preview),
            )
            await conn.exec_driver_sql(
                "UPDATE perspective_candidates SET "
                "trial=%s,trial_body=%s,trial_preview_id=%s WHERE id=%s",
                (Jsonb(trial), text, preview, candidate["id"]),
            )
            await conn.exec_driver_sql(
                "UPDATE perspective_applications SET preview_id=%s,preview_body=%s WHERE id=%s",
                (preview, text, app["id"]),
            )
            return
        # JSONB object key order is unrelated to the finding. Rank the bound points
        # by the reviewer's actual words before applying the existing three-point cap.
        named = {f"K{n}v{v}" for n, v in re.findall(r"K(\d+)\s*v(\d+)", reason)}
        terms = search_terms(reason)
        source = {
            p["reference"]: search_terms(
                " ".join([p["text"], p["reason"], p["scope"], *p["conditions"], *p["exceptions"]])
            )
            for p in app["snapshot"]["perspectives"]
        }
        targets = sorted(
            app["bindings"].items(),
            key=lambda item: (-len(terms & source.get(item[1], set())), item[1]),
        )
        if named:
            targets = [(pid, ref) for pid, ref in targets if ref in named]
        for pid, _ in targets[:3]:
            base = await one(
                conn, "SELECT * FROM perspective_versions WHERE id=%s AND status='active'", (pid,)
            )
            if not base:
                continue
            point = CandidatePoint(
                **base["payload"],
                references=[r["reference"] for r in base["evidence"]][:12],
                unresolved=["適用評価から改善案を準備します"],
                target=label(base),
            )
            candidate = await self.create_candidate(conn, case, point, base["evidence"], base=base)
            await self.relation(
                conn,
                app["scope_id"],
                evalkey,
                f"C{candidate['id']}v1",
                "proposes-change",
                confirmation="candidate",
            )
            await self.event(
                conn,
                case,
                f"perspective:feedback:{post.id}:{pid}",
                "improve",
                post.id,
                candidate=candidate["id"],
                instruction=body,
            )
        text = (
            f"R{app['id']} v{app['version'] + 1} の評価を記録しました。"
            "改善候補は確認・試行後に採用できます。"
        )
        preview = await self.notice(conn, case, text)
        await conn.exec_driver_sql(
            "UPDATE perspective_applications SET preview_id=%s,preview_body=%s WHERE id=%s",
            (preview, text, app["id"]),
        )

    async def propagate(self):
        async with self.db.session() as conn:
            roots = await all_rows(
                conn,
                "SELECT * FROM perspective_source_invalidations ORDER BY case_id "
                "FOR UPDATE SKIP LOCKED LIMIT 20",
            )
            scopes = (
                await all_rows(
                    conn,
                    "SELECT DISTINCT scope_id FROM perspective_versions WHERE roots ?| "
                    "%s OR case_id=ANY(%s) ORDER BY scope_id",
                    ([str(r["case_id"]) for r in roots], [r["case_id"] for r in roots]),
                )
                if roots
                else []
            )
            for scope in scopes:
                await graph_lock(conn, scope["scope_id"])
            for root in roots:
                await _invalidate_source_graph(
                    conn, root["case_id"], root["reason"], root["redacted"], root["changed_post"]
                )
                await conn.exec_driver_sql(
                    "DELETE FROM perspective_source_invalidations WHERE case_id=%s",
                    (root["case_id"],),
                )
        async with self.db.session() as conn:
            pending = await all_rows(
                conn,
                "SELECT * FROM perspective_invalidations WHERE NOT completed ORDER "
                "BY perspective_id LIMIT 20",
            )
        for entry in pending:
            async with self.db.session() as conn:
                current = await one(
                    conn,
                    "SELECT * FROM perspective_invalidations WHERE perspective_id=%s FOR UPDATE",
                    (entry["perspective_id"],),
                )
                if not current or current["completed"]:
                    continue
                if not await redact_dependencies(
                    conn, entry["perspective_id"], entry["reason"], entry["redacted"]
                ):
                    continue
                await conn.exec_driver_sql(
                    "UPDATE perspective_invalidations SET completed=true WHERE perspective_id=%s",
                    (entry["perspective_id"],),
                )
                consumers = await all_rows(
                    conn,
                    "SELECT DISTINCT c.* FROM cases c JOIN perspective_dependencies d "
                    "ON d.case_id=c.id WHERE d.perspective_id=%s AND NOT c.source_deleting",
                    (entry["perspective_id"],),
                )
                for case in consumers:
                    await self.notice(
                        conn,
                        case,
                        "観点の根拠・版が変わったため、関連する準備と未送信案の利用を止めました。"
                        "ITOへのメンションと普通の文章で新しい案を依頼し、現在版を再確認してください。",
                    )

    async def status(self, conn, case):
        if not case.get("perspective_scope_id"):
            return ""
        if not self.enabled:
            return "観点対応は停止中です。担当者による通常の案件対応は続けられます。"
        pending = await one(
            conn,
            "SELECT count(*) AS n FROM perspective_candidates WHERE case_id=%s "
            "AND status IN ('pending','needs_input','trial','reevaluated')",
            (case["id"],),
        )
        candidates = await all_rows(
            conn,
            "SELECT id,version,status FROM perspective_candidates WHERE "
            "case_id=%s AND status NOT IN ('adopted','rejected','invalid') "
            "ORDER BY id DESC LIMIT 3",
            (case["id"],),
        )
        app = await one(
            conn,
            "SELECT id,version FROM perspective_applications WHERE case_id=%s "
            "AND status='active' ORDER BY id DESC LIMIT 1",
            (case["id"],),
        )
        states = {
            "pending": "候補確認待ち",
            "needs_input": "未確定事項あり",
            "trial": "隔離して再評価中",
            "reevaluated": "再評価済み・採否待ち",
        }
        targets = [f"C{r['id']} v{r['version']}: {states[r['status']]}" for r in candidates]
        event = await one(
            conn,
            "SELECT status FROM perspective_events WHERE case_id=%s "
            "ORDER BY created_at DESC LIMIT 1",
            (case["id"],),
        )
        if event and event["status"] in {"pending", "queued", "failed", "stale"}:
            progress = {
                "pending": "抽出待ち",
                "queued": "抽出・改善処理中",
                "failed": "処理停止。根拠・予算と停止案内を確認してください。",
                "stale": "入力変更により処理停止。現在の根拠から修正してください。",
            }
            targets.append(progress[event["status"]])
        if app:
            targets.append(f"R{app['id']} v{app['version']}: 適用評価待ち")
        return section(
            "観点の確認（案件の待ち先とは別）",
            f"確認待ち {pending['n']} 件。\n" + "\n".join(targets),
        )

    async def bind_reply_inputs(self, conn, run):
        if run.get("purpose") != "reply_edit":
            return
        context = await one(
            conn, "SELECT snapshot FROM worker_contexts WHERE id=%s", (run["context_id"],)
        )
        private = (context["snapshot"] if context else {}).get("perspective_preparation", {})
        for pid in private.get("bindings", {}):
            await conn.exec_driver_sql(
                "INSERT INTO perspective_dependencies(case_id,perspective_id,run_id) "
                "VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
                (run["case_id"], pid, run["id"]),
            )
        if not await self.fresh_dependencies(conn, run):
            raise ModelFailure("perspective_stale")
