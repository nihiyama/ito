import json

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI

from core.schemas.worker import (
    ModelFailure,
    Proposal,
    ReplyProposal,
    SourceProposal,
    Turn,
    Usage,
)


class OpenAIGateway:
    """Responses API through OpenAI or an explicitly configured LiteLLM Proxy."""

    def __init__(self, settings, *, client=None, transport=None):
        settings.require_ready()
        self.profile = settings.ito_model_profile
        self.model = settings.model_name
        if self.profile == "litellm":
            base_url, key = settings.litellm_base_url, settings.litellm_api_key
        elif self.profile == "openai":
            base_url, key = "https://api.openai.com/v1", settings.openai_api_key
        else:
            raise ValueError("external profile required")
        self.client = client or AsyncOpenAI(
            api_key=key.get_secret_value().strip(),
            base_url=base_url,
            http_client=httpx.AsyncClient(transport=transport, follow_redirects=False),
            organization="",
            project="",
            max_retries=0,
            timeout=30,
        )

    async def close(self):
        await self.client.close()

    async def respond(self, value):
        try:
            response = await self.client.responses.create(**(value | {"model": self.model}))
        except (APITimeoutError, APIConnectionError):
            raise ModelFailure("model_outcome_unknown") from None
        except APIStatusError as exc:
            code = "model_auth" if exc.status_code in {401, 403} else "model_rate_limit"
            if exc.status_code >= 500:
                code = "model_outcome_unknown"
            elif exc.status_code not in {401, 403, 429}:
                code = "model_rejected"
            raise ModelFailure(code) from None
        usage = (
            Usage(response.usage.input_tokens, response.usage.output_tokens)
            if response.usage
            else None
        )
        turn = Turn(usage=usage)
        if usage is None or not usage.valid():
            turn.error = "usage_unknown"
            turn.usage = None
            return turn
        if response.status != "completed":
            reason = getattr(response.incomplete_details, "reason", None)
            turn.error = {
                "max_output_tokens": "model_output_limit",
                "content_filter": "model_filtered",
            }.get(reason, "model_incomplete")
            return turn
        for item in response.output:
            if item.type == "function_call":
                turn.calls.append(
                    {"name": item.name, "arguments": item.arguments, "call_id": item.call_id}
                )
            elif item.type == "message" and any(c.type == "refusal" for c in item.content):
                turn.error = "model_refused"
                return turn
        if turn.calls:
            if response.output_text.strip():
                turn.error = "model_invalid"
            # Needed for the next Responses turn, held in memory only.
            turn.continuation = [item.model_dump(exclude_none=True) for item in response.output]
            return turn
        try:
            from core.schemas.perspectives import (
                PerspectiveApplicationProposal,
                PerspectiveProposal,
                decode_application,
            )

            schema = (
                PerspectiveProposal
                if value["text"]["format"]["name"] == "perspective_proposal"
                else PerspectiveApplicationProposal
                if value["text"]["format"]["name"] == "perspective_application"
                else SourceProposal
                if value["text"]["format"]["name"] == "source_proposal"
                else (
                    ReplyProposal
                    if value["text"]["format"]["name"] == "reply_proposal"
                    else Proposal
                )
            )
            shape = value["text"]["format"].get("schema", {}).get("properties", {})
            if schema is PerspectiveApplicationProposal and "conditions" in shape:
                turn.proposal = decode_application(
                    response.output_text, shape["conditions"]["required"]
                )
            else:
                turn.proposal = schema.model_validate_json(response.output_text)
        except ValueError:
            turn.error = "model_invalid"
        return turn


class MockGateway:
    """Deterministic offline behavior, explicitly distinct from model quality."""

    profile = "mock"

    def __init__(self, proposals=None):
        self.proposals = iter(proposals) if proposals is not None else None

    async def close(self):
        pass

    async def respond(self, value):
        if self.proposals is not None:
            item = next(self.proposals)
            if isinstance(item, Exception):
                raise item
            if isinstance(item, Turn):
                return item
            return Turn(usage=Usage(30, 20), proposal=item)
        if value["text"]["format"]["name"] in {"perspective_proposal", "perspective_application"}:
            from core.infra.mock_perspectives import respond

            return respond(value)
        if value["text"]["format"]["name"] == "source_proposal":
            from core.schemas.worker import SourcePoint

            snapshot = json.loads(value["input"][0]["content"])
            outputs = [
                json.loads(item["output"])
                for item in value["input"]
                if item.get("type") == "function_call_output"
            ]
            evidence = next(
                (
                    item
                    for item in reversed(outputs)
                    if isinstance(item, dict) and item.get("reference")
                ),
                None,
            )
            if evidence:
                text = snapshot["messages"][-1]["text"]
                return Turn(
                    usage=Usage(40, 40),
                    proposal=SourceProposal(
                        action="needs_review" if "レビュー" in text or "採用" in text else "answer",
                        facts=[
                            SourcePoint(
                                text="資料の指定範囲を確認しました。（Mock）",
                                citations=[evidence["reference"]],
                            )
                        ],
                        concerns=[],
                        topics=[dict(subject=text[:120], settled=False, question=None)],
                        missing_facts=[],
                        unread=["表示した出典の範囲だけを確認しています。（Mock）"],
                        question_text=None,
                    ),
                )
            catalog = next((item for item in outputs if isinstance(item, list)), None)
            if catalog is None:
                return Turn(
                    usage=Usage(30, 20),
                    calls=[{"name": "list_materials", "arguments": "{}", "call_id": "source-list"}],
                    continuation=[
                        {
                            "type": "function_call",
                            "name": "list_materials",
                            "arguments": "{}",
                            "call_id": "source-list",
                        }
                    ],
                )
            first = catalog[0]
            path = first.get("path", "")
            start = first.get("selected_pages", [1])[0] if first["kind"] == "pdf" else 1
            if first["kind"] == "git":
                path = next(
                    (
                        p["path"]
                        for p in first["paths"]
                        if p["mode"] in {"100644", "100755"} and p["path"].endswith(".md")
                    ),
                    first["paths"][0]["path"],
                )
            args = json.dumps(
                {
                    "number": first["number"],
                    "version": first["version"],
                    "path": path,
                    "start": start,
                    "end": start,
                    "side": "head",
                    "region": None,
                }
            )
            return Turn(
                usage=Usage(30, 20),
                calls=[{"name": "read_material", "arguments": args, "call_id": "source-read"}],
                continuation=[
                    {
                        "type": "function_call",
                        "name": "read_material",
                        "arguments": args,
                        "call_id": "source-read",
                    }
                ],
            )
        snapshot = json.loads(value["input"][0]["content"])
        if value["text"]["format"]["name"] == "reply_proposal":
            from core.infra.mock_reply import compose

            text = snapshot["messages"][-1]["text"]
            return Turn(
                usage=Usage(30, 20),
                proposal=compose(
                    snapshot,
                    [
                        "構成は分かりやすく整理されています。"
                        "再試行の回数上限と停止条件を定義してください。確認ありがとうございます。（Mock）"
                    ],
                    questions=["結論を確定するため、採用条件を教えてください。"]
                    if "未確定" in text
                    else [],
                ),
            )
        text = snapshot["messages"][-1]["text"]
        data = {
            "answer_text": None,
            "question_text": None,
            "review_question": None,
            "missing_facts": [],
        }
        if any(word in text for word in ("当社", "採用", "承認", "レビュー", "不明")):
            data.update(
                action="needs_review",
                review_question="この業務での判断をお願いします。",
                answer_text="一般説明（Mock）: 条件に応じた比較が必要です。",
            )
        elif "条件不足" in text:
            data.update(action="ask_user", question_text="必要な前提を教えてください。（Mock）")
        else:
            data.update(
                action="answer", answer_text="一般説明（Mock）: 外部モデルは呼んでいません。"
            )
        if snapshot.get("source_preparation"):
            data["citations"] = list(snapshot["source_preparation"]["citations"])[:4]
        return Turn(usage=Usage(30, 20), proposal=Proposal(**data))


def gateway_for(settings):
    settings.require_ready()
    if settings.ito_model_profile in {"openai", "litellm"}:
        return OpenAIGateway(settings)
    return MockGateway() if settings.ito_model_profile == "mock" else None
