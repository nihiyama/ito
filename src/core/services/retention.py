"""Generation gates and ordered, restartable deletion of knowledge dependencies."""

from psycopg.types.json import Jsonb

from core.crud.database import all_rows, one


async def lock_delivery_roots(conn, case_id, run, delivery_id=None):
    """Freeze root generations through the final POST, with one global row order."""
    if not case_id:
        return
    run_id = run["id"] if run else None
    if not run_id and delivery_id:
        reply = await one(
            conn,
            "SELECT v.run_id FROM outbox o JOIN reply_approvals a ON a.id=o.reply_approval_id "
            "JOIN reply_versions v USING(draft_id,version) WHERE o.id=%s",
            (delivery_id,),
        )
        run_id = reply["run_id"] if reply else None
    roots = await all_rows(
        conn,
        "SELECT jsonb_array_elements_text(p.roots) AS root FROM perspective_dependencies d "
        "JOIN perspective_versions p ON p.id=d.perspective_id WHERE d.run_id=%s",
        (run_id,),
    )
    from uuid import UUID

    ids = sorted({case_id, *(UUID(r["root"]) for r in roots)})
    await conn.exec_driver_sql(
        "SELECT id FROM cases WHERE id=ANY(%s) ORDER BY id FOR UPDATE", (ids,)
    )


def label(row):
    return f"K{row['number']}v{row['version']}"


async def invalidate_point(conn, pid, reason, redacted, status="invalid"):
    point = await one(conn, "SELECT * FROM perspective_versions WHERE id=%s FOR UPDATE", (pid,))
    if not point:
        return
    await conn.exec_driver_sql(
        "UPDATE perspective_versions SET status=%s,valid_to=COALESCE(valid_to,now()),"
        "payload=CASE WHEN %s THEN '{}'::jsonb ELSE payload "
        "END,preview_body=CASE WHEN %s THEN '' ELSE preview_body END WHERE "
        "id=%s",
        (status, redacted, redacted, pid),
    )
    await conn.exec_driver_sql("DELETE FROM perspective_search WHERE perspective_id=%s", (pid,))
    if redacted:
        await conn.exec_driver_sql(
            "UPDATE outbox SET body='',status=CASE WHEN status IN "
            "('ready','retry_wait') THEN 'canceled' ELSE status "
            "END,reason='input_redacted' WHERE perspective_version_id=%s AND "
            "status NOT IN ('sending','unknown')",
            (pid,),
        )
    await conn.exec_driver_sql(
        "UPDATE perspective_scopes SET generation=generation+1 WHERE id=%s", (point["scope_id"],)
    )
    await conn.exec_driver_sql(
        "INSERT INTO perspective_invalidations(perspective_id,reason,redacted) VALUES(%s,%s,%s) "
        "ON CONFLICT(perspective_id) DO UPDATE SET reason=EXCLUDED.reason,"
        "redacted=perspective_invalidations.redacted OR EXCLUDED.redacted,completed=false",
        (pid, reason, redacted),
    )
    await conn.exec_driver_sql(
        "UPDATE perspective_nodes SET confirmation='invalid',valid_to=COALESCE(valid_to,now()),"
        "metadata=CASE WHEN %s THEN '{}'::jsonb ELSE metadata END WHERE scope_id=%s "
        "AND split_part(id,':',1)=%s",
        (redacted, point["scope_id"], label(point)),
    )
    await conn.exec_driver_sql(
        "UPDATE perspective_relations SET valid_to=COALESCE(valid_to,now()),confirmation='invalid',"
        "reason=CASE WHEN %s THEN '' ELSE reason END WHERE scope_id=%s AND "
        "(source=%s OR target=%s)",
        (redacted, point["scope_id"], label(point), label(point)),
    )


async def graph_lock(conn, scope):
    await conn.exec_driver_sql(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("ito:knowledge:" + str(scope),)
    )


async def evidence_fresh(conn, evidence):
    for ref in evidence:
        root = await one(
            conn,
            "SELECT perspective_evidence_generation,source_deleting FROM cases WHERE id=%s",
            (ref["case_id"],),
        )
        if (
            not root
            or root["source_deleting"]
            or root["perspective_evidence_generation"] != ref.get("generation", 0)
        ):
            return False
    return True


async def invalidate_source(
    conn, case_id, reason, redacted=True, changed_post=None, *, advance=True
):
    if advance:
        await conn.exec_driver_sql(
            "UPDATE cases SET perspective_evidence_generation=perspective_evide"
            "nce_generation+1 WHERE id=%s",
            (case_id,),
        )
    await conn.exec_driver_sql(
        "INSERT INTO perspective_source_invalidations(case_id,reason,redact"
        "ed,changed_post) VALUES(%s,%s,%s,%s) ON CONFLICT(case_id) DO "
        "UPDATE SET reason=EXCLUDED.reason,redacted=perspective_source_inva"
        "lidations.redacted OR EXCLUDED.redacted,changed_post=NULL",
        (case_id, reason, redacted, changed_post),
    )


async def _invalidate_source_graph(conn, case_id, reason, redacted=True, changed_post=None):
    points = await all_rows(
        conn,
        "SELECT id FROM perspective_versions WHERE (case_id=%s OR roots ? %s) "
        "AND (status<>'invalid' OR payload<>'{}') ORDER BY id",
        (case_id, str(case_id)),
    )
    for row in points:
        await invalidate_point(conn, row["id"], reason, redacted)
    candidates = await all_rows(
        conn,
        "SELECT * FROM perspective_candidates WHERE case_id=%s OR roots ? %s",
        (case_id, str(case_id)),
    )
    for candidate in candidates:
        if changed_post and not any(
            r.get("post_id") == changed_post for r in candidate["evidence"]
        ):
            continue
        await conn.exec_driver_sql(
            "UPDATE perspective_candidates SET status='invalid',payload='{}',trial='{}',"
            "preview_body='',trial_body='' WHERE id=%s",
            (candidate["id"],),
        )
        await conn.exec_driver_sql(
            "UPDATE outbox SET body='',status=CASE WHEN status IN "
            "('ready','retry_wait') THEN 'canceled' ELSE status "
            "END,reason='input_redacted' WHERE perspective_candidate_id=%s AND "
            "status NOT IN ('sending','unknown')",
            (candidate["id"],),
        )
        await conn.exec_driver_sql(
            "UPDATE outbox SET body='',status=CASE WHEN status IN ('ready','retry_wait') "
            "THEN 'canceled' ELSE status END,reason='input_redacted' WHERE id IN (%s,%s) "
            "AND status NOT IN ('sending','unknown')",
            (candidate["preview_id"], candidate["trial_preview_id"]),
        )
    if changed_post:
        await conn.exec_driver_sql(
            "UPDATE perspective_evaluations SET reason='',scores='{}' WHERE post_id=%s",
            (changed_post,),
        )
    await conn.exec_driver_sql(
        "UPDATE perspective_events SET status=CASE WHEN status IN ('pending','queued') "
        "THEN 'stale' ELSE status END,instruction='' WHERE case_id=%s",
        (case_id,),
    )
    affected_runs = await all_rows(
        conn,
        "SELECT id FROM worker_runs WHERE purpose='perspective_extract' "
        "AND (case_id=%s OR source_request->'evidence' @> %s)",
        (case_id, Jsonb([{"case_id": str(case_id)}])),
    )
    if affected_runs:
        run_ids = [r["id"] for r in affected_runs]
        await conn.exec_driver_sql(
            "UPDATE worker_contexts c SET snapshot='{}' WHERE EXISTS(SELECT 1 "
            "FROM worker_runs r WHERE r.id=ANY(%s) AND r.context_id=c.id AND "
            "r.input_hash=c.input_hash)",
            (run_ids,),
        )
        await conn.exec_driver_sql(
            "UPDATE worker_runs SET proposal=NULL,status=CASE WHEN status IN "
            "('queued','running') THEN 'stale' ELSE status END WHERE id=ANY(%s)",
            (run_ids,),
        )
        await conn.exec_driver_sql(
            "UPDATE perspective_events SET instruction='',status=CASE WHEN "
            "status IN ('pending','queued') THEN 'stale' ELSE status END WHERE "
            "run_id=ANY(%s)",
            (run_ids,),
        )
    await conn.exec_driver_sql(
        "UPDATE worker_runs SET proposal=NULL WHERE case_id=%s AND purpose='perspective_extract'",
        (case_id,),
    )


async def redact_dependencies(conn, pid, reason, redacted):
    deps = await all_rows(
        conn, "SELECT case_id,run_id FROM perspective_dependencies WHERE perspective_id=%s", (pid,)
    )
    cases = sorted({d["case_id"] for d in deps})
    if not cases:
        return True
    locked = await all_rows(
        conn, "SELECT id FROM cases WHERE id=ANY(%s) ORDER BY id FOR UPDATE SKIP LOCKED", (cases,)
    )
    if len(locked) != len(cases):
        return False
    runs = list({d["run_id"] for d in deps})
    linked = await all_rows(
        conn,
        "SELECT o.id FROM outbox o LEFT JOIN reply_approvals a ON a.id=o.reply_approval_id "
        "LEFT JOIN reply_versions v ON v.draft_id=a.draft_id AND v.version=a.version "
        "WHERE o.worker_run_id=ANY(%s) OR v.run_id=ANY(%s) OR o.perspective_application_id "
        "IN (SELECT id FROM perspective_applications WHERE run_id=ANY(%s))",
        (runs, runs, runs),
    )
    boxes = [b["id"] for b in linked]
    unsafe = await one(
        conn,
        "SELECT id FROM outbox WHERE id=ANY(%s) AND status IN ('sending','unknown') LIMIT 1",
        (boxes,),
    )
    if unsafe:
        return False
    await conn.exec_driver_sql(
        "UPDATE worker_runs SET status=CASE WHEN status IN "
        "('queued','running') THEN 'stale' ELSE status END,"
        "reason=%s,proposal=CASE WHEN %s THEN NULL ELSE proposal END WHERE id=ANY(%s)",
        (reason, redacted, runs),
    )
    await conn.exec_driver_sql(
        "UPDATE perspective_applications SET preview_body=CASE WHEN %s "
        "THEN '' ELSE preview_body END, status='invalid',result=CASE WHEN "
        "%s THEN '{}'::jsonb ELSE result END,"
        "snapshot=CASE WHEN %s THEN '{}'::jsonb ELSE snapshot END WHERE run_id=ANY(%s)",
        (redacted, redacted, redacted, runs),
    )
    await conn.exec_driver_sql(
        "UPDATE reply_drafts SET status='stale',reason=%s WHERE status NOT "
        "IN ('delivered','discarded') "
        "AND id IN (SELECT draft_id FROM reply_versions WHERE run_id=ANY(%s))",
        (reason, runs),
    )
    await conn.exec_driver_sql(
        "UPDATE outbox SET status=CASE WHEN status IN "
        "('ready','retry_wait') THEN 'canceled' ELSE status END,"
        "reason=%s,body=CASE WHEN %s THEN '' ELSE body END WHERE id=ANY(%s)",
        (reason, redacted, boxes),
    )
    if redacted:
        await conn.exec_driver_sql(
            "UPDATE case_posts SET message='',file_ids='[]',deleted=true WHERE post_id IN "
            "(SELECT external_post_id FROM outbox WHERE id=ANY(%s) "
            "AND reason=%s)",
            (boxes, reason),
        )
        # This marker also prevents remote rehydration from restoring the local copy.
        await conn.exec_driver_sql(
            "UPDATE outbox SET reason='input_redacted' WHERE id=ANY(%s)",
            (boxes,),
        )
        await conn.exec_driver_sql(
            "UPDATE model_calls SET input_payload='{}' WHERE run_id=ANY(%s)", (runs,)
        )
        await conn.exec_driver_sql(
            "UPDATE worker_contexts c SET snapshot='{}' WHERE EXISTS(SELECT 1 FROM worker_runs r "
            "WHERE r.context_id=c.id AND r.id=ANY(%s) AND r.input_hash=c.input_hash)",
            (runs,),
        )
        await conn.exec_driver_sql(
            "UPDATE reply_versions SET "
            "body='',preview_body='',points='[]',questions='[]' WHERE "
            "run_id=ANY(%s)",
            (runs,),
        )
        await conn.exec_driver_sql(
            "UPDATE perspective_evaluations SET reason='',scores='{}' WHERE application_id IN "
            "(SELECT id FROM perspective_applications WHERE run_id=ANY(%s))",
            (runs,),
        )
    for case_id in cases:
        await conn.exec_driver_sql(
            "UPDATE cases SET state='review_pending',waiting='reviewer',review_pending=true "
            ",next_action='根拠が変わったため回答案を再作成・再確認' "
            "WHERE id=%s AND state IN ('bot_pending','reply_pending') AND NOT EXISTS "
            "(SELECT 1 FROM worker_runs WHERE case_id=%s AND status IN ('queued','running') "
            "AND purpose<>'perspective_extract')",
            (case_id, case_id),
        )
    return True


async def purge_knowledge(db, case_id):
    """Runner is stopped. Return false until external outcomes are reconciled."""
    async with db.session() as conn:
        points = await all_rows(
            conn,
            "SELECT id,number,version FROM perspective_versions WHERE case_id=%s OR roots ? %s",
            (case_id, str(case_id)),
        )
        await conn.exec_driver_sql(
            "INSERT INTO perspective_deletions(case_id,phase,plan) VALUES(%s,'invalidating',%s) "
            "ON CONFLICT(case_id) DO UPDATE SET phase='invalidating',plan=EXCLUDED.plan",
            (case_id, Jsonb({"perspectives": [str(r["id"]) for r in points]})),
        )
        await invalidate_source(conn, case_id, "perspective_purged", True)
    async with db.session() as conn:
        scopes = await all_rows(
            conn,
            "SELECT DISTINCT scope_id FROM perspective_versions WHERE "
            "case_id=%s OR roots ? %s ORDER BY scope_id",
            (case_id, str(case_id)),
        )
        for scope in scopes:
            await graph_lock(conn, scope["scope_id"])
        await _invalidate_source_graph(conn, case_id, "perspective_purged", True)
        await conn.exec_driver_sql(
            "DELETE FROM perspective_source_invalidations WHERE case_id=%s", (case_id,)
        )
    for point in points:
        async with db.session() as conn:
            if not await redact_dependencies(conn, point["id"], "perspective_purged", True):
                return False
            running = await one(
                conn,
                "SELECT m.id FROM model_calls m JOIN perspective_dependencies d ON "
                "d.run_id=m.run_id "
                "WHERE d.perspective_id=%s AND m.status='sending' LIMIT 1",
                (point["id"],),
            )
            if running:
                return False
    async with db.session() as conn:
        ids = [p["id"] for p in points]
        removed = await all_rows(
            conn,
            "SELECT id FROM perspective_candidates WHERE case_id=%s OR roots ? %s "
            "OR base_id=ANY(%s)",
            (case_id, str(case_id), ids),
        )
        for candidate in removed:
            await conn.exec_driver_sql(
                "DELETE FROM perspective_nodes WHERE kind='candidate' AND id LIKE %s",
                (f"C{candidate['id']}v%",),
            )
        if ids:
            await conn.exec_driver_sql(
                "DELETE FROM perspective_candidates WHERE base_id=ANY(%s) OR roots ? %s",
                (ids, str(case_id)),
            )
            await conn.exec_driver_sql(
                "DELETE FROM perspective_relations WHERE evidence @> %s",
                (Jsonb([{"case_id": str(case_id)}]),),
            )
            for point in points:
                await conn.exec_driver_sql(
                    "DELETE FROM perspective_nodes WHERE split_part(id,':',1)=%s", (label(point),)
                )
            await conn.exec_driver_sql("DELETE FROM perspective_versions WHERE id=ANY(%s)", (ids,))
        await conn.exec_driver_sql(
            "DELETE FROM perspective_candidates WHERE case_id=%s OR roots ? %s",
            (case_id, str(case_id)),
        )
        await conn.exec_driver_sql(
            "UPDATE perspective_deletions SET phase='knowledge_removed' WHERE case_id=%s",
            (case_id,),
        )
    return True


async def rebuild_search(db):
    async with db.session() as conn:
        await conn.exec_driver_sql("DELETE FROM perspective_search")
        await conn.exec_driver_sql(
            "INSERT INTO perspective_search(perspective_id,search_text) "
            "SELECT id,payload::text FROM perspective_versions WHERE "
            "status='active' AND payload<>'{}' AND valid_to IS NULL"
        )
