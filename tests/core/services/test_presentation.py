import pytest

from core.services.presentation import (
    author_label,
    bullet_list,
    input_error,
    normalize_prose,
    prose_text,
    source_references,
)

USER_ID = "q" * 26


@pytest.mark.parametrize(
    "fields,expected",
    [
        (
            {"nickname": " 架空の質問者 ", "last_name": "別", "first_name": "の名前"},
            "架空の質問者（requester）",
        ),
        ({"last_name": "山田", "first_name": "太郎"}, "山田 太郎（requester）"),
        ({"last_name": "山田"}, "山田（requester）"),
        ({"first_name": "太郎"}, "太郎（requester）"),
        ({}, "requester"),
        ({"nickname": "requester"}, "requester"),
    ],
)
def test_author_name_precedence_and_username(fields, expected):
    profile = {"id": USER_ID, "username": "requester", **fields}
    assert author_label(USER_ID, profile) == f"` {expected} `"


@pytest.mark.parametrize(
    "profile",
    [
        None,
        [],
        {},
        {"id": "other", "username": "requester"},
        {"id": USER_ID},
        {"id": USER_ID, "username": "@all"},
        {"id": USER_ID, "username": 12},
        {"id": USER_ID, "username": "requester", "nickname": []},
    ],
)
def test_invalid_profile_never_misidentifies_author(profile):
    assert author_label(USER_ID, profile) == f"` 名前取得不可（ID: {USER_ID}） `"


def test_duplicate_names_have_distinct_usernames():
    a = author_label(USER_ID, {"id": USER_ID, "username": "alice", "nickname": "同名"})
    b = author_label(USER_ID, {"id": USER_ID, "username": "bob", "nickname": "同名"})
    assert "同名（alice）" in a and "同名（bob）" in b


def test_name_is_a_single_literal_without_control_characters():
    profile = {"id": USER_ID, "username": "requester", "nickname": "`@all`\n#送信\u202e\t[偽](url)"}
    label = author_label(USER_ID, profile)
    assert label == "`` `@all` #送信 [偽](url)（requester） ``"
    profile["nickname"] = "長" * 200
    assert author_label(USER_ID, profile) == "` " + "長" * 128 + "…（requester） `"


def test_send_recovery_example_remains_copyable_markdown_literal():
    help_text = input_error("reply_version", True, "test-bot")
    assert "@test-bot #送信 A1 v2" in help_text
    assert "囲み原文の送信は廃止" in help_text
    assert "#送信" not in input_error("reply_version", False, "test-bot")


@pytest.mark.parametrize(
    "text,expected",
    [
        ("短い回答です。", "短い回答です。"),
        ("# 結論\n必要です。", "**結論**\n\n必要です。"),
        ("## 条件 ##\n上限は3回。", "**条件**\n\n上限は3回。"),
        ("結論\n===\n条件付きです。", "**結論**\n\n条件付きです。"),
        ("理由\n---\n事実です。", "**理由**\n\n事実です。"),
        ("本文。\n# 次の操作\n確認。", "本文。\n\n**次の操作**\n\n確認。"),
        ("# `A1 v2`\n確認。", "**`A1 v2`**\n\n確認。"),
        ("### 控えめな見出し\n本文。", "### 控えめな見出し\n本文。"),
    ],
)
def test_new_prose_uses_restrained_headings_without_splitting_sentences(text, expected):
    assert normalize_prose(text) == expected
    assert normalize_prose(expected) == expected


@pytest.mark.parametrize(
    "text",
    [
        "```python\n# 設定\n## literal\n```\n",
        "~~~~md\n# literal\n~~~\n## still literal\n~~~~\n",
        "````md\n```\n# literal\n````\n",
        "```\n# unclosed\nTitle\n===\n",
        "    # 設定\n\t## タブ\n",
        "> # 原文\n> タイトル\n> ---\n",
        "`# literal` と ``## literal``\n",
        "`複数行\n# literal\n終了`\n",
        "- # literal\n- https://example.invalid/?a=1&b=2#L4\n",
        "S1 v2 README.md L1-3\n\n---\n",
    ],
)
def test_literal_regions_and_technical_locations_are_not_reformatted(text):
    assert normalize_prose(text) == text


def test_prose_keeps_existing_safety_and_escapes_only_once():
    text = "# 注意\n<script> @all ![図](https://example.invalid/?a=1&b=2)"
    result = prose_text(text)
    assert result.startswith("**注意**\n\n&lt;script&gt;")
    assert "&amp;amp;" not in result and "&amp;b=2" in result
    assert "@\u200ball" in result and "\\![図]" in result


def test_multiline_points_and_references_stay_distinct():
    assert bullet_list(["条件1\n継続行", "条件2"]) == "- 条件1\n  継続行\n- 条件2"
    assert source_references(["S1 v2 L1-3", "S2 v1 p2"]) == ("**出典**\n\n- S1 v2 L1-3\n- S2 v1 p2")
