import pytest

from tests.support.perspectives import match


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


def test_canonical_question_is_shared_across_conditions_and_settled_topics_stay_private():
    p = dict(reference="K7v1", conditions=["手順の要否"], exceptions=[])
    m = match(p, ["不足"], question="以前の手順は？")
    canonical = {"受付開始": "新規受付を開始しますか？"}
    assert m.checked(p, {"a"}, canonical)["details"][0]["question"] == canonical["受付開始"]
    assert m.checked(p, {"a"}, canonical, {"受付開始"})["details"][0]["question"] is None
