"""Offline contracts only; never a model-quality evaluator."""

import json
import re

from core.schemas.perspectives import (
    CandidatePoint,
    ConditionFinding,
    PerspectiveApplicationProposal,
    PerspectiveMatch,
    PerspectiveProposal,
    condition_labels,
)
from core.schemas.worker import Turn, Usage


def respond(value):
    snapshot = json.loads(value["input"][0]["content"])
    if value["text"]["format"]["name"] == "perspective_application":
        citations = list(snapshot.get("current_citations", {}))
        matches = [
            PerspectiveMatch(
                reference=p["reference"],
                details=[
                    ConditionFinding(
                        key=key,
                        decision=label[:120],
                        state="不足",
                        relevant=False,
                        reason="今回資料との対応は未判定です。（Mock）",
                        citations=citations[:1],
                        question=None,
                    )
                    for key, label in condition_labels(p).items()
                ],
            )
            for p in snapshot.get("perspectives", [])
        ]
        return Turn(
            usage=Usage(40, 40),
            proposal=PerspectiveApplicationProposal(
                action="reviewer_preparation", matches=matches, unread=[]
            ),
        )
    points = extract_points(snapshot)
    result = PerspectiveProposal(
        action="candidates" if points else "none",
        candidates=points[:3],
        more_findings=len(points) > 3,
        procedure_reason=None,
    )
    return Turn(usage=Usage(40, 40), proposal=result)


def extract_points(snapshot):
    """A conservative, extractive offline fixture. No expected answers or case identifiers."""
    messages = [m for m in snapshot["messages"] if m["role"] == "reviewer"]
    base = snapshot.get("base")
    if base:
        # Explicit K/C edit or feedback targets a single known version.
        payload = dict(base["payload"])
        instruction = snapshot.get("instruction", "")
        if instruction and ("例外" in instruction or "対象外" in instruction):
            payload["exceptions"] = list(
                dict.fromkeys([*payload["exceptions"], instruction[:400]])
            )[:6]
        return [
            CandidatePoint(
                **payload,
                target=base["reference"],
                references=["instruction"],
                unresolved=[],
                counter_references=[],
            )
        ]
    if snapshot.get("candidate"):
        candidate = CandidatePoint.model_validate(snapshot["candidate"])
        instruction = snapshot.get("instruction", "")
        reason = next(
            (
                s.strip()
                for s in re.split(r"[。！？\n]+", instruction)
                if re.search(r"ため|ので|理由は|からです", s)
            ),
            None,
        )
        cited = [
            m["reference"]
            for m in messages
            if candidate.finding_quote and candidate.finding_quote in m["text"]
        ]
        if reason:
            candidate.reason = reason[:400]
            candidate.reason_quote = reason[:400]
            candidate.unresolved = [u for u in candidate.unresolved if "理由" not in u]
        candidate.references = list(dict.fromkeys(["instruction", *cited]))[:12]
        return [candidate]
    points = []
    seen = set()
    for msg in messages:
        sentences = [
            s.strip()
            for s in re.split(r"[。！？\n]+", re.sub(r"^@\S+\s+", "", msg["text"]))
            if s.strip()
        ]
        for pos, finding in enumerate(sentences):
            if finding in seen or len(finding) > 400:
                continue
            if not re.search(
                r"必須|推奨|確認して|確かめ|明記|指定して|例外です|してください|必要です", finding
            ):
                continue
            if re.search(
                r"まとめて|回答案|そのまま|保持して回答|採用して|理由だけ|強めないで|根拠にしてください",
                finding,
            ):
                continue
            following = sentences[pos + 1] if pos + 1 < len(sentences) else ""
            reason = following if re.search(r"ため|からです|理由", following) else None
            if reason is None:
                reason_clause = re.search(r"^(.+?(?:ため|ので))[、，]", finding)
                reason = reason_clause.group(1) if reason_clause else None
            seen.add(finding)
            # The mock can bind an explicit exception only to an unambiguous base.
            bases = snapshot.get("applied_bases", [])
            is_exception = "例外" in finding or "適用対象外" in finding
            old = bases[0] if len(bases) == 1 and is_exception else None
            if is_exception and len(bases) > 1:
                named = [
                    b
                    for b in bases
                    if b["reference"] in finding
                    or any(term in finding for term in b["payload"]["conditions"])
                ]
                old = named[0] if len(named) == 1 else None
            quotes = re.findall(r"「([^」]+)」", finding + (reason or ""))
            sources = [
                m["reference"]
                for m in snapshot["messages"]
                if m["role"] == "source" and any(q in m["text"] for q in quotes)
            ][:11]
            refs = [msg["reference"], *sources]
            if is_exception and not bases:
                same_statement = [p for p in points if msg["reference"] in p.references]
                if len(same_statement) == 1:
                    prior = same_statement[0]
                    prior.exceptions = [*prior.exceptions, finding][:6]
                    prior.counter_references = list(
                        dict.fromkeys([*prior.counter_references, *refs])
                    )[:12]
                    continue
            scope = re.split(r"では|の場合|のとき|ときは|には|は|時の", finding, maxsplit=1)[0][
                :200
            ]
            payload = (
                dict(old["payload"])
                if old
                else dict(
                    text=finding,
                    importance="必須"
                    if "必須" in finding
                    else "推奨"
                    if "推奨" in finding
                    else "確認",
                    scope=scope or finding[:200],
                    conditions=[scope or finding[:200]],
                    reason=reason or "担当者の理由は未確認です。",
                    exceptions=[],
                )
            )
            unresolved = []
            if old:
                payload["exceptions"] = list(dict.fromkeys([*payload["exceptions"], finding]))[:6]
            elif is_exception:
                unresolved.append("例外の対象となる観点を確認してください。")
            if not reason:
                unresolved.append("担当者が明示した理由を確認してください。")
            points.append(
                CandidatePoint(
                    **payload,
                    references=[msg["reference"]] if is_exception else refs,
                    counter_references=refs if is_exception else [],
                    finding_quote=finding,
                    reason_quote=reason,
                    unresolved=unresolved,
                    case_only=bool(
                        re.search(r"この案件(だけ|限り)|今回(限り|だけ)|案件固有", finding)
                    ),
                    target=old["reference"] if old else None,
                )
            )
    return points
