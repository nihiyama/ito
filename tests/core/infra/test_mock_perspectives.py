from core.infra.mock_perspectives import extract_points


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
