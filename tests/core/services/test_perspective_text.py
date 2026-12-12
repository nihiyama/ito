from core.services.perspective_text import application_text
from tests.support.perspectives import match


def test_candidate_diff_uses_saved_text_and_identifies_the_current_version():
    from core.services.perspective_text import candidate_diff

    base = dict(
        number=7, version=2, payload=dict(conditions=["a", "b", "c"], exceptions=["x", "y"])
    )
    candidate = dict(payload=dict(conditions=["c", "a"], exceptions=["y", "x"]))
    rendered = candidate_diff(candidate, base, dict(number=7, version=3))
    for text in ("K7 v2", "K7 v3", "a / b / c", "c / a", "x / y", "y / x"):
        assert text in rendered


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
