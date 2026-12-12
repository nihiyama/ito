from uuid import uuid4

from relay_fakes import REVIEW, REVIEWER, SOURCE_A, cases, drain, setup
from relay_support import run_db
from source_fixtures import scanned_pdf

from core.crud.database import all_rows, one
from core.infra.gateway import MockGateway
from core.infra.model_config import ModelSettings
from core.infra.source_config import SourceSettings
from core.services.automation import Automation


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


async def source_setup(db, tmp_path):
    service, api, dispatcher = await setup(db)
    eid = uuid4()
    async with db.session() as conn:
        await conn.exec_driver_sql(
            (
                "INSERT INTO evaluations(id,profile,contract_version,limit_nano) "
                "VALUES(%s,'mock','source-review-v1',10000000000)"
            ),
            (eid,),
        )
    worker = Automation(
        service,
        ModelSettings(_env_file=None, ito_model_profile="mock", ito_model_evaluation_id=eid),
        MockGateway(),
        source_settings=SourceSettings(
            _env_file=None, ito_source_enabled=True, ito_source_storage_dir=tmp_path
        ),
    )
    await worker.validate()
    return service, api, dispatcher, worker


async def work(service, dispatcher, worker):
    for _ in range(10):
        await drain(service, dispatcher)
        if not await worker.process_one():
            await drain(service, dispatcher)
            return
    raise AssertionError("worker did not quiesce")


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
