"""Tests for unified LLM transient error retries and DSH retry trace emission."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_core.agent.agent import AgentCore
from agent_core.config import Config, LLMConfig, MemoryConfig, ProviderEntry
from agent_core.interfaces import AgentHooks
from agent_core.kernel_interface import ReturnAction
from agent_core.llm import LLMResponse
from agent_core.llm.error_info import (
    KIND_AUTH,
    KIND_QUOTA,
    KIND_RATE_LIMIT,
    KIND_SERVER,
    classify_llm_error,
    compute_llm_retry_delay_seconds,
    extract_retry_after_seconds,
    is_auto_retryable_llm_error,
)


class _RateLimitError(Exception):
    def __init__(self, message: str = "overloaded", retry_after: str | None = None):
        super().__init__(message)
        self.status_code = 429
        headers = {"Retry-After": retry_after} if retry_after is not None else {}
        self.response = SimpleNamespace(status_code=429, headers=headers)


class _QuotaExhaustedError(Exception):
    def __init__(self) -> None:
        super().__init__("You exceeded your current quota, check your billing details.")
        self.status_code = 429


class _AuthError(Exception):
    def __init__(self) -> None:
        super().__init__("Invalid API key")
        self.status_code = 401


def _make_agent(tmp_path, llm_client) -> AgentCore:
    cfg = Config(
        llm=LLMConfig(
            active="default",
            providers={
                "default": ProviderEntry(
                    base_url="https://api.openai.com/v1",
                    api_key="test-key",
                    model="gpt-4o-mini",
                )
            },
        ),
        memory=MemoryConfig(
            enabled=False,
            memory_base_dir=str(tmp_path / "memory"),
        ),
    )
    agent = AgentCore(config=cfg, tools=[])
    agent._llm_client = llm_client
    agent._llm_max_retries = 3
    agent._llm_retry_initial_delay_s = 0.005
    agent._llm_retry_max_delay_s = 0.02
    return agent


def test_retry_helpers_classify_and_parse_retry_after() -> None:
    exc = _RateLimitError("The inference service is overloaded.", retry_after="0.5")
    info = classify_llm_error(exc, provider="opencode", model="deepseek-v4.1-flash")
    assert info.kind == KIND_RATE_LIMIT
    assert is_auto_retryable_llm_error(info) is True
    assert extract_retry_after_seconds(exc) == pytest.approx(0.5)
    assert compute_llm_retry_delay_seconds(1, retry_after_s=0.5, max_s=30.0) == pytest.approx(0.5)
    # Huge Retry-After above cap falls back to local exponential backoff
    delay = compute_llm_retry_delay_seconds(1, retry_after_s=3600.0, initial_s=2.0, max_s=30.0)
    assert 1.5 <= delay <= 2.5

    quota_info = classify_llm_error(_QuotaExhaustedError())
    assert quota_info.kind == KIND_QUOTA
    assert is_auto_retryable_llm_error(quota_info) is False

    auth_info = classify_llm_error(_AuthError())
    assert auth_info.kind == KIND_AUTH
    assert is_auto_retryable_llm_error(auth_info) is False

    srv = SimpleNamespace(status_code=503)
    srv_exc = RuntimeError("service unavailable")
    setattr(srv_exc, "status_code", 503)
    assert srv.status_code == 503
    srv_info = classify_llm_error(srv_exc)
    assert srv_info.kind == KIND_SERVER
    assert is_auto_retryable_llm_error(srv_info) is True


@pytest.mark.asyncio
async def test_run_loop_retries_transient_429_and_emits_retry_trace(tmp_path) -> None:
    calls = 0

    async def flaky_chat(**_kwargs):
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise _RateLimitError("The inference service is overloaded.", retry_after="0.005")
        return LLMResponse(content="恢复成功")

    llm_client = SimpleNamespace(
        active_provider_name="opencode",
        model="opencode-go/deepseek-v4.1-flash",
        chat_with_tools=AsyncMock(side_effect=flaky_chat),
        close=AsyncMock(),
    )
    agent = _make_agent(tmp_path, llm_client)
    agent._context.add_user_message("查一下状态")

    traces: list[dict] = []

    async def on_trace(ev: dict) -> None:
        traces.append(dict(ev))

    hooks = AgentHooks(on_trace_event=on_trace)
    actions = []
    async for action in agent.run_loop(turn_id=1, hooks=hooks):
        actions.append(action)

    assert calls == 3
    assert len(actions) == 1
    assert isinstance(actions[0], ReturnAction)
    assert actions[0].message == "恢复成功"

    retry_events = [ev for ev in traces if ev.get("type") == "llm_retry"]
    started_events = [ev for ev in traces if ev.get("type") == "llm_retry_started"]
    assert len(retry_events) == 2
    assert len(started_events) == 2
    assert [ev["retry"] for ev in retry_events] == [1, 2]
    assert retry_events[0]["retry_id"] == retry_events[1]["retry_id"]
    assert retry_events[0]["code"] == "RATE_LIMIT"
    assert "429" in retry_events[0]["message"]
    # llm_request must not duplicate on transient retry within the same step
    assert len([ev for ev in traces if ev.get("type") == "llm_request"]) == 1


@pytest.mark.asyncio
async def test_run_loop_does_not_retry_quota_or_auth_errors(tmp_path) -> None:
    for exc_factory in (_QuotaExhaustedError, _AuthError):
        calls = 0

        async def fail_fast(**_kwargs):
            nonlocal calls
            calls += 1
            raise exc_factory()

        llm_client = SimpleNamespace(
            active_provider_name="opencode",
            model="test-model",
            chat_with_tools=AsyncMock(side_effect=fail_fast),
            close=AsyncMock(),
        )
        agent = _make_agent(tmp_path, llm_client)
        agent._context.add_user_message("hi")

        with pytest.raises(Exception):
            async for _ in agent.run_loop(turn_id=1):
                pass
        assert calls == 1


@pytest.mark.asyncio
async def test_run_loop_retry_sleep_is_immediately_cancellable(tmp_path) -> None:
    started_retry = asyncio.Event()

    async def always_429(**_kwargs):
        raise _RateLimitError("overloaded")

    llm_client = SimpleNamespace(
        active_provider_name="opencode",
        model="test-model",
        chat_with_tools=AsyncMock(side_effect=always_429),
        close=AsyncMock(),
    )
    agent = _make_agent(tmp_path, llm_client)
    agent._llm_retry_initial_delay_s = 10.0
    agent._llm_retry_max_delay_s = 10.0
    agent._context.add_user_message("hi")

    async def on_trace(ev: dict) -> None:
        if ev.get("type") == "llm_retry":
            started_retry.set()

    async def runner() -> None:
        async for _ in agent.run_loop(turn_id=1, hooks=AgentHooks(on_trace_event=on_trace)):
            pass

    task = asyncio.create_task(runner())
    await asyncio.wait_for(started_retry.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1.0)
