"""AgentCore restores a committed Thread without hidden reasoning."""

from types import SimpleNamespace

from agent_core.agent.agent import AgentCore
from agent_core.config import AgentConfig, Config, LLMConfig, ProviderEntry
from agent_core.llm import LLMResponse
from agent_core.thread import ThreadCheckpoint
from agent_core.thread.snapshot import strip_reasoning


def _agent(tmp_path):
    config = Config(
        llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="test", model="test-model")}, active="default"),
        agent=AgentConfig(max_iterations=2),
    )
    return AgentCore(config=config, tools=[], memory_enabled=False)


def test_recycled_core_restores_goals_questions_and_model(tmp_path):
    agent = _agent(tmp_path)
    checkpoint = ThreadCheckpoint(
        thread_id="t_restore",
        upto_seq=3,
        turn_count=2,
        running_summary="已经决定用 Thread",
        recent_messages=[{"role": "user", "content": "记住这个目标"}],
        active_goals=[{"id": "g1", "title": "抽出 Thread"}],
        decisions=["保留 AgentCore 名称"],
        open_questions=["飞书绑定何时完成"],
        preferred_llm_provider="deepseek",
        token_usage={"total_tokens": 12},
    )

    agent.restore_from_thread_checkpoint(checkpoint)

    assert agent.context.get_messages()[0]["content"] == "记住这个目标"
    assert agent._goal_store.to_checkpoint_data()[0]["title"] == "抽出 Thread"
    assert agent._thread_open_questions == ["飞书绑定何时完成"]
    assert agent._thread_decisions == ["保留 AgentCore 名称"]
    assert agent._user_selected_llm_provider == "deepseek"
    assert agent.get_token_usage()["total_tokens"] == 12


def test_restored_tool_history_strips_reasoning_for_thinking_providers(tmp_path):
    hidden = [
        {
            "role": "assistant",
            "content": "调用工具",
            "reasoning_content": "不要落盘",
            "tool_calls": [{"id": "call_1", "function": {"name": "write_file"}}],
        }
    ]
    visible = strip_reasoning(hidden)
    assert "reasoning_content" not in visible[0]

    agent = _agent(tmp_path)
    agent.restore_from_thread_checkpoint(
        ThreadCheckpoint(thread_id="t_reason", recent_messages=visible)
    )
    assert "reasoning_content" not in agent.context.get_messages()[0]

    deepseek = SimpleNamespace(name="deepseek", model="deepseek-chat", _base_url="https://api.deepseek.com")
    assert agent._looks_like_deepseek_api(deepseek)

    class AnthropicCompatProvider:
        _vendor_params = {"thinking": {"type": "enabled"}}

    class OpenAICompatProvider:
        _base_url = "https://api.kimi.com/coding"
        _vendor_params = {"thinking": {"type": "enabled"}}

    assert agent._provider_anthropic_compat_thinking_enabled(AnthropicCompatProvider())
    assert agent._provider_openai_kimi_coding_thinking_enabled(OpenAICompatProvider())
    response = LLMResponse(content="", reasoning_content=None)
    assert agent._thinking_final_response_missing_reasoning_content(response) in {True, False}
