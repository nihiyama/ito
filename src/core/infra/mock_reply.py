"""Compose a deterministic draft from the data supplied to the offline gateway."""

import re

from core.schemas.worker import AnsweredQuestion, ReplyFact, ReplyProposal


def compose(snapshot, parts, *, questions=(), citations=()):
    prepared = snapshot.get("source_preparation") or {}
    facts = prepared.get("result", {}).get("facts", [])
    uses = []
    citations = list(citations)
    for number, fact in enumerate(facts, 1):
        if fact.get("for_reply", True):
            parts.append(fact["text"])
            uses.append(ReplyFact(number=number, body_quote=fact["text"]))
            citations.extend(fact["citations"])
    pending = list(snapshot.get("pending_questions", []))
    answered = []
    if pending and snapshot.get("previous_reply"):
        parts.extend(p for p in snapshot["previous_reply"].split("\n\n") if p not in parts)
    for msg in snapshot["messages"]:
        if msg.get("reference") not in snapshot.get("answer_evidence", []):
            continue
        # The offline exercise accepts explicit "question = answer" lines.
        for line in re.sub(r"^@[\w.-]+ ", "", msg["text"]).splitlines():
            question, separator, answer = line.partition(" = ")
            if separator and question in pending and answer.strip():
                answer = answer.strip()
                pending.remove(question)
                parts.append(answer)
                answered.append(
                    AnsweredQuestion(
                        question=question,
                        reference=msg["reference"],
                        evidence_quote=line,
                        body_quote=answer,
                    )
                )
    selected = [
        d["key"]
        for d in (snapshot.get("perspective_preparation") or {}).get("decisions", [])
        if d["status"] == "適用"
    ]
    reviewer_sections = []
    for msg in snapshot["messages"]:
        content = re.sub(r"^@[\w.-]+ ", "", msg["text"]).strip()
        if (
            msg.get("role") == "reviewer_material"
            and content in parts
            and content
            and msg.get("reference")
            and " = " not in content
        ):
            reviewer_sections.append(
                dict(
                    reference=msg["reference"],
                    evidence_quote=content[:500],
                    body_quote=content[:800],
                )
            )
    pending = list(dict.fromkeys([*pending, *questions]))
    return ReplyProposal(
        action="needs_input" if pending else "draft",
        reply_text="\n\n".join(dict.fromkeys(p for p in parts if p)) or None,
        review_questions=pending,
        answered=answered,
        selected_findings=selected,
        reviewer_sections=reviewer_sections,
        used_facts=uses,
        incorporated_points=[],
        citations=list(dict.fromkeys(citations)),
    )
