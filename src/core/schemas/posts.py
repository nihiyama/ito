from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field
from pydantic.dataclasses import dataclass

TAGS = {
    "送信": "send",
    "案破棄": "discard",
    "状況": "status",
    "完了": "complete",
    "却下": "reject",
    "取下げ": "withdraw",
    "取り下げ": "withdraw",
    "取下": "withdraw",
    "再開": "reopen",
    "観点採用": "perspective_adopt",
    "観点修正": "perspective_revise",
    "観点却下": "perspective_reject",
    "観点試行": "perspective_trial",
    "観点廃止": "perspective_retire",
    "観点評価": "perspective_evaluate",
}


class Post(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    id: str
    channel_id: str
    user_id: str
    message: str = Field(default="", repr=False)
    root_id: str = ""
    create_at: int = 0
    update_at: int = 0
    edit_at: int = 0
    delete_at: int = 0
    file_ids: list[str] = Field(default_factory=list)
    type: str = ""

    @classmethod
    def from_dict(cls, data: dict) -> Post:
        return cls.model_validate(data)

    @property
    def root(self) -> str:
        return self.root_id or self.id

    @property
    def revision(self) -> int:
        return max(self.create_at, self.update_at, self.edit_at, self.delete_at)

    def record(self) -> dict:
        return self.model_dump()

    def operation(self, username: str = "ito") -> Operation:
        if self.type.startswith("system_"):
            return Operation()
        return parse_operation(self.message, username)


@dataclass(repr=False)
class Operation:
    action: str = "none"
    body: str = ""
    error_code: str = ""
    draft_id: int | None = None
    draft_version: int | None = None
    target_kind: str = ""


def control_text(text: str) -> str:
    "Ignore Markdown literals, blockquotes and indented code, without rendering HTML."
    lines = []
    fence = ""
    fence_size = 0
    for line in text.splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            if marker and marker[1][0] == fence and len(marker[1]) >= fence_size:
                fence = ""
            continue
        if marker:
            fence, fence_size = marker[1][0], len(marker[1])
            continue
        if re.match(r"^ {0,3}>", line) or line.startswith(("    ", "\t")):
            continue
        # Paired inline code spans can use arbitrary matching backtick runs.
        line = re.sub(r"(`+)(?!`)(.*?)(?<!`)\1(?!`)", " ", line)
        lines.append(line)
    return "\n".join(lines)


def parse_operation(message: str, username: str = "ito") -> Operation:
    text = control_text(message)
    mention = re.compile(r"(?<![\w@])@" + re.escape(username) + r"(?![\w.-])")
    if not mention.search(text):
        return Operation()
    if len(mention.findall(text)) != 1:
        return Operation("invalid", error_code="tags")
    tags = re.findall(r"(?<!\S)#([^\s#]+)", text)
    if len(tags) > 1 or any(tag not in TAGS for tag in tags):
        return Operation("invalid", error_code="tags")
    action = TAGS[tags[0]] if tags else "request"
    if action.startswith("perspective_"):
        plain = mention.sub("", message).strip()
        match = re.fullmatch(
            r"#観点(?:採用|修正|却下|試行|廃止|評価)\s+([CKR])"
            r"([1-9][0-9]{0,17})\s+v([1-9][0-9]{0,8})(?:\s+(.+))?",
            plain,
            re.DOTALL,
        )
        allowed = {
            "perspective_adopt": "C",
            "perspective_reject": "C",
            "perspective_trial": "C",
            "perspective_retire": "K",
            "perspective_revise": "CK",
            "perspective_evaluate": "R",
        }
        needs_body = action in {"perspective_revise", "perspective_evaluate"}
        if (
            not match
            or match[1] not in allowed[action]
            or needs_body != bool(match[4] and match[4].strip())
        ):
            return Operation("invalid", error_code="perspective_version")
        return Operation(
            action,
            body=(match[4] or "").strip(),
            draft_id=int(match[2]),
            draft_version=int(match[3]),
            target_kind=match[1],
        )
    if action in {"send", "discard"}:
        plain = mention.sub("", message).strip()
        match = re.fullmatch(r"#(?:送信|案破棄)\s+A([1-9][0-9]{0,17})\s+v([1-9][0-9]{0,8})", plain)
        if not match:
            return Operation("invalid", error_code="reply_version")
        return Operation(action, draft_id=int(match[1]), draft_version=int(match[2]))
    if action == "request" and not mention.sub("", text).strip():
        return Operation("invalid", error_code="empty_request")
    return Operation(action, message)
