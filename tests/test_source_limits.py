from datetime import UTC, datetime, timedelta

import pytest
from relay_fakes import cases, drain
from relay_support import run_db
from source_fixtures import text_pdf
from test_source_relay import source_setup, work

from core.crud.database import all_rows, one
from core.infra.mattermost import ApiError
from core.schemas.worker import ModelFailure
from core.services.purge import purge_case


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
    from relay_fakes import REVIEW, REVIEWER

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

    from git_fixture import git_fixture

    from core.infra.git import GitReader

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
    from relay_fakes import REVIEW, REVIEWER

    from core.infra.gateway import MockGateway
    from core.schemas.worker import ReplyProposal, SourceProposal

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


def test_purge_removes_failed_staging_without_any_committed_version(tmp_path, monkeypatch):
    async def scenario(db):
        service, api, dispatcher, worker = await source_setup(db, tmp_path)
        store = worker.sources.store
        original = store.remove
        monkeypatch.setattr(store, "remove", lambda key: (_ for _ in ()).throw(OSError()))
        root = api.attach(api.add("@ito PDFをレビューして"), "broken.pdf", b"%PDF-broken")
        await service.ingest(root, live=True)
        await work(service, dispatcher, worker)
        case = (await cases(db))[0]
        assert store.case(case["id"]).exists()
        async with db.session() as conn:
            assert not await one(conn, "SELECT id FROM source_versions")
            assert (await one(conn, "SELECT source_storage_id FROM cases"))[
                "source_storage_id"
            ] == store.identity
            await conn.exec_driver_sql("UPDATE channel_sync SET cursor_ms=9999999999999")
        monkeypatch.setattr(store, "remove", original)
        await purge_case(db, case["id"], case["id"])
        assert not store.case(case["id"]).exists()

    run_db(scenario)


def test_pdf_zoom_region_is_saved_separately_from_full_page_evidence(tmp_path):
    from source_fixtures import scanned_pdf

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
