"""Offline source/transport exercise. Reads only material returned by the bound read tool."""

import json
import re

from core.infra.gateway import MockGateway
from core.infra.mock_reply import compose
from core.schemas.worker import SourcePoint, SourceProposal, Turn, Usage, encode


class ApplicabilityMockGateway(MockGateway):
    async def respond(self, value):
        kind = value["text"]["format"]["name"]
        snap = json.loads(value["input"][0]["content"])
        if kind == "reply_proposal":
            return Turn(usage=Usage(35, 30), proposal=compose(snap, []))
        if kind != "source_proposal":
            return await super().respond(value)
        reads = [
            json.loads(i["output"])
            for i in value["input"]
            if i.get("type") == "function_call_output"
        ]
        reads = [r for r in reads if isinstance(r, dict) and "reference" in r]
        reads = snap.get("current_reads") or reads
        materials = snap["materials"]
        if len(reads) < len(materials):
            item = materials[len(reads)]
            args = dict(
                number=item["number"],
                version=item["version"],
                path="",
                start=1,
                end=min(8, item.get("line_count", 8)),
                side="head",
                region=None,
            )
            call = dict(name="read_material", arguments=encode(args), call_id=f"demo{len(reads)}")
            return Turn(
                usage=Usage(30, 20), calls=[call], continuation=[dict(type="function_call", **call)]
            )
        facts, questions = [], []
        request = " ".join(m["text"] for m in snap.get("messages", []) if m["role"] == "question")
        count_review = re.search(r"数量|台数|枚数|冊数|個数|引き?渡し|何[台枚冊個点]", request)
        quantity_only = re.search(r"(?:数量|台数|枚数|冊数|個数)(?:だけ|のみ)", request)
        for read in reads:
            lines = [re.sub(r"^\d+:\s*", "", s) for s in read["text"].splitlines()]
            lines = [s for s in lines if not s.startswith("#")]
            for sentence in re.split(r"[。\n]", "\n".join(lines)):
                if not sentence.strip():
                    continue
                match = re.fullmatch(r"(.+?)は個別の決裁事項で未決", sentence)
                delegated = re.fullmatch(
                    r"(.+?か)は[、，]?今回のレビュアー(?:が決める|の判断待ち(?:である)?)", sentence
                )
                if match:
                    questions.extend(f"{s}はどうしますか？" for s in match[1].split("と"))
                elif delegated:
                    questions.append(delegated[1] + "、判断してください。")
                else:
                    # A described write operation is evidence of a procedure, not a measured count.
                    update = re.search(r"(?:更新|上書き|書き換え)する$", sentence)
                    background = quantity_only and re.search(r"受付|窓口", sentence)
                    facts.append(
                        SourcePoint(
                            text=(
                                f"資料にある更新手順は「{sentence}」です。"
                                if update
                                else sentence + "。"
                            ),
                            citations=[read["reference"]],
                            for_reply=not ((count_review and update) or background),
                        )
                    )
        return Turn(
            usage=Usage(35, 30),
            proposal=SourceProposal(
                action="needs_review",
                facts=facts[:12],
                concerns=[],
                missing_facts=[],
                topics=[dict(subject=q, settled=False, question=q) for q in questions],
                unread=[],
                question_text=None,
            ),
        )
