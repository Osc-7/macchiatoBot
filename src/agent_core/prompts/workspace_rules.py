"""Discover and format standard workspace agent instructions & rules.

Supports industry-standard agent instruction conventions across workspace roots:
- Root instruction files: ``AGENTS.md``, ``CLAUDE.md``
- Rule directories: ``.macchiato/rules/``, ``.cursor/rules/``, ``.agents/rules/``,
  ``.claude/rules/`` (``*.md`` and ``*.mdc``)

Rules with YAML frontmatter ``alwaysApply: true`` (or root ``AGENTS.md`` /
``CLAUDE.md``, or ``.macchiato/rules/*`` without ``globs`` or ``alwaysApply: false``)
are injected inline under strict character budgets. Scoped/conditional rules are
listed as a lightweight index so the agent can ``read_file`` them on demand.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

import yaml

DEFAULT_MAX_RULE_FILE_CHARS = 12_000
DEFAULT_MAX_TOTAL_RULES_CHARS = 24_000

_ROOT_INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md")
_RULE_SUBDIRS = (
    ".macchiato/rules",
    ".cursor/rules",
    ".agents/rules",
    ".claude/rules",
)
_RULE_SUFFIXES = {".md", ".mdc"}
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.DOTALL)


@dataclass(frozen=True)
class WorkspaceRuleEntry:
    path: Path
    display_label: str
    body: str
    always_apply: bool
    description: str = ""
    globs: str = ""


def _parse_frontmatter(raw: str) -> tuple[dict, str]:
    match = _FRONTMATTER_RE.match(raw)
    if not match:
        return {}, raw.strip()
    try:
        meta = yaml.safe_load(match.group(1))
    except Exception:
        meta = None
    body = raw[match.end() :].strip()
    return (meta if isinstance(meta, dict) else {}), body


def _normalize_globs(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v).strip() for v in value if str(v).strip())
    return str(value).strip()


def _should_always_apply(
    meta: dict, *, is_root_file: bool, rel_subdir: str
) -> bool:
    if is_root_file:
        if "alwaysApply" in meta and meta.get("alwaysApply") is False:
            return False
        return True
    if "alwaysApply" in meta:
        val = meta.get("alwaysApply")
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in {"true", "yes", "1"}
    globs = _normalize_globs(meta.get("globs"))
    if globs:
        return False
    # .macchiato/rules without explicit globs/alwaysApply=false default to always-on;
    # .cursor/rules/*.mdc with only description default to agent-requested on-demand.
    if rel_subdir == ".macchiato/rules":
        return True
    if meta.get("description"):
        return False
    return True


def _safe_read_text(path: Path) -> str:
    try:
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def discover_workspace_rules(roots: Iterable[Path]) -> list[WorkspaceRuleEntry]:
    """Scan deduplicated workspace roots and return discovered rules in stable order."""
    entries: list[WorkspaceRuleEntry] = []
    seen_files: set[Path] = set()
    seen_roots: set[Path] = set()

    for raw_root in roots:
        try:
            root = Path(raw_root).expanduser().resolve()
        except OSError:
            continue
        if root in seen_roots or not root.is_dir():
            continue
        seen_roots.add(root)

        # 1. Root instruction files (AGENTS.md, CLAUDE.md)
        for filename in _ROOT_INSTRUCTION_FILES:
            cand = root / filename
            try:
                resolved = cand.resolve()
            except OSError:
                continue
            if resolved in seen_files or not resolved.is_file():
                continue
            raw = _safe_read_text(resolved)
            if not raw:
                continue
            meta, body = _parse_frontmatter(raw)
            if not body:
                continue
            seen_files.add(resolved)
            entries.append(
                WorkspaceRuleEntry(
                    path=resolved,
                    display_label=str(resolved),
                    body=body,
                    always_apply=_should_always_apply(
                        meta, is_root_file=True, rel_subdir=""
                    ),
                    description=str(meta.get("description") or "").strip(),
                    globs=_normalize_globs(meta.get("globs")),
                )
            )

        # 2. Standard rule directories
        for subdir in _RULE_SUBDIRS:
            rule_dir = root / subdir
            if not rule_dir.is_dir():
                continue
            try:
                candidates = sorted(
                    p
                    for p in rule_dir.rglob("*")
                    if p.is_file() and p.suffix.lower() in _RULE_SUFFIXES
                )
            except OSError:
                continue
            for cand in candidates:
                try:
                    resolved = cand.resolve()
                except OSError:
                    continue
                if resolved in seen_files:
                    continue
                raw = _safe_read_text(resolved)
                if not raw:
                    continue
                meta, body = _parse_frontmatter(raw)
                if not body:
                    continue
                seen_files.add(resolved)
                entries.append(
                    WorkspaceRuleEntry(
                        path=resolved,
                        display_label=str(resolved),
                        body=body,
                        always_apply=_should_always_apply(
                            meta, is_root_file=False, rel_subdir=subdir
                        ),
                        description=str(meta.get("description") or "").strip(),
                        globs=_normalize_globs(meta.get("globs")),
                    )
                )

    return entries


def format_workspace_rules_section(
    roots: Iterable[Path],
    *,
    max_file_chars: int = DEFAULT_MAX_RULE_FILE_CHARS,
    max_total_chars: int = DEFAULT_MAX_TOTAL_RULES_CHARS,
) -> str:
    """Render discovered workspace rules into a system prompt section."""
    entries = discover_workspace_rules(roots)
    if not entries:
        return ""

    inline_blocks: list[str] = []
    index_lines: list[str] = []
    used_chars = 0

    for entry in entries:
        if entry.always_apply:
            remaining = max_total_chars - used_chars
            if remaining <= 200:
                desc = f": {entry.description}" if entry.description else ""
                index_lines.append(
                    f"- `{entry.display_label}`{desc} (omitted due to prompt budget; use `read_file` if needed)"
                )
                continue
            budget = min(max_file_chars, remaining)
            text = entry.body
            if len(text) > budget:
                text = (
                    text[:budget].rstrip()
                    + f"\n\n...（已截断，完整规范请用 `read_file` 查看 `{entry.display_label}`）"
                )
            inline_blocks.append(f"## Rule: `{entry.display_label}`\n\n{text}")
            used_chars += len(text)
        else:
            meta_bits: list[str] = []
            if entry.globs:
                meta_bits.append(f"globs: `{entry.globs}`")
            if entry.description:
                meta_bits.append(entry.description)
            suffix = f" — {' | '.join(meta_bits)}" if meta_bits else ""
            index_lines.append(f"- `{entry.display_label}`{suffix}")

    sections: list[str] = []
    if inline_blocks:
        sections.append(
            "# Workspace Rules & Instructions (auto-loaded)\n\n"
            "以下为当前工作区自动加载的 `AGENTS.md` / `CLAUDE.md` 与常驻规则文件，执行任务时必须遵守。\n\n"
            + "\n\n".join(inline_blocks)
        )
    if index_lines:
        sections.append(
            "## Scoped Workspace Rules (load on demand)\n"
            "以下规则按路径/场景生效；涉及对应模块或文件时请先用 `read_file` 阅读：\n"
            + "\n".join(index_lines)
        )
    return "\n\n".join(sections)


def resolve_workspace_rule_roots_for_agent(agent: object) -> list[Path]:
    """Determine candidate local workspace roots for ``agent`` (owner root + active cwd)."""
    roots: list[Path] = []
    config = getattr(agent, "_config", None)
    if config is None:
        return roots
    try:
        from agent_core.agent.session_capabilities import resolve_session_capabilities

        caps = resolve_session_capabilities(
            config,
            source=getattr(agent, "_source", "cli") or "cli",
            user_id=getattr(agent, "_user_id", "root") or "root",
            profile=getattr(agent, "_core_profile", None),
            os_user=getattr(agent, "_os_user", None),
        )
        roots.append(caps.owner_root)
        if caps.initial_cwd != caps.owner_root:
            roots.append(caps.initial_cwd)
        # If the agent has an active working directory inside readable roots, include it too
        # so entering a git repo automatically loads that project's AGENTS.md / rules.
        bash_rt = getattr(agent, "_bash", None) or getattr(agent, "_bash_runtime", None)
        active_cwd_raw = (
            getattr(bash_rt, "current_working_dir", None)
            or getattr(bash_rt, "cwd", None)
            or getattr(getattr(bash_rt, "_config", None), "base_dir", None)
            or getattr(agent, "_working_dir", None)
        )
        if active_cwd_raw:
            try:
                active_cwd = Path(str(active_cwd_raw)).expanduser().resolve()
                allowed = any(
                    active_cwd == r or r in active_cwd.parents
                    for r in caps.readable_roots
                )
                if allowed and active_cwd.is_dir():
                    roots.append(active_cwd)
            except OSError:
                pass
    except Exception:
        return roots
    return roots
