"""In-process remote workspace state for AgentCore sessions."""

from __future__ import annotations

import threading
import time
from typing import Any, List, Optional

from macchiato_remote.protocol import (
    REMOTE_WORKSPACE_MOUNT,
    RemotePermissionProfile,
    RemoteWorkspaceState,
)

_STATE_BY_SESSION: dict[str, RemoteWorkspaceState] = {}
_EXPIRED_BY_SESSION: dict[str, RemoteWorkspaceState] = {}
_LOCK = threading.RLock()

# Cached progressive-disclosure skills index for remote sessions (daemon-side).
_SKILLS_INDEX_BY_SESSION: dict[str, dict[str, Any]] = {}


def activate_remote_workspace(
    *,
    session_id: str,
    login: str,
    requested_path: str,
    profile: RemotePermissionProfile = "dev",
    ttl_seconds: Optional[int] = None,
    resolved_path: Optional[str] = None,
    device_label: Optional[str] = None,
) -> RemoteWorkspaceState:
    """Mark a session as using a remote workspace backend.

    The first slice records state and updates prompting. Actual worker routing
    will consume this same state in the remote runtime/file adapter layer.
    """
    sid = (session_id or "").strip()
    if not sid:
        raise ValueError("session_id 不能为空")
    login_s = (login or "").strip()
    if not login_s:
        raise ValueError("login 不能为空")
    path_s = (requested_path or "").strip() or "~"
    expires_at = None
    if ttl_seconds is not None and int(ttl_seconds) > 0:
        expires_at = time.time() + int(ttl_seconds)
    state = RemoteWorkspaceState(
        session_id=sid,
        login=login_s,
        requested_path=path_s,
        resolved_path=(resolved_path or "").strip() or None,
        profile=profile,
        status="active",
        workspace_mount=REMOTE_WORKSPACE_MOUNT,
        device_label=(device_label or "").strip() or None,
        expires_at=expires_at,
    )
    with _LOCK:
        _STATE_BY_SESSION[sid] = state
        _EXPIRED_BY_SESSION.pop(sid, None)
        # New activation invalidates any previous skills index for this session.
        _SKILLS_INDEX_BY_SESSION.pop(sid, None)
    return state


def get_remote_workspace_state(session_id: str) -> Optional[RemoteWorkspaceState]:
    sid = (session_id or "").strip()
    if not sid:
        return None
    with _LOCK:
        state = _STATE_BY_SESSION.get(sid)
        if state is not None and state.is_expired():
            _STATE_BY_SESSION.pop(sid, None)
            _EXPIRED_BY_SESSION[sid] = state
            _SKILLS_INDEX_BY_SESSION.pop(sid, None)
            return None
        return state


def get_expired_remote_workspace_state(
    session_id: str,
) -> Optional[RemoteWorkspaceState]:
    """返回最近在内存中过期且尚未显式 release 的远程绑定（用于 fail-closed 拦截）。"""
    sid = (session_id or "").strip()
    if not sid:
        return None
    with _LOCK:
        state = _STATE_BY_SESSION.get(sid)
        if state is not None and state.is_expired():
            _STATE_BY_SESSION.pop(sid, None)
            _EXPIRED_BY_SESSION[sid] = state
            _SKILLS_INDEX_BY_SESSION.pop(sid, None)
        return _EXPIRED_BY_SESSION.get(sid)


async def resolve_remote_workspace_for_tool(
    session_id: str,
) -> tuple[Optional[RemoteWorkspaceState], Optional[str], Optional[str]]:
    """为 bash / 文件工具解析当前会话的远程工作区（fail-closed）。

    Returns:
        ``(remote_state, error_code, error_message)``:
        - 活跃远程会话：``(state, None, None)``
        - 真正的本地 daemon 会话：``(None, None, None)``
        - Thread 仍持久化绑定远程但内存态缺失/过期：尝试自动 reopen，成功则返回新
          ``(state, None, None)``；worker 离线或 reopen 失败时返回错误，拒绝静默回退到本地。
        - 非 Thread 会话的显式 TTL 租约过期且未显式 ``release``：直接返回错误，拒绝静默回退。
    """
    sid = (session_id or "").strip()
    if not sid:
        return None, None, None
    live = get_remote_workspace_state(sid)
    if live is not None:
        return live, None, None

    saved: Optional[dict[str, Any]] = None
    if sid.startswith("thread:"):
        try:
            from system.automation.core_gateway import _saved_thread_remote_workspace

            has_saved, saved_snap = _saved_thread_remote_workspace(sid)
            if has_saved and isinstance(saved_snap, dict):
                saved = saved_snap
        except Exception:  # noqa: BLE001
            saved = None

    login = str((saved or {}).get("login") or "").strip()
    if login and saved is not None:
        req_path = (
            str(saved.get("requested_path") or saved.get("resolved_path") or "~").strip()
            or "~"
        )
        raw_profile = str(saved.get("profile") or "dev").strip()
        profile: RemotePermissionProfile = (
            raw_profile  # type: ignore[assignment]
            if raw_profile in ("strict", "dev", "host-user", "host-admin")
            else "dev"
        )
        from agent_core.remote.worker_registry import get_remote_worker_registry

        registry = get_remote_worker_registry()
        if not registry.is_connected(login):
            return (
                None,
                "REMOTE_WORKSPACE_UNAVAILABLE",
                f"当前会话仍绑定在远程工作区 {login}（{req_path}），但 worker 当前离线。"
                "为防止误操作云端本机，已拒绝回退到本地执行。"
                "请等待远程 worker 重连后重试，或显式调用 switch_workspace(target='daemon') 切回云端。",
            )
        try:
            opened = await registry.open_workspace(
                login=login,
                session_id=sid,
                requested_path=req_path,
                profile=profile,
            )
            if getattr(opened, "success", True) is False:
                reason = (
                    getattr(opened, "message", None)
                    or getattr(opened, "error", None)
                    or "open_workspace 返回失败"
                )
                raise RuntimeError(str(reason))
        except Exception as exc:  # noqa: BLE001
            return (
                None,
                "REMOTE_WORKSPACE_UNAVAILABLE",
                f"当前会话仍绑定在远程工作区 {login}（{req_path}），但自动重新打开失败: {exc}。"
                "为防止误操作云端本机，已拒绝回退到本地执行。"
                "请确认远程 worker 状态后重试，或显式调用 switch_workspace(target='daemon') 切回云端。",
            )
        state = activate_remote_workspace(
            session_id=sid,
            login=login,
            requested_path=req_path,
            profile=profile,
            ttl_seconds=None,
            resolved_path=(
                str(getattr(opened, "resolved_path", None) or "").strip()
                or str(saved.get("resolved_path") or "").strip()
                or None
            ),
            device_label=(
                str(getattr(opened, "device_label", None) or "").strip()
                or str(saved.get("device_label") or "").strip()
                or None
            ),
        )
        try:
            from system.automation.core_gateway import _persist_thread_remote_workspace

            _persist_thread_remote_workspace(sid, snapshot_remote_workspace(sid))
        except Exception:  # noqa: BLE001
            pass
        return state, None, None

    expired = get_expired_remote_workspace_state(sid)
    if expired is not None:
        return (
            None,
            "REMOTE_WORKSPACE_EXPIRED",
            f"当前会话的远程工作区 {expired.login} 租约已过期。"
            "为防止误操作云端本机，已拒绝静默回退到本地执行。"
            f"请调用 switch_workspace(target='{expired.login}') 重新绑定，或 switch_workspace(target='daemon') 显式切回云端。",
        )
    return None, None, None


def snapshot_remote_workspace(session_id: str) -> Optional[dict[str, Any]]:
    """当前有效的远程绑定快照（``model_dump``），供 checkpoint 持久化；无绑定/已过期返回 None。"""
    state = get_remote_workspace_state(session_id)
    if state is None:
        return None
    return state.model_dump()


def restore_remote_workspace(
    session_id: str, raw: Optional[dict[str, Any]]
) -> Optional[RemoteWorkspaceState]:
    """从 checkpoint 快照回填远程绑定（仅登记内存态，不联系 worker）。

    - 快照非法 / 已过期 → 返回 None，不写入
    - session_id 以当前会话为准（快照里的值被覆盖）
    - 已存在有效绑定时不覆盖（进程内状态更新）
    """
    sid = (session_id or "").strip()
    if not sid or not isinstance(raw, dict) or not raw:
        return None
    with _LOCK:
        existing = _STATE_BY_SESSION.get(sid)
        if existing is not None and not existing.is_expired():
            return existing
    try:
        data = dict(raw)
        data["session_id"] = sid
        data.setdefault("status", "active")
        state = RemoteWorkspaceState.model_validate(data)
    except Exception:  # noqa: BLE001
        return None
    if state.is_expired():
        return None
    with _LOCK:
        _STATE_BY_SESSION[sid] = state
        _EXPIRED_BY_SESSION.pop(sid, None)
        _SKILLS_INDEX_BY_SESSION.pop(sid, None)
    return state


def update_remote_workspace_resolution(
    session_id: str,
    *,
    resolved_path: Optional[str] = None,
    device_label: Optional[str] = None,
) -> Optional[RemoteWorkspaceState]:
    """worker 重新 open_workspace 后回填 resolved_path / device_label。"""
    sid = (session_id or "").strip()
    with _LOCK:
        state = _STATE_BY_SESSION.get(sid)
        if state is None:
            return None
        updates: dict[str, Any] = {}
        if (resolved_path or "").strip():
            updates["resolved_path"] = resolved_path.strip()  # type: ignore[union-attr]
        if (device_label or "").strip():
            updates["device_label"] = device_label.strip()  # type: ignore[union-attr]
        if not updates:
            return state
        new_state = state.model_copy(update=updates)
        _STATE_BY_SESSION[sid] = new_state
        return new_state


def release_remote_workspace(session_id: str) -> Optional[RemoteWorkspaceState]:
    sid = (session_id or "").strip()
    if not sid:
        return None
    with _LOCK:
        _EXPIRED_BY_SESSION.pop(sid, None)
        _SKILLS_INDEX_BY_SESSION.pop(sid, None)
        return _STATE_BY_SESSION.pop(sid, None)


def clear_remote_workspace_state() -> None:
    """Clear all remote state; intended for tests."""
    with _LOCK:
        _STATE_BY_SESSION.clear()
        _EXPIRED_BY_SESSION.clear()
        _SKILLS_INDEX_BY_SESSION.clear()


def update_remote_workspace_skills_index(
    session_id: str,
    *,
    index: str,
    names: Optional[List[str]] = None,
) -> None:
    """Cache the remote skills index markdown for prompt injection."""
    sid = (session_id or "").strip()
    if not sid:
        return
    with _LOCK:
        if sid not in _STATE_BY_SESSION:
            return
        _SKILLS_INDEX_BY_SESSION[sid] = {
            "index": (index or "").strip(),
            "names": list(names or []),
            "updated_at": time.time(),
        }


def get_remote_workspace_skills_index(session_id: str) -> str:
    """Return cached remote skills index markdown, or empty string."""
    sid = (session_id or "").strip()
    if not sid:
        return ""
    with _LOCK:
        state = _STATE_BY_SESSION.get(sid)
        if state is None or state.is_expired():
            return ""
        cached = _SKILLS_INDEX_BY_SESSION.get(sid) or {}
        return str(cached.get("index") or "").strip()
