"""Mattermost text only; no business-state or authorization decisions."""

from core.schemas.perspectives import CandidatePoint
from core.services.presentation import bullet_list, prose_text, section


def point_text(point):
    return "\n\n".join(
        section(title, prose_text(value))
        for title, value in [
            ("観点", point["text"]),
            ("重要度", point["importance"]),
            ("適用範囲", point["scope"]),
            ("条件", " / ".join(point["conditions"])),
            ("理由", point["reason"]),
            ("例外", " / ".join(point["exceptions"]) or "確認した範囲でなし"),
        ]
    )


def evidence_text(evidence, public_url):
    lines = []
    for ref in evidence:
        if ref.get("basis") in {"context", "confirmation"}:
            continue
        role = {
            "support": "支持",
            "counter": "反例",
            "both": "支持・反例",
        }.get(ref.get("basis"), "参照")
        if ref["kind"] == "post":
            lines.append(f"{role} · {ref['reference']} {public_url}/_redirect/pl/{ref['post_id']}")
        else:
            lines.append(role + " · " + ref.get("display", ref["reference"]))
    return section("過去観点の出典（元の閲覧権限に従う）", bullet_list(lines))


def candidate_diff(row, base, active):
    current = f"K{active['number']} v{active['version']}" if active else "有効版なし"
    changes = []
    for field, name in (("conditions", "条件"), ("exceptions", "例外")):
        previous, proposed = base["payload"][field], row["payload"][field]
        if previous != proposed:
            changes.extend(
                [
                    f"{name}（基底版） " + " / ".join(previous or ["なし"]),
                    f"{name}（候補版） " + " / ".join(proposed or ["なし"]),
                ]
            )
    text = section("現在有効な版", current)
    text += "\n\n" + section(
        f"基底版 K{base['number']} v{base['version']} からの変更",
        bullet_list(changes or ["条件・例外の変更なし"]),
    )
    return text


def candidate_text(row, username, public_url, base=None, active=None):
    point = CandidatePoint.model_validate(row["payload"])
    key = f"C{row['id']} v{row['version']}"
    text = section(
        "改善候補 " + key if row["base_id"] else "観点候補 " + key, point_text(point.normalized())
    )
    if base:
        text += "\n\n" + candidate_diff(row, base, active)
    text += "\n\n" + evidence_text(row["evidence"], public_url)
    if point.finding_quote:
        text += "\n\n" + section("担当者が加えた指摘", prose_text(point.finding_quote))
    if point.reason_quote:
        text += "\n\n" + section("担当者が示した理由", prose_text(point.reason_quote))
    history = []
    stages = {"previous_draft": "ITOの前案", "confirmed_answer": "配送した回答"}
    for ref in row["evidence"]:
        if ref.get("stage") in stages and ref["case_id"] == str(row["case_id"]):
            history.append(
                f"{stages[ref['stage']]} {ref['reply_version']} "
                f"{public_url}/_redirect/pl/{ref['post_id']}"
            )
    if history:
        text += "\n\n" + section("回答の経緯", bullet_list(history))
    if point.unresolved:
        text += "\n\n" + section(
            "未確定事項（採用前に確認）", bullet_list(prose_text(s) for s in point.unresolved)
        )
    text += "\n\n**次の操作**\n\n"
    if not point.unresolved:
        action = "観点試行" if row["base_id"] else "観点採用"
        text += f"- 確認: `@{username} #{action} {key}`\n"
    text += f"- 修正: `@{username} #観点修正 {key} 修正内容`\n"
    text += f"- 却下: `@{username} #観点却下 {key}`"
    return text


def application_text(app, username="ito", *, shown_questions=()):
    if not app:
        return "観点の照合は未実施です。"
    text = f"**観点の適用 R{app['id']} v{app['version']}（担当者向け）**"
    supplied = {p["reference"]: p for p in app["snapshot"].get("perspectives", [])}
    listed = set(shown_questions)
    for match in app["result"]["matches"]:
        point = supplied[match["reference"]]
        text += "\n\n" + match["reference"]
        if "details" in match:
            for d in match["details"]:
                state = d["status"] if d["relevant"] else "記録のみ"
                if state == "要確認" and not d["question"]:
                    state = "記録のみ"
                explanation = (
                    f"記録のみ。{d['reason']}"
                    if state == "記録のみ"
                    else f"{d['decision']} — {state}。{d['reason']}"
                )
                question = d["question"] if d["question"] not in listed else None
                if question:
                    listed.add(question)
                text += "\n\n" + section(
                    f"観点の条件・例外「{d['label']}」（{d['state']}）",
                    explanation
                    + ("\n今回の出典 " + " / ".join(d["citations"]) if d["citations"] else "")
                    + ("\n確認事項 " + question if question else ""),
                )
            continue
        text += " — " + match["status"] + "\n\n**観点**\n\n" + point["text"]
        text += "\n\n**条件**\n\n" + " / ".join(point["conditions"])
        exceptions = " / ".join(point["exceptions"]) or "確認した範囲でなし"
        text += "\n\n**例外**\n\n" + exceptions
        text += "\n\n**今回への適用理由・不足**\n\n" + match["reason"]
        text += "\n\n**今回資料の出典**\n\n" + (", ".join(match["citations"]) or "未確認")
    if app["result"]["unread"]:
        text += "\n\n照合範囲: " + " / ".join(app["result"]["unread"])
    if app["snapshot"].get("coverage_limited"):
        text += "\n観点の照合は一部です。全観点を網羅していません。"
    previous = {}
    for reference, refs in app["snapshot"].get("display_sources", {}).items():
        for ref in refs:
            if ref["kind"] == "post":
                entry = ref.get("url", ref["reference"])
            else:
                entry = ref.get("display", ref["reference"])
            role = {"support": "支持", "counter": "反例", "both": "支持・反例"}.get(
                ref.get("basis"), "参照"
            )
            previous.setdefault((entry, role), set()).add(reference)
    if previous:
        text += "\n\n**過去観点の根拠（今回資料とは別）**\n\n"
        text += "\n".join(
            f"- {', '.join(sorted(points))} {role} · {entry}"
            for (entry, role), points in previous.items()
        )
    text += "\n\n評価は表示されたRのID・版で #観点評価 と、"
    text += "有用／不要／条件違い、理由を指定してください。"
    key = f"R{app['id']} v{app['version']}"
    text += f"\n`@{username} #観点評価 {key} 有用 評価理由`"
    return text
