"""Discover and format standard workspace agent instructions & rules.

Supports industry-standard agent instruction conventions across workspace roots:
- Root instruction files: ``AGENTS.md``, ``CLAUDE.md``
- Rule directories: ``.macchiato/rules/``, ``.cursor/rules/``, ``.agents/rules/``,
  ``.claude/rules/`` (``*.md`` and ``*.mdc``)

Rules with YAML frontmatter ``alwaysApply: true`` (or root ``AGENTS.md`` /
``CLAUDE.md``, or ``.macchiato/rules/*`` without ``globs`` or ``alwaysApply: false``)
are injected inline under strict character budgets. Scoped/conditional rules are
listed as a lightweight index so the agent can ``read_file`` them on demand.

Security: Because the daemon may run with elevated privileges (e.g. root), every
candidate directory and rule file is strictly verified to stay within its
workspace root without symlink escapes, and reads are strictly byte-bounded.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

import yaml

DEFAULT_MAX_RULE_FILE_CHARS = 12_000
DEFAULT_MAX_TOTAL_RULES_CHARS = 24_000
DEFAULT_MAX_RULE_READ_BYTES = 65_536
DEFAULT_MAX_INDEX_ENTRIES = 64
DEFAULT_MAX_INDEX_CHARS = 8_000
DEFAULT_MAX_RULE_FILES_PER_ROOT = 128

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
    if not isinstance(meta, dict):
        # Do not strip markdown horizontal rules when YAML frontmatter is not a dict.
        return {}, raw.strip()
    body = raw[match.end() :].strip()
    return meta, body


def _normalize_globs(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v).strip() for v in value if str(v).strip())
    return str(value).strip()


def _parse_always_apply_flag(val: object) -> Optional[bool]:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        norm = val.strip().lower()
        if norm in {"true", "yes", "1"}:
            return True
        if norm in {"false", "no", "0"}:
            return False
    return None


def _should_always_apply(
    meta: dict, *, is_root_file: bool, rel_subdir: str
) -> bool:
    if "alwaysApply" in meta:
        parsed = _parse_always_apply_flag(meta.get("alwaysApply"))
        if parsed is not None:
            return parsed
    if is_root_file:
        return True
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


def _is_within_root(target: Path, root: Path) -> bool:
    try:
        target.relative_to(root)
        return True
    except ValueError:
        return False


def _resolve_contained_path(candidate: Path, root: Path) -> Optional[Path]:
    """Resolve ``candidate`` only if it and every intermediate component stay inside ``root``."""
    try:
        rel = candidate.relative_to(root)
    except ValueError:
        return None
    cur = root
    for part in rel.parts:
        cur = cur / part
        try:
            if cur.is_symlink():
                target_resolved = cur.resolve()
                if not _is_within_root(target_resolved, root):
                    return None
        except OSError:
            return None
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if not _is_within_root(resolved, root):
        return None
    return resolved


def _safe_read_text(
    path: Path, *, max_bytes: int = DEFAULT_MAX_RULE_READ_BYTES
) -> str:
    """Safely read a regular file up to ``max_bytes`` without following symlinks on open."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return ""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return ""
        chunks: list[bytes] = []
        remaining = max(1, int(max_bytes))
        while remaining > 0:
            chunk = os.read(fd, min(8192, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        return data.decode("utf-8", errors="replace").strip()
    except OSError:
        return ""
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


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
        root_count = 0

        # 1. Root instruction files (AGENTS.md, CLAUDE.md)
        for filename in _ROOT_INSTRUCTION_FILES:
            cand = root / filename
            resolved = _resolve_contained_path(cand, root)
            if resolved is None or resolved in seen_files or not resolved.is_file():
                continue
            raw = _safe_read_text(resolved)
            if not raw:
                continue
            meta, body = _parse_frontmatter(raw)
            if not body:
                continue
            seen_files.add(resolved)
            root_count += 1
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
            resolved_dir = _resolve_contained_path(rule_dir, root)
            if resolved_dir is None or not resolved_dir.is_dir():
                continue
            candidates: list[Path] = []
            try:
                for dirpath, dirnames, filenames in os.walk(
                    resolved_dir, topdown=True, followlinks=False
                ):
                    dir_p = Path(dirpath)
                    # Prune symlinked subdirectories so os.walk never escapes root
                    dirnames[:] = sorted(
                        d
                        for d in dirnames
                        if not (dir_p / d).is_symlink()
                    )
                    for fname in sorted(filenames):
                        p = dir_p / fname
                        if p.suffix.lower() in _RULE_SUFFIXES:
                            candidates.append(p)
                            if len(candidates) >= DEFAULT_MAX_RULE_FILES_PER_ROOT:
                                break
                    if len(candidates) >= DEFAULT_MAX_RULE_FILES_PER_ROOT:
                        break
            except OSError:
                continue
            for cand in sorted(candidates):
                if root_count >= DEFAULT_MAX_RULE_FILES_PER_ROOT:
                    break
                resolved = _resolve_contained_path(cand, root)
                if resolved is None or resolved in seen_files or not resolved.is_file():
                    continue
                raw = _safe_read_text(resolved)
                if not raw:
                    continue
                meta, body = _parse_frontmatter(raw)
                if not body:
                    continue
                seen_files.add(resolved)
                root_count += 1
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
    max_index_entries: int = DEFAULT_MAX_INDEX_ENTRIES,
    max_index_chars: int = DEFAULT_MAX_INDEX_CHARS,
) -> str:
    """Format discovered workspace rules into a system prompt section (or empty string)."""
    entries = discover_workspace_rules(roots)
    if not entries:
        return ""

    inline_blocks: list[str] = []
    index_lines: list[str] = []
    used_chars = 0
    used_index_chars = 0

    for entry in entries:
        if entry.always_apply:
            body = entry.body
            if len(body) > max_file_chars:
                body = (
                    body[:max_file_chars].rstrip()
                    + "\n\n... [已截断，完整内容请用 read_file 查看]"
                )
            remaining = max_total_chars - used_chars
            if remaining <= 200:
                if len(index_lines) < max_index_entries:
                    line = f"- `{entry.display_label}` (omitted due to prompt budget; inspect with `read_file`)"
                    if used_index_chars + len(line) <= max_index_chars:
                        index_lines.append(line)
                        used_index_chars += len(line)
                continue
            if len(body) > remaining:
                body = (
                    body[:remaining].rstrip()
                    + "\n\n... [已截断，完整内容请用 read_file 查看]"
                )
            header = f"## Rule: `{entry.display_label}`"
            if entry.description:
                header += f"\n> {entry.description[:200]}"
            block = f"{header}\n\n{body}"
            inline_blocks.append(block)
            used_chars += len(block)
        else:
            if len(index_lines) >= max_index_entries:
                continue
            meta_bits: list[str] = []
            if entry.description:
                meta_bits.append(entry.description[:200])
            if entry.globs:
                meta_bits.append(f"globs: `{entry.globs[:200]}`")
            detail = f" — {' | '.join(meta_bits)}" if meta_bits else ""
            line = f"- `{entry.display_label}`{detail}"
            if used_index_chars + len(line) <= max_index_chars:
                index_lines.append(line)
                used_index_chars += len(line)

    if not inline_blocks and not index_lines:
        return ""

    parts: list[str] = [
        "# Workspace Rules & Instructions (auto-loaded)",
        "Follow these project/workspace rules carefully when working in the corresponding directories.",
    ]
    if inline_blocks:
        parts.append("\n\n".join(inline_blocks))
    if index_lines:
        parts.append(
            "## Scoped Workspace Rules (load on demand)\n"
            + "Read these with `read_file` when working on matching files or topics:\n"
            + "\n".join(index_lines)
        )
    return "\n\n".join(parts)


def resolve_workspace_rule_roots_for_agent(agent: object) -> list[Path]:
    """Return candidate workspace directories for rule discovery on ``agent``.

    Skips local host workspace rules when remote workspace mode is active so
    host instructions do not override or leak into a remote workspace session.
    """
    config = getattr(agent, "_config", None)
    if config is None:
        return []
    session_id = str(getattr(agent, "_session_id", "") or "").strip()
    if session_id:
        try:
            from agent_core.remote.workspace_state import is_remote_workspace_active

            if is_remote_workspace_active(session_id):
                return []
        except Exception:
            pass

    from agent_core.agent.session_capabilities import resolve_session_capabilities

    try:
        caps = resolve_session_capabilities(
            config,
            source=str(getattr(agent, "_source", "") or "cli"),
            user_id=str(getattr(agent, "_user_id", "") or "root"),
            profile=getattr(agent, "_core_profile", None),
            os_user=getattr(agent, "_os_user", None),
        )
    except Exception:
        return []

    roots: list[Path] = []
    # Current active bash working directory first (if inside readable roots)
    bash_rt = getattr(agent, "_bash", None) or getattr(agent, "_bash_runtime", None)
    raw_cwd = (
        (
            getattr(bash_rt, "current_working_dir", None)
            or getattr(bash_rt, "cwd", None)
        )
        if bash_rt is not None
        else None
    ) or getattr(agent, "_working_dir", None)
    if raw_cwd:
        try:
            active_cwd = Path(str(raw_cwd)).expanduser().resolve()
            if active_cwd.is_dir() and any(
                active_cwd == rr or rr in active_cwd.parents
                for rr in caps.readable_roots
            ):
                roots.append(active_cwd)
        except OSError:
            pass

    if caps.initial_cwd.is_dir():
        roots.append(caps.initial_cwd)
    if caps.can_access_project_root and caps.project_root.is_dir():
        roots.append(caps.project_root)
    return roots
