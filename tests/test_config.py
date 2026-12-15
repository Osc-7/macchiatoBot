"""严格配置包（agent_core.config）单元测试。"""

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from agent_core.config import (
    AgentConfig,
    AutomationJobConfig,
    CanvasIntegrationConfig,
    CommandToolsConfig,
    Config,
    FeishuConfig,
    FileToolsConfig,
    LLMConfig,
    MCPConfig,
    MCPServerConfig,
    MemoryConfig,
    PlanningConfig,
    PlanningWeightsConfig,
    ProviderEntry,
    ShuiyuanConfig,
    TimeConfig,
    ToolsConfig,
    find_config_file,
    get_config,
    load_config,
    persist_runtime_provider,
    reset_config,
    resolve_runtime_providers_path,
)
from agent_core.kernel_interface.profile import CoreProfile


def _llm(
    *,
    api_key: str = "test-key",
    model: str = "test-model",
    base_url: str = "https://api.openai.com/v1",
    **extra,
) -> LLMConfig:
    return LLMConfig(
        providers={
            "default": ProviderEntry(
                base_url=base_url,
                api_key=api_key,
                model=model,
            )
        },
        active="default",
        **extra,
    )


_MINIMAL_YAML = """
llm:
  active: default
  providers:
    default:
      base_url: "https://api.openai.com/v1"
      api_key: "minimal-key"
      model: "minimal-model"
"""


@pytest.fixture(autouse=True)
def reset_global_config():
    reset_config()
    yield
    reset_config()


class TestConfigModels:
    def test_llm_config_defaults(self):
        cfg = _llm()
        entry = cfg.providers["default"]
        assert entry.api_key == "test-key"
        assert entry.model == "test-model"
        assert entry.base_url == "https://api.openai.com/v1"
        assert entry.vendor_params == {}
        assert entry.capabilities.parallel_tool_calls is True
        assert entry.capabilities.context_window is None
        assert cfg.temperature == 0.7
        assert cfg.max_tokens == 8192
        assert cfg.request_timeout_seconds == 300.0
        assert cfg.stream is False

    def test_llm_config_requires_non_empty_providers(self):
        with pytest.raises(ValidationError):
            LLMConfig()
        with pytest.raises(ValidationError):
            LLMConfig(providers={})

    def test_llm_config_forbids_legacy_top_level_fields(self):
        with pytest.raises(ValidationError):
            LLMConfig(api_key="test-key", model="test-model")  # type: ignore[call-arg]

    def test_time_config_defaults(self):
        cfg = TimeConfig()
        assert cfg.timezone == "Asia/Shanghai"
        with pytest.raises(ValidationError):
            TimeConfig(sleep_start="23:00")  # type: ignore[call-arg]

    def test_frontend_ipc_timeout_is_single_agent_field(self):
        assert AgentConfig().frontend_ipc_timeout_seconds == 1800.0
        with pytest.raises(ValidationError):
            FeishuConfig(automation_ipc_timeout_seconds=1)  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            ShuiyuanConfig(automation_ipc_timeout_seconds=1)  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            ShuiyuanConfig(user_api_key="k")  # type: ignore[call-arg]

    def test_removed_top_level_and_legacy_fields_are_rejected(self):
        with pytest.raises(ValidationError):
            Config(llm=_llm(), multimodal={"enabled": True})  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            MemoryConfig(idle_timeout_minutes=30)  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            MCPConfig(inject_builtin_schedule_mcp=True)  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            LLMConfig(providers={"d": {"base_url": "x", "model": "m"}}, provider_include=["a.yaml"])  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            CommandToolsConfig(allow_run=True)  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            FileToolsConfig(allow_write=True)  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            PlanningConfig(timezone="UTC")  # type: ignore[call-arg]

    def test_planning_config_defaults(self):
        planning = PlanningConfig()
        assert planning.lookahead_days == 7
        assert planning.min_block_minutes == 30
        assert planning.working_hours == []
        assert isinstance(planning.weights, PlanningWeightsConfig)

    def test_canvas_config_defaults(self):
        canvas = CanvasIntegrationConfig()
        assert canvas.enabled is False
        assert canvas.api_key is None
        assert canvas.base_url == "https://oc.sjtu.edu.cn/api/v1"
        assert canvas.default_days_ahead == 60
        assert canvas.include_submitted is False

    def test_agent_config_defaults_and_turn_timeout(self):
        cfg = AgentConfig()
        assert cfg.max_iterations == 300
        assert cfg.session_expired_seconds == 14400
        assert cfg.subagent_max_iterations == 100
        assert cfg.working_set_size == 30
        assert cfg.turn_timeout_seconds == 3600.0
        with pytest.raises(ValidationError):
            AgentConfig(enable_debug=True)  # type: ignore[call-arg]

    def test_tools_config_defaults(self):
        cfg = ToolsConfig()
        assert cfg.core_tools == [
            "search_tools",
            "call_tool",
            "bash",
            "request_permission",
            "ask_user",
        ]
        assert "read_file" in cfg.pinned_tools
        assert "list_scheduled_jobs" in cfg.pinned_tools
        assert "delete_scheduled_job" in cfg.pinned_tools
        assert "switch_workspace" in cfg.pinned_tools
        assert cfg.templates["default"].exposure == "pinned"
        assert "shuiyuan_browse_topic" in cfg.templates["shuiyuan"].extra

    def test_shuiyuan_profile_is_full_mode(self):
        profile = CoreProfile.for_shuiyuan(dialog_window_id="alice")
        assert profile.mode == "full"
        assert profile.allowed_tools is None
        assert profile.frontend_id == "shuiyuan"
        assert profile.allow_workspace_switch is False
        assert profile.is_tool_allowed("switch_workspace") is False
        assert profile.dialog_window_id == "alice"

    def test_full_config_and_defaults(self):
        cfg = Config(llm=_llm(), time=TimeConfig(), agent=AgentConfig())
        assert cfg.llm.providers["default"].api_key == "test-key"
        assert cfg.time.timezone == "Asia/Shanghai"
        assert cfg.agent.max_iterations == 300
        assert cfg.canvas.enabled is False
        assert cfg.file_tools.enabled is True
        assert cfg.file_tools.read_only is False
        assert cfg.command_tools.enabled is True
        assert cfg.command_tools.agent_wake_inject_enabled is True
        assert cfg.mcp.enabled is False
        assert cfg.planning.working_hours == []

    def test_command_tools_config_defaults(self):
        ct = CommandToolsConfig()
        assert ct.base_dir == "."
        assert ct.default_timeout_seconds == 30.0
        assert ct.max_timeout_seconds == 300.0
        assert ct.default_output_limit == 12000
        assert ct.max_output_limit == 200000
        assert ct.workspace_base_dir == "./data/workspace"
        assert ct.workspace_isolation_enabled is True
        assert ct.workspace_admin_memory_owners == []
        assert ct.bash_extra_write_roots == []
        assert ct.bash_real_home_path_suffixes == []
        assert ct.acl_base_dir == "./data/acl"
        assert ct.agent_wake_inject_enabled is True
        with pytest.raises(ValidationError):
            CommandToolsConfig(bash_os_admin_system_users={"cli:root": "u"})  # type: ignore[call-arg]

    def test_mcp_server_and_config(self):
        mcp = MCPConfig()
        assert mcp.enabled is False
        assert mcp.call_timeout_seconds == 30
        assert mcp.servers == []

        server = MCPServerConfig(
            name="demo",
            command="python",
            args=["-m", "demo_server"],
        )
        assert server.transport == "stdio"
        assert server.enabled is True

        with pytest.raises(ValidationError):
            MCPServerConfig(name="bad", transport="streamable-http", url="https://x")  # type: ignore[arg-type]

    def test_automation_job_strict_core_mode_and_run_at_one_shot(self):
        job = AutomationJobConfig(
            name="once_job",
            description="ping",
            run_at="2026-12-31T23:59:00",
            core_mode="background",
        )
        assert job.one_shot is True

        with pytest.raises(ValidationError):
            AutomationJobConfig(name="bad_mode", description="x", core_mode="cron")  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            AutomationJobConfig(name="bad_alias", description="x", interval_time=10)  # type: ignore[call-arg]


class TestLoadConfig:
    def test_load_valid_config_preserves_default_tool_templates(self, tmp_path):
        config_content = """
llm:
  active: doubao
  temperature: 0.5
  max_tokens: 2048
  providers:
    doubao:
      base_url: "https://ark.cn-beijing.volces.com/api/v3"
      api_key: "test-api-key"
      model: "ep-20250117123456"

time:
  timezone: "Asia/Shanghai"

agent:
  max_iterations: 5
  turn_timeout_seconds: 1200

planning:
  lookahead_days: 7
  min_block_minutes: 30
  working_hours:
    - weekday: 1
      start: "09:00"
      end: "18:00"
"""
        config_file = tmp_path / "config.yaml"
        config_file.write_text(config_content, encoding="utf-8")

        cfg = load_config(config_file)
        assert cfg.llm.providers["doubao"].api_key == "test-api-key"
        assert cfg.llm.providers["doubao"].model == "ep-20250117123456"
        assert cfg.llm.temperature == 0.5
        assert cfg.agent.max_iterations == 5
        assert cfg.agent.turn_timeout_seconds == 1200
        assert cfg.planning.working_hours[0].start == "09:00"
        # Regression: omitting tools.templates in YAML must keep default templates
        assert {"default", "shuiyuan", "cron"} <= set(cfg.tools.templates.keys())

    @pytest.mark.parametrize(
        "extra_yaml",
        [
            "storage:\n  type: json\n",
            "ui:\n  show_draft: summary\n",
            "user:\n  name: alice\n",
            "agent:\n  tool_mode: kernel\n",
            "agent:\n  enable_debug: true\n",
            "feishu:\n  domain: feishu\n",
            "shuiyuan:\n  db_path: ./data/x.db\n",
            "memory:\n  short_term_k: 5\n",
            "logging:\n  enable_session_log: true\n",
            "error_reporting:\n  fallback_reply_enabled: true\n",
        ],
    )
    def test_load_rejects_removed_or_unknown_keys(self, tmp_path, extra_yaml):
        config_file = tmp_path / "config.yaml"
        config_file.write_text(_MINIMAL_YAML + "\n" + extra_yaml, encoding="utf-8")
        with pytest.raises(ValidationError):
            load_config(config_file)

    def test_load_ignores_legacy_openai_env_vars_without_crashing(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("OPENAI_API_KEY", "should-not-inject-top-level")
        monkeypatch.setenv("OPENAI_MODEL", "gpt-4o")
        config_file = tmp_path / "config.yaml"
        config_file.write_text(_MINIMAL_YAML, encoding="utf-8")

        cfg = load_config(config_file)
        assert cfg.llm.providers["default"].api_key == "minimal-key"
        assert cfg.llm.providers["default"].model == "minimal-model"

    def test_load_nonexistent_and_empty_file(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            load_config(Path("/nonexistent/config.yaml"))

        empty = tmp_path / "empty.yaml"
        empty.write_text("", encoding="utf-8")
        with pytest.raises(ValueError, match="配置文件为空"):
            load_config(empty)

    def test_canvas_and_mcp_env_overrides(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CANVAS_API_KEY", "env-canvas-key")
        monkeypatch.setenv("DEMO_MCP_TOKEN", "secret-tok")
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            _MINIMAL_YAML + """
canvas:
  enabled: true
  api_key: "file-canvas-key"
mcp:
  enabled: true
  servers:
    - name: demo
      url: "https://example.test/mcp"
      headers:
        Authorization: "Bearer ${env:DEMO_MCP_TOKEN}"
""",
            encoding="utf-8",
        )
        cfg = load_config(config_file)
        assert cfg.canvas.api_key == "env-canvas-key"
        assert cfg.mcp.servers[0].headers["Authorization"] == "Bearer secret-tok"

    def test_config_example_yaml_minimal_loads_cleanly(self):
        repo_root = Path(__file__).resolve().parents[1]
        example_path = repo_root / "config" / "config.example.yaml"
        cfg = load_config(example_path)
        assert cfg.llm.providers
        assert cfg.llm.active in cfg.llm.providers
        assert cfg.feishu.enabled is False
        assert cfg.shuiyuan.enabled is False
        assert cfg.canvas.enabled is False

    def test_config_full_example_yaml_strict_schema_sync(self):
        repo_root = Path(__file__).resolve().parents[1]
        example_path = repo_root / "config" / "config.full.example.yaml"
        raw = yaml.safe_load(example_path.read_text(encoding="utf-8"))
        assert isinstance(raw, dict)
        expected_sections = set(Config.model_fields.keys())
        missing = expected_sections - set(raw.keys())
        extra = set(raw.keys()) - expected_sections
        assert (
            not missing
        ), f"config.full.example.yaml missing top-level sections: {missing}"
        assert (
            not extra
        ), f"config.full.example.yaml has unknown top-level sections: {extra}"
        cfg = load_config(example_path)
        assert cfg.llm.providers


class TestProvidersMapAndFragments:
    def test_providers_map_and_active(self, tmp_path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            """
llm:
  active: "deepseek"
  vision_provider: "qwen3vl"
  providers:
    deepseek:
      base_url: "https://example.com/v1"
      api_key: "a"
      model: "deepseek-chat"
      capabilities:
        vision: false
    qwen3vl:
      base_url: "https://example.com/v1"
      api_key: "b"
      model: "qwen"
      capabilities:
        vision: true
""",
            encoding="utf-8",
        )
        cfg = load_config(config_file)
        assert set(cfg.llm.providers.keys()) == {"deepseek", "qwen3vl"}
        assert cfg.llm.providers["qwen3vl"].capabilities.vision is True
        assert cfg.llm.active == "deepseek"
        assert cfg.llm.vision_provider == "qwen3vl"

    def test_provider_pricing_table_keeps_currency_metadata(self, tmp_path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            """
llm:
  active: "deepseek"
  providers:
    deepseek:
      base_url: "https://example.com/v1"
      api_key: "a"
      model: "deepseek-v4-flash"
      pricing:
        currency: "USD"
        cny_per_currency_unit: 7.25
        input_cache_hit_per_million: 0.028
        input_cache_miss_per_million: 0.14
        output_per_million: 0.28
    qwen:
      base_url: "https://example.com/v1"
      api_key: "b"
      model: "qwen3.5-plus"
      pricing:
        currency: "CNY"
        tiers:
          - input_token_limit: 128000
            input_per_million: 0.8
            output_per_million: 4.8
""",
            encoding="utf-8",
        )
        cfg = load_config(config_file)
        ds = cfg.llm.providers["deepseek"].pricing
        assert ds is not None
        assert ds.currency == "USD"
        assert ds.cny_per_currency_unit == 7.25
        qwen = cfg.llm.providers["qwen"].pricing
        assert qwen is not None
        assert qwen.tiers[0].input_token_limit == 128000

    def test_provider_env_var_expansion(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SJTU_API_KEY", "env-sjtu-key")
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            """
llm:
  providers:
    sjtu:
      base_url: "https://models.sjtu.edu.cn/v1"
      api_key: "${SJTU_API_KEY}"
      model: "deepseek-chat"
""",
            encoding="utf-8",
        )
        cfg = load_config(config_file)
        assert cfg.llm.providers["sjtu"].api_key == "env-sjtu-key"

    def test_provider_fragment_with_top_level_providers_key(self, tmp_path):
        (tmp_path / "wrap.yaml").write_text(
            "providers:\n  wrapped:\n    base_url: https://w/v1\n    api_key: w\n    model: mw\n",
            encoding="utf-8",
        )
        main = tmp_path / "config.yaml"
        prov_dir = tmp_path / "prov.d"
        prov_dir.mkdir()
        (tmp_path / "wrap.yaml").rename(prov_dir / "wrap.yaml")
        main.write_text(
            "llm:\n  providers_dir: prov.d\n",
            encoding="utf-8",
        )
        cfg = load_config(main)
        assert cfg.llm.providers["wrapped"].model == "mw"


class TestGlobalAndFindConfig:
    def test_get_and_reset_config_singleton(self, tmp_path, monkeypatch):
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir()
        (cfg_dir / "config.yaml").write_text(_MINIMAL_YAML, encoding="utf-8")
        monkeypatch.chdir(tmp_path)

        c1 = get_config()
        c2 = get_config()
        assert c1 is c2
        reset_config()
        c3 = get_config()
        assert c3 is not c1
        assert c3.llm.providers["default"].api_key == "minimal-key"

    def test_find_config_ignores_legacy_root_config_yaml(self, tmp_path, monkeypatch):
        import agent_core.config as config_module

        (tmp_path / "config.yaml").write_text(_MINIMAL_YAML, encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("MACCHIATO_CONFIG", raising=False)
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty_xdg"))
        fake_file = str(tmp_path / "fake_location" / "config.py")
        monkeypatch.setattr(config_module, "__file__", fake_file)

        with pytest.raises(FileNotFoundError, match="未找到主配置文件"):
            find_config_file()

    def test_find_in_cwd_config_dir(self, tmp_path, monkeypatch):
        nested = tmp_path / "config"
        nested.mkdir()
        cfg_file = nested / "config.yaml"
        cfg_file.write_text(_MINIMAL_YAML, encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("MACCHIATO_CONFIG", raising=False)
        assert find_config_file() == cfg_file

    def test_find_config_via_env_override_and_xdg(self, tmp_path, monkeypatch):
        import agent_core.config as config_module

        # 1. MACCHIATO_CONFIG takes highest priority
        custom = tmp_path / "custom.yaml"
        custom.write_text(_MINIMAL_YAML, encoding="utf-8")
        monkeypatch.setenv("MACCHIATO_CONFIG", str(custom))
        assert find_config_file() == custom

        monkeypatch.setenv("MACCHIATO_CONFIG", str(tmp_path / "missing.yaml"))
        with pytest.raises(FileNotFoundError, match="MACCHIATO_CONFIG"):
            find_config_file()

        # 2. Falls back to $XDG_CONFIG_HOME/macchiato/config.yaml
        monkeypatch.delenv("MACCHIATO_CONFIG", raising=False)
        xdg_dir = tmp_path / "xdg"
        xdg_cfg = xdg_dir / "macchiato" / "config.yaml"
        xdg_cfg.parent.mkdir(parents=True)
        xdg_cfg.write_text(_MINIMAL_YAML, encoding="utf-8")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(
            config_module, "__file__", str(tmp_path / "fake_location" / "config.py")
        )
        assert find_config_file() == xdg_cfg

    def test_dotenv_precedence_config_adjacent_wins_and_stops_at_first(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.delenv("TEST_PREC_KEY", raising=False)
        monkeypatch.delenv("TEST_BLEED_KEY", raising=False)

        # Config lives in /srv_dir/config/config.yaml with /srv_dir/.env
        srv_dir = tmp_path / "srv"
        (srv_dir / "config").mkdir(parents=True)
        cfg_file = srv_dir / "config" / "config.yaml"
        cfg_file.write_text(
            "llm:\n  active: p\n  providers:\n    p:\n"
            '      base_url: "https://example.test/v1"\n'
            '      api_key: "${TEST_PREC_KEY}"\n'
            '      model: "m"\n',
            encoding="utf-8",
        )
        (srv_dir / ".env").write_text(
            "TEST_PREC_KEY=from-config-root\n", encoding="utf-8"
        )

        # Separate cwd with a conflicting .env and an extra key that must not bleed
        work_dir = tmp_path / "work"
        work_dir.mkdir()
        (work_dir / ".env").write_text(
            "TEST_PREC_KEY=from-cwd\nTEST_BLEED_KEY=should-not-load\n",
            encoding="utf-8",
        )

        monkeypatch.chdir(work_dir)
        monkeypatch.setenv("MACCHIATO_CONFIG", str(cfg_file))
        try:
            cfg = load_config()
            assert cfg.llm.providers["p"].api_key == "from-config-root"
            assert "TEST_BLEED_KEY" not in __import__("os").environ
        finally:
            monkeypatch.delenv("TEST_PREC_KEY", raising=False)
            monkeypatch.delenv("TEST_BLEED_KEY", raising=False)

    def test_dotenv_for_xdg_config_never_loads_parent_xdg_dir_env(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.delenv("XDG_PARENT_LEAK", raising=False)
        xdg_dir = tmp_path / "xdg"
        app_dir = xdg_dir / "macchiato"
        app_dir.mkdir(parents=True)
        # Put a stray .env in ~/.config/.env (parent of macchiato/)
        (xdg_dir / ".env").write_text("XDG_PARENT_LEAK=leaked\n", encoding="utf-8")
        cfg_file = app_dir / "config.yaml"
        cfg_file.write_text(
            "llm:\n  active: p\n  providers:\n    p:\n"
            '      base_url: "https://example.test/v1"\n'
            '      api_key: "${XDG_PARENT_LEAK}"\n'
            '      model: "m"\n',
            encoding="utf-8",
        )
        empty_cwd = tmp_path / "empty_cwd"
        empty_cwd.mkdir()
        monkeypatch.chdir(empty_cwd)
        try:
            cfg = load_config(cfg_file)
            assert cfg.llm.providers["p"].api_key == "${XDG_PARENT_LEAK}"
        finally:
            monkeypatch.delenv("XDG_PARENT_LEAK", raising=False)


class TestRuntimeProviderRegistration:
    def test_persist_runtime_provider_merges_entries(self, tmp_path, monkeypatch):
        cfg_dir = tmp_path / "config"
        prov_dir = cfg_dir / "llm" / "providers.d"
        prov_dir.mkdir(parents=True)
        (prov_dir / "base.yaml").write_text(
            "base:\n  base_url: https://base/v1\n  api_key: kb\n  model: mb\n",
            encoding="utf-8",
        )
        main = cfg_dir / "config.yaml"
        main.write_text("llm:\n  providers_dir: llm/providers.d\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        cfg = load_config(main)
        monkeypatch.setattr("agent_core.config.get_config", lambda: cfg)

        path = resolve_runtime_providers_path(main)
        assert path.name == "_runtime.yaml"
        assert path.parent == prov_dir.resolve()

        persist_runtime_provider(
            "first",
            {"base_url": "https://a/v1", "api_key": "k", "model": "ma"},
            config_path=main,
        )
        persist_runtime_provider(
            "second",
            {"base_url": "https://b/v1", "api_key": "k", "model": "mb"},
            config_path=main,
        )
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert set(loaded.keys()) == {"first", "second"}
        assert loaded["second"]["model"] == "mb"
