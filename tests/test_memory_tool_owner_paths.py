"""Regression tests for Principal/Thread memory tool path unification.

Guards against the feishu+p_<id> -> m_feishu_<hash> corpus split bug where
AgentCore used Principal.memory_dir / os_user while build_tool_registry(),
MemoryStoreTool, MemorySearchTool, and MemoryUpdateTool fell back to
profile.frontend_id + principal_id.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from agent_core.config import CommandToolsConfig, Config, LLMConfig, MemoryConfig
from agent_core.kernel_interface import CoreProfile
from agent_core.memory.memory_docs import resolve_memory_doc_path
from system.kernel.core_pool import CorePool
from system.tools import build_tool_registry
from system.tools.factory import get_default_tools
from system.tools.file_tools import _redirect_memory_md_if_needed


def _isolated_config(tmp_path: Path) -> Config:
    return Config(
        llm=LLMConfig(api_key="test", model="test"),
        memory=MemoryConfig(
            enabled=True,
            memory_base_dir=str(tmp_path / "memory"),
            qmd_enabled=False,
        ),
        command_tools=CommandToolsConfig(
            enabled=True,
            allow_run=False,
            workspace_isolation_enabled=True,
            bash_os_user_enabled=True,
            bash_os_tenant_user_prefix="m_",
            bash_os_user_home_base_dir=str(tmp_path / "homes"),
        ),
    )


def test_build_tool_registry_and_factory_honor_principal_memory_dir_and_os_user(
    tmp_path: Path,
) -> None:
    cfg = _isolated_config(tmp_path)
    principal_id = "p_b8a9977abbb34c3db6967ffaca40efbc"
    os_user = "m_principal_bf3212b1"
    auth_mem_dir = tmp_path / "homes" / os_user / "data" / "memory"

    # Feishu frontend profile with a Principal owner MUST NOT hash feishu:p_<id>
    profile = CoreProfile.full_from_config(
        cfg, frontend_id="feishu", dialog_window_id=principal_id
    )

    reg = build_tool_registry(
        profile=profile,
        config=cfg,
        memory_owner_id=principal_id,
        memory_source="principal",
        os_user=os_user,
        memory_owner_dir=str(auth_mem_dir),
    )
    store_tool = reg.get("memory_store")
    search_tool = reg.get("memory_search")
    assert store_tool is not None and search_tool is not None
    expected_corpus = (auth_mem_dir / "corpus").resolve()
    assert Path(store_tool._corpus.root).resolve() == expected_corpus
    assert Path(search_tool._corpus.root).resolve() == expected_corpus
    assert "m_feishu_" not in str(store_tool._corpus.root)

    # Without explicit memory_owner_dir, os_user + memory_source="principal" still pins to m_principal_*
    reg_os = build_tool_registry(
        profile=profile,
        config=cfg,
        memory_owner_id=principal_id,
        memory_source="principal",
        os_user=os_user,
    )
    store_os = reg_os.get("memory_store")
    assert store_os is not None
    assert Path(store_os._corpus.root).resolve() == expected_corpus

    # Factory get_default_tools respects os_user & memory_owner_dir too
    factory_tools = {
        t.name: t
        for t in get_default_tools(
            cfg,
            user_id=principal_id,
            source="principal",
            os_user=os_user,
            memory_owner_dir=str(auth_mem_dir),
        )
    }
    assert Path(factory_tools["memory_store"]._corpus.root).resolve() == expected_corpus
    assert Path(factory_tools["memory_search"]._corpus.root).resolve() == expected_corpus


def test_memory_docs_and_file_redirect_honor_owner_dir_and_os_user(
    tmp_path: Path,
) -> None:
    cfg = _isolated_config(tmp_path)
    principal_id = "p_b8a9977abbb34c3db6967ffaca40efbc"
    os_user = "m_principal_bf3212b1"
    auth_mem_dir = tmp_path / "homes" / os_user / "data" / "memory"

    # 1. Explicit memory_owner_dir wins over feishu/principal namespace hashing
    ctx = {
        "source": "principal",
        "user_id": principal_id,
        "os_user": os_user,
        "memory_owner_dir": str(auth_mem_dir),
    }
    doc_path, err = resolve_memory_doc_path("memory", config=cfg, exec_ctx=ctx)
    assert err is None
    assert doc_path == (auth_mem_dir / "long_term" / "MEMORY.md").resolve()

    # 2. Without memory_owner_dir, os_user on principal session still pins to m_principal_*
    ctx_os_only = {
        "source": "feishu",
        "user_id": principal_id,
        "os_user": os_user,
    }
    doc_path2, err2 = resolve_memory_doc_path("memory", config=cfg, exec_ctx=ctx_os_only)
    assert err2 is None
    assert doc_path2 == (auth_mem_dir / "long_term" / "MEMORY.md").resolve()

    # 3. Non-isolated MEMORY.md redirect honors memory_owner_dir too
    cfg_non_iso = Config(
        llm=LLMConfig(api_key="test", model="test"),
        memory=MemoryConfig(
            enabled=True,
            memory_base_dir=str(tmp_path / "memory"),
            qmd_enabled=False,
        ),
        command_tools=CommandToolsConfig(
            enabled=True,
            allow_run=False,
            workspace_isolation_enabled=False,
            bash_os_user_enabled=False,
        ),
    )
    redirected = _redirect_memory_md_if_needed("MEMORY.md", ctx, cfg_non_iso)
    assert Path(redirected).resolve() == (auth_mem_dir / "long_term" / "MEMORY.md").resolve()


@pytest.mark.asyncio
async def test_core_pool_load_and_hot_update_keep_memory_tools_aligned_with_agent(
    tmp_path: Path,
) -> None:
    cfg = _isolated_config(tmp_path)
    principal_id = "p_b8a9977abbb34c3db6967ffaca40efbc"
    os_user = "m_principal_bf3212b1"
    auth_mem_dir = tmp_path / "homes" / os_user / "data" / "memory"
    auth_mem_dir.mkdir(parents=True, exist_ok=True)
    expected_corpus = (auth_mem_dir / "corpus").resolve()

    pool = CorePool(config=cfg)
    sid = f"thread:{principal_id}:t_main"
    feishu_profile = CoreProfile.full_from_config(
        cfg, frontend_id="feishu", dialog_window_id=principal_id
    )

    with patch.object(pool, "_principal_memory_dir", return_value=auth_mem_dir):
        agent = await pool.acquire(
            sid,
            source="feishu",
            user_id=principal_id,
            profile=feishu_profile,
            os_user=os_user,
            memory_owner_dir=str(auth_mem_dir),
        )
        try:
            assert agent._memory_corpus is not None
            assert Path(agent._memory_corpus.root).resolve() == expected_corpus
            store_tool = agent._tool_registry.get("memory_store")
            search_tool = agent._tool_registry.get("memory_search")
            assert store_tool is not None and search_tool is not None
            assert Path(store_tool._corpus.root).resolve() == expected_corpus
            assert Path(search_tool._corpus.root).resolve() == expected_corpus

            # Force a hot profile rebuild (e.g. switching channel + toggling deny_tools)
            cli_profile = CoreProfile.full_from_config(
                cfg, frontend_id="cli", dialog_window_id=principal_id
            )
            cli_profile.deny_tools = ["nonexistent_dummy_tool"]
            await pool.acquire(
                sid,
                source="cli",
                user_id=principal_id,
                profile=cli_profile,
                os_user=os_user,
            )
            store_after = agent._tool_registry.get("memory_store")
            search_after = agent._tool_registry.get("memory_search")
            assert store_after is not None and search_after is not None
            assert Path(store_after._corpus.root).resolve() == expected_corpus
            assert Path(search_after._corpus.root).resolve() == expected_corpus
        finally:
            await pool.evict(sid, shutdown=True)
