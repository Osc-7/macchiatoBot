"""Helpers for agent memory path resolution and session identifiers."""

from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent_core.config import Config, MemoryConfig

_NS_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _ns_segment(value: str, default: str) -> str:
    """规范化命名空间片段，空则用默认值。"""
    return (value or "").strip() or default


def validate_logic_namespace_segment(value: str, *, what: str = "segment") -> str:
    """
    校验多前端/多用户下的逻辑命名片段（frontend、user_id 等）。

    禁止路径穿越与冒号（session_id / memory_owner 用冒号拼接）。
    允许 Unicode 字符（支持中文用户名等），现代文件系统都支持。
    """
    s = (value or "").strip()
    if not s:
        raise ValueError(f"{what} 不能为空")
    if len(s) > 128:
        raise ValueError(f"{what} 过长（最多 128 字符）")
    if s in (".", "..") or any(c in s for c in "/\\:"):
        raise ValueError(f"{what} 不能包含路径分隔符或冒号")
    # 允许 Unicode（中文用户名等），只禁止路径穿越字符
    return s


def ensure_real_directory(path: Path) -> bool:
    """创建真实目录。断掉的符号链接先删掉，避免 mkdir 抛 FileExistsError。"""
    if path.is_symlink() and not path.is_dir():
        path.unlink()
    if path.exists():
        if not path.is_dir():
            raise ValueError(f"路径已存在且不是目录: {path}")
        return False
    path.mkdir(parents=True, exist_ok=True)
    return True


def ensure_memory_owner_layout(
    mem_cfg: MemoryConfig,
    user_id: str,
    *,
    source: str = "cli",
    config: Optional[Config] = None,
    os_user: Optional[str] = None,
    owner_dir_override: Optional[str] = None,
) -> Dict[str, Any]:
    """
    在 data/memory/{frontend}/{user}/（或 Principal 权威目录 / OS home）下创建标准目录布局（幂等）。

    返回 memory_owner、default_session_id、已新建的路径列表等。
    """
    fe = validate_logic_namespace_segment(_ns_segment(source, "cli"), what="frontend")
    uid = validate_logic_namespace_segment(_ns_segment(user_id, "root"), what="user_id")
    paths = resolve_memory_owner_paths(
        mem_cfg,
        uid,
        config=config,
        source=fe,
        os_user=os_user,
        owner_dir_override=owner_dir_override,
    )
    owner = Path(paths["chat_history_db_path"]).parent
    long_term = Path(paths["long_term_dir"])
    content = Path(paths["content_dir"])
    created_paths: List[str] = []
    for p in (owner, long_term, content, owner / "corpus"):
        if ensure_real_directory(p):
            created_paths.append(str(p))
    home_marker = _logic_user_marker_path(
        config, source=fe, user_id=uid, os_user=os_user
    )
    if home_marker is not None:
        if not home_marker.parent.exists():
            home_marker.parent.mkdir(parents=True, exist_ok=True)
        if not home_marker.exists():
            home_marker.write_text(
                json.dumps(
                    {
                        "frontend": fe,
                        "user_id": uid,
                        "memory_owner": f"{fe}:{uid}",
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            created_paths.append(str(home_marker))
    return {
        "frontend": fe,
        "user_id": uid,
        "memory_owner": f"{fe}:{uid}",
        "default_session_id": f"{fe}:{uid}",
        "owner_dir": str(owner),
        "paths": paths,
        "created_paths": created_paths,
    }


def list_user_ids_under_frontend(mem_cfg: MemoryConfig, *, frontend: str = "cli") -> List[str]:
    """列出磁盘上某 frontend 下已有记忆目录的 user_id（仅一级子目录名）。"""
    fe = validate_logic_namespace_segment(_ns_segment(frontend, "cli"), what="frontend")
    base = Path((mem_cfg.memory_base_dir or "./data/memory").strip()) / fe
    names: List[str] = []
    if base.is_dir():
        for p in sorted(base.iterdir()):
            if p.is_dir() and not p.name.startswith("."):
                names.append(p.name)
    return names


def effective_memory_namespace_from_execution_context(exec_ctx: dict) -> tuple[str, str]:
    """
    解析 data/memory/{frontend}/{user}/ 所需的 frontend 与 user_id。

    优先使用自动化任务在 __execution_context__ 中注入的 memory_owner（如 feishu:ou_xxx），
    否则使用 source + user_id。供 file_tools 将 ``MEMORY.md`` 映射到对应用户的 long_term 路径。
    """
    mo = (exec_ctx.get("memory_owner") or "").strip()
    if mo and ":" in mo:
        left, right = mo.split(":", 1)
        left, right = left.strip(), right.strip()
        if left and right:
            return left, right
    src = (exec_ctx.get("source") or "").strip() or "cli"
    uid = (exec_ctx.get("user_id") or "").strip() or "root"
    return src, uid


def resolve_memory_owner_paths(
    mem_cfg: MemoryConfig,
    user_id: str,
    config: Optional[Config] = None,
    source: str = "cli",
    *,
    os_user: Optional[str] = None,
    owner_dir_override: Optional[str] = None,
) -> Dict[str, str]:
    """
    计算记忆库路径：优先 ``owner_dir_override``（Principal/Space 权威目录），
    其次在启用 Linux OS 隔离时与 ``resolve_owner_os_user`` 保持一致，最后回退
    ``data/memory/{frontend}/{user}/``。
    """
    frontend_id = _ns_segment(source, "cli")
    uid = _ns_segment(user_id, "root")
    override = (owner_dir_override or "").strip()
    if override:
        owner_dir = Path(override)
    elif _should_use_os_home_layout(config, source=frontend_id, user_id=uid):
        owner_dir = _resolve_os_home_memory_owner_dir(
            config, source=frontend_id, user_id=uid, os_user=os_user
        )
    else:
        base = Path((mem_cfg.memory_base_dir or "./data/memory").strip())
        owner_dir = base / frontend_id / uid

    # 统一按 data/memory/{frontend}/{user}/ 划分，不使用 data/memory/long_term/shuiyuan
    long_term_dir = owner_dir / "long_term"
    content_dir = owner_dir / "content"
    corpus_dir = owner_dir / "corpus"
    chat_db_path = owner_dir / "chat_history.db"
    memory_md_path = long_term_dir / "MEMORY.md"

    checkpoint_path = owner_dir / "checkpoint.json"

    return {
        "long_term_dir": str(long_term_dir),
        "content_dir": str(content_dir),
        "corpus_dir": str(corpus_dir),
        "chat_history_db_path": str(chat_db_path),
        "memory_md_path": str(memory_md_path),
        "checkpoint_path": str(checkpoint_path),
    }

def get_kernel_shutdown_at_path(mem_cfg: MemoryConfig) -> str:
    """
    Kernel 关闭时写入的时间戳文件路径（进程级单例）。

    用于下次启动时计算 elapsed = shutdown_at - checkpoint.last_active_at，
    判断 core 是否已过期并正确恢复剩余 TTL。
    """
    base = Path((mem_cfg.memory_base_dir or "./data/memory").strip())
    return str(base / ".kernel_last_shutdown_at")


def _should_use_os_home_layout(
    config: Optional[Config],
    *,
    source: str,
    user_id: str,
) -> bool:
    if config is None:
        return False
    cmd_cfg = getattr(config, "command_tools", None)
    if cmd_cfg is None:
        return False
    from agent_core.bash_os_user import should_use_os_home_for_logic_user

    return should_use_os_home_for_logic_user(
        cmd_cfg, source=source, user_id=user_id, profile=None
    )


def _resolve_os_home_memory_owner_dir(
    config: Optional[Config],
    *,
    source: str,
    user_id: str,
    os_user: Optional[str] = None,
) -> Path:
    if config is None:
        raise ValueError("config is required for os-home memory layout")
    from agent_core.bash_os_user import (
        resolve_os_user_home,
        resolve_owner_os_user,
    )

    cmd_cfg = config.command_tools
    posix_name = resolve_owner_os_user(
        os_user=os_user,
        source=source,
        user_id=user_id,
        prefix=str(getattr(cmd_cfg, "bash_os_tenant_user_prefix", "m_")),
    )
    home_dir = resolve_os_user_home(cmd_cfg, posix_name)
    return home_dir / "data" / "memory"


def _logic_user_marker_path(
    config: Optional[Config],
    *,
    source: str,
    user_id: str,
    os_user: Optional[str] = None,
) -> Optional[Path]:
    if not _should_use_os_home_layout(config, source=source, user_id=user_id):
        return None
    if config is None:
        return None
    from agent_core.bash_os_user import (
        resolve_os_user_home,
        resolve_owner_os_user,
    )

    cmd_cfg = config.command_tools
    posix_name = resolve_owner_os_user(
        os_user=os_user,
        source=source,
        user_id=user_id,
        prefix=str(getattr(cmd_cfg, "bash_os_tenant_user_prefix", "m_")),
    )
    return resolve_os_user_home(cmd_cfg, posix_name) / ".macchiato-owner.json"


def new_session_id() -> str:
    return f"sess-{int(time.time())}-{uuid.uuid4().hex[:6]}"
