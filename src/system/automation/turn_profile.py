"""Per-turn limits that do not rebuild an AgentCore profile."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from system.automation.auth.models import AuthContext
from system.automation.auth.store import principal_bash_identity

__all__ = [
    "TurnProfile",
    "build_thread_core_profile",
    "build_turn_profile",
    "needs_profile_rebuild",
    "principal_bash_identity",
]


@dataclass(frozen=True)
class TurnProfile:
    core_profile_key: str
    deny_tools_extra: frozenset[str]
    block_side_effects: bool
    ask_user_route: str | None
    channel_id: str


def build_thread_core_profile(
    auth: AuthContext,
    *,
    legacy_key: str | None = None,
    config: Any = None,
    thread_id: str | None = None,
    thread_store: Any = None,
    auth_store: Any = None,
):
    """已登录入口使用完整主对话权限。

    管理员判定与 ``principal_bash_identity`` 完全统一：``role == 'admin'``、
    ``owner_ref``、``legacy_key`` 或任一活跃登录绑定命中 ``workspace_admin_memory_owners``
    均保留 ``bash_workspace_admin=True``。
    """
    from agent_core.config import get_config
    from agent_core.kernel_interface import CoreProfile

    cfg = config if config is not None else get_config()
    profile = CoreProfile.full_from_config(
        cfg,
        frontend_id=(auth.channel_id or "cli").strip() or "cli",
        dialog_window_id=auth.owner_ref,
    )
    owners = {
        str(item).strip()
        for item in (
            getattr(
                getattr(cfg, "command_tools", None),
                "workspace_admin_memory_owners",
                None,
            )
            or []
        )
        if str(item).strip()
    }
    is_admin = str(getattr(auth, "role", "") or "") == "admin"
    if not is_admin:
        keys = {auth.owner_ref, (legacy_key or "").strip()}
        if keys & owners:
            is_admin = True
        elif auth_store is not None:
            _, is_admin = principal_bash_identity(auth_store, auth.owner_ref, owners)
    if is_admin:
        profile.bash_workspace_admin = True
    # 仅管理员 Principal（非群 Space、非普通成员）允许挂载/切换宿主机远程 worker，避免跨租户劫持笔记本
    profile.allow_workspace_switch = bool(
        is_admin and auth.owner_ref == auth.principal_id
    )

    reviewer, bypass = _thread_runtime_prefs(thread_store, thread_id)
    if reviewer:
        profile.approvals_reviewer = reviewer
    if bypass is not None:
        profile.approval_bypass_enabled = bypass
    return profile


def _thread_runtime_prefs(
    thread_store: Any, thread_id: str | None
) -> tuple[str | None, bool | None]:
    tid = (thread_id or "").strip()
    if thread_store is None or not tid:
        return None, None
    try:
        return thread_store.get_runtime_prefs(tid)
    except Exception:
        return None, None


def build_turn_profile(auth: AuthContext, *, kind: str = "chat") -> TurnProfile:
    # 入口只决定 ask_user 回哪边。已绑定的飞书和 CLI 是同一个 Principal，工具权限相同。
    author = auth.author_ref or ""
    return TurnProfile(
        core_profile_key=f"{auth.owner_ref}:{kind}",
        deny_tools_extra=frozenset(),
        block_side_effects=author.startswith("ext:"),
        ask_user_route=auth.endpoint_id,
        channel_id=auth.channel_id,
    )


def needs_profile_rebuild(previous: TurnProfile, current: TurnProfile) -> bool:
    """Channel-only differences must not rebuild the tool registry."""
    return previous.core_profile_key != current.core_profile_key
