"""Per-turn limits that do not rebuild an AgentCore profile."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agent_core.kernel_interface.owner import OwnerContext, canonical_owner_namespace
from system.automation.auth.models import AuthContext
from system.automation.auth.store import principal_bash_identity

__all__ = [
    "OwnerContext",
    "TurnProfile",
    "build_owner_context",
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
    unattended: bool = False
    prompt_recipe: str | None = None


def _resolve_is_admin(
    auth: AuthContext,
    *,
    cfg: Any,
    legacy_key: str | None = None,
    auth_store: Any = None,
) -> bool:
    if (auth.channel_id or "").strip().lower() == "shuiyuan":
        return False
    if auth.owner_ref.startswith("s_"):
        return False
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
    if str(getattr(auth, "role", "") or "") == "admin":
        return True
    keys = {auth.owner_ref, (legacy_key or "").strip()}
    if keys & owners:
        return True
    if auth_store is not None:
        _, is_admin = principal_bash_identity(auth_store, auth.owner_ref, owners)
        return bool(is_admin)
    return False


def build_owner_context(
    auth: AuthContext,
    config: Any = None,
    *,
    legacy_key: str | None = None,
    auth_store: Any = None,
) -> OwnerContext:
    """Resolve immutable owner identity and local root paths from AuthContext."""
    from pathlib import Path

    from agent_core.agent.workspace_paths import (
        resolve_workspace_owner_dir,
        resolve_workspace_tmp_dir,
    )
    from agent_core.bash_os_user import resolve_owner_os_user
    from agent_core.config import get_config

    cfg = config if config is not None else get_config()
    owner_ref = (auth.owner_ref or auth.principal_id or "").strip()
    owner_kind = "space" if owner_ref.startswith("s_") else "principal"
    is_admin = _resolve_is_admin(
        auth, cfg=cfg, legacy_key=legacy_key, auth_store=auth_store
    )
    cmd_cfg = getattr(cfg, "command_tools", None)
    prefix = str(getattr(cmd_cfg, "bash_os_tenant_user_prefix", "m_") or "m_")
    os_user = (auth.os_user or "").strip() or resolve_owner_os_user(
        owner_ref=owner_ref,
        prefix=prefix,
    )
    memory_dir = (auth.memory_dir or "").strip()
    ns_src, ns_uid = canonical_owner_namespace(owner_kind, owner_ref, owner_ref=owner_ref)
    workspace_dir = ""
    tmp_dir = ""
    acl_dir = ""
    if cmd_cfg is not None:
        try:
            workspace_dir = str(
                Path(
                    resolve_workspace_owner_dir(
                        cmd_cfg, ns_uid, source=ns_src, os_user=os_user
                    )
                ).resolve()
            )
        except Exception:
            workspace_dir = ""
        try:
            tmp_dir = str(
                Path(
                    resolve_workspace_tmp_dir(
                        cmd_cfg, ns_uid, source=ns_src, owner_ref=owner_ref
                    )
                ).resolve()
            )
        except Exception:
            tmp_dir = ""
        acl_base = Path(str(getattr(cmd_cfg, "acl_base_dir", "./data/acl") or "./data/acl"))
        acl_dir = str((acl_base / ns_src / ns_uid).resolve())
    return OwnerContext(
        owner_ref=owner_ref,
        owner_kind=owner_kind,  # type: ignore[arg-type]
        role=str(getattr(auth, "role", "user") or "user"),
        is_admin=is_admin,
        os_user=os_user,
        memory_dir=memory_dir,
        workspace_dir=workspace_dir,
        acl_dir=acl_dir,
        tmp_dir=tmp_dir,
    )


def build_thread_core_profile(
    auth: AuthContext,
    *,
    legacy_key: str | None = None,
    config: Any = None,
    thread_id: str | None = None,
    thread_store: Any = None,
    auth_store: Any = None,
    kind: str | None = None,
):
    """已登录入口使用完整主对话权限（水源入口受 shuiyuan 模板约束；子 Agent Thread 用 sub 模式）。

    CoreProfile 的 ``frontend_id`` 按 Owner 归属规范化为 ``principal`` / ``space``
    （水源为 ``shuiyuan``），不随 CLI / 飞书 / DSH / Web 入口漂移。
    管理员判定与 ``principal_bash_identity`` 完全统一：``role == 'admin'``、
    ``owner_ref``、``legacy_key`` 或任一活跃登录绑定命中 ``workspace_admin_memory_owners``
    均保留 ``bash_workspace_admin=True``。
    """
    from agent_core.config import get_config
    from agent_core.kernel_interface import CoreProfile

    cfg = config if config is not None else get_config()
    resolved_kind = (kind or "").strip().lower()
    if not resolved_kind and thread_store is not None and thread_id:
        try:
            meta = thread_store.get_thread(thread_id)
            if meta is not None:
                resolved_kind = (meta.kind or "").strip().lower()
        except Exception:
            pass

    channel = (auth.channel_id or "").strip().lower()
    if channel == "shuiyuan":
        profile = CoreProfile.for_shuiyuan(
            dialog_window_id=auth.owner_ref,
            tools_config=getattr(cfg, "tools", None),
        )
        profile.bash_workspace_admin = False
        profile.allow_workspace_switch = False
    else:
        canonical_frontend = (
            "space" if auth.owner_ref.startswith("s_") else "principal"
        )
        profile = CoreProfile.full_from_config(
            cfg,
            frontend_id=canonical_frontend,
            dialog_window_id=auth.owner_ref,
        )
        is_admin = _resolve_is_admin(
            auth, cfg=cfg, legacy_key=legacy_key, auth_store=auth_store
        )
        if is_admin:
            profile.bash_workspace_admin = True
        # 仅管理员 Principal（非群 Space、非普通成员）允许挂载/切换宿主机远程 worker，避免跨租户劫持笔记本
        profile.allow_workspace_switch = bool(
            is_admin and auth.owner_ref == auth.principal_id
        )

    if resolved_kind == "subagent":
        # Subagent child Thread keeps mode="sub" (blocks recursive spawn + applies sub limits)
        # while inheriting parent's effective permission_mode and OwnerContext boundaries.
        parent_perm_mode = profile.effective_permission_mode()
        profile.mode = "sub"
        profile.permission_mode = parent_perm_mode
        profile.max_total_tokens = getattr(cfg.agent, "subagent_max_tokens", None)
        if getattr(cfg.agent, "subagent_max_context_tokens", None) is not None:
            profile.max_context_tokens = cfg.agent.subagent_max_context_tokens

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
    # 入口只决定 ask_user 路由、无人值守策略与提示词配方。
    # 已绑定的飞书 / CLI / DSH / Web 是同一个 Principal，共享同一个 CoreProfile。
    author = auth.author_ref or ""
    channel = (auth.channel_id or "").strip().lower()
    is_shuiyuan = channel == "shuiyuan"
    return TurnProfile(
        core_profile_key=(
            f"{auth.owner_ref}:{kind}:shuiyuan"
            if is_shuiyuan
            else f"{auth.owner_ref}:{kind}"
        ),
        deny_tools_extra=frozenset(),
        block_side_effects=author.startswith("ext:"),
        ask_user_route=auth.endpoint_id,
        channel_id=auth.channel_id,
        unattended=is_shuiyuan,
        prompt_recipe="shuiyuan" if is_shuiyuan else None,
    )


def needs_profile_rebuild(previous: TurnProfile, current: TurnProfile) -> bool:
    """Channel-only differences must not rebuild the tool registry."""
    return previous.core_profile_key != current.core_profile_key
