"""LLM 异常分类：传输断开不能进拒答桶。"""

from __future__ import annotations

import httpx

from agent_core.llm.error_info import classify_llm_error
from system.kernel.error_notify import dedupe_key


class _ApiError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.request = object()


def test_remote_protocol_error_is_stream_drop_not_refusal() -> None:
    request = httpx.Request("POST", "https://54741234.xyz/antigravity/v1beta")
    exc = httpx.RemoteProtocolError(
        "peer closed connection without sending complete message body (incomplete chunked read)",
        request=request,
    )
    info = classify_llm_error(
        exc,
        provider="custom_gemini_4_carbon",
        model="gemini-4-carbon-high",
    )
    assert info.kind == "stream_error"
    assert info.retryable is True
    assert dedupe_key("feishu", info) == "feishu|stream_error|custom_gemini_4_carbon"


def test_model_refusal_text_stays_refusal() -> None:
    exc = _ApiError("I must refuse this request because it violates the usage policy.")
    info = classify_llm_error(exc, provider="custom_gemini_4_carbon")
    assert info.kind == "refusal"
    assert dedupe_key("feishu", info) == "feishu|refusal|custom_gemini_4_carbon"


def test_protocol_sentence_without_transport_type_is_not_refusal() -> None:
    exc = _ApiError(
        "peer closed connection without sending complete message body (incomplete chunked read)"
    )
    info = classify_llm_error(exc, provider="custom_gemini_4_carbon")
    assert info.kind == "stream_error"


def test_http_408_and_response_request_id() -> None:
    req = httpx.Request("POST", "https://api.example.com/v1/messages")
    resp = httpx.Response(
        408,
        headers={"x-request-id": "req-resp-123"},
        request=req,
        text="request timeout",
    )
    exc = httpx.HTTPStatusError("timeout", request=req, response=resp)
    info = classify_llm_error(exc, provider="test")
    assert info.kind == "timeout"
    assert info.retryable is True
    assert info.request_id == "req-resp-123"


def test_gemini_and_anthropic_stream_errors_are_retryable() -> None:
    from agent_core.llm.providers.anthropic_compat import _AnthropicStreamError
    from agent_core.llm.providers.gemini_native import (
        _GeminiStreamError,
        _is_retryable_gemini_exception,
    )

    g_info = classify_llm_error(_GeminiStreamError("stream_timeout", code=504))
    assert g_info.kind == "server"
    assert g_info.retryable is True

    a_info = classify_llm_error(_AnthropicStreamError("overloaded"))
    assert a_info.kind == "stream_error"
    assert a_info.retryable is True

    assert _is_retryable_gemini_exception(httpx.ProxyError("proxy dropped")) is True


def test_anthropic_data_url_converts_to_base64_and_openai_pops_proxy() -> None:
    from agent_core.llm.capabilities import Capabilities
    from agent_core.llm.providers.anthropic_compat import _anthropic_image_block
    from agent_core.llm.providers.openai_compat import OpenAICompatProvider

    block = _anthropic_image_block("data:image/png;base64,AAAA")
    assert block == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"},
    }

    prov = OpenAICompatProvider(
        name="p",
        base_url="https://example.com/v1",
        api_key="k",
        model="m",
        capabilities=Capabilities(),
        vendor_params={"proxy": "http://127.0.0.1:7890", "trust_env": False, "seed": 1},
    )
    assert "proxy" not in prov._vendor_params
    assert "trust_env" not in prov._vendor_params
    assert prov._vendor_params["seed"] == 1
