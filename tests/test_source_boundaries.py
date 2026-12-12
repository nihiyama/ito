from uuid import uuid4

import pytest
from relay_fakes import SOURCE_A, cases, drain
from relay_support import run_db
from test_source_relay import source_setup, work

from core.crud.database import all_rows, one
from core.infra.config import RelayError
from core.infra.gateway import MockGateway
from core.schemas.materials import material_request
from core.schemas.posts import Post
from core.schemas.worker import ModelFailure, SourcePoint, SourceProposal, Turn, Usage
from core.services.purge import purge_case


def test_explicit_source_operation_parsing():
    change = material_request("@ito S2を main に更新して", [])
    assert change["number"] == 2 and change["ref"] == "main"
    parsed = material_request("@ito https://git.example/repo.git の feature/x、src/ を確認して", [])
    assert parsed["ref"] == "feature/x" and parsed["path"] == "src/"
    parsed = material_request("@ito https://git.example/S3.git ref S1 path docs/S2 を確認して", [])
    assert parsed["number"] is None and parsed["ref"] == "S1" and parsed["path"] == "docs/S2"
    assert material_request("@ito S1とS2を確認して", [])["operation"] == "inspect"
    change = material_request("@ito S1を S3 に更新して", [])
    assert change["number"] == 1 and change["ref"] == "S3"
    assert not material_request("@ito READMEの差分を説明して。採用判断は不要です。", [])[
        "review_required"
    ]
    assert not material_request("@ito 資料の値を教えて。レビューは必要ありません。", [])[
        "review_required"
    ]
    assert not material_request("@ito 自動承認と事前承認の説明を教えて。採用判断は不要です。", [])[
        "review_required"
    ]
    assert material_request("@ito この案を承認してください。", [])["review_required"]
    assert material_request("@ito 採用判断は不要ですが、品質レビューをお願いします。", [])[
        "review_required"
    ]
    for invalid in ["@ito 差し替えて", "@ito S1 S2を除外して", "@ito S1を更新して除外して"]:
        with pytest.raises(ModelFailure):
            material_request(invalid, [])


@pytest.mark.parametrize("message", ["@ito AWS S3とは何ですか", "@ito S3の更新時の整合性を教えて"])
def test_nonmaterial_s3_question_uses_general_answer(tmp_path, message):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        await service.ingest(api.add(message), live=True)
        await work(service, dispatcher, worker)
        case = (await cases(db))[0]
        assert case["state"] == "answered" and case["reviewer_root"] is None
        assert case["source_calls"] == 0 and case["model_calls"] == 1
        async with db.session() as conn:
            assert not await one(conn, "SELECT id FROM source_materials")

    run_db(scenario)


@pytest.mark.parametrize("reason", ["source_pdf", "source_encrypted"])
def test_pdf_tool_failure_is_reported_as_unread_for_human_recovery(tmp_path, monkeypatch, reason):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        original = worker.sources.tool

        async def unread(run, name, arguments):
            if name == "read_material":
                raise ModelFailure(reason)
            return await original(run, name, arguments)

        monkeypatch.setattr(worker.sources, "tool", unread)
        call = {"name": "read_material", "arguments": "{}", "call_id": "unread-pdf"}
        worker.gateway = MockGateway(
            [
                Turn(
                    usage=Usage(30, 20),
                    calls=[call],
                    continuation=[{"type": "function_call", **call}],
                ),
                SourceProposal(
                    action="needs_review",
                    facts=[],
                    concerns=[],
                    missing_facts=[],
                    unread=["読める資料の再添付が必要です。"],
                    question_text=None,
                ),
            ]
        )
        root = api.attach(api.add("@ito 資料をレビューして"), "x.md", b"# Design")
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        case = (await cases(db))[0]
        assert case["waiting"] == "reviewer"
        async with db.session() as conn:
            result = await one(conn, "SELECT result FROM source_preparations")
            assert result["result"]["unread"] and not result["result"]["facts"]
            assert (
                await one(conn, "SELECT status FROM worker_runs WHERE purpose='source_prepare'")
            )["status"] == "accepted"

    run_db(scenario)


def test_deleted_source_is_removed_from_files_inputs_and_delivered_local_context(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        post = api.attach(
            api.add("@ito この資料の値を教えて"), "design.md", b"# UNIQUE_DELETED_SOURCE\nlimit=3"
        )
        await service.ingest(post, live=True)
        await work(service, dispatcher, worker)
        case = (await cases(db))[0]
        async with db.session() as conn:
            version = await one(conn, "SELECT * FROM source_versions")
        assert worker.sources.store.path(version["storage_key"]).exists()
        api.posts[post.id]["delete_at"] = post.revision + 100
        await service.ingest(Post.from_dict(api.posts[post.id]), "post_deleted")
        await drain(service, dispatcher)
        assert not worker.sources.store.path(version["storage_key"]).exists()
        async with db.session() as conn:
            assert (await one(conn, "SELECT metadata FROM source_versions"))["metadata"] == {}
            assert not await one(conn, "SELECT id FROM source_reads WHERE excerpt<>''")
            assert not await one(conn, "SELECT id FROM model_calls WHERE input_payload<>'{}'")
            assert not await one(conn, "SELECT case_id FROM source_preparations")
            assert not await one(
                conn,
                "SELECT p.post_id FROM case_posts p JOIN outbox o ON o.external_post_id=p.post_id "
                "WHERE p.case_id=%s AND p.user_id=%s AND p.message<>'' AND o.kind='bot_answer'",
                (case["id"], service.bot_id),
            )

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


def test_invalid_citation_and_unknown_usage_fail_without_fact_answer(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        worker.gateway = MockGateway(
            [
                SourceProposal(
                    action="answer",
                    facts=[SourcePoint(text="UNSUPPORTED", citations=["S999v1:p999"])],
                    concerns=[],
                    missing_facts=[],
                    unread=[],
                    question_text=None,
                )
            ]
        )
        root = api.attach(api.add("@ito 資料の値を教えて"), "design.md", b"# Design")
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        assert not any("UNSUPPORTED" in sent[3] for sent in api.sent)
        case = (await cases(db))[0]
        worker.gateway = MockGateway([Turn(usage=None, error="usage_unknown")])
        new = api.add("@ito S1の資料を確認して", root=root.id)
        await service.ingest(new, live=True)
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            current = await one(conn, "SELECT * FROM cases WHERE id=%s", (case["id"],))
            assert current["model_blocked"]
            unknown = await one(conn, "SELECT * FROM model_calls WHERE status='unknown'")
            assert unknown["charged_nano"] == unknown["reserved_nano"] > 0
        assert not any("出典" in sent[3] and sent[1] == SOURCE_A for sent in api.sent)

    run_db(scenario)


def test_old_budget_and_nonmention_attachments_are_unchanged(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        root = api.add("@ito 一般質問")
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        before = len(api.sent)
        note = api.attach(api.add("資料のメモです", root=root.id), "design.md", b"# Memo")
        await service.ingest(note, live=True)
        await drain(service, dispatcher)
        assert not await worker.process_one() and len(api.sent) == before
        async with db.session() as conn:
            assert not await all_rows(conn, "SELECT * FROM source_materials")
            legacy = uuid4()
            await conn.exec_driver_sql(
                "INSERT INTO evaluations(id,profile) VALUES(%s,'mock')", (legacy,)
            )
            assert (await one(conn, "SELECT * FROM evaluations WHERE id=%s", (legacy,)))[
                "limit_nano"
            ] == 5000000000

    run_db(scenario)
