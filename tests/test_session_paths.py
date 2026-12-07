"""session_paths：主进程 ~ 与会话工作区对齐。"""

from pathlib import Path

import pytest

from agent_core.config import CommandToolsConfig, Config, LLMConfig, ProviderEntry
from agent_core.agent.session_paths import (
    expand_user_path_str_for_session,
    session_home_path,
)
from agent_core.kernel_interface.profile import CoreProfile


@pytest.fixture
def isolated_config(tmp_path) -> Config:
    return Config(
        llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="k", model="m")}, active="default"),
        command_tools=CommandToolsConfig(
            base_dir=str(tmp_path),
            workspace_base_dir=str(tmp_path / "ws"),
            workspace_isolation_enabled=True,
        ),
    )


def test_tilde_maps_to_user_cell_when_isolated(isolated_config: Config, tmp_path) -> None:
    ctx = {"source": "feishu", "user_id": "u1", "bash_workspace_admin": False}
    out = expand_user_path_str_for_session(
        "~/.agents/foo.txt", isolated_config, exec_ctx=ctx
    )
    assert ".agents" in out and "feishu" in out and "u1" in out
    assert Path(out).is_absolute()


def test_tilde_uses_os_home_when_no_isolation(tmp_path) -> None:
    cfg = Config(
        llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="k", model="m")}, active="default"),
        command_tools=CommandToolsConfig(
            base_dir=str(tmp_path),
            workspace_isolation_enabled=False,
        ),
    )
    out = expand_user_path_str_for_session("~/x", cfg, exec_ctx={"source": "cli", "user_id": "root"})
    assert Path(out).resolve() == (Path.home() / "x").resolve()


def test_admin_session_home_uses_own_logic_linux_home(tmp_path) -> None:
    cfg = Config(
        llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="k", model="m")}, active="default"),
        command_tools=CommandToolsConfig(
            base_dir=str(tmp_path),
            workspace_base_dir=str(tmp_path / "ws"),
            workspace_isolation_enabled=True,
            bash_os_user_enabled=True,
            bash_os_user_home_base_dir=str(tmp_path / "homes"),
        ),
    )
    home = session_home_path(
        cfg,
        source="cli",
        user_id="root",
        profile=CoreProfile(bash_workspace_admin=True),
    )
    assert home == (tmp_path / "homes" / "m_cli_root").resolve()
