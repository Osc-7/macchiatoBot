"""Principal/Space-scoped shared working memory (LIVE_STATE).

Bridges the 0–4h gap between raw per-Thread events in ``threads.db`` and slow
``recent_topic`` / ``MEMORY.md`` updates, while keeping ``system_prompt`` 100%
static so KV prefix caches are never invalidated mid-conversation.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from .write_lock import atomic_write_text, memory_write_lock, owner_lock_path

if TYPE_CHECKING:
    from agent_core.thread.models import LiveStateItem
    from agent_core.thread.store import ThreadStore

_TRANSIENT_BLOCK_RE = re.compile(
    r"<(?:shared-state|shared-state-update|main-thread-context|memory-recall)\b[^>]*>.*?"
    r"</(?:shared-state|shared-state-update|main-thread-context|memory-recall)>\s*",
    re.DOTALL,
)
_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)

_STATUS_BADGES = {
    "active": "进行中",
    "resolved": "已确认/完结",
    "invalidated": "已失效/取消",
}

LIVE_STATE_SYSTEM_PROMPT = """你是一个后台「跨会话共享状态板 (LIVE_STATE)」增量整理器。
你的职责是读取同一用户新增的一段对话记录，对比当前状态板，输出严格的 JSON 补丁，使该用户的所有并行会话与定时任务都能看到最新事实。

规则：
1. **只提炼跨会话有价值的事实与状态变化**：
   - 已敲定/改期/取消的日程、会议时间与平台号（必须保留明确日期如 YYYY-MM-DD 与时间）；
   - 待办事项的新增、推进或完成；
   - 重要技术结论、配置经验、已确认的方案决策。
2. **忽略噪声**：纯寒暄、单次工具报错排查的中间尝试过程、一次性问答，不要写入状态板；若本段对话没有任何值得跨会话同步的变化，直接输出 `{"ops": []}`。
3. **防止旧记忆反杀（关键）**：
   - 当状态板上已有某事项（或对话中刚把某件“待定/待回信/待办”的事敲定或取消），**不要用 remove 删除**，而是用相同的 `key` 执行 `upsert`，把 `status` 设为 `"resolved"` 或 `"invalidated"`，并在 `summary` 中写明最新结论（例如：“Chenfeng 会议已排定 2026-12-04 08:30–09:00，无需再起草回信”），以便覆盖尚未同步的旧长期记忆。
   - 仅当某条记录完全是误记或彻底过时无参考价值时才用 `"op": "remove"`。
4. **格式要求**：
   - 只输出合法 JSON 对象，不要附加任何解释文字：
     `{"ops": [{"op": "upsert", "key": "snake_case_id", "category": "schedule|todo|project|decision|fact", "status": "active|resolved|invalidated", "summary": "单行精炼结论(<=180字)", "ttl_hours": 72}, {"op": "remove", "key": "old_id"}]}`
   - `key` 使用简短稳定的英文小写下划线标识（若更新已有条目，必须复用其原有 `key`）。
"""


def strip_transient_context_blocks(text: str) -> str:
    """Remove transient ``<shared-state*>`` / ``<main-thread-context>`` / ``<memory-recall>`` blocks."""
    if not text or "<" not in text:
        return text
    cleaned = _TRANSIENT_BLOCK_RE.sub("", text)
    return cleaned.strip()


def build_main_thread_seed_preface(
    store: "ThreadStore",
    thread_id: str,
    *,
    tz_name: str = "Asia/Shanghai",
    max_chars: int = 1200,
    max_recent_messages: int = 6,
) -> str:
    """Build a one-shot ``<main-thread-context>`` seed block for Turn 1 of a fresh topic Thread.

    Draws zero-latency context from the owner's open ``is_main=True`` Thread checkpoint summary
    and latest visible user/assistant turns, keeping ``system_prompt`` static and KV-cache warm.
    Marks ``meta["main_seed_applied"] = True`` without touching ``updated_at`` so subsequent
    turns never re-inject the seed.
    """
    budget_total = int(max_chars or 0)
    if budget_total <= 0 or not thread_id:
        return ""
    meta = store.get_thread(thread_id)
    if meta is None or meta.status != "open" or meta.kind != "chat":
        return ""
    tmeta = meta.meta or {}
    if bool(tmeta.get("is_main")) or bool(tmeta.get("main_seed_applied")):
        return ""
    if int(meta.head_seq or 0) > 0:
        return ""
    main = store.get_main_thread()
    if main is None or main.thread_id == thread_id or int(main.head_seq or 0) <= 0:
        return ""

    state = store.load_state(main.thread_id)
    summary_text = strip_transient_context_blocks(
        str(getattr(state.checkpoint, "summary", "") or "")
    ).strip()

    # Collect latest visible user/assistant exchanges from main Thread
    window_start = max(0, int(main.head_seq) - 80)
    recent_events = store.events_after(main.thread_id, window_start)
    dialogue_lines: list[str] = []
    for ev in reversed(recent_events):
        if len(dialogue_lines) >= max_recent_messages:
            break
        if ev.kind in ("user_input", "user_message"):
            raw = str(
                ev.text or ev.payload.get("text") or ev.payload.get("content") or ""
            )
            label = "用户"
            ch = str(ev.channel_id or "").strip()
            if ch in ("feishu", "cli", "dsh", "web"):
                ch_name = {"feishu": "飞书", "cli": "CLI", "dsh": "Web", "web": "Web"}[ch]
                label = f"用户({ch_name})"
        elif ev.kind == "assistant_message":
            raw = str(
                ev.text or ev.payload.get("content") or ev.payload.get("text") or ""
            )
            label = "助手"
        elif ev.kind == "digest_card":
            title = str(ev.payload.get("title") or "").strip()
            sm = str(ev.payload.get("summary") or ev.text or "").strip()
            if not sm:
                continue
            ts = _format_local_ts(ev.created_at, tz_name)
            prefix = f"[{ts}] 摘要({title})" if title else f"[{ts}] 摘要"
            line = f"- {prefix}: {sm[:180].replace(chr(10), ' ')}"
            dialogue_lines.append(line)
            continue
        else:
            continue
        cleaned = strip_transient_context_blocks(raw)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if not cleaned or cleaned.startswith("/"):
            continue
        if len(cleaned) > 200:
            cleaned = cleaned[:199].rstrip() + "…"
        ts = _format_local_ts(ev.created_at, tz_name)
        dialogue_lines.append(f"- [{ts}] {label}: {cleaned}")
    dialogue_lines.reverse()

    if not summary_text and not dialogue_lines:
        return ""

    header = (
        f'<main-thread-context main_thread_id="{main.thread_id}" head_seq="{int(main.head_seq)}">\n'
        "[主对话近期前情（用户新开了独立话题窗口；仅作背景参考，以本窗口最新指令为准）]"
    )
    footer = "</main-thread-context>"
    body_budget = max(200, budget_total) - len(header) - len(footer) - 4
    parts: list[str] = []
    used = 0
    if summary_text:
        cap = min(len(summary_text), max(160, body_budget // 2))
        s_clean = re.sub(r"\s+", " ", summary_text).strip()
        if len(s_clean) > cap:
            s_clean = s_clean[: cap - 1].rstrip() + "…"
        block = f"近期摘要：{s_clean}"
        parts.append(block)
        used += len(block) + 1
    if dialogue_lines:
        kept_rev: list[str] = []
        for line in reversed(dialogue_lines):
            if used + len(line) + 1 > body_budget:
                break
            kept_rev.append(line)
            used += len(line) + 1
        if kept_rev:
            kept_rev.reverse()
            parts.append("最近对话：\n" + "\n".join(kept_rev))

    if not parts:
        return ""

    try:
        store.update_thread_meta(
            thread_id,
            {"main_seed_applied": True, "main_seed_seq": int(main.head_seq)},
            touch_updated_at=False,
        )
    except Exception:
        pass
    return f"{header}\n" + "\n".join(parts) + f"\n{footer}"


def _format_local_ts(iso_ts: str, tz_name: str) -> str:
    if not iso_ts:
        return ""
    try:
        dt = datetime.fromisoformat(iso_ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone(ZoneInfo(tz_name))
        now = datetime.now(ZoneInfo(tz_name))
        if local.year != now.year:
            return local.strftime("%Y-%m-%d %H:%M")
        return local.strftime("%m-%d %H:%M")
    except Exception:
        return iso_ts[:16]


def _render_item_line(item: "LiveStateItem", tz_name: str) -> str:
    badge = _STATUS_BADGES.get(item.status, item.status)
    ts = _format_local_ts(item.updated_at, tz_name)
    tid_short = item.source_thread_id[:10] if item.source_thread_id else "thread"
    return f"- [{badge} | {ts} | {tid_short}] ({item.item_key}) {item.summary}"


def format_live_state_snapshot(
    items: list["LiveStateItem"],
    *,
    version: int,
    tz_name: str = "Asia/Shanghai",
    max_chars: int = 1800,
) -> str:
    """Format full ``<shared-state>`` block for Turn 1 of a Thread."""
    if not items or version <= 0:
        return ""
    header = (
        f'<shared-state version="{int(version)}">\n'
        "[同账号跨会话共享实时状态（优先级高于 MEMORY.md 与旧最近话题；冲突时以本块最新结论为准）]"
    )
    footer = "</shared-state>"
    budget = max(200, int(max_chars)) - len(header) - len(footer) - 4
    lines: list[str] = []
    used = 0
    for item in items:
        line = _render_item_line(item, tz_name)
        if used + len(line) + 1 > budget:
            if not lines:
                lines.append(line[: max(40, budget - 1)] + "…")
            break
        lines.append(line)
        used += len(line) + 1
    if not lines:
        return ""
    return f"{header}\n" + "\n".join(lines) + f"\n{footer}"


def format_live_state_update(
    items: list["LiveStateItem"],
    *,
    version: int,
    tz_name: str = "Asia/Shanghai",
    max_chars: int = 900,
) -> str:
    """Format incremental ``<shared-state-update>`` block when other Threads mutated state."""
    if not items or version <= 0:
        return ""
    header = (
        f'<shared-state-update version="{int(version)}">\n'
        "[同账号其他会话刚产生的状态变更（优先级高于旧记忆）]"
    )
    footer = "</shared-state-update>"
    budget = max(160, int(max_chars)) - len(header) - len(footer) - 4
    lines: list[str] = []
    used = 0
    for item in items:
        line = _render_item_line(item, tz_name)
        if used + len(line) + 1 > budget:
            if not lines:
                lines.append(line[: max(40, budget - 1)] + "…")
            break
        lines.append(line)
        used += len(line) + 1
    if not lines:
        return ""
    return f"{header}\n" + "\n".join(lines) + f"\n{footer}"


def build_live_state_preface_for_turn(
    store: "ThreadStore",
    thread_id: str,
    *,
    tz_name: str = "Asia/Shanghai",
    max_chars: int = 1800,
    persist_seen: bool = True,
) -> tuple[str, int]:
    """Compute cache-safe ``LIVE_STATE`` preface for ``thread_id`` and advance ``seen_state_version``.

    - Turn 1 (``seen_state_version == 0``): returns full ``<shared-state>`` snapshot once.
    - Subsequent turns: returns ``""`` unless *another* Thread mutated state since ``seen_state_version``,
      in which case only the small ``<shared-state-update>`` diff is returned.
    """
    cur_ver = store.live_state_version()
    if cur_ver <= 0:
        return "", 0
    meta = store.get_thread(thread_id)
    if meta is None:
        return "", cur_ver
    seen_ver = int((meta.meta or {}).get("seen_state_version") or 0)
    if seen_ver >= cur_ver:
        return "", cur_ver

    if seen_ver <= 0:
        items = store.list_live_state()
        block = format_live_state_snapshot(
            items, version=cur_ver, tz_name=tz_name, max_chars=max_chars
        )
    else:
        delta = store.list_live_state(
            since_version=seen_ver, exclude_source_thread_id=thread_id
        )
        block = format_live_state_update(
            delta,
            version=cur_ver,
            tz_name=tz_name,
            max_chars=min(900, max_chars),
        )

    if persist_seen:
        store.update_thread_meta(thread_id, {"seen_state_version": cur_ver})
    return block, cur_ver


def extract_unsynced_dialogue_batches(
    store: "ThreadStore",
    thread_id: str,
    *,
    tz_name: str = "Asia/Shanghai",
    max_batch_chars: int = 12_000,
    max_msg_chars: int = 1_600,
    max_lookback_events: int = 80,
) -> list[tuple[int, str]]:
    """Extract unsynced ``user_input`` / ``assistant_message`` batches after ``state_synced_seq``.

    Caps cold-start lookback to the most recent ``max_lookback_events`` events so
    pre-existing long Threads never trigger dozens of backfill LLM calls on old
    history already covered by ``MEMORY.md`` / ``recent_topic``.
    """
    meta = store.get_thread(thread_id)
    if meta is None:
        return []
    synced_seq = int((meta.meta or {}).get("state_synced_seq") or 0)
    if meta.head_seq <= synced_seq:
        return []

    effective_since = synced_seq
    if max_lookback_events > 0 and (meta.head_seq - synced_seq) > max_lookback_events:
        effective_since = meta.head_seq - max_lookback_events

    events = store.events_after(thread_id, effective_since)
    if not events:
        return [(meta.head_seq, "")]

    batches: list[tuple[int, str]] = []
    cur_lines: list[str] = []
    cur_chars = 0
    last_seq = synced_seq

    for ev in events:
        last_seq = max(last_seq, int(ev.seq))
        if ev.kind not in ("user_input", "assistant_message"):
            continue
        raw = str(ev.payload.get("content", ev.payload.get("text", ev.text)) or "")
        cleaned = strip_transient_context_blocks(raw).strip()
        if not cleaned:
            continue
        if len(cleaned) > max_msg_chars:
            half = max_msg_chars // 2
            cleaned = cleaned[:half].rstrip() + " … " + cleaned[-half:].lstrip()
        role_label = "用户" if ev.kind == "user_input" else "助手"
        ts = _format_local_ts(ev.created_at, tz_name)
        line = f"[{ts} | seq={ev.seq}] {role_label}: {cleaned}"
        if cur_lines and cur_chars + len(line) + 1 > max_batch_chars:
            batches.append((ev.seq - 1, "\n".join(cur_lines)))
            cur_lines = [line]
            cur_chars = len(line)
        else:
            cur_lines.append(line)
            cur_chars += len(line) + 1

    if cur_lines:
        batches.append((max(last_seq, meta.head_seq), "\n".join(cur_lines)))
    elif last_seq > synced_seq:
        batches.append((max(last_seq, meta.head_seq), ""))
    return batches


def build_live_state_extraction_prompt(
    existing_items: list["LiveStateItem"],
    *,
    thread_title: str,
    thread_kind: str,
    transcript: str,
    now_local_str: str,
) -> str:
    """Build user message sent to the background LIVE_STATE extraction model."""
    if existing_items:
        cur_lines = [
            json.dumps(
                {
                    "key": it.item_key,
                    "category": it.category,
                    "status": it.status,
                    "summary": it.summary,
                    "updated_at": it.updated_at,
                },
                ensure_ascii=False,
            )
            for it in existing_items
        ]
        state_section = "\n".join(cur_lines)
    else:
        state_section = "（当前为空）"

    return (
        f"当前本地时间：{now_local_str}\n"
        f"来源会话：{thread_title or '(未命名)'} (kind={thread_kind})\n\n"
        f"## 当前 LIVE_STATE 条目\n{state_section}\n\n"
        f"## 本次新增对话记录\n{transcript}\n\n"
        "请输出 JSON 补丁 `{\"ops\": [...]}`（若无值得跨会话同步的状态变化，输出 `{\"ops\": []}`）："
    )


def parse_live_state_ops_json(raw_text: str) -> list[dict[str, Any]]:
    """Parse ``{"ops": [...]}`` from LLM output; raises ``ValueError`` if malformed."""
    cleaned = _THINK_TAG_RE.sub("", str(raw_text or "")).strip()
    if not cleaned:
        raise ValueError("empty LLM response for LIVE_STATE")

    candidates: list[str] = []
    fence_match = _CODE_FENCE_RE.search(cleaned)
    if fence_match:
        candidates.append(fence_match.group(1).strip())
    first_brace = cleaned.find("{")
    last_brace = cleaned.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(cleaned[first_brace : last_brace + 1])
    candidates.append(cleaned)

    parsed: Any = None
    last_err: Exception | None = None
    for cand in candidates:
        try:
            parsed = json.loads(cand)
            break
        except Exception as exc:
            last_err = exc
    if not isinstance(parsed, dict) or not isinstance(parsed.get("ops"), list):
        raise ValueError(f"invalid LIVE_STATE JSON payload: {last_err or parsed!r}")
    return [op for op in parsed["ops"] if isinstance(op, dict)]


def export_live_state_markdown(
    store: "ThreadStore",
    memory_dir: str | Path,
    *,
    tz_name: str = "Asia/Shanghai",
) -> Path | None:
    """Atomically export a human-readable ``LIVE_STATE.md`` mirror in ``memory_dir``."""
    base = Path(memory_dir)
    if not base.exists():
        return None
    ver = store.live_state_version()
    items = store.list_live_state()
    now_str = datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M:%S %Z")
    lines = [
        "# LIVE_STATE — 跨会话共享实时状态板",
        "",
        f"- **Owner**: `{store.owner_ref}`",
        f"- **Version**: `{ver}`",
        f"- **Updated**: `{now_str}`",
        "",
    ]
    if not items:
        lines.append("_（当前暂无活跃状态条目）_")
    else:
        for item in items:
            lines.append(_render_item_line(item, tz_name))
    content = "\n".join(lines) + "\n"

    md_path = base / "LIVE_STATE.md"
    lock_path = owner_lock_path(base)
    with memory_write_lock(lock_path):
        atomic_write_text(md_path, content)
        # Preserve Principal directory uid/gid when daemon runs as root
        try:
            st = base.stat()
            if os.geteuid() == 0:
                os.chown(md_path, st.st_uid, st.st_gid)
        except OSError:
            pass
    return md_path
