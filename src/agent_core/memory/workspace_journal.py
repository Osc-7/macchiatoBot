"""Workspace ``.macchiato/journal/*.md`` search across local and remote workspaces.

Routes journal search to whichever machine the session's workspace currently
points to:
- Local mode: scans ``<workspace_root>/.macchiato/journal/*.md`` on daemon host.
- Remote mode (``macchiato-remote`` active): executes a bounded, read-only scan
  on the remote worker's active workspace ``.macchiato/journal/*.md``.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
from pathlib import Path
from typing import Any, List

logger = logging.getLogger(__name__)

_MAX_JOURNAL_FILES = 60
_MAX_JOURNAL_FILE_BYTES = 65_536
_SNIPPET_CHARS = 180


def _extract_snippet(text: str, terms: list[str], max_chars: int = _SNIPPET_CHARS) -> str:
    flat = " ".join(text.split())
    if not flat:
        return ""
    lower = flat.lower()
    best_pos = -1
    for term in terms:
        t = term.lower()
        if not t:
            continue
        idx = lower.find(t)
        if idx != -1 and (best_pos == -1 or idx < best_pos):
            best_pos = idx
    if best_pos == -1:
        return flat[:max_chars] + ("…" if len(flat) > max_chars else "")
    start = max(0, best_pos - max_chars // 3)
    end = min(len(flat), start + max_chars)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(flat) else ""
    return f"{prefix}{flat[start:end].strip()}{suffix}"


def search_local_journal_roots(
    roots: list[Path],
    terms: list[str],
    *,
    top_n: int = 3,
) -> List[dict[str, Any]]:
    """Search ``.macchiato/journal/*.md`` under local workspace ``roots``."""
    clean_terms = [t.strip() for t in terms if t and t.strip()]
    if not clean_terms or top_n <= 0:
        return []

    seen_files: set[Path] = set()
    scored: list[tuple[int, str, Path, str]] = []

    for root in roots:
        try:
            root_resolved = root.resolve()
            journal_dir = (root_resolved / ".macchiato" / "journal").resolve()
            if not journal_dir.is_dir():
                continue
            # Prevent symlink escape outside workspace root
            if journal_dir != root_resolved and root_resolved not in journal_dir.parents:
                continue
        except OSError:
            continue

        try:
            md_files = sorted(
                (p for p in journal_dir.iterdir() if p.suffix.lower() == ".md"),
                key=lambda p: p.name,
                reverse=True,
            )[:_MAX_JOURNAL_FILES]
        except OSError:
            continue

        for md_file in md_files:
            try:
                if md_file.is_symlink():
                    continue
                resolved = md_file.resolve()
                if resolved in seen_files or journal_dir not in resolved.parents:
                    continue
                st = resolved.stat()
                if st.st_size <= 0 or st.st_size > _MAX_JOURNAL_FILE_BYTES:
                    continue
                seen_files.add(resolved)
                text = resolved.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue

            lower = text.lower()
            matched = [t for t in clean_terms if t.lower() in lower]
            if not matched:
                continue
            snippet = _extract_snippet(text, matched)
            if snippet:
                scored.append((len(matched), resolved.name, resolved, snippet))

    # Sort by match count desc, then filename (YYYY-MM-DD.md) desc
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    hits: List[dict[str, Any]] = []
    for _score, name, resolved, snippet in scored[:top_n]:
        hits.append(
            {
                "dedup_key": f"journal:local:{resolved}",
                "path": f".macchiato/journal/{name}",
                "snippet": snippet,
                "source": "journal",
            }
        )
    return hits


def _build_remote_journal_scan_command(terms: list[str], top_n: int) -> str:
    payload_json = json.dumps(
        {
            "terms": [t for t in terms if t][:16],
            "top_n": max(1, int(top_n)),
            "max_files": _MAX_JOURNAL_FILES,
            "max_bytes": _MAX_JOURNAL_FILE_BYTES,
            "snip_chars": _SNIPPET_CHARS,
        },
        ensure_ascii=False,
    )
    py_code = "\n".join(
        [
            "import json, pathlib",
            f"cfg = json.loads({json.dumps(payload_json)})",
            "terms = [str(t).strip() for t in cfg['terms'] if str(t).strip()]",
            "jdir = pathlib.Path('.macchiato/journal')",
            "scored = []",
            "if terms and jdir.is_dir():",
            "    files = sorted((p for p in jdir.iterdir() if p.suffix.lower() == '.md' and not p.is_symlink()), key=lambda p: p.name, reverse=True)[:cfg['max_files']]",
            "    for f in files:",
            "        try:",
            "            st = f.stat()",
            "            if st.st_size <= 0 or st.st_size > cfg['max_bytes']:",
            "                continue",
            "            txt = f.read_text(encoding='utf-8', errors='replace')",
            "        except OSError:",
            "            continue",
            "        low = txt.lower()",
            "        m = [t for t in terms if t.lower() in low]",
            "        if not m:",
            "            continue",
            "        flat = ' '.join(txt.split())",
            "        fl = flat.lower()",
            "        pos = min((fl.find(t.lower()) for t in m if fl.find(t.lower()) != -1), default=0)",
            "        sc = cfg['snip_chars']",
            "        s = max(0, pos - sc // 3)",
            "        e = min(len(flat), s + sc)",
            "        snip = ('…' if s > 0 else '') + flat[s:e].strip() + ('…' if e < len(flat) else '')",
            "        scored.append((len(m), f.name, snip))",
            "scored.sort(key=lambda x: (x[0], x[1]), reverse=True)",
            "out = [{'name': name, 'snippet': snip} for _, name, snip in scored[:cfg['top_n']]]",
            "print(json.dumps(out, ensure_ascii=False))",
        ]
    )
    return "python3 -c " + shlex.quote(py_code)


async def search_workspace_journal_for_agent(
    agent: Any,
    terms: list[str],
    *,
    top_n: int = 2,
    remote_timeout_seconds: float = 4.0,
) -> List[dict[str, Any]]:
    """Search ``.macchiato/journal/*.md`` on whichever workspace ``agent`` currently uses."""
    clean_terms = [t.strip() for t in terms if t and t.strip()]
    if not clean_terms or top_n <= 0 or agent is None:
        return []

    session_id = str(getattr(agent, "_session_id", "") or "").strip()
    remote_state = None
    if session_id:
        try:
            from agent_core.remote.workspace_state import get_remote_workspace_state

            remote_state = get_remote_workspace_state(session_id)
        except Exception:
            remote_state = None

    if remote_state is not None:
        login = str(getattr(remote_state, "login", "") or "").strip()
        if not login:
            return []
        try:
            from agent_core.remote.worker_registry import get_remote_worker_registry

            cmd = _build_remote_journal_scan_command(clean_terms, top_n=top_n)
            res = await get_remote_worker_registry().execute_command(
                login=login,
                session_id=session_id,
                command=cmd,
                timeout_seconds=remote_timeout_seconds,
                wait_for_completion=True,
                output_limit=64 * 1024,
            )
            if getattr(res, "error", None) or int(getattr(res, "exit_code", 1) or 0) != 0:
                return []
            stdout = str(getattr(res, "stdout", "") or "").strip()
            if not stdout:
                return []
            # Parse last JSON line in stdout
            last_line = stdout.splitlines()[-1].strip()
            parsed = json.loads(last_line)
            if not isinstance(parsed, list):
                return []
            out: List[dict[str, Any]] = []
            for item in parsed[:top_n]:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                snippet = str(item.get("snippet") or "").strip()
                if not name or not snippet:
                    continue
                out.append(
                    {
                        "dedup_key": f"journal:remote:{login}:{name}",
                        "path": f"[{login}] .macchiato/journal/{name}",
                        "snippet": snippet,
                        "source": "journal",
                    }
                )
            return out
        except Exception as exc:
            logger.debug(
                "workspace_journal: remote scan skipped session=%s login=%s: %s",
                session_id,
                login,
                exc,
            )
            return []

    # Local workspace mode on daemon
    roots: list[Path] = []
    try:
        from agent_core.prompts.workspace_rules import (
            resolve_workspace_rule_roots_for_agent,
        )

        roots.extend(resolve_workspace_rule_roots_for_agent(agent))
    except Exception:
        pass

    os_user = str(getattr(agent, "_os_user", "") or "").strip()
    if os_user:
        cand = Path(f"/home/{os_user}")
        if cand.is_dir() and cand not in roots:
            roots.append(cand)
    elif not roots:
        wd = getattr(agent, "_working_dir", None)
        if wd and Path(str(wd)).is_dir():
            roots.append(Path(str(wd)))
        elif os.geteuid() != 0:
            roots.append(Path.home())

    return search_local_journal_roots(roots, clean_terms, top_n=top_n)
