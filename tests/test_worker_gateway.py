import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from openai import AsyncOpenAI
from pydantic import ValidationError

from core.infra.config import RelayError
from core.infra.gateway import OpenAIGateway, gateway_for
from core.infra.model_config import ModelSettings
from core.schemas.worker import (
    MAX_OUTPUT_TOKENS,
    ModelFailure,
    Proposal,
    ReplyProposal,
    encode,
    managed_skills,
    request,
    reservation,
)
from core.services.presentation import generated_text


def settings(profile="mock", **values):
    return ModelSettings(
        _env_file=None, ito_model_profile=profile, ito_model_evaluation_id=uuid4(), **values
    )


def proposal(action="answer", **values):
    data = {
        "action": action,
        "answer_text": "一般説明です。" if action == "answer" else None,
        "question_text": "必要な条件は？" if action == "ask_user" else None,
        "review_question": "採用可否を判断してください。" if action == "needs_review" else None,
        "missing_facts": [],
    }
    return Proposal(**(data | values))


def snapshot(text="架空の一般質問"):
    return {
        "messages": [{"role": "question", "text": text}],
        "review_pending": False,
        "clarifications": 0,
        "unread_attachments": False,
    }


def payload(*, text=None, status="completed", usage=True, output=None):
    data = {
        "id": "resp_synthetic",
        "object": "response",
        "created_at": 0,
        "model": "gpt-6-luna",
        "status": status,
        "output": output
        if output is not None
        else [
            {
                "id": "msg_synthetic",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {
                        "type": "output_text",
                        "text": text if text is not None else proposal().model_dump_json(),
                        "annotations": [],
                    }
                ],
            }
        ],
    }
    if usage:
        data["usage"] = {
            "input_tokens": 40,
            "output_tokens": 20,
            "total_tokens": 60,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        }
    return data


def run_gateway(handler, purpose="general"):
    async def run():
        config = settings("openai", openai_model="gpt-6-luna", openai_api_key="synthetic-only")
        async with AsyncOpenAI(
            api_key="synthetic-only",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ) as client:
            gateway = OpenAIGateway(config, client=client)
            return await gateway.respond(
                request([{"role": "user", "content": encode(snapshot())}], purpose=purpose)
            )

    return asyncio.run(run())


def test_invalid_settings_never_construct_a_client():
    disabled = settings("disabled", openai_model="gpt-6-luna", openai_api_key="synthetic-only")
    assert gateway_for(disabled) is None
    assert gateway_for(settings()).profile == "mock"
    with pytest.raises(RelayError, match="LiteLLM"):
        gateway_for(settings("litellm"))
    for config in [
        settings("openai"),
        settings("openai", openai_model="other"),
    ]:
        with pytest.raises(RelayError, match="OpenAI"):
            gateway_for(config)
    ModelSettings(_env_file=None, ito_model_profile="mock").require_ready()
    assert "synthetic-only" not in repr(disabled)


def test_responses_contract_with_real_sdk_and_mock_transport():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json=payload())

    result = run_gateway(handler)
    assert result.proposal.action == "answer"
    assert result.usage.valid() and result.usage.output_tokens == 20
    assert len(seen) == 1 and seen[0].url.path == "/v1/responses"
    body = json.loads(seen[0].content)
    assert body["model"] == "gpt-6-luna"
    assert body["store"] is False and body["background"] is False
    assert body["max_output_tokens"] == MAX_OUTPUT_TOKENS
    assert body["reasoning"] == {"effort": "low"}
    assert body["service_tier"] == "default"
    assert body["text"]["format"]["strict"] is True
    assert body["text"]["format"]["schema"]["additionalProperties"] is False
    assert [t["name"] for t in body["tools"]] == ["get_case_context"]
    assert body["tools"][0]["parameters"]["additionalProperties"] is False
    assert not body["parallel_tool_calls"]
    assert all(x not in body for x in ("previous_response_id", "conversation", "temperature"))


@pytest.mark.parametrize(
    "status,code",
    [
        (401, "model_auth"),
        (403, "model_auth"),
        (429, "model_rate_limit"),
        (500, "model_outcome_unknown"),
        (400, "model_rejected"),
    ],
)
def test_errors_are_safe_and_not_retried(status, code):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(status, json={"error": {"message": "SYNTHETIC_PRIVATE_ERROR"}})

    with pytest.raises(ModelFailure) as exc:
        run_gateway(handler)
    assert exc.value.code == code and str(exc.value) == code
    assert len(seen) == 1


def test_timeout_is_uncertain_and_does_not_retry():
    seen = []

    def handler(req):
        seen.append(req)
        raise httpx.ReadTimeout("SYNTHETIC_PRIVATE_ERROR", request=req)

    with pytest.raises(ModelFailure, match="model_outcome_unknown"):
        run_gateway(handler)
    assert len(seen) == 1


@pytest.mark.parametrize(
    "data,reason",
    [
        (payload(status="incomplete"), "model_incomplete"),
        (
            payload(status="incomplete") | {"incomplete_details": {"reason": "max_output_tokens"}},
            "model_output_limit",
        ),
        (
            payload(status="incomplete") | {"incomplete_details": {"reason": "content_filter"}},
            "model_filtered",
        ),
        (payload(text="{}"), "model_invalid"),
        (payload(text=""), "model_invalid"),
        (
            payload(text=proposal().model_dump_json().replace('"answer"', '"publish"')),
            "model_invalid",
        ),
        (payload(usage=False), "usage_unknown"),
        (
            payload(
                output=[
                    {
                        "id": "msg_refusal",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "refusal", "refusal": "no"}],
                    }
                ]
            ),
            "model_refused",
        ),
    ],
)
def test_bad_output_is_not_an_answer(data, reason):
    result = run_gateway(lambda _: httpx.Response(200, json=data))
    assert result.proposal is None and result.error == reason


def test_function_call_remains_a_request_for_the_application_to_validate():
    data = payload(
        output=[
            {
                "type": "function_call",
                "id": "fc_synthetic",
                "call_id": "call_test",
                "name": "get_case_context",
                "arguments": "{}",
                "status": "completed",
            }
        ]
    )
    result = run_gateway(lambda _: httpx.Response(200, json=data))
    assert result.proposal is None
    assert result.calls == [{"name": "get_case_context", "arguments": "{}", "call_id": "call_test"}]
    assert result.continuation[0]["type"] == "function_call"


@pytest.mark.parametrize(
    "values",
    [
        {"answer_text": ""},
        {"question_text": "unexpected"},
        {"recipient": "elsewhere"},
        {"missing_facts": ["x" * 201]},
    ],
)
def test_schema_success_does_not_bypass_business_validation(values):
    with pytest.raises(ValidationError):
        proposal(**values)


def test_request_bound_counts_utf8_and_uses_only_managed_skills():
    value = request([{"role": "user", "content": encode(snapshot("山田さんの架空の本文"))}])
    upper, reserved = reservation(value)
    assert upper > len(encode(value).encode()) and reserved > 0
    assert "山田さん" in encode(value)
    assert managed_skills()[1] == managed_skills()[1]
    with pytest.raises(ModelFailure, match="context_limit"):
        request([{"role": "user", "content": "あ" * 32768}])
    assert (
        generated_text("@here <script>#完了</script>")
        == "@\u200bhere &lt;script&gt;#完了&lt;/script&gt;"
    )


def test_reply_schema_and_managed_instructions_are_separate():
    seen = []
    reply = ReplyProposal(
        action="draft", reply_text="構成は良いです。", review_questions=[], incorporated_points=[]
    )

    def handler(req):
        seen.append(json.loads(req.content))
        return httpx.Response(200, json=payload(text=reply.model_dump_json()))

    result = run_gateway(handler, "reply_edit")
    assert result.proposal == reply
    body = seen[0]
    assert body["text"]["format"]["name"] == "reply_proposal"
    assert body["text"]["format"]["schema"]["additionalProperties"] is False
    assert body["instructions"] == managed_skills("reply_edit")[0]
    assert managed_skills("reply_edit")[1] != managed_skills("general")[1]
    assert [t["name"] for t in body["tools"]] == ["get_case_context"]


@pytest.mark.parametrize(
    "data",
    [
        {"action": "draft", "reply_text": "", "review_questions": [], "incorporated_points": []},
        {
            "action": "draft",
            "reply_text": "回答",
            "review_questions": ["未確定"],
            "incorporated_points": [],
        },
        {
            "action": "needs_input",
            "reply_text": None,
            "review_questions": [],
            "incorporated_points": [],
        },
        {
            "action": "draft",
            "reply_text": "回答",
            "review_questions": [],
            "incorporated_points": [],
            "approved": True,
        },
        {
            "action": "draft",
            "reply_text": "回答",
            "review_questions": [],
            "incorporated_points": [{"text": "補足", "references": []}],
        },
    ],
)
def test_reply_schema_rejects_incoherent_results(data):
    turn = run_gateway(
        lambda _: httpx.Response(200, json=payload(text=json.dumps(data))), "reply_edit"
    )
    assert turn.proposal is None and turn.error == "model_invalid"


def test_purpose_mismatch_never_uses_a_general_answer_as_a_draft():
    turn = run_gateway(lambda _: httpx.Response(200, json=payload()), "reply_edit")
    assert turn.error == "model_invalid" and turn.proposal is None


@pytest.mark.parametrize("profile", ["openai", "litellm"])
def test_provider_endpoint_key_model_and_function_call_are_isolated(profile):
    config = settings(
        profile,
        litellm_base_url="https://proxy.example.test/proxy/v1",
        litellm_api_key="proxy-test-key",
        litellm_model="ito-review",
        openai_model="direct-model",
        openai_api_key="direct-test-key",
    )
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(
            200,
            json=payload(
                output=[
                    {
                        "type": "function_call",
                        "name": "get_case_context",
                        "arguments": "{}",
                        "call_id": "test-call",
                        "id": "synthetic",
                        "status": "completed",
                    }
                ]
            ),
        )

    async def scenario():
        gateway = OpenAIGateway(config, transport=httpx.MockTransport(handler))
        try:
            assert gateway.profile == profile
            result = await gateway.respond(request([{"role": "user", "content": "test"}]))
            assert result.calls[0]["name"] == "get_case_context"
        finally:
            await gateway.close()

    asyncio.run(scenario())
    (req,) = seen
    proxied = profile == "litellm"
    assert str(req.url) == (
        "https://proxy.example.test/proxy/v1/responses"
        if proxied
        else "https://api.openai.com/v1/responses"
    )
    assert req.headers["authorization"] == (
        "Bearer proxy-test-key" if proxied else "Bearer direct-test-key"
    )
    data = json.loads(req.content)
    assert data["model"] == ("ito-review" if proxied else "direct-model")
    assert data["text"]["format"]["strict"] and data["store"] is False
    assert "test-key" not in repr(config)


def test_litellm_failure_never_falls_back_to_openai():
    config = settings(
        "litellm",
        litellm_base_url="http://proxy:4000/v1",
        litellm_api_key="proxy-test-key",
        litellm_model="aliased",
        openai_api_key="direct-test-key",
        openai_model="direct",
    )
    seen = []

    def handler(req):
        seen.append(req.url.host)
        return httpx.Response(503, json={"error": {"message": "private"}})

    async def scenario():
        gateway = OpenAIGateway(config, transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(ModelFailure, match="model_outcome_unknown"):
                await gateway.respond(request([]))
        finally:
            await gateway.close()

    asyncio.run(scenario())
    assert seen == ["proxy"]
