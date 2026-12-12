import pytest
from relay_fakes import SOURCE_A, cases
from relay_support import run_db
from test_perspectives import command, perspective_setup, pump, seed

from core.crud.database import one
from core.schemas.perspectives import ConditionFinding, PerspectiveMatch, condition_labels
from core.schemas.worker import ModelFailure, ReplyProposal
from core.services.perspective_text import application_text
from core.services.reply_checks import validate_reply


def match(point, states, decision="受付開始", relevant=True, question=None):
    return PerspectiveMatch(
        reference=point["reference"],
        details=[
            ConditionFinding(
                key=k,
                decision=decision,
                topic=decision if relevant else None,
                state=state,
                relevant=relevant,
                reason="資料と照合",
                citations=["a", "b"] if state == "矛盾" else ["a"],
                question=question if state in {"不足", "矛盾"} else None,
            )
            for k, state in zip(condition_labels(point), states, strict=True)
        ],
    )


@pytest.mark.parametrize("reference", ["K7v2", "trial:C11v4"])
def test_conflict_is_recorded_for_both_scopes_but_only_one_asks(reference):
    p = dict(reference=reference, conditions=["受付要領"], exceptions=[])
    for requested in (False, True):
        m = match(
            p,
            ["矛盾"],
            relevant=requested,
            question="どの要領で開始しますか？" if requested else None,
        )
        row = m.checked(p, {"a", "b"}, {"受付開始": None} if requested else {"引渡し数": None})[
            "details"
        ][0]
        assert row["citations"] == ["a", "b"] and bool(row["question"]) == requested
        with pytest.raises(ValueError):
            m.checked(p, {"a"}, {"受付開始": None})
        m.details[0].key = "K7v1/c1"
        with pytest.raises(ValueError):
            m.checked(p, {"a", "b"}, {"受付開始": None})


def test_trial_checks_membership_duplicates_and_exceptions_per_decision():
    p = dict(reference="trial:C8v3", conditions=["現物照合", "発行者"], exceptions=["稼働中"])
    m = match(p, ["成立", "不足", "成立"], question="発行者は？")
    m.details[0].decision = m.details[0].topic = "引渡し数"
    result = m.checked(p, {"a"}, {"引渡し数": None, "受付開始": None})
    assert [d["status"] for d in result["details"]] == ["適用", "非適用", "非適用"]
    assert all(d["question"] is None for d in result["details"])
    assert result["details"][0]["label"] == "現物照合"
    m.details[2].key = m.details[1].key
    with pytest.raises(ValueError):
        m.checked(p, {"a"}, {"引渡し数": None, "受付開始": None})
    m.details.pop()
    with pytest.raises(ValueError):
        m.checked(p, {"a"}, {"引渡し数": None, "受付開始": None})


def test_an_absent_exception_cannot_establish_an_independent_obligation():
    point = dict(reference="K4v1", conditions=["発行元が不明"], exceptions=["稼働中"])
    result = match(point, ["不成立", "不成立"])
    result.details[1].decision = "稼働中窓口での手順取得"
    checked = result.checked(point, {"a"}, {"受付開始": None})
    assert [d["status"] for d in checked["details"]] == ["非適用", "非適用"]


def test_wire_contract_binds_conditions_to_the_displayed_trial_and_rejects_duplicate_keys():
    import json

    from core.schemas.perspectives import application_schema, decode_application
    from core.schemas.worker import request

    p = dict(reference="trial:C4v3", conditions=["発行者", "現物照合"], exceptions=["稼働中"])
    base = request([], purpose="perspective_apply")["text"]["format"]["schema"]
    schema = application_schema(base, [p], ["出庫"], {"a"})
    required = schema["properties"]["conditions"]["required"]
    assert required == ["trial:C4v3/c1", "trial:C4v3/c2", "trial:C4v3/e1"]
    item = dict(
        topic=None, decision="参考", state="不足", reason="未記載", citations=[], question=None
    )
    wire = json.dumps(dict(conditions=dict.fromkeys(required, item), unread=[]))
    result = decode_application(wire, required)
    assert [d.key for d in result.matches[0].details] == required
    with pytest.raises(ValueError):
        decode_application(wire.replace("trial:C4v3/c2", "trial:C4v3/c1"), required)
    with pytest.raises(ValueError):
        decode_application(wire.replace("trial:C4v3/c2", "K8v1/c2"), required)


def test_candidate_diff_uses_saved_text_and_identifies_the_current_version():
    from core.services.perspective_text import candidate_diff

    base = dict(
        number=7, version=2, payload=dict(conditions=["a", "b", "c"], exceptions=["x", "y"])
    )
    candidate = dict(payload=dict(conditions=["c", "a"], exceptions=["y", "x"]))
    rendered = candidate_diff(candidate, base, dict(number=7, version=3))
    for text in ("K7 v2", "K7 v3", "a / b / c", "c / a", "x / y", "y / x"):
        assert text in rendered


def test_canonical_question_is_shared_across_conditions_and_settled_topics_stay_private():
    p = dict(reference="K7v1", conditions=["手順の要否"], exceptions=[])
    m = match(p, ["不足"], question="以前の手順は？")
    canonical = {"受付開始": "新規受付を開始しますか？"}
    assert m.checked(p, {"a"}, canonical)["details"][0]["question"] == canonical["受付開始"]
    assert m.checked(p, {"a"}, canonical, {"受付開始"})["details"][0]["question"] is None


def test_review_preparation_asks_a_shared_decision_once():
    point = dict(reference="K5v1", conditions=["発行元", "手順"], exceptions=[])
    question = "開始しますか？"
    checked = match(point, ["不足", "不足"], question=question).checked(
        point, {"a"}, {"受付開始": question}
    )
    app = {
        "id": 2,
        "version": 1,
        "snapshot": {"perspectives": [point]},
        "result": {"matches": [checked], "unread": []},
    }
    assert application_text(app).count(question) == 1
    assert question not in application_text(app, shown_questions=[question])


def test_public_initial_draft_only_includes_sections_bound_to_this_review():
    snap = {
        "messages": [],
        "grounded_sections": True,
        "source_preparation": {
            "result": {"facts": [{"text": "現物照合済みは14点。", "citations": ["S1"]}]}
        },
    }
    reply = ReplyProposal(
        action="draft",
        verbatim_facts=[1],
        reply_text="現物を再確認してください。",
        review_questions=[],
        incorporated_points=[],
    )
    validate_reply(snap, reply)
    assert reply.reply_text == "現物照合済みは14点。"
    assert reply.citations == ["S1"]


def test_new_decision_retains_previous_evidence_without_requiring_a_second_answer():
    snapshot = {
        "grounded_sections": True,
        "source_preparation": {"result": {"facts": []}},
        "prior_decisions": {"開始は？": "受付は保留。"},
        "pending_questions": ["担当は？"],
        "answer_evidence": ["m2"],
        "messages": [
            {"reference": "m1", "role": "reviewer_material", "text": "受付は保留。"},
            {"reference": "m2", "role": "reviewer_material", "text": "検品主任が担当。"},
        ],
    }
    reply = ReplyProposal(
        action="draft",
        reply_text="検品主任が担当。",
        review_questions=[],
        answered=[
            {
                "question": "担当は？",
                "reference": "m2",
                "evidence_quote": "検品主任が担当。",
                "body_quote": "検品主任が担当。",
            },
        ],
        incorporated_points=[{"text": "受付と担当を反映", "references": ["m1", "m2"]}],
    )
    validate_reply(snapshot, reply)
    assert reply.reply_text == "受付は保留。\n\n検品主任が担当。"
    response = reply.answered[0].model_copy(
        update={
            "question": "開始は？",
            "reference": "m1",
            "evidence_quote": "受付は保留。",
            "body_quote": "受付は保留。",
        }
    )
    reply.answered.append(response)
    validate_reply(snapshot, reply)
    response.body_quote = "受付は開始。"
    with pytest.raises(ModelFailure, match="reply_decision_missing"):
        validate_reply(snapshot, reply)


def test_unanswered_item_and_uncited_fact_cannot_disappear():
    snapshot = dict(
        messages=[dict(reference="m1", text="開始は保留")],
        answer_evidence=["m1"],
        pending_questions=["開始は？", "再点検担当は？"],
        source_preparation={
            "result": {"facts": [dict(text="12個を引き渡せる。", citations=["s"])]}
        },
    )
    result = ReplyProposal(
        action="draft",
        reply_text="開始は保留。",
        verbatim_facts=[1],
        review_questions=[],
        incorporated_points=[],
        answered=[
            dict(
                question="開始は？",
                reference="m1",
                evidence_quote="開始は保留",
                body_quote="開始は保留",
            )
        ],
    )
    with pytest.raises(ModelFailure, match="reply_decision_missing"):
        validate_reply(snapshot, result)
    result = ReplyProposal(
        action="needs_input",
        reply_text=None,
        review_questions=snapshot["pending_questions"],
        incorporated_points=[],
    )
    with pytest.raises(ModelFailure, match="reply_fact_missing"):
        validate_reply(snapshot, result)


def test_offline_quantity_review_keeps_write_procedures_and_unrelated_rules_in_preparation(
    monkeypatch,
):
    import asyncio
    import json

    from applicability_mock import ApplicabilityMockGateway

    snap = {
        "messages": [{"role": "question", "text": "本日の枚数だけ確認してください。"}],
        "materials": [{"number": 1}],
        "current_reads": [
            {
                "reference": "S1v1:head::L1-1",
                "text": (
                    "1: 現物を数えた6枚は配布可。旧手順では画面の上限を上書きする。"
                    "受付には申請書を使う。"
                ),
            }
        ],
    }
    turn = asyncio.run(
        ApplicabilityMockGateway().respond(
            {
                "text": {"format": {"name": "source_proposal"}},
                "input": [{"content": json.dumps(snap)}],
            }
        )
    )
    assert [p.for_reply for p in turn.proposal.facts] == [True, False, False]
    assert "資料にある更新手順" in turn.proposal.facts[1].text
    assert all(p.citations == ["S1v1:head::L1-1"] for p in turn.proposal.facts)


def test_partial_revision_keeps_fact_and_refuses_delivery_until_all_answers(tmp_path, monkeypatch):
    from applicability_mock import ApplicabilityMockGateway

    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        worker.gateway = ApplicabilityMockGateway()
        root = api.attach(
            api.add("@ito 添付の数量・開始と確認担当をレビューしてください", channel=SOURCE_A),
            "review.md",
            "照合済み12個は引渡し可。開始可否と確認担当は個別の決裁事項で未決。".encode(),
        )
        await service.ingest(root, live=True)
        await pump(service, dispatcher, worker)
        case = (await cases(db))[0]

        async def latest():
            async with db.session() as conn:
                return await one(
                    conn,
                    "SELECT d.status,v.* FROM reply_drafts d JOIN reply_versions v "
                    "ON d.id=v.draft_id AND d.version=v.version WHERE d.case_id=%s",
                    (case["id"],),
                )

        async def post(text):
            await command(service, api, dispatcher, worker, case, text)

        await post("回答をまとめてください。")
        first = await latest()
        q1, q2 = first["questions"]
        assert "12個" in first["body"]
        await post(q1 + " = 受付開始は保留します。")
        partial = await latest()
        assert partial["status"] == "needs_input" and partial["questions"] == [q2]
        assert "12個" in partial["body"] and "受付開始は保留" in partial["body"]
        await post(f"#送信 A{partial['draft_id']} v{partial['version']}")
        async with db.session() as conn:
            assert not await one(
                conn, "SELECT id FROM outbox WHERE kind='answer' AND case_id=%s", (case["id"],)
            )
        await post(q2 + " = 検品主任が担当します。")
        last = await latest()
        assert last["status"] == "awaiting_approval" and not last["questions"]
        assert all(s in last["body"] for s in ("12個", "受付開始は保留", "検品主任"))
        await post(f"#送信 A{first['draft_id']} v{first['version']}")
        await post(f"#送信 A{last['draft_id']} v{last['version']}")
        async with db.session() as conn:
            delivery = await one(
                conn,
                "SELECT count(*) AS n,min(body) AS body FROM outbox WHERE "
                "case_id=%s AND kind='answer' AND status='sent'",
                (case["id"],),
            )
        assert delivery == dict(n=1, body=last["body"])

    run_db(scenario)


def test_legacy_history_remains_readable_but_new_drafts_need_an_explicit_preparation(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        origin, _ = await seed(service, api, dispatcher, worker)
        from test_perspectives import review_case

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
