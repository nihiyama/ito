from uuid import uuid4

from core.infra.model_config import ModelSettings
from core.schemas.worker import Proposal


def settings(profile="mock", **values):
    return ModelSettings(
        _env_file=None, ito_model_profile=profile, ito_model_evaluation_id=uuid4(), **values
    )


def proposal(action="answer", **values):
    data = {
        "action": action,
        "answer_text": "一般説明です。" if action == "answer" else None,
        "question_text": "必要な条件は？" if action == "ask_user" else None,
        "review_question": "採用可否を判断してください。" if action == "needs_review" else None,
        "missing_facts": [],
    }
    return Proposal(**(data | values))


def snapshot(text="架空の一般質問"):
    return {
        "messages": [{"role": "question", "text": text}],
        "review_pending": False,
        "clarifications": 0,
        "unread_attachments": False,
    }
