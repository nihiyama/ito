import base64
import hashlib
import re
from uuid import uuid4

from psycopg.types.json import Jsonb

from core.crud.database import all_rows, one
from core.infra.documents import FILE_BYTES, file_kind, markdown, pdf
from core.infra.git import READ_BYTES, GitReader, citation_links, safe_path
from core.infra.mattermost import ApiError
from core.infra.source_config import SourceSettings
from core.infra.storage import SourceStore
from core.schemas.materials import material_request
from core.schemas.posts import Post, control_text
from core.schemas.worker import MaterialRead, MaterialSearch, ModelFailure, encode
from core.services.presentation import bullet_list, section, source_references


class SourceService:
    def __init__(self, worker, settings=None, git=None):
        self.worker, self.service = worker, worker.service
        self.db, self.api = worker.db, worker.api
        self.settings = settings or SourceSettings(
            _env_file=None,
            **{name: getattr(worker.settings, name) for name in SourceSettings.model_fields},
        )
        self.enabled = self.settings.ito_source_enabled
        self.git = git or GitReader(self.settings.ito_git_repositories_file)
        self._store = None
        self.authorized = {}

    @property
    def store(self):
        if self._store is None:
            self._store = SourceStore(self.settings.ito_source_storage_dir)
            self.db.source_store = self._store
        return self._store

    async def records(self, conn, case_id):
        return await all_rows(
            conn,
            "SELECT m.*,v.id AS version_id,v.content_hash,v.storage_key,v.metadata "
            "FROM source_materials m JOIN source_versions v ON v.material_id=m.id "
            "AND v.version=m.current_version WHERE m.case_id=%s AND m.status='active' "
            "ORDER BY m.number",
            (case_id,),
        )

    async def request(self, conn, case, post):
        existing = await self.records(conn, case["id"])
        text = control_text(post.message)
        if not existing and not post.file_ids and not re.search(r"https?://", text):
            prior = await one(
                conn, "SELECT id FROM source_materials WHERE case_id=%s LIMIT 1", (case["id"],)
            )
            attached = await one(
                conn,
                "SELECT post_id FROM case_posts WHERE case_id=%s AND channel_id=%s "
                "AND NOT deleted AND file_ids<>'[]' LIMIT 1",
                (case["id"], case["source_channel"]),
            )
            operation = re.search(r"差し替|差替|除外|更新(?:して|してください)", text)
            if not prior and not attached and not operation:
                return None
        request = material_request(post.message, post.file_ids)
        if not request["files"] and not existing and not request.get("url"):
            rows = await all_rows(
                conn,
                "SELECT post_id,file_ids FROM case_posts WHERE case_id=%s AND channel_id=%s "
                "AND NOT deleted AND file_ids<>'[]'",
                (case["id"], case["source_channel"]),
            )
            if len(rows) == 1:
                request["files"] = rows[0]["file_ids"]
                request["origin_post"] = rows[0]["post_id"]
            elif rows:
                raise ModelFailure("source_instruction")
        request.setdefault("origin_post", post.id)
        if not existing and any(word in post.message for word in ("資料", "PDF", "Git", "出典")):
            prior = await one(
                conn, "SELECT id FROM source_materials WHERE case_id=%s LIMIT 1", (case["id"],)
            )
            if prior:
                return request
        return (
            request
            if existing or request["files"] or request.get("url") or request["number"]
            else None
        )

    async def validate_config(self):
        if not self.enabled:
            return
        if not self.worker.enabled:
            raise ModelFailure("source_activation")
        _ = self.store
        async with self.db.session() as conn:
            evaluation = await one(
                conn,
                "SELECT * FROM evaluations WHERE id=%s",
                (self.worker.settings.ito_model_evaluation_id,),
            )
        if not evaluation or evaluation["contract_version"] not in {
            "source-review-v1",
            "review-perspectives-v1",
        }:
            raise ModelFailure("source_activation")

    async def invalidate_post(self, conn, case, post):
        if not case.get("source_contract_version"):
            return
        materials = await self.versions(conn, case["id"])
        removed = [
            m
            for m in materials
            if m["origin_post"] == post.id
            and (post.delete_at or (m["file_id"] and m["file_id"] not in post.file_ids))
        ]
        if removed:
            await self.redact(conn, case, removed, "source_deleted")

    async def redact(self, conn, case, materials, reason):
        self.authorized.pop(str(case["id"]), None)
        await conn.exec_driver_sql(
            "INSERT INTO source_cleanup(storage_key,case_id) VALUES(%s,%s) ON CONFLICT DO NOTHING",
            (str(case["id"]) + "/work", case["id"]),
        )
        for m in materials:
            if m.get("read_version", m["current_version"]) == m["current_version"]:
                await conn.exec_driver_sql(
                    "UPDATE source_materials SET status='unavailable' WHERE id=%s", (m["id"],)
                )
            await conn.exec_driver_sql(
                "INSERT INTO source_cleanup(storage_key,case_id) VALUES(%s,%s) ON CON"
                "FLICT DO NOTHING",
                (m["storage_key"], case["id"]),
            )
            await conn.exec_driver_sql(
                "UPDATE source_versions SET metadata='{}' WHERE id=%s", (m["version_id"],)
            )
        await conn.exec_driver_sql(
            "UPDATE cases SET source_generation=source_generation+1 WHERE id=%s", (case["id"],)
        )
        await conn.exec_driver_sql(
            "DELETE FROM source_preparations WHERE case_id=%s", (case["id"],)
        )
        await conn.exec_driver_sql(
            "UPDATE source_reads SET excerpt='' WHERE case_id=%s", (case["id"],)
        )
        await conn.exec_driver_sql(
            "UPDATE model_calls c SET input_payload='{}' FROM worker_runs r WHERE c.run_id="
            "r.id AND r.case_id=%s",
            (case["id"],),
        )
        await self.worker.invalidate(conn, case, reason)
        await conn.exec_driver_sql(
            "UPDATE worker_runs SET proposal=NULL WHERE case_id=%s", (case["id"],)
        )
        await conn.exec_driver_sql(
            "UPDATE reply_versions v SET body='',preview_body='',points='[]',questions='[]'"
            " FROM reply_drafts d WHERE v.draft_id=d.id AND d.case_id=%s",
            (case["id"],),
        )
        await conn.exec_driver_sql(
            "UPDATE outbox SET body='',status='canceled',reason='input_redacted' WHERE case"
            "_id=%s AND status NOT IN ('sent','unknown','sending')",
            (case["id"],),
        )
        await conn.exec_driver_sql(
            "UPDATE outbox SET body='',reason='input_redacted' WHERE case_id=%s AND ("
            "worker_run_id IS NOT NULL OR reply_approval_id IS NOT NULL)",
            (case["id"],),
        )
        await conn.exec_driver_sql(
            "UPDATE case_posts SET message='',file_ids='[]',deleted=true WHERE case_i"
            "d=%s AND post_id IN (SELECT external_post_id FROM outbox WHERE case_id=%"
            "s AND reason='input_redacted')",
            (case["id"], case["id"]),
        )

    async def versions(self, conn, case_id):
        rows = await all_rows(
            conn,
            "SELECT m.*,v.id AS version_id,v.version AS read_version,v.storage_key,v."
            "metadata FROM source_materials m JOIN source_versions v ON v.material_id"
            "=m.id WHERE m.case_id=%s AND v.metadata<>'{}'",
            (case_id,),
        )
        for row in rows:
            row["origin_post"] = row["metadata"].get("origin_post", row["origin_post"])
            row["file_id"] = row["metadata"].get("file_id", row["file_id"])
        return rows

    async def cleanup(self):
        async with self.db.session() as conn:
            # Recheck after late conversions have stopped; a first cleanup may
            # have raced a child process belonging to a now-invalidated run.
            await conn.exec_driver_sql(
                "INSERT INTO source_cleanup(storage_key,case_id) "
                "SELECT c.id::text || '/work',c.id FROM cases c WHERE EXISTS "
                "(SELECT 1 FROM source_materials m JOIN source_versions v ON v.material_id=m.id "
                "WHERE m.case_id=c.id AND v.metadata='{}') AND NOT EXISTS "
                "(SELECT 1 FROM worker_runs r WHERE r.case_id=c.id AND r.status='running') "
                "ON CONFLICT DO NOTHING"
            )
            rows = await all_rows(
                conn,
                "SELECT q.storage_key,c.source_storage_id FRO"
                "M source_cleanup q JOIN cases c ON c.id=q.ca"
                "se_id",
            )
        for row in rows:
            if row["source_storage_id"] != self.store.identity:
                continue
            try:
                self.store.remove(row["storage_key"])
            except OSError:
                continue
            async with self.db.session() as conn:
                await conn.exec_driver_sql(
                    "DELETE FROM source_cleanup WHERE storage_key=%s", (row["storage_key"],)
                )

    async def refresh(self, case_id):
        async with self.db.session() as conn:
            case = await one(conn, "SELECT * FROM cases WHERE id=%s", (case_id,))
            if not case or not case.get("source_contract_version"):
                return True
            materials = await self.versions(conn, case_id)
        if materials and case["source_storage_id"] != self.store.identity:
            self.authorized[str(case_id)] = False
            return False
        allowed = True
        for m in materials:
            deleted = False
            try:
                post = Post.from_dict(await self.api.post(m["origin_post"]))
                await self.api.membership(case["source_channel"], self.service.bot_id)
                deleted = (
                    post.delete_at
                    or post.channel_id != case["source_channel"]
                    or post.root != case["source_root"]
                    or (m["file_id"] and m["file_id"] not in post.file_ids)
                )
                if not deleted and m["file_id"]:
                    info = await self.api.file_info(m["file_id"])
                    deleted = info.get("post_id") != post.id
                if not deleted and m["repo_alias"]:
                    repo = self.git.select(m["repo_alias"])
                    if repo.url != m["metadata"].get("url") or list(repo.paths) != m[
                        "metadata"
                    ].get("allowed_paths"):
                        raise ModelFailure("source_git_config")
                    await self.git.permitted(repo)
                if not self.store.path(m["storage_key"]).is_dir():
                    raise ModelFailure("source_storage")
            except ApiError as exc:
                deleted = exc.code in {"401", "403", "404"}
                allowed = False
            except ModelFailure as exc:
                deleted = exc.code == "source_git_revoked"
                allowed = False
            except OSError:
                allowed = False
            if deleted:
                async with self.db.session() as conn:
                    current = await one(
                        conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (case_id,)
                    )
                    if current:
                        await self.redact(conn, current, [m], "source_deleted")
                allowed = False
        self.authorized[str(case_id)] = allowed
        await self.cleanup()
        return allowed

    async def fresh(self, conn, case, run):
        if not case.get("source_contract_version"):
            return True
        return (
            not case["source_deleting"]
            and case["source_generation"] == run.get("source_generation", 0)
            and self.authorized.get(str(case["id"]), True)
        )

    async def prepare(self, run, snapshot):
        run["converted_pages"] = set()
        snapshot.pop("source_preparation", None)
        request = run["source_request"]
        storage_id = self.store.identity
        async with self.db.session() as conn:
            case = await one(conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (run["case_id"],))
            if (
                not case
                or case["source_deleting"]
                or case["automation_generation"] != run["generation"]
            ):
                raise ModelFailure("stale_execution")
            if case["source_storage_id"] and case["source_storage_id"] != storage_id:
                raise ModelFailure("source_storage")
            # Register before staging: purge must also remove a failed acquisition
            # whose cleanup was interrupted before any version could be committed.
            await conn.exec_driver_sql(
                "UPDATE cases SET source_storage_id=%s WHERE id=%s", (storage_id, case["id"])
            )
            materials = await self.records(conn, case["id"])
        number = request.get("number")
        target = next((m for m in materials if m["number"] == number), None)
        if number and not target:
            raise ModelFailure("source_instruction")
        if request["operation"] == "exclude":
            async with self.db.session() as conn:
                current = await one(
                    conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (case["id"],)
                )
                if (
                    current["automation_generation"] != run["generation"]
                    or current["source_deleting"]
                ):
                    raise ModelFailure("stale_execution")
                await conn.exec_driver_sql(
                    "UPDATE source_materials SET status='excluded' WHERE id=%s", (target["id"],)
                )
                await conn.exec_driver_sql(
                    "UPDATE cases SET source_generation=source_generation+1 WHERE id=%s",
                    (case["id"],),
                )
                await self.worker.replies.invalidate(conn, case, "source_changed")
                from core.services.retention import invalidate_source

                await invalidate_source(conn, case["id"], "source_changed", True)
        else:
            files = request.get("files", [])
            origin = Post.from_dict(await self.api.post(request["origin_post"]))
            if (
                origin.delete_at
                or origin.channel_id != case["source_channel"]
                or origin.root != case["source_root"]
                or any(f not in origin.file_ids for f in files)
            ):
                raise ModelFailure("source_origin")
            await self.api.membership(origin.channel_id, self.service.bot_id)
            for file_id in files:
                prior = next((m for m in materials if m["file_id"] == file_id), None)
                if prior and request["operation"] != "replace":
                    continue
                info = await self.api.file_info(file_id)
                if (
                    info.get("id") != file_id
                    or info.get("post_id") != origin.id
                    or info.get("size", FILE_BYTES + 1) > FILE_BYTES
                ):
                    raise ModelFailure("source_origin")
                data = await self.api.file_bytes(file_id, FILE_BYTES)
                if len(data) != info.get("size"):
                    raise ModelFailure("source_origin")
                kind = file_kind(info["name"], data)
                current = [m for m in materials if not target or m["id"] != target["id"]]
                attachments = [m for m in current if m["file_id"]]
                if (
                    len(attachments) >= 5
                    or sum(m["metadata"].get("bytes", 0) for m in attachments) + len(data)
                    > 30 * 1024 * 1024
                ):
                    raise ModelFailure("source_size")
                stage = self.store.stage(case["id"])
                try:
                    (stage / "original").write_bytes(data)
                    metadata = (
                        markdown(data)
                        if kind == "markdown"
                        else await pdf(
                            stage / "original",
                            stage / "pdf",
                            request.get("pages"),
                            page_limit=30 - len(run["converted_pages"]),
                        )
                    )
                    metadata["bytes"] = len(data)
                    row = await self.persist(
                        run,
                        case,
                        stage,
                        kind,
                        info["name"],
                        origin.id,
                        file_id,
                        None,
                        metadata,
                        hashlib.sha256(data).hexdigest(),
                        target if request["operation"] == "replace" else None,
                    )
                    materials = current + [row]
                    if kind == "pdf":
                        run["converted_pages"].update(
                            (row["id"], "", p["page"]) for p in metadata["pages"]
                        )
                finally:
                    if stage.exists():
                        self.store.remove(str(stage.relative_to(self.store.root)))
            if request.get("url") or request["operation"] == "refresh":
                if target and target["kind"] != "git":
                    raise ModelFailure("source_instruction")
                repo = self.git.select(
                    target["repo_alias"] if request["operation"] == "refresh" else request["url"]
                )
                stage = self.store.stage(case["id"])
                try:
                    metadata = await self.git.acquire(
                        repo,
                        stage / "repo.git",
                        request.get("ref", "HEAD"),
                        request.get("base"),
                        request.get("path", target["metadata"].get("path", "") if target else ""),
                    )
                    await self.persist(
                        run,
                        case,
                        stage,
                        "git",
                        repo.alias,
                        origin.id,
                        None,
                        repo.alias,
                        metadata,
                        hashlib.sha256(encode(metadata).encode()).hexdigest(),
                        target if request["operation"] == "refresh" else None,
                    )
                finally:
                    if stage.exists():
                        self.store.remove(str(stage.relative_to(self.store.root)))
        # This pre-acquisition flag is not an actual-read record.
        snapshot.pop("unread_attachments", None)
        async with self.db.session() as conn:
            case = await one(conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (case["id"],))
            if case["automation_generation"] != run["generation"] or case["source_deleting"]:
                raise ModelFailure("stale_execution")
            run["source_generation"] = case["source_generation"]
            await conn.exec_driver_sql(
                "UPDATE worker_runs SET source_generation=%s WHERE id=%s",
                (run["source_generation"], run["id"]),
            )
            snapshot["materials"] = await self.catalog(conn, case["id"])
            snapshot["source_generation"] = run["source_generation"]
            run["input_hash"] = hashlib.sha256(
                encode([snapshot, run["input_refs"]]).encode()
            ).hexdigest()
            await conn.exec_driver_sql(
                "UPDATE worker_contexts SET snapshot=%s,input_hash=%s WHERE id=%s",
                (Jsonb(snapshot), run["input_hash"], run["context_id"]),
            )
            await conn.exec_driver_sql(
                "UPDATE worker_runs SET input_hash=%s WHERE id=%s",
                (run["input_hash"], run["id"]),
            )
        self.authorized[str(case["id"])] = True
        if not snapshot["materials"]:
            raise ModelFailure("source_empty")
        # Supply both sides of small cross-document reviews before the first judgment.
        # Read through the same version, permission and cumulative-byte checks as a tool call.
        if (
            request.get("review_required")
            and case.get("perspective_scope_id")
            and len(materials) > 1
            and all(m["kind"] == "markdown" for m in materials)
            and sum(m["metadata"]["bytes"] for m in materials) <= 6000
        ):
            snapshot["current_reads"] = []
            for item in snapshot["materials"]:
                excerpt, _ = await self.tool(
                    run,
                    "read_material",
                    {
                        "number": item["number"],
                        "version": item["version"],
                        "path": "",
                        "start": 1,
                        "end": min(1001, max(1, item["line_count"])),
                        "side": "head",
                        "region": None,
                    },
                )
                snapshot["current_reads"].append(excerpt)
        return snapshot

    async def persist(
        self,
        run,
        case,
        stage,
        kind,
        name,
        origin,
        file_id,
        alias,
        metadata,
        content_hash,
        target=None,
    ):
        metadata.update(origin_post=origin, file_id=file_id, repo_alias=alias)
        version_id = uuid4()
        key = self.store.commit(case["id"], stage, version_id)
        try:
            async with self.db.session() as conn:
                current = await one(
                    conn, "SELECT * FROM cases WHERE id=%s FOR UPDATE", (case["id"],)
                )
                if (
                    current["state"] == "archived"
                    or current["automation_generation"] != run["generation"]
                    or current["source_deleting"]
                ):
                    raise ModelFailure("stale_execution")
                if (
                    current["source_storage_id"]
                    and current["source_storage_id"] != self.store.identity
                ):
                    raise ModelFailure("source_storage")
                await conn.exec_driver_sql(
                    "UPDATE cases SET source_storage_id=%s WHERE id=%s",
                    (self.store.identity, case["id"]),
                )
                if target:
                    number, mid, version = (
                        target["number"],
                        target["id"],
                        target["current_version"] + 1,
                    )
                    await conn.exec_driver_sql(
                        "UPDATE source_materials SET kind=%s,name=%s,origin_post=%s,file_id"
                        "=%s,repo_alias=%s,current_version=%s WHERE id=%s AND case_id=%s",
                        (kind, name, origin, file_id, alias, version, mid, case["id"]),
                    )
                else:
                    number, mid, version = current["source_next_id"], uuid4(), 1
                    await conn.exec_driver_sql(
                        "INSERT INTO source_materials(id,case_id,number,kind,name,origin_po"
                        "st,file_id,repo_alias,current_version) VALUES(%s,%s,%s,%s,%s,%s,%s"
                        ",%s,%s)",
                        (mid, case["id"], number, kind, name, origin, file_id, alias, version),
                    )
                    await conn.exec_driver_sql(
                        "UPDATE cases SET source_next_id=source_next_id+1 WHERE id=%s",
                        (case["id"],),
                    )
                await conn.exec_driver_sql(
                    "INSERT INTO source_versions(id,material_id,version,content_hash,storag"
                    "e_key,metadata) VALUES(%s,%s,%s,%s,%s,%s)",
                    (version_id, mid, version, content_hash, key, Jsonb(metadata)),
                )
                await conn.exec_driver_sql(
                    "UPDATE cases SET source_generation=source_generation+1 WHERE id=%s",
                    (case["id"],),
                )
                await self.worker.replies.invalidate(conn, current, "source_changed")
                from core.services.retention import invalidate_source

                await invalidate_source(conn, case["id"], "source_changed", True)
                return next(m for m in await self.records(conn, case["id"]) if m["id"] == mid)
        except BaseException:
            self.store.remove(key)
            raise

    async def catalog(self, conn, case_id):
        result = []
        for m in await self.records(conn, case_id):
            row = {
                "number": m["number"],
                "version": m["current_version"],
                "name": m["name"],
                "kind": m["kind"],
                "content_hash": m["content_hash"],
            }
            meta = m["metadata"]
            if m["kind"] == "git":
                row.update({key: meta.get(key) for key in ("sha", "base", "path")})
            elif m["kind"] == "pdf":
                row.update(
                    path="",
                    total_pages=meta["total_pages"],
                    selected_pages=[p["page"] for p in meta["pages"]],
                )
            else:
                row["path"] = ""
                row["line_count"] = len(meta["lines"])
            result.append(row)
        return result

    async def preparation(self, conn, case):
        if not case.get("source_contract_version"):
            return None
        row = await one(
            conn,
            "SELECT * FROM source_preparations WHERE case_id=%s AND generation=%s",
            (case["id"], case["source_generation"]),
        )
        return (
            {
                "result": row["result"],
                "citations": row["citations"],
                "source_generation": row["generation"],
            }
            if row
            else None
        )

    async def tool(self, run, name, arguments):
        images = []
        async with self.db.session() as conn:
            records = await self.records(conn, run["case_id"])
            if name == "list_materials":
                if arguments:
                    raise ModelFailure("invalid_tool")
                result = await self.catalog(conn, run["case_id"])
                if run["source_request"].get("pages"):
                    for item in result:
                        if item["kind"] == "pdf":
                            item["selected_pages"] = run["source_request"]["pages"]
                # Git paths are metadata only; they are not evidence until read.
                for item in result:
                    m = next(m for m in records if m["number"] == item["number"])
                    if m["kind"] == "git":
                        entries = await self.git.entries(
                            self.store.path(m["storage_key"]) / "repo.git",
                            self.git.select(m["repo_alias"]),
                            m["metadata"]["sha"],
                            m["metadata"].get("path", ""),
                        )
                        item["paths"] = [
                            {k: e[k] for k in ("path", "mode", "size")} for e in entries[:50]
                        ]
                        item["path_count"] = len(entries)
                return result, images
        if name == "search_materials":
            query = MaterialSearch.model_validate(arguments).query
            found = []
            for m in records:
                if m["kind"] == "markdown":
                    found += [
                        {"number": m["number"], "version": m["current_version"], "line": i}
                        for i, line in enumerate(m["metadata"]["lines"], 1)
                        if query in line
                    ][:20]
                elif m["kind"] == "pdf":
                    found += [
                        {"number": m["number"], "version": m["current_version"], "page": p["page"]}
                        for p in m["metadata"]["pages"]
                        if query in p["text"]
                    ][:20]
                else:
                    entries = await self.git.entries(
                        self.store.path(m["storage_key"]) / "repo.git",
                        self.git.select(m["repo_alias"]),
                        m["metadata"]["sha"],
                        m["metadata"].get("path", ""),
                    )
                    for e in entries[:50]:
                        if query in e["path"]:
                            found.append(
                                {
                                    "number": m["number"],
                                    "version": m["current_version"],
                                    "path": e["path"],
                                }
                            )
                        if e["path"].lower().endswith(".pdf"):
                            continue
                        try:
                            data = await self.git.blob(
                                self.store.path(m["storage_key"]) / "repo.git", e
                            )
                        except ModelFailure:
                            continue
                        await self.loaded_git(run, m, e["path"], m["metadata"]["sha"], data)
                        found.extend(
                            {
                                "number": m["number"],
                                "version": m["current_version"],
                                "path": e["path"],
                                "line": i,
                            }
                            for i, line in enumerate(data.decode().splitlines(), 1)
                            if query in line
                        )
            return {"matches": found[:50], "evidence": False}, images
        if name not in {"read_material", "diff_material"}:
            raise ModelFailure("invalid_tool")
        args = MaterialRead.model_validate(arguments)
        m = next(
            (
                m
                for m in records
                if m["number"] == args.number and m["current_version"] == args.version
            ),
            None,
        )
        if not m or args.end < args.start or args.end - args.start > 1000:
            raise ModelFailure("source_range")
        meta = m["metadata"]
        prefix = f"S{m['number']}v{m['current_version']}"
        root = self.store.path(m["storage_key"])
        location = {"path": args.path, "start": args.start, "end": args.end, "side": args.side}
        selected = run["source_request"].get("pages")
        if (
            (m["kind"] == "pdf" or args.path.lower().endswith(".pdf"))
            and selected
            and args.start not in selected
        ):
            raise ModelFailure("source_pages")
        async with self.db.session() as conn:
            previous = await all_rows(
                conn, "SELECT * FROM source_reads WHERE run_id=%s", (run["id"],)
            )
        pages_used = set(run.get("converted_pages", set())) | {
            (r["material_id"], r["location"].get("path", ""), r["location"].get("page"))
            for r in previous
            if r["visual"]
        }
        if (m["kind"] == "pdf" or args.path.lower().endswith(".pdf")) and (
            len(pages_used | {(m["id"], args.path, args.start)}) > 30
        ):
            raise ModelFailure("source_pages")
        if name == "diff_material":
            if m["kind"] != "git":
                raise ModelFailure("source_comparison")
            repo = self.git.select(m["repo_alias"])
            if not repo.accepts(args.path) or not args.path:
                raise ModelFailure("source_path")
            fixed_prefix = meta.get("path", "").rstrip("/")
            if fixed_prefix and not (
                args.path == fixed_prefix or args.path.startswith(fixed_prefix + "/")
            ):
                raise ModelFailure("source_path")
            text = (await self.git.diff(root / "repo.git", meta, args.path)).decode()
            if not text:
                raise ModelFailure("source_range")
            reference = prefix + ":diff:" + args.path
            hunks = re.findall(
                r"^@@ -([0-9]+)(?:,([0-9]+))? \+([0-9]+)(?:,([0-9]+))? @@", text, re.M
            )
            if not hunks:
                raise ModelFailure("source_unread")
            location["hunks"] = [list(h) for h in hunks]
            location["start"] = min(int(h[2]) for h in hunks)
            location["end"] = max(int(h[2]) + max(0, int(h[3] or 1) - 1) for h in hunks)
            location.update(base=meta["base"], sha=meta["sha"])
        else:
            if m["kind"] == "git":
                path = safe_path(args.path)
                if not path:
                    raise ModelFailure("source_path")
                repo = self.git.select(m["repo_alias"])
                sha = meta.get("base") if args.side == "base" else meta["sha"]
                if not sha:
                    raise ModelFailure("source_comparison")
                entries = await self.git.entries(root / "repo.git", repo, sha, meta.get("path", ""))
                entry = next((e for e in entries if e["path"] == path), None)
                if not entry:
                    raise ModelFailure("source_path")
                data = await self.git.blob(root / "repo.git", entry)
                location["sha"] = sha
                if path.lower().endswith(".pdf"):
                    work = (
                        self.store.case(run["case_id"])
                        / "work"
                        / str(run["id"])
                        / hashlib.sha256((path + sha).encode()).hexdigest()
                    )
                    work.mkdir(parents=True, exist_ok=True, mode=0o700)
                    (work / "original").write_bytes(data)
                    meta = await pdf(
                        work / "original", work / "pdf", [args.start], region=args.region
                    )
                    root = work
                else:
                    await self.loaded_git(run, m, path, sha, data)
                    location["git_body"] = True
                    meta = {"lines": data.decode("utf-8").splitlines()}
            elif args.path or args.side != "head":
                raise ModelFailure("source_range")
            if "pages" in meta:
                if args.start != args.end:
                    raise ModelFailure("source_range")
                if m["kind"] == "pdf" and (
                    args.region or not any(p["page"] == args.start for p in meta["pages"])
                ):
                    work = self.store.case(run["case_id"]) / "work" / str(run["id"]) / uuid4().hex
                    meta = await pdf(root / "original", work, [args.start], region=args.region)
                    page = meta["pages"][0]
                    image = work / page["image"]
                else:
                    page = next((p for p in meta["pages"] if p["page"] == args.start), None)
                    if not page:
                        raise ModelFailure("source_pages")
                    image = root / "pdf" / page["image"]
                text = page["text"]
                reference = prefix + ":" + args.path + f":p{args.start}"
                location["page"] = args.start
                location["region"] = args.region
                if args.region:
                    reference += ":r" + ",".join(map(str, args.region))
                images = [
                    {
                        "type": "input_image",
                        "image_url": "data:image/png;base64,"
                        + base64.b64encode(image.read_bytes()).decode(),
                        "detail": "high",
                    }
                ]
            else:
                lines = meta["lines"]
                if args.start > len(lines):
                    raise ModelFailure("source_range")
                end = min(args.end, len(lines))
                location["end"] = end
                if end != args.end:
                    location["requested_end"] = args.end
                text = "\n".join(f"{i}: {lines[i - 1]}" for i in range(args.start, end + 1))
                reference = prefix + ":" + args.side + ":" + args.path + f":L{args.start}-{end}"
        if len(text.encode()) > READ_BYTES:
            raise ModelFailure("source_size")
        async with self.db.session() as conn:
            reads = await all_rows(conn, "SELECT * FROM source_reads WHERE run_id=%s", (run["id"],))
            unique = {(r["material_id"], r["location"].get("path", "")) for r in reads}
            pages = {
                (r["material_id"], r["location"].get("path", ""), r["location"].get("page"))
                for r in reads
                if r["visual"]
            } | pages_used
            if (
                len(unique | {(m["id"], args.path)}) > 50
                or sum(self.read_bytes(r) for r in reads)
                + (0 if location.get("git_body") else len(text.encode()))
                > READ_BYTES
                or (images and len(pages | {(m["id"], args.path, args.start)}) > 30)
            ):
                raise ModelFailure("source_size")
            await conn.exec_driver_sql(
                "INSERT INTO source_reads(id,case_id,run_id,material_id,version,citation,lo"
                "cation,excerpt,visual) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(run_"
                "id,citation) DO NOTHING",
                (
                    uuid4(),
                    run["case_id"],
                    run["id"],
                    m["id"],
                    m["current_version"],
                    reference,
                    Jsonb(location),
                    text,
                    bool(images),
                ),
            )
        return {
            "reference": reference,
            "text": text,
            "location": location,
            "visual_page": bool(images),
        }, images

    @staticmethod
    def read_bytes(row):
        location = row["location"]
        return (
            location.get("bytes", 0)
            if location.get("git_loaded")
            else (0 if location.get("git_body") else len(row["excerpt"].encode()))
        )

    async def loaded_git(self, run, material, path, sha, data):
        # Search scans count toward the same cap as explicit reads, but are not citations.
        reference = f"S{material['number']}v{material['current_version']}:loaded:{sha}:{path}"
        async with self.db.session() as conn:
            reads = await all_rows(conn, "SELECT * FROM source_reads WHERE run_id=%s", (run["id"],))
            if any(r["citation"] == reference for r in reads):
                return
            unique = {(r["material_id"], r["location"].get("path", "")) for r in reads}
            if len(unique | {(material["id"], path)}) > 50 or (
                sum(self.read_bytes(r) for r in reads) + len(data) > READ_BYTES
            ):
                raise ModelFailure("source_size")
            await conn.exec_driver_sql(
                "INSERT INTO source_reads(id,case_id,run_id,material_id,version,citation,"
                "location,excerpt,visual) VALUES(%s,%s,%s,%s,%s,%s,%s,'',false)",
                (
                    uuid4(),
                    run["case_id"],
                    run["id"],
                    material["id"],
                    material["current_version"],
                    reference,
                    Jsonb({"path": path, "sha": sha, "bytes": len(data), "git_loaded": True}),
                ),
            )

    async def citations(self, conn, case, labels, *, run_id=None):
        available = await all_rows(
            conn,
            "SELECT r.*,m.number,m.name,m.kind,m.origin_post,m.repo_alias,v.metadata FROM s"
            "ource_reads r JOIN source_materials m ON m.id=r.material_id JOIN source_versio"
            "ns v ON v.material_id=m.id AND v.version=r.version WHERE r.case_id=%s AND m.st"
            "atus='active' AND r.version=m.current_version",
            (case["id"],),
        )
        result = {}
        for label in labels:
            found = next(
                (
                    r
                    for r in available
                    if r["citation"] == label
                    and not r["location"].get("git_loaded")
                    and (not run_id or r["run_id"] == run_id)
                ),
                None,
            )
            if not found:
                raise ModelFailure("source_citation")
            loc = found["location"]
            if found["kind"] == "git":
                origin = citation_links(found["metadata"]["url"], loc)
                position = (
                    f"{loc.get('base', loc.get('sha', found['metadata']['sha']))} {loc['path']}"
                )
                if loc.get("base"):
                    position += f" → {loc['sha']}"
                    position += (
                        " (差分: "
                        + ", ".join(
                            f"旧L{h[0]}+{h[1] or 1}/新L{h[2]}+{h[3] or 1}"
                            for h in loc.get("hunks", [])
                        )
                        + ")"
                    )
            else:
                origin = self.service.public_url + "/_redirect/pl/" + found["origin_post"]
                position = loc.get("path", "")
            position += f" p{loc['page']}" if loc.get("page") else f" L{loc['start']}-{loc['end']}"
            if loc.get("region"):
                position += " (領域 " + ",".join(map(str, loc["region"])) + ")"
            result[label] = (
                f"S{found['number']} v{found['version']} {found['name']} {position}\n{origin}"
            )
        return result

    async def report(self, conn, case, proposal, run):
        labels = [label for p in proposal.facts + proposal.concerns for label in p.citations]
        citations = await self.citations(conn, case, labels, run_id=run["id"])
        material = await self.catalog(conn, case["id"])
        body = section(
            "資料レビュー準備（判断前の整理）",
            bullet_list(f"S{m['number']} v{m['version']}: {m['name']}" for m in material),
        )
        for title, points in [
            ("事実と根拠", proposal.facts),
            ("懸念・矛盾の候補（未確定）", proposal.concerns),
        ]:
            body += "\n\n" + section(
                title,
                bullet_list(p.text + " [" + ", ".join(p.citations) + "]" for p in points) or "なし",
            )
        missing_label = (
            "資料で確認できなかった点" if proposal.action == "needs_review" else "必要な不足"
        )
        body += "\n\n" + section(missing_label, bullet_list(proposal.missing_facts) or "なし")
        questions = [t.question for t in proposal.topics if t.question]
        if questions:
            body += "\n\n" + section("レビュアーへの確認", bullet_list(questions))
        body += "\n\n" + section(
            "未読・確認範囲",
            (
                bullet_list(proposal.unread)
                or "指定範囲のうち、出典に示した位置を確認。資料全体の読了を意味しません。"
            ),
        )
        body += "\n\n" + source_references(citations.values())
        body += "\n\n" + section(
            "次の操作",
            "ITOへのメンションと普通の文章で下書きを依頼し、表示された案ID・版で確認してください。",
        )
        await conn.exec_driver_sql(
            "INSERT INTO source_preparations(case_id,generation,run_id,result,citations) VA"
            "LUES(%s,%s,%s,%s,%s) ON CONFLICT(case_id) DO UPDATE SET generation=EXCLUDED.ge"
            "neration,run_id=EXCLUDED.run_id,result=EXCLUDED.result,citations=EXCLUDED.cita"
            "tions",
            (
                case["id"],
                case["source_generation"],
                run["id"],
                Jsonb(proposal.model_dump()),
                Jsonb(citations),
            ),
        )
        # The handoff owns final escaping; returning escaped Markdown here would
        # double-escape facts and source URLs on their way to Mattermost.
        return body
