import pytest

from core.schemas.worker import ModelFailure, ReplyProposal
from core.services.reply_checks import validate_reply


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
