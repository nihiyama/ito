import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class CandidatePoint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    text: str = Field(min_length=1, max_length=400)
    importance: Literal["必須", "推奨", "確認"]
    scope: str = Field(min_length=1, max_length=200)
    conditions: list[str] = Field(min_length=1, max_length=6)
    reason: str = Field(min_length=1, max_length=400)
    exceptions: list[str] = Field(max_length=6)
    references: list[str] = Field(min_length=1, max_length=12)
    counter_references: list[str] = Field(default_factory=list, max_length=12)
    finding_quote: str | None = Field(default=None, min_length=1, max_length=400)
    reason_quote: str | None = Field(default=None, min_length=1, max_length=400)
    case_only: bool = False
    unresolved: list[str] = Field(max_length=6)
    target: str | None

    @model_validator(mode="after")
    def bounded(self):
        strings = [
            self.text,
            self.scope,
            self.reason,
            *self.conditions,
            *self.exceptions,
            *self.references,
            *self.counter_references,
            *self.unresolved,
        ]
        if any(not s.strip() or len(s) > 400 for s in strings):
            raise ValueError("invalid_perspective")
        return self

    def normalized(self):
        return self.model_dump(
            include={"text", "importance", "scope", "conditions", "reason", "exceptions"}
        )


class PerspectiveProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["candidates", "none", "procedure"]
    candidates: list[CandidatePoint] = Field(max_length=3)
    more_findings: bool = False
    procedure_reason: str | None = Field(max_length=1000)

    @model_validator(mode="after")
    def coherent(self):
        if (self.action == "candidates") != bool(self.candidates):
            raise ValueError("invalid_candidates")
        if self.action == "procedure" and not self.procedure_reason:
            raise ValueError("missing_procedure_reason")
        return self


def condition_labels(point):
    return {
        f"{point['reference']}/{kind}{index}": text
        for field, kind in (("conditions", "c"), ("exceptions", "e"))
        for index, text in enumerate(point[field], 1)
    }


class ConditionFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    key: str = Field(min_length=1, max_length=110)
    decision: str = Field(min_length=1, max_length=120)
    topic: str | None = Field(default=None, max_length=120)
    state: Literal["成立", "不成立", "不足", "矛盾"]
    relevant: bool
    reason: str = Field(min_length=1, max_length=300)
    citations: list[str] = Field(max_length=12)
    question: str | None = Field(max_length=200)


class PerspectiveMatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    reference: str = Field(min_length=1, max_length=100)
    details: list[ConditionFinding] = Field(min_length=1, max_length=12)

    def checked(self, point, current, topics, settled=()):
        labels = condition_labels(point)
        if set(labels) != {d.key for d in self.details} or len(labels) != len(self.details):
            raise ValueError("invalid_condition_binding")
        groups = {}
        for detail in self.details:
            if detail.relevant and detail.topic not in topics:
                raise ValueError("decision_outside_request")
            refs = set(detail.citations)
            if refs - current or detail.state in {"成立", "不成立"} and not refs:
                raise ValueError("invalid_condition_citation")
            if detail.state == "矛盾" and len(refs) < 2:
                raise ValueError("missing_conflict_citations")
            groups.setdefault(detail.decision, []).append(detail)
        rows = []
        for details in groups.values():
            # A failed prerequisite or a satisfied exception settles this decision.
            excluded = any(
                d.state == ("成立" if d.key.rsplit("/", 1)[1].startswith("e") else "不成立")
                for d in details
            )
            unsettled = any(d.state in {"不足", "矛盾"} for d in details)
            relevant = any(d.relevant for d in details)
            # An inapplicable exception alone cannot establish a separate positive requirement.
            supported = not point["conditions"] or any(
                d.key.rsplit("/", 1)[1].startswith("c") for d in details
            )
            status = (
                "非適用"
                if excluded
                else "要確認"
                if unsettled
                else "適用"
                if relevant and supported
                else "非適用"
            )
            for d in details:
                needs_answer = (
                    status == "要確認"
                    and d.relevant
                    and d.state in {"不足", "矛盾"}
                    and (d.topic not in settled or d.state == "矛盾")
                )
                question = topics.get(d.topic) or d.question if needs_answer else None
                if needs_answer and not (question and question.strip()):
                    raise ValueError("invalid_condition_question")
                rows.append(
                    dict(
                        d.model_dump(),
                        label=labels[d.key],
                        status=status,
                        question=question,
                    )
                )
        statuses = {row["status"] for row in rows}
        return {
            "reference": self.reference,
            "details": rows,
            "status": next(iter(statuses)) if len(statuses) == 1 else "要確認",
            "reason": " / ".join(dict.fromkeys(row["reason"] for row in rows)),
            "citations": list(dict.fromkeys(ref for row in rows for ref in row["citations"])),
        }


def application_schema(schema, perspectives, topics, citations):
    """Bind every expected condition to an object property, including trial-only keys."""
    finding = schema["$defs"]["ConditionFinding"]["properties"].copy()
    del finding["key"], finding["relevant"]
    finding["topic"] = {"type": ["string", "null"], "enum": [None, *topics]}
    variants = []
    for states, minimum in ((["成立", "不成立"], 1), (["矛盾"], 2), (["不足"], 0)):
        if len(citations) < minimum:
            continue
        properties = dict(
            finding,
            state={"type": "string", "enum": states},
            citations={
                "type": "array",
                "minItems": minimum,
                "maxItems": 12,
                "items": {"type": "string", "enum": list(citations)}
                if citations
                else {"type": "string"},
            },
        )
        variants.append(
            {
                "type": "object",
                "properties": properties,
                "required": list(properties),
                "additionalProperties": False,
            }
        )
    keys = {k: {"$ref": "#/$defs/Finding"} for p in perspectives for k in condition_labels(p)}
    return {
        "type": "object",
        "properties": {
            "conditions": {
                "type": "object",
                "properties": keys,
                "required": list(keys),
                "additionalProperties": False,
            },
            "unread": schema["properties"]["unread"],
        },
        "required": ["conditions", "unread"],
        "additionalProperties": False,
        "$defs": {"Finding": {"anyOf": variants}},
    }


def decode_application(text, expected):
    def unique_properties(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate_condition_property")
        return obj

    data = json.loads(text, object_pairs_hook=unique_properties)
    if not isinstance(data, dict) or set(data) != {"conditions", "unread"}:
        raise ValueError("invalid_application")
    details = data["conditions"]
    if not isinstance(details, dict) or set(details) != set(expected):
        raise ValueError("invalid_condition_binding")
    groups = {}
    for key in expected:
        item = details[key]
        if not isinstance(item, dict) or "key" in item or "relevant" in item:
            raise ValueError("invalid_condition")
        ref, _ = key.rsplit("/", 1)
        groups.setdefault(ref, []).append(
            dict(item, key=key, relevant=item.get("topic") is not None)
        )
    return PerspectiveApplicationProposal(
        action="reviewer_preparation",
        unread=data["unread"],
        matches=[PerspectiveMatch(reference=ref, details=rows) for ref, rows in groups.items()],
    )


class PerspectiveApplicationProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["reviewer_preparation"]
    matches: list[PerspectiveMatch] = Field(max_length=10)
    unread: list[str] = Field(max_length=6)


PERSPECTIVE_TOOLS = [
    {
        "type": "function",
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": {arg: {"type": "string", "maxLength": limit}},
            "required": [arg],
            "additionalProperties": False,
        },
        "strict": True,
    }
    for name, arg, limit, description in [
        (
            "search_confirmed_perspectives",
            "query",
            100,
            "Search only the normalized confirmed perspectives bound to this private preparation.",
        ),
        (
            "read_confirmed_perspective",
            "reference",
            100,
            "Read only a supplied confirmed perspective reference; never read "
            "source case conversations.",
        ),
    ]
]
