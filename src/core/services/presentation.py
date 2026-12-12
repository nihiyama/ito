"Text presentation only; identity and command authorization remain in the service."

import re
import unicodedata
from html import escape


def generated_text(text):
    """Display only: do not change stored source bodies or human send instructions."""
    return escape(text, quote=False).replace("@", "@\u200b").replace("![", "\\![")


def normalize_prose(text):
    """Restrict large headings in new bot prose, leaving literal regions alone.

    This is not a Markdown renderer or a sentence splitter. Never apply it to
    source messages, stored previews or delivery bodies.
    """
    lines = text.splitlines(keepends=True)
    protected = []
    fence, inline = None, 0
    for line in lines:
        value = line.rstrip("\r\n")
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", value)
        if fence:
            protected.append(True)
            if re.fullmatch(
                r" {0,3}" + re.escape(fence[0]) + "{" + str(fence[1]) + r",}\s*", value
            ):
                fence = None
            continue
        if marker and not inline:
            run, info = marker.groups()
            if run[0] != "`" or "`" not in info:
                fence = (run[0], len(run))
                protected.append(True)
                continue
        literal = value.startswith(("    ", "\t")) or bool(re.match(r"^ {0,3}>", value))
        was_inline = bool(inline)
        if not literal:
            for run in re.findall(r"`+", value):
                if not inline:
                    inline = len(run)
                elif len(run) == inline:
                    inline = 0
        protected.append(literal or was_inline or bool(inline))
    output = []
    i = 0
    while i < len(lines):
        line = lines[i]
        title = None
        if not protected[i]:
            atx = re.match(
                r"^ {0,3}#{1,2}[ \t]+(.+?)[ \t]*(?:[ \t]+#+[ \t]*)?$", line.rstrip("\r\n")
            )
            if atx:
                title = atx[1]
            elif (
                i + 1 < len(lines)
                and not protected[i + 1]
                and re.fullmatch(r" {0,3}(?:=+|-+)[ \t]*(?:\r?\n)?", lines[i + 1])
                and line.strip()
                and not re.match(r"^\s*(?:[-*+#>|]|\d+[.)]\s|\*\*)", line)
            ):
                title = line.strip()
                i += 1
        if title is None:
            output.append(line)
        else:
            if output and output[-1].strip():
                output.append("\n")
            label = title if title.startswith("**") and title.endswith("**") else f"**{title}**"
            output.append(label + "\n")
            if i + 1 < len(lines) and lines[i + 1].strip():
                output.append("\n")
        i += 1
    return "".join(output)


def prose_text(text):
    """Format and escape a newly generated explanation exactly once."""
    return generated_text(normalize_prose(text))


def section(title, body):
    return f"**{title}**\n\n{body}"


def bullet_list(items):
    return "\n".join("- " + item.replace("\n", "\n  ") for item in items)


def source_references(items):
    return section("出典", bullet_list(items))


def has_source_citation(text, references=()):
    """Recognize citation fields copied into prose without removing substantive text."""
    if not text:
        return False
    if re.search(
        r"(?im)(?:^[ \t]*(?:#{1,6}[ \t]+)?|[（(【〔\[]\s*)"
        r"(?:\*\*)?(?:出典|引用元|参考資料|Sources?|References?)"
        r"(?:\*\*)?[ \t]*(?:[：:]|$)"
        r"|(?<![A-Za-z0-9_])S[1-9]\d*\s*v[1-9]\d*(?![A-Za-z0-9_])",
        text,
    ):
        return True
    for ref in references:
        location, _, origin = ref.partition("\n")
        material = location.partition(" ")[0]
        if re.fullmatch(r"S[1-9]\d*", material) and re.search(
            rf"[\[【〔(（]\s*{material}\s*[\]】〕)）]", text
        ):
            return True
        if any(url in text for url in re.findall(r"https?://[^\s]+", origin)):
            return True
    return False


def model_reason_text(code):
    return {
        "reply_fact_missing": (
            "資料の確定事項と回答本文の対応を確認できません。回答案の再作成を依頼してください。"
        ),
        "reply_decision_missing": "未決事項と返答を照合できません。残る判断を示してください。",
        "perspective_evidence": (
            "観点の根拠・閲覧権限を確認できません。元の資料と指摘を確認してください。"
        ),
        "perspective_stale": "観点・候補の版が変わりました。現在版から確認し直してください。",
        "perspective_prepare_again": (
            "旧版には条件別の照合結果がありません。現在の資料でレビュー準備を再依頼してください。"
        ),
        "perspective_trial": (
            "改善候補の試行条件を確認できません。現在の候補と今回資料を確認してください。"
        ),
        "perspective_limit": (
            "この改善系列は3巡の上限です。有効版を維持し、担当者が採否を判断してください。"
        ),
        "perspective_relation": "根拠との対応を確認できません。観点を通常利用へ反映していません。",
        "stale_execution": "入力が更新されたため処理を止めました。現在の根拠から依頼してください。",
        "source_instruction": "資料ID（S1等）で対象を一つ指定し、再依頼してください。",
        "source_size": "容量・読取量の上限です。資料や範囲を分割してください。",
        "source_pages": "PDFは計30ページまでです。対象ページを指定してください。",
        "source_format": "利用者側へMarkdown/PDFを添付してください。",
        "source_encoding": "文字を読めません。UTF-8で再添付してください。",
        "source_pdf": "PDFを変換できません。破損とページ範囲を確認してください。",
        "source_encrypted": "暗号化PDFは未対応です。閲覧可能なPDFを用意してください。",
        "source_empty": "参照資料がありません。利用者側へ添付して依頼してください。",
        "source_citation": "出典を確認できません。資料版と範囲を確認して再依頼してください。",
        "citation_in_body": "送信本文に出典があります。出典を外して回答案を作り直してください。",
        "source_preparation_required": (
            "資料の読取が未完了です。利用者側で資料を指定して再依頼してください。"
        ),
        "source_git_unavailable": "Gitの登録先・専用認証・refを確認してください。",
        "source_git_revoked": "Gitの参照権限を失いました。権限と登録先を確認してください。",
        "source_repository": "登録済みHTTPSリポジトリを指定してください。",
        "source_path": "許可範囲のpathを指定してください。リンク先は取得しません。",
        "source_ref": "既存のブランチ・タグ・commitを指定してください。",
        "source_comparison": "同じリポジトリの比較元baseと比較先refを指定してください。",
        "source_unread": "未読の形式・リンク先です。必要な内容を資料へ添付してください。",
        "source_storage": "資料保存先を回復してください。処理を停止しています。",
        "source_activation": "資料の有効化とS4評価契約をREADMEで確認してください。",
        "source_range": "実在する資料ID・版・行・ページの範囲を指定してください。",
        "source_origin": "同じ利用者側スレッドの添付と権限を確認してください。",
        "budget_limit": "呼出し回数または費用の上限に達したため、追加生成を止めています。",
        "call_limit": "1回の対応の呼出し上限に達しました。",
        "clarification_limit": "追加確認の上限、または担当者の判断待ちのため人へ確認します。",
        "usage_unknown": "利用量を確認できないため、追加生成を止めています。",
        "model_outcome_unknown": "モデルの応答・利用量が未確定のため、追加生成を止めています。",
        "event_timeout": "処理時間の上限に達しました。利用量の確認が必要です。",
        "model_auth": "モデル接続の認証を確認する必要があります。",
        "model_rate_limit": "モデル接続が混み合っているため、担当者へ確認します。",
        "model_output_limit": "生成結果が長さの上限に達しました。未完の結果は採用していません。",
        "model_filtered": "モデル側の制限で結果を完了できませんでした。担当者へ確認します。",
        "context_limit": "文脈の上限または未確認範囲があります。",
        "context_unavailable": "元の文脈や権限を確認できません。",
    }.get(code, "ITOの処理を完了できないため、担当者へ確認します。")


def literal_label(text):
    fence = "`" * (max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    return f"{fence} {text} {fence}"


def author_label(user_id, profile):
    fallback = literal_label(f"名前取得不可（ID: {user_id}）")
    if not isinstance(profile, dict) or profile.get("id") != user_id:
        return fallback
    username = profile.get("username")
    if not isinstance(username, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", username):
        return fallback
    names = [profile.get(key, "") for key in ("nickname", "last_name", "first_name")]
    if not all(isinstance(name, str) for name in names):
        return fallback
    nickname, last, first = (name.strip() for name in names)
    name = nickname or " ".join(part for part in (last, first) if part) or username
    name = (
        " ".join(
            "".join(" " if unicodedata.category(c).startswith("C") else c for c in name).split()
        )
        or username
    )
    if len(name) > 128:
        name = name[:128] + "…"
    label = username if name == username else f"{name}（{username}）"
    return literal_label(label)


def operation_help(reviewer_side, username="ito"):
    if reviewer_side:
        return section(
            "次の操作（担当者のみ）",
            bullet_list(
                [
                    f"作成・修正: `@{username} 回答をまとめてください`（普通の文章で依頼）",
                    f"確認して送信: `@{username} #送信 A1 v2`（表示された案ID・版に置き換えます）",
                    f"案だけを破棄: `@{username} #案破棄 A1 v2`",
                    f"状況: `@{username} #状況`",
                    f"状態変更: `@{username} #完了` / `@{username} #却下` / "
                    f"`@{username} #再開` の一つ",
                ]
            ),
        )
    return section(
        "次の操作",
        bullet_list(
            [
                f"補足: `@{username}` と依頼・追加連絡を新しい投稿に入力します。",
                f"状況: `@{username} #状況`",
                f"取り下げ: `@{username} #取下げ`（質問者本人が指示します）",
            ]
        ),
    )


def input_error(code, reviewer_side, username="ito"):
    if code == "perspective_version":
        return (
            section(
                "観点操作の入力を確認",
                "担当者側の対象スレッドで、一つの操作と現在のC/K/RのID・版を指定してください。",
            )
            + "\n\n"
            + section(
                "次の操作",
                f"候補採用: `@{username} #観点採用 C1 v1`\n"
                f"修正: `@{username} #観点修正 C1 v1 修正内容`\n"
                f"適用評価: `@{username} #観点評価 R1 v1 有用 評価理由`",
            )
            if reviewer_side
            else section("入力の確認", "観点の確認・評価は担当者側で行います。")
        )
    if code == "reply_version":
        return (
            section(
                "入力の確認",
                "囲み原文の送信は廃止しました。現在の回答案のID・版を確認してください。",
            )
            + "\n\n"
            + section(
                "次の操作", f"`@{username} #送信 A1 v2` のように新しい投稿で指定してください。"
            )
            if reviewer_side
            else section("入力の確認", "回答の確認・送信は担当者側で行います。")
            + "\n\n"
            + operation_help(False, username)
        )
    reason = (
        "メンションと一緒に本文を入力してください。"
        if code == "empty_request"
        else "不明な操作タグ、または複数の操作タグは実行できません。"
    )
    return section("入力の確認", reason) + "\n\n" + operation_help(reviewer_side, username)


def next_action_text(case, reviewer_side, username="ito"):
    state = case["state"]
    if state != "archived" and case.get("context_complete") is False:
        return (
            "元スレッドの閲覧権限と未確認の履歴を確認し、回収の完了を確認してください。"
            if reviewer_side
            else "文脈に未確認範囲があるため、回答の準備が止まっています。"
        )
    if state == "bot_pending":
        return "ITOが説明・確認を進めています。#状況 で確認できます。"
    if state == "awaiting_user":
        return (
            "質問者による追加確認への返答を待ってください。"
            if reviewer_side
            else f"確認した内容を新しい投稿で @{username} と一緒に返答してください。"
        )
    if state == "archived":
        return (
            f"必要なら担当者が新しい投稿で @{username} #再開 を指示してください。"
            if reviewer_side
            else "必要なら担当者へ再開を依頼してください。"
        )
    if state == "delivery_blocked":
        return (
            "担当者がREADMEの配送照合手順を確認してください。"
            if reviewer_side
            else "回答の配送を確認しています。結果の確認までお待ちください。"
        )
    if state == "reply_pending":
        return "ITOによる回答の配送を待ってください。"
    if state == "answered":
        return (
            "質問者による回答の確認・必要な補足を待ってください。"
            if reviewer_side
            else f"回答を確認し、補足があれば @{username} と一緒に投稿してください。"
        )
    reason = {
        "指示が変わったため、新しい投稿で #送信": "未送信の指示が変更されました。",
        "配送失敗の理由を確認し、新しい #送信": "配送失敗の理由を確認する必要があります。",
        "照合が完了しました。状況を確認してください。": "配送結果の照合が完了しました。",
    }.get(case["next_action"], "")
    return reason + (
        f"@{username} と普通の文章で回答案を依頼し、表示された案ID・版で確認・送信してください。"
        if reviewer_side
        else "内容を確認しています。補足があればITOへのメンションと一緒に投稿してください。"
    )
