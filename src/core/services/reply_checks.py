"""Bind review questions and settled facts to the visible revision of a reply."""

from core.schemas.worker import ModelFailure


def bind_reply_decisions(snapshot, refs, old):
    source = snapshot.get("source_preparation") or {}
    application = snapshot.get("perspective_preparation") or {}
    basis = [snapshot.get("source_generation"), application.get("application")]
    # Exclude redacted revisions. On a failed attempt the last visible version still matters.
    questions = list(old["questions"]) if old else []
    messages = snapshot["messages"]
    eligible = {}
    for (post_id, revision), msg in zip(refs.items(), messages, strict=True):
        if msg["role"] == "reviewer_material" and (
            not old or old["input_refs"].get(post_id) != revision
        ):
            eligible[msg["reference"]] = msg["text"]
    if not old or old["basis"] != basis:
        result = source.get("result", {})
        questions.extend(result.get("review_decisions", []))  # Earlier stored preparations.
        questions.extend(t["question"] for t in result.get("topics", []) if t["question"])
        questions.extend(d["question"] for d in application.get("decisions", []) if d["question"])
    snapshot["prior_decisions"] = (
        (old.get("decisions") or {}) if old and old["basis"] == basis else {}
    )
    snapshot["pending_questions"] = list(dict.fromkeys(questions))
    snapshot["answer_evidence"] = list(eligible)
    if old and old["generation"] != snapshot.get("source_generation", 0):
        snapshot["answer_evidence"].extend(source.get("citations", {}))
    snapshot["previous_reply"] = old["body"] if old and old["basis"] == basis else None
    return basis


def validate_reply(snapshot, reply):
    body = reply.reply_text or ""
    prepared = snapshot.get("source_preparation") or {}
    facts = prepared.get("result", {}).get("facts", [])
    required = {i for i, fact in enumerate(facts, 1) if fact.get("for_reply", True)}

    verbatim = set(reply.verbatim_facts)
    if len(verbatim) != len(reply.verbatim_facts) or not verbatim <= set(range(1, len(facts) + 1)):
        raise ModelFailure("reply_fact_missing")
    paragraphs = []
    for n in sorted(verbatim):
        fact = facts[n - 1]
        if fact["text"] not in body:
            paragraphs.append(fact["text"])
        reply.citations.extend(c for c in fact["citations"] if c not in reply.citations)
    if paragraphs:
        body = "\n\n".join([*paragraphs, *([body] if body else [])])
        if len(body) > 6000:
            raise ModelFailure("reply_fact_missing")
        reply.reply_text = body
    if len(reply.citations) > 32:
        raise ModelFailure("source_citation")
    used = set()
    for use in reply.used_facts:
        if (
            use.number > len(facts)
            or use.number in used
            or use.body_quote not in body
            or not set(facts[use.number - 1]["citations"]).intersection(reply.citations)
        ):
            raise ModelFailure("reply_fact_missing")
        used.add(use.number)
    if not required <= used | verbatim:
        raise ModelFailure("reply_fact_missing")
    pending = set(snapshot.get("pending_questions", []))
    remaining = set(reply.review_questions)
    eligible = set(snapshot.get("answer_evidence", []))
    evidence = {m["reference"]: m["text"] for m in snapshot["messages"]}
    for fact in facts:
        for key in fact["citations"]:
            evidence[key] = evidence.get(key, "") + "\n" + fact["text"]
    decisions = dict(snapshot.get("prior_decisions", {}))
    for answer in reply.answered:
        # A model may cite an already incorporated decision again in the next revision.
        retained = (
            snapshot.get("grounded_sections")
            and answer.question not in pending
            and decisions.get(answer.question) == answer.body_quote
        )
        if (
            (answer.question not in pending and answer.question not in decisions)
            or answer.question in remaining
            or (answer.reference not in eligible and not retained)
            or answer.evidence_quote not in evidence.get(answer.reference, "")
            or (
                answer.body_quote not in body
                and not retained
                and not (
                    snapshot.get("grounded_sections") and answer.evidence_quote == answer.body_quote
                )
            )
        ):
            raise ModelFailure("reply_decision_missing")
        pending.discard(answer.question)
        decisions[answer.question] = answer.body_quote
    if not pending <= remaining:
        raise ModelFailure("reply_decision_missing")

    if snapshot.get("grounded_sections"):
        # Only evidenced sections enter the public draft; unassigned model prose is private.
        sections = [facts[n - 1]["text"] for n in sorted(verbatim)]
        sections.extend(use.body_quote for use in reply.used_facts)
        findings = {
            f"concern:{i}": (point["text"], point["citations"])
            for i, point in enumerate(prepared["result"].get("concerns", []), 1)
        }
        for d in (snapshot.get("perspective_preparation") or {}).get("decisions", []):
            if d["status"] == "適用":
                findings[d["key"]] = (d["reason"], d["citations"])
        for ref in reply.selected_findings:
            if ref not in findings:
                raise ModelFailure("source_citation")
            sentence, citations = findings[ref]
            sections.append(sentence)
            reply.citations.extend(c for c in citations if c not in reply.citations)
        reviewer = {
            m["reference"]: m["text"]
            for m in snapshot["messages"]
            if m["role"] == "reviewer_material"
        }
        attributed = {p.reference for p in reply.reviewer_sections} | {
            p.reference for p in reply.answered
        }
        if any(
            ref in reviewer and ref in eligible and ref not in attributed
            for point in reply.incorporated_points
            for ref in point.references
        ):
            raise ModelFailure("reply_decision_missing")
        for part in reply.reviewer_sections:
            if part.evidence_quote not in reviewer.get(part.reference, "") or (
                part.body_quote not in body and part.body_quote != part.evidence_quote
            ):
                raise ModelFailure("reply_decision_missing")
            sections.append(part.body_quote)
        sections.extend(decisions.values())
        rendered = "\n\n".join(dict.fromkeys(sections))
        if (
            (reply.action == "draft" and not rendered)
            or len(rendered) > 6000
            or len(reply.citations) > 32
        ):
            raise ModelFailure("reply_fact_missing")
        reply.reply_text = rendered or None
    return decisions
