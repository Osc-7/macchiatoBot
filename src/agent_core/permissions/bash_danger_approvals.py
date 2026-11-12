"""危险 bash 命令的一次性人类批准（与 request_permission 联动）。

LLM 不得自行「确认」：仅在 request_permission 被人类允许后，为本 permission_id
登记与 details.command 完全一致的命令；下一次 bash 携带相同 permission_id 与 command 时消费该许可。
"""

from __future__ import annotations

from typing import Dict, Optional

# permission_id -> 已批准、待执行的命令全文（strip 后严格相等）
_pending: Dict[str, str] = {}
# (session_id, command) -> permission_id。下一次同会话同命令可直接消费，不必让模型回传 id。
_session_commands: Dict[tuple, str] = {}


def register_bash_danger_grant(
    permission_id: str,
    command: str,
    session_id: str = "",
) -> None:
    """人类批准带 command 的 request_permission 后登记一次性执行权。"""
    pid = (permission_id or "").strip()
    cmd = (command or "").strip()
    if not pid or not cmd:
        return
    _pending[pid] = cmd
    sid = (session_id or "").strip()
    if sid:
        _session_commands[(sid, cmd)] = pid


def has_bash_danger_grant(
    permission_id: Optional[str],
    command: str,
    session_id: str = "",
) -> bool:
    """查看是否已有一次性许可，不消费。"""
    cmd = command.strip()
    pid = (permission_id or "").strip()
    if pid and _pending.get(pid) == cmd:
        return True
    sid = (session_id or "").strip()
    if not sid or not cmd:
        return False
    return _session_commands.get((sid, cmd)) is not None


def consume_bash_danger_grant(
    permission_id: Optional[str],
    command: str,
    session_id: str = "",
) -> bool:
    """
    若 permission_id 或同一会话里已登记的命令与 command 完全一致，则消费并返回 True。
    每条许可仅可使用一次。命令不一致时不消费，便于更正后重试。
    """
    cmd = command.strip()
    pid = (permission_id or "").strip()
    if pid:
        expected = _pending.get(pid)
        if expected is not None and expected == cmd:
            _drop_grant(pid)
            return True
        if expected is not None:
            return False
    sid = (session_id or "").strip()
    if not sid or not cmd:
        return False
    found = _session_commands.get((sid, cmd))
    if not found:
        return False
    _drop_grant(found)
    return True


def _drop_grant(permission_id: str) -> None:
    _pending.pop(permission_id, None)
    stale = [key for key, pid in _session_commands.items() if pid == permission_id]
    for key in stale:
        _session_commands.pop(key, None)


def clear_bash_danger_grant_for_tests() -> None:
    """测试用：清空待消费表。"""
    _pending.clear()
    _session_commands.clear()
