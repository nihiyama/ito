import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_REQUEST_BYTES = 32768
MAX_OUTPUT_TOKENS = 4096
EVENT_SECONDS = 60
EVENT_CALLS = 3
CASE_CALLS = 10
CASE_LIMIT = 250_000_000  # Internal units for per-case limits.
PRICE_VERSION = "ito-usage-units-v1"
INPUT_RATE = 125  # Internal accounting weights, independent of provider billing.
OUTPUT_RATE = 500


class ModelFailure(Exception):
    """Only a fixed reason code can leave the model boundary."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal["answer", "ask_user", "needs_review"]
    answer_text: str | None = Field(max_length=6000)
    question_text: str | None = Field(max_length=1000)
    review_question: str | None = Field(max_length=2000)
    missing_facts: list[str] = Field(max_length=8)
    citations: list[str] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def coherent(self):
        a, q, r = self.answer_text, self.question_text, self.review_question
        if any(len(s) > 200 for s in self.missing_facts):
            raise ValueError("invalid_missing_facts")
        if any(s is not None and not s.strip() for s in (a, q, r)):
            raise ValueError("empty_text")
        if self.action == "answer" and (not a or q is not None or r is not None):
            raise ValueError("invalid_answer")
        if self.action == "ask_user" and (not q or a is not None or r is not None):
            raise ValueError("invalid_question")
        if self.action == "needs_review" and (not r or q is not None):
            raise ValueError("invalid_review")
        return self


class IncorporatedPoint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(min_length=1, max_length=200)
    references: list[str] = Field(min_length=1, max_length=8)


class AnsweredQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    question: str = Field(min_length=1, max_length=200)
    reference: str = Field(min_length=1, max_length=130)
    evidence_quote: str = Field(min_length=1, max_length=500)
    body_quote: str = Field(min_length=1, max_length=500)


class ReplyFact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    number: int = Field(ge=1, le=12)
    body_quote: str = Field(min_length=1, max_length=600)


class ReviewedSection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    reference: str = Field(min_length=1, max_length=130)
    evidence_quote: str = Field(min_length=1, max_length=500)
    body_quote: str = Field(min_length=1, max_length=800)


class ReplyProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["draft", "needs_input"]
    reply_text: str | None = Field(max_length=6000)
    review_questions: list[str] = Field(max_length=8)
    answered: list[AnsweredQuestion] = Field(default_factory=list, max_length=16)
    reviewer_sections: list[ReviewedSection] = Field(default_factory=list, max_length=12)
    selected_findings: list[str] = Field(default_factory=list, max_length=16)
    used_facts: list[ReplyFact] = Field(default_factory=list, max_length=12)
    verbatim_facts: list[int] = Field(default_factory=list, max_length=12)
    incorporated_points: list[IncorporatedPoint] = Field(max_length=8)
    citations: list[str] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def coherent(self):
        if self.reply_text is not None and not self.reply_text.strip():
            raise ValueError("empty_reply")
        if any(not q.strip() or len(q) > 200 for q in self.review_questions):
            raise ValueError("invalid_questions")
        if self.action == "draft" and (
            (not self.reply_text and not self.verbatim_facts) or self.review_questions
        ):
            raise ValueError("invalid_draft")
        if self.action == "needs_input" and not self.review_questions:
            raise ValueError("missing_questions")
        return self


class SourcePoint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    for_reply: bool = True
    text: str = Field(min_length=1, max_length=500)
    citations: list[str] = Field(min_length=1, max_length=8)


class ReviewTopic(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    subject: str = Field(min_length=1, max_length=120)
    settled: bool
    question: str | None = Field(max_length=200)


class SourceProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["answer", "ask_user", "needs_review"]
    facts: list[SourcePoint] = Field(max_length=12)
    topics: list[ReviewTopic] = Field(default_factory=list, max_length=8)
    concerns: list[SourcePoint] = Field(max_length=8)
    missing_facts: list[str] = Field(max_length=8)
    unread: list[str] = Field(max_length=12)
    question_text: str | None = Field(max_length=1000)

    @model_validator(mode="after")
    def coherent(self):
        if len({t.subject for t in self.topics}) != len(self.topics):
            raise ValueError("duplicate_review_topic")
        if any(t.question and (t.settled or self.action != "needs_review") for t in self.topics):
            raise ValueError("invalid_review_decision")
        if self.action == "answer" and not self.facts:
            raise ValueError("missing_evidence")
        if self.action == "ask_user" and not self.question_text:
            raise ValueError("missing_question")
        if any(not x.strip() or len(x) > 300 for x in self.missing_facts + self.unread):
            raise ValueError("invalid_source_result")
        return self


class MaterialRead(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    number: int = Field(ge=1)
    version: int = Field(ge=1)
    path: str = Field(max_length=1000)
    start: int = Field(ge=1)
    end: int = Field(ge=1)
    side: Literal["head", "base"]
    region: list[float] | None


class MaterialSearch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    query: str = Field(min_length=1, max_length=100)


def strict_schema(schema):
    if isinstance(schema, dict):
        schema.pop("default", None)
        if schema.get("type") == "object":
            schema["required"] = list(schema.get("properties", {}))
        for value in schema.values():
            strict_schema(value)
    elif isinstance(schema, list):
        for value in schema:
            strict_schema(value)
    return schema


SOURCE_TOOLS = [
    {
        "type": "function",
        "name": name,
        "description": description,
        "parameters": strict_schema(schema),
        "strict": True,
    }
    for name, description, schema in [
        (
            "list_materials",
            "List only bound material versions and coverage.",
            {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
        ),
        (
            "read_material",
            "Read bound text lines or one PDF page (start=end). Cite the returned reference"
            " exactly.",
            MaterialRead.model_json_schema(),
        ),
        (
            "search_materials",
            "Search literal text in the bound sources; results require reading before citation.",
            MaterialSearch.model_json_schema(),
        ),
        (
            "diff_material",
            "Read an existing fixed two-commit text diff for a bound path.",
            MaterialRead.model_json_schema(),
        ),
    ]
]


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int

    def valid(self):
        return all(type(n) is int and n >= 0 for n in (self.input_tokens, self.output_tokens))

    @property
    def cost(self):
        return self.input_tokens * INPUT_RATE + self.output_tokens * OUTPUT_RATE

    @property
    def source_cost(self):
        long = self.input_tokens > 272000
        return self.input_tokens * INPUT_RATE * (2 if long else 1) + self.output_tokens * (
            750 if long else OUTPUT_RATE
        )


@dataclass(repr=False)
class Turn:
    usage: Usage | None = None
    proposal: Proposal | ReplyProposal | SourceProposal | None = None
    calls: list[dict] = field(default_factory=list)
    continuation: list[dict] = field(default_factory=list)
    error: str = ""


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def managed_skills(purpose="general"):
    if purpose not in {
        "general",
        "reply_edit",
        "source_prepare",
        "perspective_extract",
        "perspective_apply",
    }:
        raise ModelFailure("invalid_purpose")
    base = Path(__file__).with_name("skills")
    names = (
        ("perspective.md",)
        if purpose == "perspective_extract"
        else ("perspective-apply.md",)
        if purpose == "perspective_apply"
        else ("source.md",)
        if purpose == "source_prepare"
        else ("reply.md",)
        if purpose == "reply_edit"
        else ("answer.md", "handoff.md")
    )
    text = "\n\n".join((base / name).read_text() for name in names)
    return text, hashlib.sha256(text.encode()).hexdigest()


TOOL = {
    "type": "function",
    "name": "get_case_context",
    "description": "Return only the context snapshot bound to this case execution.",
    "parameters": {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    },
    "strict": True,
}


def request(input_items, *, force_tool=False, purpose="general", model="mock"):
    instructions, _ = managed_skills(purpose)
    from core.schemas.perspectives import (
        PerspectiveApplicationProposal,
        PerspectiveProposal,
    )

    schema = (
        PerspectiveProposal
        if purpose == "perspective_extract"
        else PerspectiveApplicationProposal
        if purpose == "perspective_apply"
        else SourceProposal
        if purpose == "source_prepare"
        else ReplyProposal
        if purpose == "reply_edit"
        else Proposal
    )
    value = {
        "model": model,
        "instructions": instructions,
        "input": input_items,
        "tools": deepcopy([TOOL, *SOURCE_TOOLS]) if purpose == "source_prepare" else [TOOL],
        "tool_choice": {"type": "function", "name": "get_case_context"} if force_tool else "auto",
        "parallel_tool_calls": False,
        "text": {
            "format": {
                "type": "json_schema",
                "name": "perspective_proposal"
                if purpose == "perspective_extract"
                else "perspective_application"
                if purpose == "perspective_apply"
                else "source_proposal"
                if purpose == "source_prepare"
                else "reply_proposal"
                if purpose == "reply_edit"
                else "case_proposal",
                "strict": True,
                "schema": strict_schema(schema.model_json_schema()),
            }
        },
        "reasoning": {
            "effort": "medium"
            if purpose in {"source_prepare", "perspective_apply", "reply_edit"}
            else "low"
        },
        "service_tier": "default",
        "store": False,
        "background": False,
        "max_output_tokens": MAX_OUTPUT_TOKENS,
    }
    if purpose == "perspective_apply":
        from core.schemas.perspectives import PERSPECTIVE_TOOLS

        value["tools"].extend(PERSPECTIVE_TOOLS)
    size = len(encode(value).encode())
    if size > (48 * 1024 * 1024 if purpose == "source_prepare" else MAX_REQUEST_BYTES):
        raise ModelFailure("context_limit")
    return value


def reservation(value):
    if value["text"]["format"]["name"] == "source_proposal":
        # Full model context at the higher long-context/cache-write rate. Does
        # not rely on base64 byte length or an unverified image sizing formula.
        return 1050000, 1050000 * 250 + MAX_OUTPUT_TOKENS * 750
    # UTF-8 bytes bound text BPE tokens. The fixed protocol has a further 4096
    # token margin; user-defined tools, media, streaming and remote tools are absent.
    upper = len(encode(value).encode()) + 4096
    if upper > MAX_REQUEST_BYTES + 4096:
        raise ModelFailure("context_limit")
    return upper, upper * INPUT_RATE + MAX_OUTPUT_TOKENS * OUTPUT_RATE


def bind_citations(value, labels):
    schema = value["text"]["format"]["schema"]
    if not labels:
        if value["text"]["format"]["name"] == "source_proposal":
            schema["properties"]["facts"]["maxItems"] = 0
            schema["properties"]["concerns"]["maxItems"] = 0
            schema["properties"]["action"]["enum"] = ["ask_user", "needs_review"]
        return
    target = (
        schema["$defs"]["SourcePoint"]
        if value["text"]["format"]["name"] == "source_proposal"
        else schema
    )
    target["properties"]["citations"]["items"]["enum"] = sorted(set(labels))
    target["properties"]["citations"]["minItems"] = 1


def bind_material_tools(value, materials):
    """Constrain attachment reads without treating display names as repository paths."""
    if materials and all(m["kind"] in {"markdown", "pdf"} for m in materials):
        for tool in value["tools"]:
            if tool["name"] == "read_material":
                fields = tool["parameters"]["properties"]
                fields["path"]["enum"] = [""]
                fields["side"]["enum"] = ["head"]
                fields["number"]["enum"] = sorted({m["number"] for m in materials})
                fields["version"]["enum"] = sorted({m["version"] for m in materials})
