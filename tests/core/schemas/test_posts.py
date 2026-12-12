import pytest

from core.schemas.posts import parse_operation


@pytest.mark.parametrize(
    "text,action",
    [
        ("@ito #観点採用 C1 v1", "perspective_adopt"),
        ("@ito #観点試行 C2 v3", "perspective_trial"),
        ("@ito #観点評価 R1 v1 有用 根拠が明確", "perspective_evaluate"),
        ("@ito #観点修正 K3 v1 条件を限定", "perspective_revise"),
        ("@ito #観点採用 K1 v1", "invalid"),
        ("@ito #観点採用 C1", "invalid"),
        ("@ito #観点廃止 K1 v1 #送信 A1 v1", "invalid"),
        ("#観点採用 C1 v1", "none"),
        ("> @ito #観点採用 C1 v1", "none"),
        ("`@ito #観点廃止 K1 v1`", "none"),
    ],
)
def test_versioned_controls_do_not_accept_other_operations(text, action):
    assert parse_operation(text).action == action


@pytest.mark.parametrize("start,end", [("---", "---"), ("---", "-----"), (" ------ ", "\t---")])
def test_legacy_delimiters_are_rejected(start, end):
    raw = f"@ito #送信\n担当者メモ\n{start}\n 良い点。\n留保と感謝。  \n{end}\n内部メモ"
    op = parse_operation(raw)
    assert op.action == "invalid"


def test_crlf_is_preserved():
    text = "@ito 回答をまとめて\r\n---\r\na\r\nb\r\n-----\r\n"
    op = parse_operation(text)
    assert op.action == "request" and op.body == text


@pytest.mark.parametrize(
    "body",
    [
        "@ito #送信\n---\nx",
        "@ito #送信\n---\n \n---",
        "@ito #送信\n---\nx\n----\ny\n-----",
        "@ito #送信\nーーー\nx\nーーー",
        "@ito #送信\n- - -\nx\n- - -",
    ],
)
def test_invalid_send_never_selects_a_partial_body(body):
    assert parse_operation(body).action == "invalid"


@pytest.mark.parametrize(
    "raw",
    [
        "#送信\n---\nx\n---",
        "> @ito #完了",
        "```\n@ito #完了\n```",
        "~~~\n@ito #完了\n~~~",
        "`@ito #完了`",
        "    @ito #完了",
        "@ito-other #完了",
    ],
)
def test_literals_and_unmentioned_posts_do_not_act(raw):
    assert parse_operation(raw).action == "none"


def test_markers_in_normal_text_and_control_tokens_in_body():
    op = parse_operation("@ito #送信\n---\na---b\n@ito #完了\n| --- | --- |\n---")
    assert op.action == "invalid"
    text = "@ito 回答をまとめて\n---\na---b\n| --- | --- |\n---"
    assert parse_operation(text).body == text


@pytest.mark.parametrize("raw", ["@ito #送信 #完了\n---\nx\n---", "@ito #未知", "@ito"])
def test_invalid_operations(raw):
    assert parse_operation(raw).action == "invalid"


@pytest.mark.parametrize(
    "raw,code", [("@ito #未知", "tags"), ("@ito #送信", "reply_version"), ("@ito", "empty_request")]
)
def test_parser_returns_error_kind_without_channel_guidance(raw, code):
    assert parse_operation(raw).error_code == code


@pytest.mark.parametrize(
    "tag,action",
    [
        ("状況", "status"),
        ("完了", "complete"),
        ("却下", "reject"),
        ("取下げ", "withdraw"),
        ("取り下げ", "withdraw"),
        ("取下", "withdraw"),
        ("再開", "reopen"),
    ],
)
def test_commands(tag, action):
    assert parse_operation(f"@ito #{tag}").action == action


def test_request_can_contain_a_mention_within_prose():
    assert parse_operation("お願いします @ito 設計を確認してください").action == "request"


@pytest.mark.parametrize("tag", ["取り下げ", "取下げ", "取下"])
@pytest.mark.parametrize(
    "template",
    [
        "#{tag}",
        "> @ito #{tag}",
        "`@ito #{tag}`",
        "```\n@ito #{tag}\n```",
    ],
)
def test_withdrawal_aliases_do_not_change_mention_or_literal_rules(tag, template):
    assert parse_operation(template.format(tag=tag)).action == "none"


@pytest.mark.parametrize(
    "raw", ["@ito #取り下げ #取下げ", "@ito #取下 #取り下げ", "@ito #取下げ #状況"]
)
def test_equivalent_withdrawal_tags_still_count_as_multiple_operations(raw):
    assert parse_operation(raw).action == "invalid"


@pytest.mark.parametrize("tag,action", [("送信", "send"), ("案破棄", "discard")])
def test_explicit_version(tag, action):
    op = parse_operation(f"@ito #{tag} A123 v2")
    assert (op.action, op.draft_id, op.draft_version) == (action, 123, 2)


@pytest.mark.parametrize(
    "text",
    [
        "@ito #送信 A0 v1",
        "@ito #送信 A1 v0",
        "@ito #送信 A1 v1 ありがとう",
        "@ito #送信 A1 v1\n---\n本文\n---",
        "@ito @ito #送信 A1 v1",
        "@ito #案破棄 A1",
        "@ito #送信 `A1 v1`",
        "@ito #送信 A01 v1",
    ],
)
def test_invalid_version_or_extra_text_never_sends(text):
    assert parse_operation(text).action == "invalid"
