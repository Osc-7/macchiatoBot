"""Tests for standard workspace agent instruction & rule discovery/injection."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from agent_core.agent.prompt_builder import build_agent_system_prompt
from agent_core.config import CommandToolsConfig, Config, LLMConfig, MemoryConfig, ProviderEntry
from agent_core.kernel_interface import CoreProfile
from agent_core.prompts.workspace_rules import (
    discover_workspace_rules,
    format_workspace_rules_section,
)


def test_discover_root_instructions_and_rule_dirs(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("# Agent Guide\nFollow strict tests.", encoding="utf-8")
    (tmp_path / "CLAUDE.md").write_text("# Claude Guide\nKeep diffs minimal.", encoding="utf-8")

    mac_rules = tmp_path / ".macchiato" / "rules"
    mac_rules.mkdir(parents=True)
    (mac_rules / "always.md").write_text("Always use uv run.", encoding="utf-8")
    (mac_rules / "scoped.md").write_text(
        "---\nglobs: 'src/frontend/**'\ndescription: Frontend styling\n---\nKeep UI thin.",
        encoding="utf-8",
    )

    cursor_rules = tmp_path / ".cursor" / "rules"
    cursor_rules.mkdir(parents=True)
    (cursor_rules / "global.mdc").write_text(
        "---\nalwaysApply: true\ndescription: Global cursor rule\n---\nNo dead code.",
        encoding="utf-8",
    )
    (cursor_rules / "ondemand.mdc").write_text(
        "---\ndescription: Database migration guide\n---\nUse WAL mode.",
        encoding="utf-8",
    )

    claude_rules = tmp_path / ".claude" / "rules"
    claude_rules.mkdir(parents=True)
    (claude_rules / "style.md").write_text("Prefer dataclasses.", encoding="utf-8")

    entries = discover_workspace_rules([tmp_path, tmp_path])  # duplicate root deduped
    by_name = {e.path.name: e for e in entries}

    assert set(by_name) == {
        "AGENTS.md",
        "CLAUDE.md",
        "always.md",
        "scoped.md",
        "global.mdc",
        "ondemand.mdc",
        "style.md",
    }
    assert by_name["AGENTS.md"].always_apply is True
    assert by_name["CLAUDE.md"].always_apply is True
    assert by_name["always.md"].always_apply is True
    assert by_name["scoped.md"].always_apply is False
    assert by_name["scoped.md"].globs == "src/frontend/**"
    assert by_name["global.mdc"].always_apply is True
    assert by_name["ondemand.mdc"].always_apply is False
    assert by_name["style.md"].always_apply is True


def test_format_workspace_rules_inline_vs_index_and_budget(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("A" * 500, encoding="utf-8")
    (tmp_path / "CLAUDE.md").write_text("B" * 500, encoding="utf-8")
    rule_dir = tmp_path / ".cursor" / "rules"
    rule_dir.mkdir(parents=True)
    (rule_dir / "db.mdc").write_text(
        "---\nglobs: '*.sql'\ndescription: SQL conventions\n---\nAlways parameterize.",
        encoding="utf-8",
    )

    section = format_workspace_rules_section(
        [tmp_path], max_file_chars=300, max_total_chars=450
    )
    assert "# Workspace Rules & Instructions (auto-loaded)" in section
    assert "已截断" in section
    # Second always-on file overflows total budget -> falls back to on-demand index
    assert "CLAUDE.md" in section
    assert "omitted due to prompt budget" in section
    # Scoped rule appears in index, not inline body
    assert "## Scoped Workspace Rules (load on demand)" in section
    assert "SQL conventions" in section
    assert "Always parameterize." not in section


class _StubRegistry:
    def __init__(self, tools: list[str]) -> None:
        self._tools = list(tools)

    def has(self, name: str) -> bool:
        return name in self._tools

    def list_tools(self) -> list[str]:
        return list(self._tools)

    def __len__(self) -> int:
        return len(self._tools)


def _make_stub_agent(tmp_path: Path, *, mode: str = "full", has_tools: bool = True):
    cfg = Config(
        llm=LLMConfig(providers={"default": ProviderEntry(base_url="https://api.openai.com/v1", api_key="test", model="test")}, active="default"),
        command_tools=CommandToolsConfig(
            workspace_isolation_enabled=True,
            workspace_base_dir=str(tmp_path / "ws"),
            workspace_admin_memory_owners=[],
            bash_os_user_enabled=False,
        ),
        memory=MemoryConfig(enabled=False),
    )
    tool_registry = _StubRegistry(["read_file"] if has_tools else [])
    profile = CoreProfile(mode=mode, frontend_id="cli", dialog_window_id="u1")
    return SimpleNamespace(
        _config=cfg,
        _source="cli",
        _user_id="u1",
        _os_user=None,
        _core_profile=profile,
        _tool_registry=tool_registry,
        _memory_enabled=False,
        _bash=None,
        _working_dir=None,
        _long_term_memory=None,
        _content_memory=None,
        _session_id="cli:u1",
    )


def test_prompt_builder_injects_workspace_rules_in_full_mode_only(
    tmp_path: Path, monkeypatch
) -> None:
    agent = _make_stub_agent(tmp_path, mode="full")
    ws_root = tmp_path / "ws" / "cli" / "u1"
    ws_root.mkdir(parents=True)
    (ws_root / "AGENTS.md").write_text("MUST_FOLLOW_WORKSPACE_RULE_XYZ", encoding="utf-8")

    prompt_full = build_agent_system_prompt(agent)
    assert "MUST_FOLLOW_WORKSPACE_RULE_XYZ" in prompt_full
    assert "每次工具调用都必须填写 purpose" in prompt_full

    agent_bg = _make_stub_agent(tmp_path, mode="background", has_tools=False)
    prompt_bg = build_agent_system_prompt(agent_bg)
    assert "MUST_FOLLOW_WORKSPACE_RULE_XYZ" not in prompt_bg
    assert "每次工具调用都必须填写 purpose" not in prompt_bg

    monkeypatch.setattr(
        "agent_core.agent.prompt_builder.get_remote_workspace_state",
        lambda _sid: SimpleNamespace(worker_id="w1"),
    )
    monkeypatch.setattr(
        "agent_core.agent.prompt_builder.get_remote_workspace_skills_index",
        lambda _sid: "",
    )
    prompt_remote = build_agent_system_prompt(agent)
    assert "MUST_FOLLOW_WORKSPACE_RULE_XYZ" not in prompt_remote


def test_prompt_builder_loads_active_bash_cwd_rules_when_readable(tmp_path: Path) -> None:
    agent = _make_stub_agent(tmp_path, mode="full")
    ws_root = tmp_path / "ws" / "cli" / "u1"
    project = ws_root / "my_repo"
    project.mkdir(parents=True)
    (project / "AGENTS.md").write_text("PROJECT_SPECIFIC_RULE_ABC", encoding="utf-8")
    agent._bash = SimpleNamespace(current_working_dir=str(project))

    prompt = build_agent_system_prompt(agent)
    assert "PROJECT_SPECIFIC_RULE_ABC" in prompt
