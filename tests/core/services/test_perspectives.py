from uuid import uuid4

import pytest

from core.crud.database import all_rows, one
from core.infra.gateway import MockGateway
from core.infra.mock_perspectives import extract_points
from core.schemas.perspectives import CandidatePoint
from core.schemas.worker import ModelFailure
from core.services.perspective_text import application_text
from core.services.perspectives import finding_evidence, rebuild_search
from tests.support.database import run_db
from tests.support.mattermost import REVIEW, REVIEWER, SOURCE_A, drain
from tests.support.perspectives import command, perspective_setup, pump, review_case, seed


@pytest.mark.parametrize(
    ("version", "bot_reason", "new"),
    [
        (1, "対応漏れを防ぐためです", False),
        (2, "対応漏れを防ぐためです", True),
        (1, "集計時間を短くするためです", True),
    ],
)
def test_earlier_bot_finding_and_reason_are_not_new(version, bot_reason, new):
    finding = "照合担当を指定してください"
    messages = [
        {
            "reference": f"A1v{version}",
            "role": "previous_draft",
            "text": f"{finding}。{bot_reason}。",
            "reply_version": version,
        },
        {
            "reference": "e1",
            "role": "reviewer",
            "first_reply_version": 2,
            "text": f"{finding}。対応漏れを防ぐためです。",
        },
    ]
    # Even if the model attributes the whole passage to the reviewer, the app checks.
    (point,) = extract_points({"messages": messages})
    proof = finding_evidence(point, messages, [{"reference": "e1"}], require_attribution=True)
    assert (proof is not None) == new


def test_delivered_revision_splits_findings_and_keeps_attribution(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        _, known = await seed(service, api, dispatcher, worker)
        case = await review_case(service, api, dispatcher, worker, SOURCE_A)
        memo = api.add(
            "架空の作業メモ。担当範囲は調整中。", REVIEW, REVIEWER, case["reviewer_root"]
        )
        await service.ingest(memo, live=True)
        await pump(service, dispatcher, worker)
        await command(service, api, dispatcher, worker, case, "資料から回答をまとめてください。")
        finding = await command(
            service,
            api,
            dispatcher,
            worker,
            case,
            "読み取り専用の照会は例外です。更新を伴わないためです。"
            "照合失敗時の復旧担当を指定してください。対応漏れを防ぐためです。",
        )
        async with db.session() as conn:
            draft = await one(conn, "SELECT * FROM reply_drafts WHERE case_id=%s", (case["id"],))
            assert draft["version"] == 2
        await command(service, api, dispatcher, worker, case, f"#送信 A{draft['id']} v2")
        # These arrived after approval, even if the extraction worker was offline until now.
        later = api.add(
            "@ito 別の理由で暗号化が必要です。", REVIEW, REVIEWER, case["reviewer_root"]
        )
        await service.ingest(later, live=True)
        await pump(service, dispatcher, worker, background=True)
        await worker.perspectives.recover_events()
        await pump(service, dispatcher, worker, background=True)
        async with db.session() as conn:
            candidates = await all_rows(
                conn,
                "SELECT * FROM perspective_candidates WHERE case_id=%s ORDER BY id",
                (case["id"],),
            )
            assert [(c["kind"], c["base_id"], c["status"]) for c in candidates] == [
                ("revise", known["id"], "pending"),
                ("new", None, "pending"),
            ]
            for c in candidates:
                supported = [e for e in c["evidence"] if e["basis"] in {"support", "both"}]
                assert [e["post_id"] for e in supported] == [finding.id]
                assert any(
                    e.get("post_id") == memo.id and e["basis"] == "context" for e in c["evidence"]
                )
                assert later.id not in {e.get("post_id") for e in c["evidence"]}
            assert candidates[0]["payload"]["counter_references"]
            assert candidates[0]["payload"]["reason_quote"] == "更新を伴わないためです"
            assert candidates[1]["payload"]["reason"] == "対応漏れを防ぐためです"
            assert await one(conn, "SELECT id FROM perspective_relations WHERE kind='counters'")
            extract = await one(
                conn,
                "SELECT snapshot FROM worker_contexts WHERE case_id=%s "
                "AND purpose='perspective_extract'",
                (case["id"],),
            )
            messages = extract["snapshot"]["messages"]
            assert all("担当範囲は調整中" not in m["text"] for m in messages)
            assert any(
                m["role"] == "previous_draft" and m["reference"] == f"A{draft['id']}v1"
                for m in messages
            )
            assert len(await all_rows(conn, "SELECT id FROM perspective_versions")) == 1

    run_db(scenario)


def test_case_only_and_unknown_reason_do_not_become_active(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        case = await review_case(service, api, dispatcher, worker)
        await command(
            service,
            api,
            dispatcher,
            worker,
            case,
            "この案件だけ照合担当を指定してください。対応漏れを防ぐためです。"
            "次回も復旧手順を確認してください。",
        )
        async with db.session() as conn:
            draft = await one(conn, "SELECT * FROM reply_drafts")
        await command(service, api, dispatcher, worker, case, f"#送信 A{draft['id']} v1")
        await pump(service, dispatcher, worker, background=True)
        async with db.session() as conn:
            candidates = await all_rows(conn, "SELECT * FROM perspective_candidates")
            assert len(candidates) == 1 and candidates[0]["status"] == "needs_input"
            assert candidates[0]["payload"]["reason_quote"] is None
            assert await one(
                conn, "SELECT id FROM outbox WHERE body LIKE %s", ("%この案件限りの指摘%",)
            )
        await command(
            service, api, dispatcher, worker, case, f"#観点採用 C{candidates[0]['id']} v1"
        )
        async with db.session() as conn:
            assert not await one(conn, "SELECT id FROM perspective_versions")
        cid = candidates[0]["id"]
        await command(
            service,
            api,
            dispatcher,
            worker,
            case,
            f"#観点修正 C{cid} v1 復旧の遅れを防ぐためです。",
        )
        await pump(service, dispatcher, worker, background=True)
        async with db.session() as conn:
            repaired = await one(conn, "SELECT * FROM perspective_candidates WHERE id=%s", (cid,))
            assert repaired["status"] == "pending" and repaired["version"] == 2
            assert repaired["payload"]["reason_quote"] == "復旧の遅れを防ぐためです"
        await command(service, api, dispatcher, worker, case, f"#観点却下 C{cid} v2")
        async with db.session() as conn:
            assert not await one(conn, "SELECT id FROM perspective_versions")

    run_db(scenario)


def test_source_stage_keeps_one_call_for_private_matching(tmp_path):
    import json

    from core.schemas.worker import Turn, Usage

    class ContextHungry(MockGateway):
        async def respond(self, value):
            name = value["text"]["format"]["name"]
            if name == "source_proposal" and value["tool_choice"] != "none":
                read = any(
                    i.get("type") == "function_call_output"
                    and isinstance(json.loads(i["output"]), dict)
                    and json.loads(i["output"]).get("reference")
                    for i in value["input"]
                )
                if read:
                    tool = {"name": "get_case_context", "arguments": "{}", "call_id": uuid4().hex}
                    return Turn(
                        usage=Usage(30, 20),
                        calls=[tool],
                        continuation=[{"type": "function_call", **tool}],
                    )
            if name == "perspective_application":
                assert value["tool_choice"] == "none"
            return await super().respond(value)

    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        await seed(service, api, dispatcher, worker)
        worker.gateway = ContextHungry()
        case = await review_case(service, api, dispatcher, worker, channel=SOURCE_A)
        async with db.session() as conn:
            saved = await one(conn, "SELECT source_calls FROM cases WHERE id=%s", (case["id"],))
            app = await one(
                conn, "SELECT status FROM perspective_applications WHERE case_id=%s", (case["id"],)
            )
        assert saved["source_calls"] == 6
        assert app["status"] == "active"

    run_db(scenario)


def test_delivered_reply_requires_separate_perspective_adoption(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        case, point = await seed(service, api, dispatcher, worker)
        async with db.session() as conn:
            current = await one(conn, "SELECT * FROM cases WHERE id=%s", (case["id"],))
            assert current["state"] == "answered" and current["waiting"] == "requester"
            assert current["perspective_calls"] == 1 and point["version"] == 1
            assert await one(
                conn,
                "SELECT id FROM perspective_relations WHERE kind='supports' AND "
                "confirmation='confirmed'",
            )
            assert await one(
                conn, "SELECT id FROM perspective_relations WHERE kind='requires-condition'"
            )
        await command(service, api, dispatcher, worker, case, "#完了")
        async with db.session() as conn:
            assert (await one(conn, "SELECT status FROM perspective_versions"))[
                "status"
            ] == "active"
        await rebuild_search(db)
        async with db.session() as conn:
            assert len(await all_rows(conn, "SELECT * FROM perspective_search")) == 1

    run_db(scenario)


def test_cross_case_preparation_is_private_and_records_dependencies(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        original, point = await seed(service, api, dispatcher, worker)
        second = await review_case(service, api, dispatcher, worker, SOURCE_A)
        async with db.session() as conn:
            app = await one(
                conn,
                "SELECT * FROM perspective_applications WHERE case_id=%s ORDER BY id DESC LIMIT 1",
                (second["id"],),
            )
            assert app["bindings"] == {str(point["id"]): f"K{point['number']}v1"}
            assert app["result"]["matches"][0]["status"] == "要確認"
            assert await one(
                conn,
                "SELECT run_id FROM perspective_dependencies WHERE case_id=%s",
                (second["id"],),
            )
            contexts = await all_rows(
                conn,
                "SELECT snapshot FROM worker_contexts WHERE case_id=%s AND purpose='general'",
                (second["id"],),
            )
            assert all("perspectives" not in c["snapshot"] for c in contexts)
            assert await one(conn, "SELECT id FROM perspective_relations WHERE kind='applied-in'")
        public = [p[3] for p in api.sent if p[1] == SOURCE_A]
        assert not any("K1v1" in p or "観点の適用" in p for p in public)
        assert original["id"] != second["id"]

    run_db(scenario)


def test_feedback_trial_independent_evaluation_and_adoption_form_a_loop(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        _, old = await seed(service, api, dispatcher, worker)
        second = await review_case(service, api, dispatcher, worker, SOURCE_A)
        async with db.session() as conn:
            app = await one(
                conn,
                "SELECT * FROM perspective_applications WHERE case_id=%s ORDER BY id DESC LIMIT 1",
                (second["id"],),
            )
        await command(
            service,
            api,
            dispatcher,
            worker,
            second,
            f"#観点評価 R{app['id']} v1 条件違い 非同期配送は別判断と明記してください",
        )
        await pump(service, dispatcher, worker, background=True)
        async with db.session() as conn:
            candidate = await one(
                conn,
                "SELECT * FROM perspective_candidates WHERE case_id=%s ORDER BY id DESC LIMIT 1",
                (second["id"],),
            )
            assert candidate["kind"] == "revise" and candidate["base_id"] == old["id"]
            assert candidate["status"] == "pending", await all_rows(
                conn, "SELECT status,reason FROM worker_runs"
            )
        await command(
            service,
            api,
            dispatcher,
            worker,
            second,
            f"#観点試行 C{candidate['id']} v{candidate['version']}",
        )
        await pump(service, dispatcher, worker, background=True)
        async with db.session() as conn:
            candidate = await one(
                conn, "SELECT * FROM perspective_candidates WHERE id=%s", (candidate["id"],)
            )
            assert candidate["status"] == "reevaluated", await all_rows(
                conn, "SELECT status,reason FROM worker_runs"
            )
            assert (
                await one(conn, "SELECT status FROM perspective_versions WHERE id=%s", (old["id"],))
            )["status"] == "active"
        await command(
            service,
            api,
            dispatcher,
            worker,
            second,
            f"#観点採用 C{candidate['id']} v{candidate['version']}",
        )
        async with db.session() as conn:
            assert (
                await one(
                    conn,
                    "SELECT status FROM perspective_candidates WHERE id=%s",
                    (candidate["id"],),
                )
            )["status"] == "reevaluated"
        await command(
            service,
            api,
            dispatcher,
            worker,
            second,
            f"#観点評価 R{candidate['trial']['application_id']} v1 有用 "
            "条件と根拠を独立に確認しました",
        )
        await command(
            service,
            api,
            dispatcher,
            worker,
            second,
            f"#観点採用 C{candidate['id']} v{candidate['version']}",
        )
        async with db.session() as conn:
            point = await one(conn, "SELECT * FROM perspective_versions WHERE status='active'")
            assert point["number"] == old["number"] and point["version"] == 2
            assert await one(conn, "SELECT id FROM perspective_relations WHERE kind='supersedes'")
            assert await one(
                conn, "SELECT id FROM perspective_relations WHERE kind='proposes-change'"
            )

    run_db(scenario)


def test_scope_permissions_unconfirmed_candidates_and_relation_cycles_are_rejected(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        case, point = await seed(service, api, dispatcher, worker)
        async with db.session() as conn:
            scope = case["perspective_scope_id"]
            await worker.perspectives.node(conn, scope, "test:K1", case["id"], "perspective")
            await worker.perspectives.node(conn, scope, "test:K2", case["id"], "perspective")
            await worker.perspectives.relation(conn, scope, "test:K1", "test:K2", "supersedes")
            with pytest.raises(ModelFailure):
                await worker.perspectives.relation(conn, scope, "test:K2", "test:K1", "supersedes")
        async with db.session() as conn:
            foreign = dict(case, evaluation_id=uuid4())
        assert await worker.perspectives.search(foreign) == ([], False)
        api.denied.add(case["source_channel"])
        selected, limited = await worker.perspectives.search(case)
        assert selected == [] and limited
        await worker.perspectives.propagate()
        async with db.session() as conn:
            assert (
                await one(
                    conn, "SELECT status FROM perspective_versions WHERE id=%s", (point["id"],)
                )
            )["status"] == "invalid"

    run_db(scenario)


def test_unknown_delivery_extracts_once_after_reconciliation(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        case = await review_case(service, api, dispatcher, worker)
        await command(
            service, api, dispatcher, worker, case, "再試行の停止条件は必須です。回答をまとめて"
        )
        async with db.session() as conn:
            draft = await one(conn, "SELECT * FROM reply_drafts")
            version = await one(conn, "SELECT * FROM reply_versions")
        api.error_body, api.error_after_store = version["body"], True
        await command(service, api, dispatcher, worker, case, f"#送信 A{draft['id']} v1")
        async with db.session() as conn:
            answer = await one(conn, "SELECT * FROM outbox WHERE kind='answer'")
            assert answer["status"] == "unknown"
            assert not await one(conn, "SELECT * FROM perspective_events")
        assert await dispatcher.reconcile(answer["id"]) == "sent"
        await pump(service, dispatcher, worker, background=True)
        await worker.perspectives.recover_events()
        async with db.session() as conn:
            assert len(await all_rows(conn, "SELECT * FROM perspective_events")) == 1
            assert len(await all_rows(conn, "SELECT * FROM perspective_candidates")) == 1
            await conn.exec_driver_sql("DELETE FROM perspective_events")
        # Lost notification recovery is idempotent and never resends the answer.
        await worker.perspectives.recover_events()
        await worker.perspectives.recover_events()
        async with db.session() as conn:
            assert len(await all_rows(conn, "SELECT * FROM perspective_events")) == 1
        assert sum(p[3] == version["body"] and p[1] == SOURCE_A for p in api.sent) == 1

    run_db(scenario)


@pytest.mark.parametrize("fault", ["old_version", "other_actor", "unshown", "edited"])
def test_candidate_confirmation_checks_actor_display_and_live_post(tmp_path, fault):
    from tests.support.mattermost import OTHER

    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        case, point = await seed(service, api, dispatcher, worker)
        # Retire the first point and create a distinct pending candidate to inspect refusal.
        async with db.session() as conn:
            old = await one(conn, "SELECT * FROM perspective_candidates")
            payload = CandidatePoint.model_validate(old["payload"])
            candidate = await worker.perspectives.create_candidate(
                conn, case, payload, old["evidence"]
            )
        await drain(service, dispatcher)
        if fault == "unshown":
            async with db.session() as conn:
                await conn.exec_driver_sql(
                    "UPDATE outbox SET status='unknown' WHERE perspective_candidate_id=%s",
                    (candidate["id"],),
                )
        version = candidate["version"] + (1 if fault == "old_version" else 0)
        post = api.add(
            f"@ito #観点採用 C{candidate['id']} v{version}",
            REVIEW,
            OTHER if fault == "other_actor" else REVIEWER,
            case["reviewer_root"],
        )
        await service.ingest(post, live=True)
        if fault == "edited":
            api.posts[post.id]["message"] += " 改変"
            api.posts[post.id]["edit_at"] = post.create_at + 1
        await pump(service, dispatcher, worker)
        async with db.session() as conn:
            assert (
                await one(
                    conn,
                    "SELECT status FROM perspective_candidates WHERE id=%s",
                    (candidate["id"],),
                )
            )["status"] == "pending"
            assert len(await all_rows(conn, "SELECT * FROM perspective_versions")) == 1

    run_db(scenario)


def test_three_trial_limit_survives_new_candidate_id_and_keeps_active_version(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        _, point = await seed(service, api, dispatcher, worker)
        second = await review_case(service, api, dispatcher, worker, SOURCE_A)
        await command(
            service,
            api,
            dispatcher,
            worker,
            second,
            f"#観点修正 K{point['number']} v1 条件を確認してください",
        )
        await pump(service, dispatcher, worker, background=True)
        for index in range(3):
            async with db.session() as conn:
                candidate = await one(
                    conn,
                    "SELECT * FROM perspective_candidates WHERE case_id=%s "
                    "ORDER BY id DESC LIMIT 1",
                    (second["id"],),
                )
            await command(
                service,
                api,
                dispatcher,
                worker,
                second,
                f"#観点試行 C{candidate['id']} v{candidate['version']}",
            )
            await pump(service, dispatcher, worker, background=True)
            async with db.session() as conn:
                saved = await one(
                    conn, "SELECT * FROM perspective_candidates WHERE id=%s", (candidate["id"],)
                )
                assert saved["rounds"] == index + 1 and saved["status"] == "reevaluated"
            await command(
                service,
                api,
                dispatcher,
                worker,
                second,
                f"#観点評価 R{saved['trial']['application_id']} v1 不要 条件がまだ不足しています",
            )
            if index < 2:
                await command(
                    service,
                    api,
                    dispatcher,
                    worker,
                    second,
                    f"#観点修正 C{saved['id']} v{saved['version']} 条件を補足",
                )
                await pump(service, dispatcher, worker, background=True)
        await command(
            service,
            api,
            dispatcher,
            worker,
            second,
            f"#観点修正 K{point['number']} v1 新しい候補IDでも上限を維持",
        )
        async with db.session() as conn:
            last = await one(
                conn,
                "SELECT * FROM perspective_candidates WHERE case_id=%s ORDER BY id DESC LIMIT 1",
                (second["id"],),
            )
            assert last["id"] != saved["id"] and last["rounds"] == 3
            assert last["series_id"] == saved["series_id"]
            assert (
                await one(
                    conn, "SELECT status FROM perspective_versions WHERE id=%s", (point["id"],)
                )
            )["status"] == "active"
        await command(
            service, api, dispatcher, worker, second, f"#観点試行 C{last['id']} v{last['version']}"
        )
        async with db.session() as conn:
            assert not await one(
                conn,
                "SELECT * FROM perspective_events WHERE candidate_id=%s AND kind='trial'",
                (last["id"],),
            )

    run_db(scenario)


def test_temporary_evidence_failure_holds_without_retiring_point(tmp_path, monkeypatch):
    from core.infra.mattermost import ApiError

    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        case, point = await seed(service, api, dispatcher, worker)
        original = api.post

        async def unavailable(_):
            raise ApiError("timeout")

        monkeypatch.setattr(api, "post", unavailable)
        assert await worker.perspectives.search(case) == ([], True)
        await worker.perspectives.propagate()
        async with db.session() as conn:
            assert (
                await one(
                    conn, "SELECT status FROM perspective_versions WHERE id=%s", (point["id"],)
                )
            )["status"] == "active"
        monkeypatch.setattr(api, "post", original)
        assert len((await worker.perspectives.search(case))[0]) == 1
        worker.perspectives.enabled = False
        second = await review_case(service, api, dispatcher, worker, SOURCE_A)
        async with db.session() as conn:
            assert not await one(
                conn, "SELECT * FROM perspective_dependencies WHERE case_id=%s", (second["id"],)
            )

    run_db(scenario)


def test_delivered_state_survives_failed_notification_and_recovery_is_once(tmp_path, monkeypatch):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        case = await review_case(service, api, dispatcher, worker)
        await command(service, api, dispatcher, worker, case, "停止条件は必須です。回答をまとめて")
        async with db.session() as conn:
            draft = await one(conn, "SELECT * FROM reply_drafts")
        original = worker.perspectives.delivered

        async def fail(*_):
            raise RuntimeError("synthetic_notification_failure")

        monkeypatch.setattr(worker.perspectives, "delivered", fail)
        await command(service, api, dispatcher, worker, case, f"#送信 A{draft['id']} v1")
        async with db.session() as conn:
            assert (await one(conn, "SELECT status FROM outbox WHERE kind='answer'"))[
                "status"
            ] == "sent"
            assert (await one(conn, "SELECT state FROM cases"))["state"] == "answered"
            assert not await one(conn, "SELECT * FROM perspective_events")
        monkeypatch.setattr(worker.perspectives, "delivered", original)
        await worker.perspectives.recover_events()
        await worker.perspectives.recover_events()
        await pump(service, dispatcher, worker, background=True)
        async with db.session() as conn:
            assert len(await all_rows(conn, "SELECT * FROM perspective_candidates")) == 1

    run_db(scenario)


def test_legacy_history_remains_readable_but_new_drafts_need_an_explicit_preparation(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        origin, _ = await seed(service, api, dispatcher, worker)
        from tests.support.perspectives import review_case

        case = await review_case(service, api, dispatcher, worker, SOURCE_A)
        async with db.session() as conn:
            row = await one(
                conn, "SELECT * FROM perspective_applications WHERE case_id=%s", (case["id"],)
            )
            from psycopg.types.json import Jsonb

            result = row["result"]
            result.pop("format_version")
            for m in result["matches"]:
                m.pop("details")
            assert "今回への適用理由" in application_text(dict(row, result=result))
            await conn.exec_driver_sql(
                "UPDATE perspective_applications SET result=%s WHERE id=%s",
                (Jsonb(result), row["id"]),
            )
            with pytest.raises(ModelFailure, match="perspective_prepare_again"):
                await worker.perspectives.private_preparation(conn, case)
        assert origin["id"] != case["id"]

    run_db(scenario)
