"""Bash 工作区路径：按 frontend / user 划分，与 data/memory 布局一致。"""

from __future__ import annotations

import logging
import os
import shlex
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from agent_core.bash_user_env import render_terminal_like_bootstrap_bash
from agent_core.config import CommandToolsConfig
from agent_core.bash_os_user import (
    logic_os_user_name,
    resolve_os_user_home,
    should_use_os_home_for_logic_user,
)

from .memory_paths import (
    ensure_memory_owner_layout,
    resolve_memory_owner_paths,
    validate_logic_namespace_segment,
)
from .path_grants import list_ephemeral_path_prefixes, load_user_path_prefixes

if TYPE_CHECKING:
    from agent_core.config import Config

logger = logging.getLogger(__name__)


def tmp_macchiato_base_dir() -> Path:
    """飞书/CLI 等使用的共享临时根目录；测试可通过 ``MACCHIATO_TMP_BASE`` 覆写。"""
    raw = (os.environ.get("MACCHIATO_TMP_BASE") or "").strip()
    return Path(raw) if raw else Path("/tmp/macchiato")

# workspace_paths.py -> agent/ -> agent_core/ -> src/ -> 仓库根
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent


def resolve_project_root() -> Path:
    """仓库根目录（含 config/、src/ 的目录）。"""
    return _PROJECT_ROOT


def resolve_configured_write_roots(entries: List[str], *, project_root: Path) -> List[Path]:
    """将配置中的可写根（~、相对仓库根）解析为绝对 Path。"""
    out: List[Path] = []
    for e in entries or []:
        s = (e or "").strip()
        if not s:
            continue
        p = Path(s).expanduser()
        if not p.is_absolute():
            p = (project_root / p).resolve()
        else:
            p = p.resolve()
        out.append(p)
    return out


def merged_bash_write_root_paths(
    cmd_cfg: CommandToolsConfig,
    source: str,
    user_id: str,
    *,
    app_config: Optional["Config"] = None,
    include_canonical_memory_owner: bool = True,
    os_user: Optional[str] = None,
    memory_owner_dir: Optional[str] = None,
    owner_ref: Optional[str] = None,
) -> List[Path]:
    """全局 bash_extra_write_roots + 每用户 ACL + 可选真实 data/memory/{fe}/{uid}，去重后供 BashSecurity/file_tools。"""
    pr = resolve_project_root().resolve()
    from_cfg = resolve_configured_write_roots(
        list(cmd_cfg.bash_extra_write_roots or []),
        project_root=pr,
    )
    user_strs = load_user_path_prefixes(
        cmd_cfg.acl_base_dir,
        source,
        user_id,
        access_mode="write",
        owner_ref=owner_ref,
    )
    user_paths = [Path(p).resolve() for p in user_strs]
    ephemeral_strs = list_ephemeral_path_prefixes(
        source,
        user_id,
        access_mode="write",
        owner_ref=owner_ref,
    )
    ephemeral_paths = [Path(p).resolve() for p in ephemeral_strs]
    mem_paths: List[Path] = []
    if include_canonical_memory_owner and app_config is not None:
        mem = getattr(app_config, "memory", None)
        if mem is not None and getattr(mem, "enabled", True):
            try:
                mp = resolve_memory_owner_paths(
                    mem,
                    user_id,
                    config=app_config,
                    source=source,
                    os_user=os_user,
                    owner_dir_override=memory_owner_dir,
                )
                mem_paths.append(Path(mp["chat_history_db_path"]).parent.resolve())
            except Exception:
                pass
    seen: set[str] = set()
    merged: List[Path] = []
    for p in from_cfg + user_paths + ephemeral_paths + mem_paths:
        key = str(p)
        if key not in seen:
            seen.add(key)
            merged.append(p)
    return merged


def ensure_workspace_data_memory_symlink(
    owner_dir: Path,
    *,
    project_root: Optional[Path] = None,
    source: str = "cli",
    user_id: str = "root",
) -> None:
    """
    在工作区下创建 ``data/memory`` -> **仅当前用户**的 ``data/memory/{frontend}/{user_id}/``。

    历史上曾指向整棵 ``data/memory``，导致在用户目录里能看到所有前端子目录，像「整仓数据搬进工作区」；
    现改为只嫁接本会话 owner 目录，与 ``MACCHIATO_MEMORY_*`` 语义一致。

    在用户根下相对路径请用 ``data/memory/long_term``、``content`` 等（不要再叠一层 ``data/memory/feishu/...``）。
    """
    pr = (project_root or resolve_project_root()).resolve()
    fe = validate_logic_namespace_segment(_ns_segment(source, "cli"), what="frontend")
    uid = validate_logic_namespace_segment(_ns_segment(user_id, "root"), what="user_id")
    target = (pr / "data" / "memory" / fe / uid).resolve()
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("ensure_workspace_data_memory_symlink: cannot mkdir target %s: %s", target, exc)
        return

    data_sub = owner_dir / "data"
    try:
        data_sub.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("ensure_workspace_data_memory_symlink: cannot mkdir %s: %s", data_sub, exc)
        return

    link = data_sub / "memory"
    if link.is_symlink():
        try:
            if link.resolve() == target:
                return
        except OSError:
            pass
        try:
            link.unlink()
        except OSError as exc:
            logger.warning("ensure_workspace_data_memory_symlink: cannot replace symlink %s: %s", link, exc)
            return
    elif link.exists():
        logger.warning(
            "ensure_workspace_data_memory_symlink: %s exists and is not a symlink; skip graft",
            link,
        )
        return

    try:
        rel = os.path.relpath(str(target), str(data_sub))
        os.symlink(rel, link, target_is_directory=True)
        logger.info("grafted workspace data/memory symlink %s -> %s", link, rel)
    except OSError as exc:
        logger.warning("ensure_workspace_data_memory_symlink: symlink failed %s: %s", link, exc)


def _ns_segment(value: str, default: str) -> str:
    return (value or "").strip() or default


def resolve_workspace_owner_dir(
    cmd_cfg: CommandToolsConfig,
    user_id: str,
    *,
    source: str = "cli",
    profile: Optional[Any] = None,
    os_user: Optional[str] = None,
) -> str:
    """返回 {workspace_base_dir}/{frontend}/{user_id}/ 目录路径字符串。"""
    from agent_core.bash_os_user import resolve_owner_os_user

    fe = validate_logic_namespace_segment(_ns_segment(source, "cli"), what="frontend")
    uid = validate_logic_namespace_segment(_ns_segment(user_id, "root"), what="user_id")
    if should_use_os_home_for_logic_user(cmd_cfg, source=fe, user_id=uid, profile=None):
        posix_name = resolve_owner_os_user(
            os_user=os_user,
            source=fe,
            user_id=uid,
            prefix=str(getattr(cmd_cfg, "bash_os_tenant_user_prefix", "m_")),
        )
        return str(resolve_os_user_home(cmd_cfg, posix_name))
    base = Path((cmd_cfg.workspace_base_dir or "./data/workspace").strip())
    return str(base / fe / uid)


def resolve_workspace_tmp_dir(
    cmd_cfg: CommandToolsConfig,
    user_id: str,
    *,
    source: str = "cli",
    owner_ref: Optional[str] = None,
) -> str:
    """返回 /tmp/macchiato/{namespace}/{owner}/ 目录路径字符串（Principal/Space 跨频道统一）。"""
    from agent_core.kernel_interface.owner import canonical_owner_namespace

    ns_src, ns_uid = canonical_owner_namespace(source, user_id, owner_ref=owner_ref)
    fe = validate_logic_namespace_segment(ns_src, what="frontend")
    uid = validate_logic_namespace_segment(ns_uid, what="user_id")
    return str(tmp_macchiato_base_dir() / fe / uid)


def ensure_workspace_owner_layout(
    cmd_cfg: CommandToolsConfig,
    user_id: str,
    *,
    source: str = "cli",
    app_config: Optional["Config"] = None,
    profile: Optional[Any] = None,
    os_user: Optional[str] = None,
) -> Dict[str, Any]:
    """
    在 {workspace_base_dir}/{frontend}/{user}/ 与 /tmp/macchiato/{frontend}/{user}/
    下创建目录（幂等）。

    与 ensure_memory_owner_layout 的命名空间规则一致。
    """
    fe = validate_logic_namespace_segment(_ns_segment(source, "cli"), what="frontend")
    uid = validate_logic_namespace_segment(_ns_segment(user_id, "root"), what="user_id")
    owner = Path(
        resolve_workspace_owner_dir(
            cmd_cfg, uid, source=fe, profile=profile, os_user=os_user
        )
    ).resolve()
    tmp_dir = tmp_macchiato_base_dir() / fe / uid
    created_paths: List[str] = []
    for path_obj, label in ((owner, "工作区路径"), (tmp_dir, "临时目录路径")):
        from agent_core.agent.memory_paths import ensure_real_directory

        try:
            created = ensure_real_directory(path_obj)
        except ValueError as exc:
            raise ValueError(f"{label}已存在且不是目录: {path_obj}") from exc
        if created:
            created_paths.append(str(path_obj))

    if should_use_os_home_for_logic_user(cmd_cfg, source=fe, user_id=uid, profile=None):
        if app_config is not None and getattr(app_config, "memory", None) is not None:
            ensure_memory_owner_layout(
                app_config.memory,
                uid,
                source=fe,
                config=app_config,
                os_user=os_user,
            )
    else:
        try:
            ensure_workspace_data_memory_symlink(
                owner, project_root=resolve_project_root(), source=source, user_id=uid
            )
        except Exception as exc:
            logger.warning("ensure_workspace_owner_layout: data/memory graft skipped: %s", exc)

    macchiato_paths: Dict[str, Any] = {}
    try:
        from macchiato_remote.runtime.macchiato_dir import ensure_macchiato_layout

        macchiato_paths = ensure_macchiato_layout(owner)
        created_paths.extend(macchiato_paths.get("created_paths") or [])
    except Exception as exc:
        logger.warning("ensure_workspace_owner_layout: .macchiato layout skipped: %s", exc)

    return {
        "frontend": fe,
        "user_id": uid,
        "workspace_owner": f"{fe}:{uid}",
        "owner_dir": str(owner),
        "tmp_dir": str(tmp_dir),
        "created_paths": created_paths,
        "macchiato": {
            k: v
            for k, v in macchiato_paths.items()
            if k != "created_paths"
        }
        if macchiato_paths
        else {},
    }


def migrate_legacy_workspace_and_memory_to_home(
    cmd_cfg: CommandToolsConfig,
    mem_cfg: Optional[Any],
    *,
    source: str,
    user_id: str,
    os_user: Optional[str] = None,
) -> Dict[str, Any]:
    """
    将 legacy {workspace_base_dir}/{fe}/{uid} 与 {memory_base_dir}/{fe}/{uid} 合并迁入 Linux home。

    仅在 tenant Linux 用户隔离模式下生效；幂等，不覆盖目标已有同名文件。
    """
    from agent_core.bash_os_user import resolve_owner_os_user

    fe = validate_logic_namespace_segment(_ns_segment(source, "cli"), what="frontend")
    uid = validate_logic_namespace_segment(_ns_segment(user_id, "root"), what="user_id")
    if not should_use_os_home_for_logic_user(cmd_cfg, source=fe, user_id=uid, profile=None):
        return {"migrated": False, "reason": "os_home_disabled"}

    posix_name = resolve_owner_os_user(
        os_user=os_user,
        source=fe,
        user_id=uid,
        prefix=str(getattr(cmd_cfg, "bash_os_tenant_user_prefix", "m_")),
    )
    home_root = resolve_os_user_home(cmd_cfg, posix_name)
    legacy_workspace_root = (
        Path((cmd_cfg.workspace_base_dir or "./data/workspace").strip()) / fe / uid
    ).resolve()
    legacy_memory_root: Optional[Path] = None
    if mem_cfg is not None:
        legacy_memory_root = (
            Path((getattr(mem_cfg, "memory_base_dir", "./data/memory") or "./data/memory").strip())
            / fe
            / uid
        ).resolve()

    migrated_paths: List[str] = []
    skipped_paths: List[str] = []
    home_root.mkdir(parents=True, exist_ok=True)
    if legacy_workspace_root != home_root:
        _merge_move_tree(
            legacy_workspace_root,
            home_root,
            migrated_paths=migrated_paths,
            skipped_paths=skipped_paths,
            skip_relative_paths={"data/memory"},
        )
    if legacy_memory_root is not None:
        target_memory_root = home_root / "data" / "memory"
        # 断掉的符号链接或同名文件会让 mkdir(exist_ok=True) 抛 FileExistsError，
        # 启动时主任务直接退出。只删掉这个名字本身，不跟随链接。
        # 无论链接是否还能指向目录，都不顺着它合并，避免写进共享树或递归到自身。
        if target_memory_root.is_symlink() or (
            target_memory_root.exists() and not target_memory_root.is_dir()
        ):
            target_memory_root.unlink()
        target_memory_root.mkdir(parents=True, exist_ok=True)
        if legacy_memory_root != target_memory_root:
            _merge_move_tree(
                legacy_memory_root,
                target_memory_root,
                migrated_paths=migrated_paths,
                skipped_paths=skipped_paths,
            )
    return {
        "migrated": bool(migrated_paths),
        "home_root": str(home_root),
        "migrated_paths": migrated_paths,
        "skipped_paths": skipped_paths,
    }


def list_user_ids_under_workspace(
    cmd_cfg: CommandToolsConfig, *, frontend: str = "cli"
) -> List[str]:
    """列出磁盘上某 frontend 下已有工作区目录的 user_id（仅一级子目录名）。"""
    fe = validate_logic_namespace_segment(_ns_segment(frontend, "cli"), what="frontend")
    base = Path((cmd_cfg.workspace_base_dir or "./data/workspace").strip()) / fe
    if not base.is_dir():
        return []
    names: List[str] = []
    for p in sorted(base.iterdir()):
        if p.is_dir() and not p.name.startswith("."):
            names.append(p.name)
    return names


def _merge_move_tree(
    src: Path,
    dst: Path,
    *,
    migrated_paths: List[str],
    skipped_paths: List[str],
    skip_relative_paths: Optional[set[str]] = None,
    rel_prefix: str = "",
) -> None:
    if src.is_symlink() or not src.exists():
        return
    skip = {s.strip("/").strip() for s in (skip_relative_paths or set()) if s.strip()}
    dst.mkdir(parents=True, exist_ok=True)
    for child in list(src.iterdir()):
        if child.is_symlink():
            skipped_paths.append(str(child))
            continue
        rel = f"{rel_prefix}/{child.name}".strip("/")
        if rel in skip or child.name in skip:
            skipped_paths.append(str(child))
            continue
        target = dst / child.name
        if target.is_symlink():
            target.unlink()
        if not target.exists():
            shutil.move(str(child), str(target))
            migrated_paths.append(f"{child} -> {target}")
            continue
        if child.is_dir() and target.is_dir() and not child.is_symlink():
            _merge_move_tree(
                child,
                target,
                migrated_paths=migrated_paths,
                skipped_paths=skipped_paths,
                skip_relative_paths=skip,
                rel_prefix=rel,
            )
            try:
                child.rmdir()
            except OSError:
                pass
            continue
        skipped_paths.append(str(child))
    try:
        src.rmdir()
    except OSError:
        pass


def is_bash_workspace_admin(
    cmd_cfg: CommandToolsConfig,
    source: str,
    user_id: str,
    profile: Optional[Any] = None,
) -> bool:
    """
    是否对该 Core 关闭「按用户工作区隔离」并视为 bash 工作区管理员（cwd=base_dir，无 cd 笼）。

    优先级：CoreProfile.bash_workspace_admin → workspace_admin_memory_owners 列表。
    """
    if profile is not None and bool(getattr(profile, "bash_workspace_admin", False)):
        return True
    fe = validate_logic_namespace_segment(_ns_segment(source, "cli"), what="frontend")
    uid = validate_logic_namespace_segment(_ns_segment(user_id, "root"), what="user_id")
    mo = f"{fe}:{uid}"
    owners = {
        x.strip()
        for x in (cmd_cfg.workspace_admin_memory_owners or [])
        if x and x.strip()
    }
    return mo in owners


def resolve_bash_working_dir(
    cmd_cfg: CommandToolsConfig,
    user_id: str,
    *,
    source: str = "cli",
    profile: Optional[Any] = None,
    os_user: Optional[str] = None,
) -> str:
    """
    解析 BashRuntime 应使用的初始 cwd。

    开启隔离时，无论租户还是管理员都进入各自 canonical owner root；
    未开启隔离时回落到 ``command_tools.base_dir``。
    """
    if cmd_cfg.workspace_isolation_enabled:
        layout = ensure_workspace_owner_layout(
            cmd_cfg, user_id, source=source, profile=profile, os_user=os_user
        )
        return layout["owner_dir"]
    return (cmd_cfg.base_dir or ".").strip() or "."


def build_bash_workspace_guard_init(
    workspace_root_resolved: str,
    *,
    project_root: Optional[str] = None,
    memory_long_term_dir: Optional[str] = None,
    memory_owner_dir: Optional[str] = None,
    real_home: Optional[str] = None,
    extra_real_home_path_suffixes: Optional[List[str]] = None,
    jail_cd: bool = True,
) -> List[str]:
    """
    返回写入 bash 启动序列的脚本：覆盖 cd/pushd/popd；**HOME 即用户单元格根目录**
    （``MACCHIATO_WORKSPACE_ROOT``），不再嵌套 ``.sandbox_home``，避免「工作区里再套一层家目录」。

    并导出 ``MACCHIATO_PROJECT_ROOT``、``MACCHIATO_REAL_HOME``（进程级真实主目录）、记忆路径。

    在每次成功 cd 后用 pwd -P 校验是否仍位于 MACCHIATO_WORKSPACE_ROOT 之下。

    会话内 ``~`` / ``$HOME`` = 该用户数据根；需写**宿主机**用户主目录下路径时使用
    ``$MACCHIATO_REAL_HOME``（或经 ``request_permission`` 批准后的绝对路径）。

    ``HOME`` 设置后由 ``agent_core.bash_user_env`` 注入 **XDG 基线** 与 **类终端 PATH**
    （项目 / 工作区 node_modules、宿主常见工具链目录）；详见 ``render_terminal_like_bootstrap_bash``。

    ``jail_cd``：为 False 时不重写 cd/pushd/popd（配合以 Linux 用户 + DAC 隔离时使用）。
    """
    q = shlex.quote(str(Path(workspace_root_resolved).resolve()))
    pr = project_root or str(_PROJECT_ROOT.resolve())
    q_pr = shlex.quote(pr)
    q_real_home = shlex.quote(
        str(Path(real_home).resolve()) if real_home else str(Path.home().resolve())
    )
    extra_exports = ""
    if memory_long_term_dir:
        extra_exports += f'\nexport MACCHIATO_MEMORY_LONG_TERM={shlex.quote(memory_long_term_dir)}'
    if memory_owner_dir:
        extra_exports += f'\nexport MACCHIATO_MEMORY_OWNER_DIR={shlex.quote(memory_owner_dir)}'
    user_env = render_terminal_like_bootstrap_bash(
        extra_real_home_suffixes=list(extra_real_home_path_suffixes or []),
    )
    script = f"""
export MACCHIATO_REAL_HOME={q_real_home}
export MACCHIATO_WORKSPACE_ROOT={q}
export MACCHIATO_USER_ROOT="$MACCHIATO_WORKSPACE_ROOT"
export MACCHIATO_PROJECT_ROOT={q_pr}
export MACCHIATO_DIR="$MACCHIATO_WORKSPACE_ROOT/.macchiato"
mkdir -p "$MACCHIATO_WORKSPACE_ROOT" "$MACCHIATO_DIR" "$MACCHIATO_DIR/jobs" "$MACCHIATO_DIR/journal" "$MACCHIATO_DIR/rules" "$MACCHIATO_DIR/skills" "$MACCHIATO_DIR/scratch" || true
export HOME="$MACCHIATO_WORKSPACE_ROOT"{extra_exports}
{user_env}
unset CDPATH
{(
        """
cd() {
  builtin cd "$@" || return $?
  local here
  here=$(pwd -P)
  case "$here" in
    "$MACCHIATO_WORKSPACE_ROOT"|"$MACCHIATO_WORKSPACE_ROOT"/*) ;;
    *)
      echo "cd: 已阻止离开工作区 (macchiato)；允许的根：$MACCHIATO_WORKSPACE_ROOT" >&2
      builtin cd "$MACCHIATO_WORKSPACE_ROOT" || true
      return 1
      ;;
  esac
}
pushd() {
  builtin pushd "$@" || return $?
  local here
  here=$(pwd -P)
  case "$here" in
    "$MACCHIATO_WORKSPACE_ROOT"|"$MACCHIATO_WORKSPACE_ROOT"/*) ;;
    *)
      echo "pushd: 已阻止离开工作区 (macchiato)；允许的根：$MACCHIATO_WORKSPACE_ROOT" >&2
      builtin popd 2>/dev/null || true
      builtin cd "$MACCHIATO_WORKSPACE_ROOT" || true
      return 1
      ;;
  esac
}
popd() {
  builtin popd "$@" || return $?
  local here
  here=$(pwd -P)
  case "$here" in
    "$MACCHIATO_WORKSPACE_ROOT"|"$MACCHIATO_WORKSPACE_ROOT"/*) ;;
    *)
      echo "popd: 已阻止离开工作区 (macchiato)；允许的根：$MACCHIATO_WORKSPACE_ROOT" >&2
      builtin cd "$MACCHIATO_WORKSPACE_ROOT" || true
      return 1
      ;;
  esac
}
"""
        if jail_cd
        else ""
    )}
""".strip()
    return [script]


def build_bash_admin_bootstrap_init(
    base_dir_resolved: str,
    *,
    project_root: Optional[str] = None,
    memory_long_term_dir: Optional[str] = None,
    memory_owner_dir: Optional[str] = None,
    real_home: Optional[str] = None,
    extra_real_home_path_suffixes: Optional[List[str]] = None,
) -> List[str]:
    """
    管理员 OS 用户模式下的 bash 启动片段：cwd 通常为 ``command_tools.base_dir``（项目根），
    不重写 cd；导出与租户一致的 MACCHIATO_* 与 PATH/XDG 基线。
    """
    q = shlex.quote(str(Path(base_dir_resolved).resolve()))
    pr = project_root or str(_PROJECT_ROOT.resolve())
    q_pr = shlex.quote(pr)
    q_real_home = shlex.quote(
        str(Path(real_home).resolve()) if real_home else str(Path.home().resolve())
    )
    extra_exports = ""
    if memory_long_term_dir:
        extra_exports += f'\nexport MACCHIATO_MEMORY_LONG_TERM={shlex.quote(memory_long_term_dir)}'
    if memory_owner_dir:
        extra_exports += f'\nexport MACCHIATO_MEMORY_OWNER_DIR={shlex.quote(memory_owner_dir)}'
    user_env = render_terminal_like_bootstrap_bash(
        extra_real_home_suffixes=list(extra_real_home_path_suffixes or []),
    )
    script = f"""
export MACCHIATO_REAL_HOME={q_real_home}
export MACCHIATO_WORKSPACE_ROOT={q}
export MACCHIATO_USER_ROOT="$MACCHIATO_WORKSPACE_ROOT"
export MACCHIATO_PROJECT_ROOT={q_pr}
export MACCHIATO_DIR="$MACCHIATO_WORKSPACE_ROOT/.macchiato"
mkdir -p "$MACCHIATO_WORKSPACE_ROOT" "$MACCHIATO_DIR" "$MACCHIATO_DIR/jobs" "$MACCHIATO_DIR/journal" "$MACCHIATO_DIR/rules" "$MACCHIATO_DIR/skills" "$MACCHIATO_DIR/scratch" || true
export HOME="$MACCHIATO_WORKSPACE_ROOT"{extra_exports}
{user_env}
unset CDPATH
""".strip()
    return [script]


def remove_subagent_workspace_trees(
    cmd_cfg: CommandToolsConfig,
    sub_session_id: str,
) -> None:
    """
    删除 subagent 在隔离工作区下的目录（与 Bash 初始 cwd / ensure_workspace_owner_layout 一致）。

    - legacy: ``{workspace_base_dir}/subagent/{subagent_id}/``
    - os-home: ``{bash_os_user_home_base_dir}/{logic_user}/``（启用 Linux 用户隔离时）
    - ``/tmp/macchiato/subagent/{subagent_id}/``

    路径经 ``relative_to`` 校验，防止误删；目录不存在则跳过。
    供 CorePool.reap_zombie 在父会话拉取完整结果并收割 zombie 时调用。
    """
    sid = (sub_session_id or "").strip()
    if not sid.startswith("sub:"):
        return
    raw_id = sid[4:].strip()
    if not raw_id:
        return
    try:
        uid = validate_logic_namespace_segment(_ns_segment(raw_id, ""), what="subagent_id")
    except ValueError as exc:
        logger.warning(
            "remove_subagent_workspace_trees: invalid sub_session_id=%s: %s",
            sid,
            exc,
        )
        return

    base_data = Path((cmd_cfg.workspace_base_dir or "./data/workspace").strip()).resolve() / "subagent"
    owner_str = resolve_workspace_owner_dir(cmd_cfg, uid, source="subagent")
    owner_p = Path(owner_str).resolve()

    owner_safe = False
    try:
        owner_p.relative_to(base_data)
        owner_safe = True
    except ValueError:
        owner_safe = False

    if not owner_safe and should_use_os_home_for_logic_user(
        cmd_cfg, source="subagent", user_id=uid, profile=None
    ):
        posix_name = logic_os_user_name(
            "subagent",
            uid,
            prefix=str(getattr(cmd_cfg, "bash_os_tenant_user_prefix", "m_")),
        )
        expected_home = resolve_os_user_home(cmd_cfg, posix_name).resolve()
        # os-home 模式下 owner 应该精确落在该 logic 用户 home，避免误删其他目录。
        owner_safe = owner_p == expected_home

    if not owner_safe:
        logger.warning(
            "remove_subagent_workspace_trees: refused unexpected owner path owner=%s base=%s",
            owner_p,
            base_data,
        )
    elif owner_p.is_dir():
        shutil.rmtree(owner_p)
        logger.info("removed subagent workspace dir %s", owner_p)

    tmp_base = tmp_macchiato_base_dir().resolve() / "subagent"
    tmp_str = resolve_workspace_tmp_dir(cmd_cfg, uid, source="subagent")
    tmp_p = Path(tmp_str).resolve()
    try:
        tmp_p.relative_to(tmp_base)
    except ValueError:
        logger.warning(
            "remove_subagent_workspace_trees: refused path outside tmp subagent base tmp=%s base=%s",
            tmp_p,
            tmp_base,
        )
    else:
        if tmp_p.is_dir():
            shutil.rmtree(tmp_p)
            logger.info("removed subagent tmp workspace dir %s", tmp_p)
