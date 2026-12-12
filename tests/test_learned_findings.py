import pytest
from relay_fakes import REVIEW, REVIEWER, SOURCE_A
from relay_support import run_db
from test_perspectives import command, perspective_setup, pump, review_case, seed

from core.crud.database import all_rows, one
from core.infra.mock_perspectives import extract_points
from core.services.perspectives import finding_evidence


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


def test_only_the_quoted_source_is_counterevidence():
    points = extract_points(
        {
            "messages": [
                {
                    "reference": "e1",
                    "role": "reviewer",
                    "text": "「照会は読み取り専用」とある場合は例外です。更新を伴わないためです。",
                },
                {"reference": "s1", "role": "source", "text": "この照会は読み取り専用です。"},
                {"reference": "s2", "role": "source", "text": "照会の後で受付状態を更新する。"},
            ]
        }
    )
    assert points[0].references == ["e1"]
    assert points[0].counter_references == ["e1", "s1"]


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
