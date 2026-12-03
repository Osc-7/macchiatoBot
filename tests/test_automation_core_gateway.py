"""AutomationCoreGateway tests."""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_core.interfaces import (
    AgentHooks,
    AgentRunInput,
    AgentRunResult,
    InjectMessageCommand,
)
from system.automation import AutomationCoreGateway, SessionCutPolicy
from system.kernel import CorePool


def _make_mock_scheduler(
    *,
    default_result: AgentRunResult | None = None,
    results_by_session: dict[str, AgentRunResult] | None = None,
    pool_sessions: list[str] | None = None,
    pool_entries: dict[str, MagicMock] | None = None,
):
    """创建 mock KernelScheduler，用于 Gateway 测试。"""
    results_by_session = results_by_session or {}
    default_result = default_result or AgentRunResult(output_text="ok")
    pool_sessions = list(pool_sessions or [])
    pool_entries = pool_entries or {}
    preferred_llm_by_session: dict[str, str] = {}

    def _get_pref(sid: str):
        return preferred_llm_by_session.get((sid or "").strip())

    def _set_pref(session_id: str, name: str) -> None:
        preferred_llm_by_session[(session_id or "").strip()] = (name or "").strip()

    def _clear_pref(session_id: str) -> None:
        preferred_llm_by_session.pop((session_id or "").strip(), None)

    async def _submit(request):
        sid = getattr(request, "session_id", "thread:p_test:t_main")

        class Handle:
            request_id = getattr(request, "request_id", "mock-req-id")
            session_id = sid

            def __await__(self):
                return _wait_result(self).__await__()

        return Handle()

    async def _wait_result(handle):
        sid = getattr(handle, "session_id", "thread:p_test:t_main")
        return results_by_session.get(sid, default_result)

    mock_pool = MagicMock(spec=CorePool)
    mock_pool.list_sessions = MagicMock(side_effect=lambda: list(pool_sessions))
    mock_pool.has_session = MagicMock(side_effect=lambda s: s in pool_sessions)
    mock_pool.evict = AsyncMock()
    mock_pool.get_entry = MagicMock(
        side_effect=lambda sid: pool_entries.get(sid)
    )
    mock_pool.get_session_preferred_llm_provider = MagicMock(side_effect=_get_pref)
    mock_pool.set_session_preferred_llm_provider = MagicMock(side_effect=_set_pref)
    mock_pool.clear_session_preferred_llm_provider = MagicMock(side_effect=_clear_pref)

    mock_scheduler = MagicMock()
    mock_scheduler.submit = AsyncMock(side_effect=_submit)
    mock_scheduler.wait_result = AsyncMock(side_effect=_wait_result)
    mock_scheduler.core_pool = mock_pool
    mock_scheduler.subscribe_out = MagicMock(return_value="mock-sub-id")
    mock_scheduler.unsubscribe_out = MagicMock()
    mock_scheduler._preferred_llm_by_session = preferred_llm_by_session

    return mock_scheduler


def _make_gateway(
    tmp_path,
    core=None,
    *,
    kernel_scheduler=None,
    session_id: str = "thread:p_test:t_main",
    **kwargs,
):
    _ = tmp_path
    if kernel_scheduler is None:
        kernel_scheduler = _make_mock_scheduler(
            default_result=AgentRunResult(output_text="ok")
        )
    return AutomationCoreGateway(
        core,
        kernel_scheduler=kernel_scheduler,
        session_id=session_id,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_gateway_dispatches_run_turn_via_scheduler(tmp_path):
    result_ok = AgentRunResult(output_text="ok")
    scheduler = _make_mock_scheduler(default_result=result_ok)

    gateway = _make_gateway(tmp_path, kernel_scheduler=scheduler)
    result = await gateway.run_turn(AgentRunInput(text="hello"), hooks=AgentHooks())

    assert result.output_text == "ok"
    scheduler.submit.assert_awaited_once()
    scheduler.wait_result.assert_awaited_once()


@pytest.mark.asyncio
async def test_gateway_expire_flow_calls_evict(tmp_path):
    scheduler = _make_mock_scheduler()
    gateway = _make_gateway(
        tmp_path,
        kernel_scheduler=scheduler,
        policy=SessionCutPolicy(idle_timeout_minutes=0, daily_cutoff_hour=4),
    )
    changed = await gateway.expire_session_if_needed(reason="idle_timeout")

    assert changed is True
    scheduler.core_pool.evict.assert_awaited_once_with(
        "thread:p_test:t_main", release_remote=True
    )


@pytest.mark.asyncio
async def test_gateway_expire_session_calls_evict(tmp_path):
    scheduler = _make_mock_scheduler()
    gateway = _make_gateway(tmp_path, kernel_scheduler=scheduler)
    await gateway.expire_session(reason="manual")

    scheduler.core_pool.evict.assert_awaited_once_with(
        "thread:p_test:t_main", release_remote=True
    )


@pytest.mark.asyncio
async def test_gateway_expired_session_not_repeated_until_activity(tmp_path):
    scheduler = _make_mock_scheduler()
    gateway = _make_gateway(
        tmp_path,
        kernel_scheduler=scheduler,
        policy=SessionCutPolicy(idle_timeout_minutes=0, daily_cutoff_hour=4),
    )
    changed_1 = await gateway.expire_session_if_needed(reason="idle")
    changed_2 = await gateway.expire_session_if_needed(reason="idle")
    assert changed_1 is True
    assert changed_2 is False

    await gateway.mark_activity("thread:p_test:t_main")
    changed_3 = await gateway.expire_session_if_needed(reason="idle")
    assert changed_3 is True
    await gateway.close()


@pytest.mark.asyncio
async def test_gateway_should_expire_uses_last_activity_timestamp(tmp_path):
    scheduler = _make_mock_scheduler()
    gateway = _make_gateway(
        tmp_path,
        kernel_scheduler=scheduler,
        policy=SessionCutPolicy(idle_timeout_minutes=30, daily_cutoff_hour=4),
    )
    gateway._last_activity["thread:p_test:t_stale"] = datetime.now() - timedelta(minutes=120)
    assert await gateway.should_expire_session("thread:p_test:t_stale") is True
    assert await gateway.should_expire_session("thread:p_test:t_unknown") is False
    await gateway.close()


@pytest.mark.asyncio
async def test_gateway_inject_message_submits_to_scheduler(tmp_path):
    result_ok = AgentRunResult(output_text="ok")
    scheduler = _make_mock_scheduler(default_result=result_ok)

    gateway = _make_gateway(tmp_path, kernel_scheduler=scheduler)
    result = await gateway.inject_message(
        command=InjectMessageCommand(
            session_id="thread:p_u1:t_1",
            input=AgentRunInput(
                text="hello",
                metadata={"from_input": "1", "trace_id": "input"},
            ),
            metadata={"from_command": "2", "trace_id": "command"},
        ),
        hooks=AgentHooks(),
    )

    assert result.output_text == "ok"
    call = scheduler.submit.await_args
    req = call[0][0]
    assert req.session_id == "thread:p_u1:t_1"
    assert req.text == "hello"


@pytest.mark.asyncio
async def test_gateway_switch_session_routes_to_new_target(tmp_path):
    scheduler = _make_mock_scheduler(
        results_by_session={
            "thread:p_test:t_main": AgentRunResult(output_text="default"),
            "thread:p_test:t_work": AgentRunResult(output_text="new"),
        },
        pool_sessions=["thread:p_test:t_main"],
    )
    gateway = _make_gateway(tmp_path, kernel_scheduler=scheduler)
    created = await gateway.switch_session("thread:p_test:t_work")
    result = await gateway.run_turn(AgentRunInput(text="hello"), hooks=AgentHooks())

    assert created is True
    assert result.output_text == "new"
    assert "thread:p_test:t_main" in await gateway.list_sessions()


@pytest.mark.asyncio
async def test_gateway_inject_message_uses_target_session(tmp_path):
    scheduler = _make_mock_scheduler(
        results_by_session={
            "thread:p_test:t_main": AgentRunResult(output_text="default"),
            "thread:p_other:t_1": AgentRunResult(output_text="other"),
        }
    )
    gateway = _make_gateway(tmp_path, kernel_scheduler=scheduler)
    inject_result = await gateway.inject_message(
        InjectMessageCommand(
            session_id="thread:p_other:t_1", input=AgentRunInput(text="push")
        ),
        hooks=AgentHooks(),
    )
    result = await gateway.run_turn(AgentRunInput(text="local"), hooks=AgentHooks())

    assert gateway.active_session_id == "thread:p_test:t_main"
    assert inject_result.output_text == "other"
    assert result.output_text == "default"
    assert scheduler.submit.await_count == 2


@pytest.mark.asyncio
async def test_gateway_close_does_not_close_optional_fallback_core(tmp_path):
    scheduler = _make_mock_scheduler()
    core_default = AsyncMock()
    core_default.close = AsyncMock()

    gateway = _make_gateway(tmp_path, core_default, kernel_scheduler=scheduler)
    await gateway.close()

    core_default.close.assert_not_awaited()


def test_switch_model_without_live_core_stores_preference_in_pool(tmp_path, monkeypatch):
    """无 live Core 时 switch_model 写入 CorePool，并返回与配置一致的信息。"""
    from agent_core.config import CapabilitiesModel, Config, LLMConfig, ProviderEntry

    minimal = Config(
        llm=LLMConfig(
            api_key="k",
            model="m",
            providers={
                "p_a": ProviderEntry(
                    base_url="https://a/v1",
                    api_key="k",
                    model="ma",
                    capabilities=CapabilitiesModel(vision=False),
                ),
                "p_b": ProviderEntry(
                    base_url="https://b/v1",
                    api_key="k",
                    model="mb",
                    capabilities=CapabilitiesModel(vision=True),
                ),
            },
            active="p_a",
            vision_provider="p_b",
        ),
    )
    monkeypatch.setattr("agent_core.config.get_config", lambda: minimal)

    scheduler = _make_mock_scheduler(pool_entries={})
    scheduler.core_pool.get_live_entry = MagicMock(return_value=None)

    gateway = _make_gateway(tmp_path, kernel_scheduler=scheduler)
    info = gateway.switch_model("p_b", session_id="thread:p_test:t_main")
    assert scheduler._preferred_llm_by_session.get("thread:p_test:t_main") == "p_b"
    assert info.get("name") == "p_b"
    assert info.get("api_model") == "mb"


def test_list_models_fallback_reflects_pool_preferred_without_live_core(
    tmp_path, monkeypatch
):
    """未物化 Core 时，list_models 的 is_active 应跟随池内预选主模型。"""
    from agent_core.config import CapabilitiesModel, Config, LLMConfig, ProviderEntry

    minimal = Config(
        llm=LLMConfig(
            api_key="k",
            model="m",
            providers={
                "p_a": ProviderEntry(
                    base_url="https://a/v1",
                    api_key="k",
                    model="ma",
                    capabilities=CapabilitiesModel(vision=False),
                ),
                "p_b": ProviderEntry(
                    base_url="https://b/v1",
                    api_key="k",
                    model="mb",
                    capabilities=CapabilitiesModel(vision=True),
                ),
            },
            active="p_a",
            vision_provider="p_b",
        ),
    )
    monkeypatch.setattr("agent_core.config.get_config", lambda: minimal)

    scheduler = _make_mock_scheduler(pool_entries={})
    scheduler.core_pool.get_live_entry = MagicMock(return_value=None)
    gateway = _make_gateway(tmp_path, kernel_scheduler=scheduler)
    gateway.switch_model("p_b", session_id="thread:p_test:t_main")
    models = gateway.list_models(session_id="thread:p_test:t_main")
    by_name = {m["name"]: m for m in models}
    assert by_name["p_b"]["is_active"] is True
    assert by_name["p_a"]["is_active"] is False


def test_list_models_fallback_when_core_not_in_pool(tmp_path, monkeypatch):
    """首次对话前 core_pool 可能尚无 entry，/model 仍应列出全局 llm.providers。"""
    from agent_core.config import CapabilitiesModel, Config, LLMConfig, ProviderEntry

    minimal = Config(
        llm=LLMConfig(
            api_key="k",
            model="m",
            providers={
                "only_p": ProviderEntry(
                    base_url="https://example.com/v1",
                    api_key="k",
                    model="m-id",
                    label="L",
                    capabilities=CapabilitiesModel(
                        vision=True,
                        function_calling=True,
                        reasoning_content=False,
                    ),
                )
            },
            active="only_p",
            vision_provider="only_p",
        ),
    )
    monkeypatch.setattr("agent_core.config.get_config", lambda: minimal)

    scheduler = _make_mock_scheduler(pool_entries={})
    gateway = _make_gateway(tmp_path, kernel_scheduler=scheduler)
    models = gateway.list_models(session_id="thread:p_test:t_main")
    assert len(models) == 1
    assert models[0]["name"] == "only_p"
    assert models[0]["api_model"] == "m-id"
    assert models[0]["is_active"] is True
    assert models[0]["is_vision_provider"] is True


def test_register_model_updates_global_config_and_list(tmp_path, monkeypatch):
    """register_model 应写入全局 providers 并出现在 list_models。"""
    from agent_core.config import CapabilitiesModel, Config, LLMConfig, ProviderEntry

    minimal = Config(
        llm=LLMConfig(
            api_key="k",
            model="m",
            providers={
                "p_a": ProviderEntry(
                    base_url="https://a/v1",
                    api_key="k",
                    model="ma",
                    capabilities=CapabilitiesModel(vision=False),
                ),
            },
            active="p_a",
        ),
    )
    monkeypatch.setattr("agent_core.config.get_config", lambda: minimal)

    scheduler = _make_mock_scheduler(pool_entries={})
    gateway = _make_gateway(tmp_path, kernel_scheduler=scheduler)

    with monkeypatch.context() as m:
        m.setattr(
            "agent_core.config.persist_runtime_provider",
            lambda *a, **k: tmp_path / "_runtime.yaml",
        )
        info = gateway.register_model(
            "glm52",
            {
                "base_url": "https://glm/v1",
                "api_key": "k-glm",
                "model": "glm-5.2",
                "label": "GLM 5.2",
            },
            persist=True,
            session_id="thread:p_test:t_main",
        )

    assert info["name"] == "glm52"
    assert info["api_model"] == "glm-5.2"
    assert "glm52" in minimal.llm.providers
    models = gateway.list_models(session_id="thread:p_test:t_main")
    assert any(m["name"] == "glm52" for m in models)


def _minimal_llm_config():
    from agent_core.config import CapabilitiesModel, Config, LLMConfig, ProviderEntry

    return Config(
        llm=LLMConfig(
            providers={
                "p_a": ProviderEntry(
                    base_url="https://a/v1",
                    api_key="k",
                    model="ma",
                    capabilities=CapabilitiesModel(vision=False),
                ),
            },
            active="p_a",
        ),
    )


def test_model_add_help_and_inline_register_with_switch(tmp_path, monkeypatch):
    """/model add 全文由 gateway 解析：help 返回帮助；--switch 注册后切换当前会话。"""
    from agent_core.llm.catalog import reset_model_catalog

    reset_model_catalog()
    minimal = _minimal_llm_config()
    monkeypatch.setattr("agent_core.config.get_config", lambda: minimal)
    monkeypatch.setattr(
        "agent_core.config.persist_runtime_provider",
        lambda *a, **k: tmp_path / "_runtime.yaml",
    )
    scheduler = _make_mock_scheduler(pool_entries={})
    gateway = _make_gateway(tmp_path, kernel_scheduler=scheduler)

    helped = gateway.model_add("add help", session_id="thread:p_test:t_main")
    assert "/model add" in helped["help"]
    assert helped["registered"] == []

    out = gateway.model_add(
        'add glm52 -u https://glm/v1 -k k -m glm-5.2 --label "GLM 5.2" --switch --no-persist',
        session_id="thread:p_test:t_main",
    )
    assert out["persisted"] is False
    assert [r["name"] for r in out["registered"]] == ["glm52"]
    assert out["registered"][0]["persisted"] is False
    assert out["switched"]["name"] == "glm52"
    assert "glm52" in minimal.llm.providers
    assert scheduler._preferred_llm_by_session["thread:p_test:t_main"] == "glm52"

    with pytest.raises(ValueError):
        gateway.model_add("add glm52 -u https://glm/v1 -m glm-5.2 --no-persist")


def test_reload_models_delegates_to_catalog(tmp_path, monkeypatch):
    from agent_core.llm import catalog as catalog_mod

    minimal = _minimal_llm_config()
    monkeypatch.setattr("agent_core.config.get_config", lambda: minimal)
    calls = {}

    class FakeCatalog:
        def reload_from_disk(self, *, config=None, config_path=None):
            calls["config"] = config
            return {"generation": 7, "added": ["x"], "removed": [], "changed": []}

    monkeypatch.setattr(catalog_mod, "get_model_catalog", lambda: FakeCatalog())
    gateway = _make_gateway(tmp_path, kernel_scheduler=_make_mock_scheduler())
    result = gateway.reload_models()
    assert result["generation"] == 7
    assert calls["config"] is minimal


@pytest.mark.asyncio
async def test_remote_workspace_use_rejects_shuiyuan(tmp_path, monkeypatch):
    opened = {"n": 0}

    async def _open(**kwargs):
        opened["n"] += 1
        return MagicMock(resolved_path="/srv/work", device_label="box")

    registry = MagicMock()
    registry.open_workspace = AsyncMock(side_effect=_open)
    monkeypatch.setattr(
        "agent_core.remote.worker_registry.get_remote_worker_registry",
        lambda: registry,
    )
    gateway = _make_gateway(
        tmp_path,
        session_id="shuiyuan:alice",
        source="shuiyuan",
    )
    with pytest.raises(ValueError, match="无权切换工作区"):
        await gateway.remote_workspace_use(
            session_id="shuiyuan:alice",
            login="work",
            requested_path="/srv/work",
        )
    assert opened["n"] == 0


def test_remote_workspace_status_reports_worker_online(tmp_path, monkeypatch):
    """/remote-status 附带 worker_online：绑定可跨重启持久化，在线态以 WS 连接为准。"""
    from agent_core.remote.workspace_state import (
        activate_remote_workspace,
        clear_remote_workspace_state,
    )

    clear_remote_workspace_state()
    gateway = _make_gateway(tmp_path, kernel_scheduler=_make_mock_scheduler())

    out = gateway.remote_workspace_status()
    assert out == {
        "active": False,
        "worker_online": None,
        "state": None,
        "connected_workers": [],
    }

    activate_remote_workspace(
        session_id="thread:p_test:t_main",
        login="laptop",
        requested_path="~/P",
        ttl_seconds=None,
    )
    online = {"laptop"}
    monkeypatch.setattr(
        "agent_core.remote.worker_registry.get_remote_worker_registry",
        lambda: MagicMock(is_connected=lambda login: login in online),
    )
    out = gateway.remote_workspace_status()
    assert out["active"] is True
    assert out["worker_online"] is True
    assert out["state"]["worker_online"] is True

    online.clear()
    out = gateway.remote_workspace_status()
    assert out["worker_online"] is False
    assert out["state"]["login"] == "laptop"
    clear_remote_workspace_state()
