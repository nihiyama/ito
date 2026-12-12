from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from core.crud.database import all_rows, one
from core.infra.gateway import MockGateway
from core.infra.mattermost import ApiError
from core.schemas.posts import Post
from core.schemas.worker import ModelFailure, SourcePoint, SourceProposal, Turn, Usage
from tests.support.database import run_db
from tests.support.documents import scanned_pdf, text_pdf
from tests.support.mattermost import REVIEW, REVIEWER, SOURCE_A, cases, drain
from tests.support.sources import source_setup, work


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


def test_attachment_count_and_pdf_conversion_pages_are_aggregate(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        post = api.add("@ito 資料の値を教えて")
        for i in range(6):
            post = api.attach(post, f"{i}.md", b"# Design\nlimit=3")
        await service.ingest(post, live=True)
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            assert len(await all_rows(conn, "SELECT * FROM source_materials")) <= 5
            assert not await one(conn, "SELECT id FROM model_calls")
        second = api.add("@ito PDFの設計をレビューして")
        for i in range(2):
            second = api.attach(second, f"{i}.pdf", text_pdf(pages=16))
        await service.ingest(second, live=True)
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            run = await one(
                conn, "SELECT reason FROM worker_runs WHERE trigger_post_id=%s", (second.id,)
            )
            assert run["reason"] == "source_pages"
            assert not await one(conn, "SELECT id FROM model_calls")

    run_db(scenario)


def test_permission_outage_preserves_source_but_revocation_removes_work(tmp_path, monkeypatch):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        root = api.attach(api.add("@ito 資料の値を教えて"), "x.md", b"# Design\nlimit=3")
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        case = (await cases(db))[0]
        workdir = worker.sources.store.case(case["id"]) / "work"
        workdir.mkdir()
        (workdir / "render.png").write_bytes(b"synthetic")
        original = api.post

        async def unavailable(_):
            raise ApiError("timeout")

        monkeypatch.setattr(api, "post", unavailable)
        assert not await worker.sources.refresh(case["id"])
        async with db.session() as conn:
            assert (await one(conn, "SELECT status FROM source_materials"))["status"] == "active"
        assert workdir.exists()
        monkeypatch.setattr(api, "post", original)
        assert await worker.sources.refresh(case["id"])
        api.denied.add(case["source_channel"])
        assert not await worker.sources.refresh(case["id"])
        assert not workdir.exists()
        async with db.session() as conn:
            assert (await one(conn, "SELECT status FROM source_materials"))[
                "status"
            ] == "unavailable"

    run_db(scenario)


def test_expired_preparation_and_exhausted_budget_do_not_call_model(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        root = api.attach(api.add("@ito 資料の値を教えて"), "x.md", b"# Design")
        await service.ingest(root, live=True)
        await drain(service, dispatcher)
        async with db.session() as conn:
            await conn.exec_driver_sql(
                "UPDATE worker_runs SET deadline_at=%s", (datetime.now(UTC) - timedelta(seconds=1),)
            )
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            assert (await one(conn, "SELECT reason FROM worker_runs"))["reason"] == "event_timeout"
            assert not await one(conn, "SELECT id FROM model_calls")
            await conn.exec_driver_sql("UPDATE cases SET source_calls=12")
        await service.ingest(api.add("@ito 資料を再確認して", root=root.id), live=True)
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            assert await one(conn, "SELECT id FROM worker_runs WHERE reason='budget_limit'")
            assert not await one(conn, "SELECT id FROM model_calls")

    run_db(scenario)


def test_git_load_ledger_shares_search_budget_and_cannot_be_cited(tmp_path, monkeypatch):
    import core.services.sources as module

    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        root = api.attach(api.add("@ito 資料の値を教えて"), "x.md", b"# Design")
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        case = (await cases(db))[0]
        async with db.session() as conn:
            run = await one(conn, "SELECT * FROM worker_runs WHERE purpose='source_prepare'")
            material = (await worker.sources.records(conn, case["id"]))[0]
        monkeypatch.setattr(module, "READ_BYTES", 100)
        await worker.sources.loaded_git(run, material, "a.md", "a" * 40, b"x" * 60)
        await worker.sources.loaded_git(run, material, "a.md", "a" * 40, b"x" * 60)
        with pytest.raises(ModelFailure, match="source_size"):
            await worker.sources.loaded_git(run, material, "b.md", "a" * 40, b"x" * 60)
        async with db.session() as conn:
            row = await one(conn, "SELECT citation FROM source_reads WHERE location ? 'git_loaded'")
            with pytest.raises(ModelFailure, match="source_citation"):
                await worker.sources.citations(conn, case, [row["citation"]])

    run_db(scenario)


def test_legacy_enable_does_not_add_source_contract(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        worker.sources.enabled = False
        root = api.add("@ito 一般質問")
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        case = (await cases(db))[0]
        worker.sources.enabled = True
        async with db.session() as conn:
            await worker.initialize(conn, case)
            current = await one(
                conn, "SELECT source_contract_version FROM cases WHERE id=%s", (case["id"],)
            )
            assert current["source_contract_version"] == ""

    run_db(scenario)


def test_reply_waits_for_current_source_preparation(tmp_path):
    from tests.support.mattermost import REVIEW, REVIEWER

    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        root = api.attach(api.add("@ito この設計をレビューして"), "x.md", b"# Design\nlimit=3")
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        case = (await cases(db))[0]
        async with db.session() as conn:
            before = (await one(conn, "SELECT count(*) AS n FROM model_calls"))["n"]
            await conn.exec_driver_sql("DELETE FROM source_preparations")
        note = api.add(
            "@ito 判断を回答案にして", channel=REVIEW, user=REVIEWER, root=case["reviewer_root"]
        )
        await service.ingest(note, live=True)
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            assert (await one(conn, "SELECT reason FROM reply_drafts"))[
                "reason"
            ] == "source_preparation_required"
            assert (await one(conn, "SELECT count(*) AS n FROM model_calls"))["n"] == before

    run_db(scenario)


def test_changed_registered_git_identity_holds_old_snapshot(tmp_path):
    from dataclasses import replace

    from core.infra.git import GitReader
    from tests.support.git import git_fixture

    with git_fixture(tmp_path / "remote", private=True) as fixture:

        async def scenario(db):
            service, api, dispatcher, worker = await source_setup(db, tmp_path / "sources")
            worker.sources.git = GitReader(fixture["config"], allow_fixture=True)
            root = api.add("@ito Gitの値を教えて\n" + fixture["url"] + " path design.md")
            await service.ingest(root, live=True)
            await work(service, dispatcher, worker)
            case = (await cases(db))[0]
            repo = worker.sources.git.select("fixture")
            worker.sources.git.repositories["fixture"] = replace(repo, url=repo.url + "/other")
            assert not await worker.sources.refresh(case["id"])
            worker.sources.git.repositories["fixture"] = replace(repo, paths=("other",))
            assert not await worker.sources.refresh(case["id"])
            worker.sources.git.repositories["fixture"] = repo
            assert await worker.sources.refresh(case["id"])

        run_db(scenario)


@pytest.mark.parametrize("field,value", [("size", 1), ("id", "z" * 26), ("post_id", "z" * 26)])
def test_wrong_attachment_identity_or_declared_size_never_reaches_model(tmp_path, field, value):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        root = api.attach(api.add("@ito 資料を確認して"), "x.md", b"# Design\nlimit=3")
        api.files[root.file_ids[0]][field] = value
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            assert (await one(conn, "SELECT reason FROM worker_runs"))["reason"] == "source_origin"
            assert not await one(conn, "SELECT id FROM model_calls")
            assert not await one(conn, "SELECT id FROM source_materials")

    run_db(scenario)


def test_read_to_eof_never_cites_nonexistent_requested_lines(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        root = api.attach(api.add("@ito 資料を確認して"), "x.md", b"# Design\nlimit=3")
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            run = await one(conn, "SELECT * FROM worker_runs WHERE purpose='source_prepare'")
        result, _ = await worker.sources.tool(
            run,
            "read_material",
            {
                "number": 1,
                "version": 1,
                "path": "",
                "start": 1,
                "end": 20,
                "side": "head",
                "region": None,
            },
        )
        assert result["reference"] == "S1v1:head::L1-2"
        assert result["location"]["end"] == 2 and result["location"]["requested_end"] == 20
        async with db.session() as conn:
            case = (await cases(db))[0]
            with pytest.raises(ModelFailure, match="source_citation"):
                await worker.sources.citations(conn, case, ["S1v1:head::L1-20"])

    run_db(scenario)


def test_human_can_request_readable_source_after_unread_preparation(tmp_path):
    from core.infra.gateway import MockGateway
    from core.schemas.worker import ReplyProposal, SourceProposal
    from tests.support.mattermost import REVIEW, REVIEWER

    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        worker.gateway = MockGateway(
            [
                SourceProposal(
                    action="needs_review",
                    facts=[],
                    concerns=[],
                    missing_facts=[],
                    unread=["本文は未読です。"],
                    question_text=None,
                ),
                ReplyProposal(
                    action="draft",
                    reply_text="読める資料を再添付してください。",
                    review_questions=[],
                    incorporated_points=[],
                    citations=[],
                ),
            ]
        )
        root = api.attach(api.add("@ito 資料をレビューして"), "x.md", b"# Design")
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        case = (await cases(db))[0]
        note = api.add(
            "@ito 読める資料の再添付を依頼する回答案を作って",
            channel=REVIEW,
            user=REVIEWER,
            root=case["reviewer_root"],
        )
        await service.ingest(note, live=True)
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            assert (await one(conn, "SELECT status FROM reply_drafts"))[
                "status"
            ] == "awaiting_approval"

    run_db(scenario)


def test_pdf_zoom_region_is_saved_separately_from_full_page_evidence(tmp_path):
    from tests.support.documents import scanned_pdf

    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        root = api.attach(api.add("@ito PDFをレビューして"), "scan.pdf", scanned_pdf())
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            run = await one(conn, "SELECT * FROM worker_runs WHERE purpose='source_prepare'")
        region = [0.0, 0.0, 0.5, 0.5]
        result, images = await worker.sources.tool(
            run,
            "read_material",
            {
                "number": 1,
                "version": 1,
                "path": "",
                "start": 1,
                "end": 1,
                "side": "head",
                "region": region,
            },
        )
        assert images and result["location"]["region"] == region
        assert result["reference"] != "S1v1::p1"
        async with db.session() as conn:
            rows = await all_rows(
                conn, "SELECT location FROM source_reads WHERE run_id=%s", (run["id"],)
            )
            assert len(rows) == 2 and any(r["location"].get("region") == region for r in rows)

    run_db(scenario)


def test_pdf_later_page_is_read_without_new_version_and_respects_selected_scope(tmp_path):
    from io import BytesIO

    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.append(BytesIO(text_pdf("FIRST_PAGE")))
    writer.append(BytesIO(text_pdf("SECOND_PAGE")))
    output = BytesIO()
    writer.write(output)

    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        root = api.attach(api.add("@ito PDFのページ1をレビューして"), "two.pdf", output.getvalue())
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            run = await one(conn, "SELECT * FROM worker_runs WHERE purpose='source_prepare'")
        arguments = {
            "number": 1,
            "version": 1,
            "path": "",
            "start": 2,
            "end": 2,
            "side": "head",
            "region": [0.0, 0.0, 0.5, 0.5],
        }
        with pytest.raises(ModelFailure, match="source_pages"):
            await worker.sources.tool(run, "read_material", arguments)
        followup = api.add("@ito S1のページ2を確認して", root=root.id)
        await service.ingest(followup, live=True)
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            run = await one(
                conn,
                "SELECT * FROM worker_runs WHERE trigger_post_id=%s AND purpose='source_prepare'",
                (followup.id,),
            )
            assert (await one(conn, "SELECT current_version FROM source_materials"))[
                "current_version"
            ] == 1
            read = await one(conn, "SELECT excerpt FROM source_reads WHERE run_id=%s", (run["id"],))
            assert "SECOND_PAGE" in read["excerpt"]
        catalog, _ = await worker.sources.tool(run, "list_materials", {})
        assert catalog[0]["selected_pages"] == [2]

    run_db(scenario)


def test_source_report_is_structured_and_safely_escaped_once(tmp_path):
    class WithLiteralText(MockGateway):
        async def respond(self, value):
            from core.schemas.worker import SourceProposal

            turn = await super().respond(value)
            if isinstance(turn.proposal, SourceProposal):
                turn.proposal.facts[0].text = "A & B <設定> @all ![図](https://example.invalid/)"
            return turn

    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        worker.gateway = WithLiteralText()
        post = api.attach(api.add("@ito この資料をレビューして"), "design.md", b"# Design\n")
        await service.ingest(post, live=True)
        await work(service, dispatcher, worker)
        report = next(p[3] for p in api.sent if p[1] == REVIEW and "判断前の整理" in p[3])
        assert "**事実と根拠**\n\n- " in report
        assert "**未読・確認範囲**" in report and "**出典**\n\n- S1 v1" in report
        assert "A &amp; B &lt;設定&gt;" in report and "&amp;amp;" not in report
        assert "@\u200ball" in report and "\\![図]" in report
        assert not any("A &amp; B" in p[3] for p in api.sent if p[1] == SOURCE_A)

    run_db(scenario)


def test_source_fact_answer_keeps_citation_internally_and_no_reviewer_thread(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        post = api.attach(
            api.add("@ito この資料の値を教えて"), "design.md", b"# Design\nRetry limit: 3\n"
        )
        await service.ingest(post, live=True)
        await work(service, dispatcher, worker)
        case = (await cases(db))[0]
        assert case["state"] == "answered"
        assert case["reviewer_root"] is None
        assert case["source_calls"] == 3 and case["model_calls"] == 1
        async with db.session() as conn:
            answer = await one(conn, "SELECT body,status FROM outbox WHERE kind='bot_answer'")
            assert answer["status"] == "sent" and "一般説明" in answer["body"]
            assert all(s not in answer["body"] for s in ("出典", "S1", "/_redirect/pl/"))
            run = await one(conn, "SELECT proposal FROM worker_runs WHERE purpose='general'")
            assert run["proposal"]["citations"]
            sources = await all_rows(conn, "SELECT * FROM source_materials")
            assert len(sources) == 1 and sources[0]["current_version"] == 1
            assert (await one(conn, "SELECT * FROM source_reads"))["citation"].startswith("S1v1:")

    run_db(scenario)


def test_mixed_explanation_and_approved_reply_keep_citations_private(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        root = api.attach(
            api.add("@ito 値を教えて、設計レビューもお願いします"), "design.md", b"Retry: 3"
        )
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        case = (await cases(db))[0]
        review = case["reviewer_root"]
        async with db.session() as conn:
            partial = await one(
                conn, "SELECT body FROM outbox WHERE kind='bot_answer' AND status='sent'"
            )
            assert "資料の指定範囲" in partial["body"]
            assert not any(t in partial["body"] for t in ("出典", "S1", root.id))
        await service.ingest(api.add("@ito 回答案をまとめて", REVIEW, REVIEWER, review), live=True)
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            version = await one(conn, "SELECT * FROM reply_versions")
        body = version["body"]
        assert "確認ありがとうございます" in body and not any(
            t in body for t in ("出典", "S1", root.id)
        )
        assert (
            f"**送信予定本文**\n\n{body}\n\n**出典（担当者のみ・送信対象外）**"
            in version["preview_body"]
        )
        assert f"/_redirect/pl/{root.id}" in version["preview_body"]
        assert any(p[1] == REVIEW and p[3] == version["preview_body"] for p in api.sent)
        await service.ingest(
            api.add(
                f"@ito #送信 A{version['draft_id']} v{version['version']}", REVIEW, REVIEWER, review
            ),
            live=True,
        )
        await work(service, dispatcher, worker)
        assert any(p[1] == SOURCE_A and p[3] == body for p in api.sent)

    run_db(scenario)


def test_model_copied_source_link_is_not_sent(tmp_path):
    import json

    class WithSourceLink(MockGateway):
        async def respond(self, value):
            turn = await super().respond(value)
            if value["text"]["format"]["name"] == "case_proposal":
                snapshot = json.loads(value["input"][0]["content"])
                ref = next(iter(snapshot["source_preparation"]["citations"].values()))
                turn.proposal.answer_text += " [参考](" + ref.splitlines()[-1] + ")"
            return turn

    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        worker.gateway = WithSourceLink()
        root = api.attach(api.add("@ito この資料の値を教えて"), "design.md", b"Retry: 3")
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            run = await one(conn, "SELECT reason FROM worker_runs WHERE purpose='general'")
            assert run["reason"] == "citation_in_body"
            assert not await one(conn, "SELECT id FROM outbox WHERE kind='bot_answer'")
        assert (await cases(db))[0]["waiting"] == "reviewer"

    run_db(scenario)


def test_old_cited_preview_requires_confirmation_of_new_body(tmp_path):
    from core.services.replies import digest

    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        root = api.attach(api.add("@ito この資料をレビューして"), "design.md", b"Retry: 3")
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        review = (await cases(db))[0]["reviewer_root"]
        await service.ingest(api.add("@ito 回答案をまとめて", REVIEW, REVIEWER, review), live=True)
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            version = await one(conn, "SELECT * FROM reply_versions")
            old = version["body"] + "\n\n**出典**\n\n- S1 v1 design.md L1-1"
            await conn.exec_driver_sql(
                "UPDATE reply_versions SET body=%s,body_hash=%s WHERE draft_id=%s AND version=%s",
                (old, digest(old), version["draft_id"], version["version"]),
            )
        await service.ingest(
            api.add(f"@ito #送信 A{version['draft_id']} v1", REVIEW, REVIEWER, review), live=True
        )
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            assert not await one(conn, "SELECT id FROM outbox WHERE kind='answer'")
            updated = await one(conn, "SELECT * FROM reply_versions WHERE version=2")
            assert updated and "出典" not in updated["body"] and "出典" in updated["preview_body"]

    run_db(scenario)


def test_pending_legacy_auto_answer_with_sources_is_held(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        root = api.attach(api.add("@ito この資料の値を教えて"), "design.md", b"Retry: 3")
        await service.ingest(root, live=True)
        await drain(service, dispatcher)
        assert await worker.process_one()  # Read and validate the source.
        await drain(service, dispatcher)
        assert await worker.process_one()  # Queue the answer, before delivery.
        async with db.session() as conn:
            item = await one(
                conn,
                "UPDATE outbox SET body=body || %s WHERE kind='bot_answer' AND status='ready' "
                "RETURNING id",
                ("\n\n**出典**\n\n- S1 v1 design.md L1-1",),
            )
            assert item
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            row = await one(conn, "SELECT status,reason FROM outbox WHERE id=%s", (item["id"],))
            assert row == {"status": "canceled", "reason": "citation_in_body"}
        assert (await cases(db))[0]["waiting"] == "reviewer"
        assert not any("**出典**" in p[3] for p in api.sent if p[1] == SOURCE_A)

    run_db(scenario)


def test_source_worker_separates_initial_attachment_flag_from_actual_read_coverage(tmp_path):
    import json

    class InspectCoverage(MockGateway):
        def __init__(self):
            super().__init__()
            self.observed = []

        async def respond(self, value):
            if value["text"]["format"]["name"] == "source_proposal":
                snapshot = json.loads(value["input"][0]["content"])
                assert "unread_attachments" not in snapshot
                assert snapshot["materials"][0]["path"] == ""
                coverage = json.loads(value["input"][-1]["content"])["application_read_coverage"]
                self.observed.append(coverage)
            return await super().respond(value)

    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        gateway = InspectCoverage()
        worker.gateway = gateway
        root = api.attach(api.add("@ito 添付資料をレビューして"), "design-1.md", b"# Design\n")
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        assert gateway.observed[0] == []
        assert gateway.observed[-1][0]["citation"].endswith(":L1-1")
        async with db.session() as conn:
            run = await one(conn, "SELECT * FROM worker_runs WHERE purpose='source_prepare'")
            assert run["status"] == "accepted"

    run_db(scenario)


def test_pdf_page_image_is_bound_to_read_ledger_and_preparation(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        post = api.attach(api.add("@ito このPDFをレビューして"), "scan.pdf", scanned_pdf())
        await service.ingest(post, live=True)
        await work(service, dispatcher, worker)
        case = (await cases(db))[0]
        assert case["waiting"] == "reviewer" and case["reviewer_root"]
        async with db.session() as conn:
            read = await one(conn, "SELECT * FROM source_reads")
            assert read["visual"] and read["location"]["page"] == 1
            calls = await all_rows(conn, "SELECT * FROM model_calls ORDER BY sequence")
            assert any("input_image" in str(c["input_payload"]) for c in calls)
        assert any("判断前の整理" in p[3] and "出典" in p[3] for p in api.sent if p[1] == REVIEW)
        assert not any("判断前の整理" in p[3] for p in api.sent if p[1] == SOURCE_A)

    run_db(scenario)


def test_source_replacement_never_sends_old_draft(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        root = api.attach(api.add("@ito この資料をレビューして"), "design.md", b"# Old\nRetry: 3\n")
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        case = (await cases(db))[0]
        edit = api.add(
            "@ito 構成は良い。上限は必須。ありがとう。回答をまとめて",
            REVIEW,
            REVIEWER,
            case["reviewer_root"],
        )
        await service.ingest(edit, live=True)
        await work(service, dispatcher, worker)
        async with db.session() as conn:
            draft = await one(conn, "SELECT * FROM reply_drafts")
        assert draft["status"] == "awaiting_approval"
        replacement = api.attach(
            api.add("@ito S1をこの添付に差し替えて", root=root.id),
            "design.md",
            b"# New\nRetry: 5\n",
        )
        await service.ingest(replacement, live=True)
        await work(service, dispatcher, worker)
        confirm = api.add(
            f"@ito #送信 A{draft['id']} v{draft['version']}",
            REVIEW,
            REVIEWER,
            case["reviewer_root"],
        )
        await service.ingest(confirm, live=True)
        await drain(service, dispatcher)
        async with db.session() as conn:
            assert not await one(conn, "SELECT * FROM outbox WHERE kind='answer' AND status='sent'")
            assert (await one(conn, "SELECT * FROM source_materials"))["current_version"] == 2

    run_db(scenario)
