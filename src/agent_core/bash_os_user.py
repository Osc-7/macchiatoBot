"""
Bash 会话以 Linux 系统用户（runuser）运行。

Principal 的 Linux 账号只由 principal_id 决定，CLI / 飞书登录绑定不再各自生成执行用户。
管理员的 sudoers / sudo group 挂在这个 Principal 账号上。群 Space 仍按频道和外部群 id 命名。
"""

from __future__ import annotations

import hashlib
import grp
import logging
import os
import pwd
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from agent_core.agent.memory_paths import validate_logic_namespace_segment

if TYPE_CHECKING:
    from agent_core.config import CommandToolsConfig

logger = logging.getLogger(__name__)

# Linux 用户名常用上限（含 systemd 等），保守取 31
POSIX_USER_NAME_MAX = 31

_SAFE_POSIX_BODY = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def _sanitize_segment(s: str, *, max_len: int) -> str:
    t = (s or "").strip().lower()
    t = re.sub(r"[^a-z0-9_-]+", "_", t)
    t = re.sub(r"_+", "_", t).strip("_")
    if not t:
        t = "u"
    if not t[0].isalpha() and t[0] != "_":
        t = "u" + t
    if len(t) > max_len:
        t = t[:max_len].rstrip("_") or "u"
    return t


def canonical_principal_os_user(principal_id: str, *, prefix: str = "m_") -> str:
    """Linux 用户名只由 Principal id 决定，不随登录频道变化。"""
    ref = (principal_id or "").strip() or "unknown"
    return logic_os_user_name("principal", ref, prefix=prefix)


def canonical_space_os_user(space_id: str, *, prefix: str = "m_") -> str:
    """Linux 用户名只由 Space id 决定，与群组频道解耦。"""
    ref = (space_id or "").strip() or "unknown"
    return logic_os_user_name("space", ref, prefix=prefix)


def resolve_owner_os_user(
    *,
    os_user: str | None = None,
    legacy_key: str | None = None,
    owner_ref: str | None = None,
    source: str | None = None,
    user_id: str | None = None,
    prefix: str = "m_",
) -> str:
    """解析 Linux 用户名。

    顺序：显式 os_user、owner_ref（Principal ``p_*`` / Space ``s_*``）、legacy_key、source+user_id。
    """
    explicit = (os_user or "").strip()
    if explicit:
        return explicit
    ref = (owner_ref or "").strip()
    if ref:
        if ref.startswith("s_"):
            return canonical_space_os_user(ref, prefix=prefix)
        return canonical_principal_os_user(ref, prefix=prefix)
    legacy = (legacy_key or "").strip()
    if legacy and ":" in legacy:
        src, _, uid = legacy.partition(":")
        src = src.strip()
        # legacy_key 形如 cli:local:1000 / feishu:ou_xxx —— uid 段可能含冒号，换下划线。
        uid = uid.strip().replace(":", "_").replace("/", "_")
        if src and uid:
            return logic_os_user_name(src, uid, prefix=prefix)
    src = (source or "").strip()
    uid = (user_id or "").strip()
    if src and uid:
        return logic_os_user_name(src, uid, prefix=prefix)
    return canonical_principal_os_user("unknown", prefix=prefix)


def logic_os_user_name(
    source: str,
    user_id: str,
    *,
    prefix: str = "m_",
    max_len: int = POSIX_USER_NAME_MAX,
) -> str:
    """
    将 (source, user_id) 映射为可审计的 POSIX 用户名，稳定且幂等。

    优先 ``{prefix}{frontend}_{user}``；超长则用 ``{prefix}{frontend}_{digest8}`` 等缩短形式。
    """
    fe = validate_logic_namespace_segment(
        (source or "").strip() or "cli", what="frontend"
    )
    uid = validate_logic_namespace_segment(
        (user_id or "").strip() or "root", what="user_id"
    )
    p = (prefix or "m_").strip() or "m_"
    if not p.endswith("_") and not p[-1].isalnum():
        p = p + "_"
    fe_s = _sanitize_segment(fe, max_len=16)
    uid_s = _sanitize_segment(uid, max_len=max_len)  # trimmed in candidate check

    digest8 = hashlib.sha256(f"{fe}\0{uid}".encode()).hexdigest()[:8]
    budget = max_len - len(p)
    if budget < 6:
        return (p + digest8)[:max_len]

    candidate = f"{p}{fe_s}_{uid_s}"
    if len(candidate) <= max_len and _SAFE_POSIX_BODY.match(candidate[len(p) :]):
        return candidate

    short = f"{p}{fe_s}_{digest8}"
    if len(short) <= max_len:
        return short
    return (p + digest8)[:max_len]


def memory_owner_key(source: str, user_id: str) -> str:
    fe = validate_logic_namespace_segment(
        (source or "").strip() or "cli", what="frontend"
    )
    uid = validate_logic_namespace_segment(
        (user_id or "").strip() or "root", what="user_id"
    )
    return f"{fe}:{uid}"


def resolve_admin_system_user(
    cmd_cfg: "CommandToolsConfig",
    *,
    source: str,
    user_id: str,
) -> Optional[str]:
    key = memory_owner_key(source, user_id)
    mapping: Dict[str, str] = getattr(cmd_cfg, "bash_os_admin_system_users", {}) or {}
    name = (mapping.get(key) or "").strip()
    return name or None


def runuser_available(runuser_path: str) -> bool:
    p = shutil.which(runuser_path) if not os.path.isabs(runuser_path) else runuser_path
    if not p:
        return False
    return os.path.isfile(p) and os.access(p, os.X_OK)


def platform_supports_runuser() -> bool:
    return sys.platform.startswith("linux")


def provision_system_user(
    posix_name: str,
    *,
    system: bool = True,
    comment: str = "macchiato bash",
    home_dir: Optional[Path] = None,
) -> None:
    """若系统用户不存在则 useradd（幂等）。需 root。"""
    check = subprocess.run(
        ["id", "-u", posix_name],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if check.returncode == 0:
        return
    args: List[str] = ["useradd", "-m", "-c", comment]
    if home_dir is not None:
        args.extend(["-d", str(home_dir)])
    if system:
        args.insert(1, "-r")
    args.append(posix_name)
    proc = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"useradd {posix_name} failed: {err}")


def _safe_contained_subpath(base_r: Path, rel: str) -> Optional[Path]:
    """Resolve ``base_r / rel`` only if NO component between base_r and leaf is a symlink."""
    cur = base_r
    for part in Path(rel).parts:
        cur = cur / part
        try:
            if cur.is_symlink():
                return None
        except OSError:
            return None
    try:
        resolved = cur.resolve()
        resolved.relative_to(base_r)
    except (OSError, ValueError):
        return None
    return resolved


def chown_tree_to_user(paths: List[Path], posix_name: str) -> None:
    """将路径及其内容递归 chown 为 posix 用户的主 UID/GID。需 root；非 root 时静默跳过。"""
    try:
        pw = pwd.getpwnam(posix_name)
    except KeyError as exc:
        raise RuntimeError(f"unknown system user: {posix_name}") from exc
    uid, gid = pw.pw_uid, pw.pw_gid

    for base in paths:
        try:
            if base.is_symlink() or not base.exists():
                continue
        except OSError:
            continue
        base_r = base.resolve()
        if not base_r.exists():
            continue
        skip_full_walk = False
        try:
            st = base_r.lstat()
            if st.st_uid == uid and st.st_gid == gid:
                # 常见重启路径：home 已属目标用户，跳过整树 walk（大 uploads 目录会卡死启动），
                # 但仍须校正 daemon 常写入的受管子目录（.macchiato / .agents / data/memory）。
                skip_full_walk = True
        except OSError:
            pass
        walk_roots: list[Path] = []
        if skip_full_walk:
            for rel in (".macchiato", ".agents", "data/memory", ".macchiato-owner.json"):
                cand = _safe_contained_subpath(base_r, rel)
                if cand is not None and cand.exists():
                    walk_roots.append(cand)
        else:
            walk_roots.append(base_r)

        for target_root in walk_roots:
            if target_root.is_file() or target_root.is_symlink():
                try:
                    os.chown(target_root, uid, gid, follow_symlinks=False)
                except OSError:
                    pass
                continue
            for root, dirs, files in os.walk(target_root, topdown=False, followlinks=False):
                root_p = Path(root)
                for name in files:
                    p = root_p / name
                    try:
                        os.chown(p, uid, gid, follow_symlinks=False)
                    except OSError:
                        pass
                for name in dirs:
                    p = root_p / name
                    try:
                        os.chown(p, uid, gid, follow_symlinks=False)
                    except OSError:
                        pass
            try:
                os.chown(target_root, uid, gid, follow_symlinks=False)
            except OSError:
                pass
        # 隔离租户目录收敛为 0700，避免同机其他 m_* 用户直接只读遍历家目录
        try:
            if base_r.is_dir() and base_r.name == posix_name:
                os.chmod(base_r, 0o700)
        except OSError:
            pass


def minimal_subprocess_env_for_runuser(
    *,
    cwd: Path,
    project_root: Path,
    macchiato_real_home: Path,
    home_for_session: Optional[Path] = None,
    target_user: Optional[str] = None,
) -> Dict[str, str]:
    """
    传给 runuser 子进程的环境（不全量继承服务进程，避免泄露机密 env 或 USER=root）。

    子 shell 内仍由 workspace / admin 启动脚本导出 MACCHIATO_* 与 PATH 片段。
    ``home_for_session``：会话 ``HOME``/``PWD`` 初始值；默认与 ``cwd`` 相同（租户工作区）。
    """
    home = home_for_session if home_for_session is not None else cwd
    base = {k: v for k, v in os.environ.items() if k in ("LANG", "LC_ALL", "LC_CTYPE")}
    base.setdefault("LANG", "C.UTF-8")
    effective_user = (target_user or "").strip()
    if not effective_user:
        env_user = (os.environ.get("USER") or "").strip()
        effective_user = "" if env_user == "root" else env_user
    base.update(
        {
            "MACCHIATO_BASH": "1",
            "HOME": str(home),
            "PWD": str(cwd),
            "USER": effective_user,
            "LOGNAME": effective_user,
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "TERM": os.environ.get("TERM", "dumb"),
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
            "MACCHIATO_PROJECT_ROOT": str(project_root.resolve()),
            "MACCHIATO_REAL_HOME": str(macchiato_real_home.resolve()),
        }
    )
    return base


def resolve_os_user_home(
    cmd_cfg: "CommandToolsConfig",
    posix_name: str,
) -> Path:
    """解析 Linux 用户 home；并与 ``bash_os_user_home_base_dir`` 对齐。

    若 passwd 中已有该用户但 ``pw_dir`` 不在配置的 home base 之下（例如旧安装留在
    ``/home/m_*``，而当前配置为测试或数据盘下的 base），则采用
    ``{bash_os_user_home_base_dir}/{posix_name}``，避免单测与可重复部署偏离预期。
    """
    raw_base = (getattr(cmd_cfg, "bash_os_user_home_base_dir", "/home") or "/home").strip()
    home_base = Path(raw_base).expanduser().resolve()
    candidate = (home_base / posix_name).resolve()
    try:
        pw_dir = Path(pwd.getpwnam(posix_name).pw_dir).resolve()
    except KeyError:
        return candidate
    if pw_dir == candidate:
        return pw_dir
    try:
        pw_dir.relative_to(home_base)
    except ValueError:
        return candidate
    return pw_dir


def should_use_os_home_for_logic_user(
    cmd_cfg: "CommandToolsConfig",
    *,
    source: str,
    user_id: str,
    profile: Optional[Any] = None,
) -> bool:
    """启用 Linux 用户与工作区隔离时，逻辑用户的 Linux home 即 canonical workspace/memory 根。"""
    return bool(
        getattr(cmd_cfg, "bash_os_user_enabled", False)
        and getattr(cmd_cfg, "workspace_isolation_enabled", False)
    )


def _user_in_group(username: str, group_name: str) -> bool:
    try:
        pw = pwd.getpwnam(username)
        gr = grp.getgrnam(group_name)
    except KeyError:
        return False
    if pw.pw_gid == gr.gr_gid:
        return True
    return username in set(gr.gr_mem or [])


_POSIX_USERNAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,30}$")


def _sudoers_dropin_path(cmd_cfg: "CommandToolsConfig", username: str) -> Path:
    base = Path(
        (getattr(cmd_cfg, "bash_os_admin_sudoers_dir", "/etc/sudoers.d") or "/etc/sudoers.d").strip()
    ).expanduser()
    safe_user = re.sub(r"[^a-zA-Z0-9_-]+", "_", username).strip("_") or "user"
    return base / f"macchiato-{safe_user}"


def _ensure_admin_home_owned(cmd_cfg: "CommandToolsConfig", username: str) -> None:
    home = resolve_os_user_home(cmd_cfg, username)
    home.mkdir(parents=True, exist_ok=True)
    chown_tree_to_user([home], username)


def _write_admin_sudoers_dropin(cmd_cfg: "CommandToolsConfig", username: str) -> None:
    if not _POSIX_USERNAME_RE.fullmatch(username or ""):
        raise ValueError(f"invalid POSIX username for sudoers drop-in: {username!r}")
    path = _sudoers_dropin_path(cmd_cfg, username)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = f"{username} ALL=(ALL) NOPASSWD:ALL\n"
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o440)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(tmp_path, 0o440)
        visudo = shutil.which("visudo")
        if visudo:
            proc = subprocess.run(
                [visudo, "-cf", str(tmp_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(
                    f"visudo rejected sudoers drop-in for {username}: "
                    f"{(proc.stderr or proc.stdout or '').strip()}"
                )
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _remove_admin_sudoers_dropin(cmd_cfg: "CommandToolsConfig", username: str) -> None:
    path = _sudoers_dropin_path(cmd_cfg, username)
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning(
            "reconcile_admin_linux_users: failed to remove sudoers drop-in %s: %s",
            path,
            exc,
        )


def _admin_logic_usernames(cmd_cfg: "CommandToolsConfig") -> Dict[str, str]:
    """Return workspace-admin memory owners mapped to their own logic Linux usernames."""
    out: Dict[str, str] = {}
    prefix = str(getattr(cmd_cfg, "bash_os_tenant_user_prefix", "m_"))
    for owner in getattr(cmd_cfg, "workspace_admin_memory_owners", []) or []:
        key = (owner or "").strip()
        if not key or ":" not in key:
            continue
        source, user_id = key.split(":", 1)
        try:
            out[key] = logic_os_user_name(source, user_id, prefix=prefix)
        except Exception as exc:
            logger.warning("invalid workspace admin owner %s: %s", key, exc)
    return out


def _admin_principal_os_users(cmd_cfg: "CommandToolsConfig") -> set[str]:
    """管理员 Principal 实际执行 bash 的 Linux 账号。

    ``workspace_admin_memory_owners`` 推出的逻辑用户名不一定等于 Principal.os_user。
    sudo 必须落在真正被 runuser 使用的那个账号上。
    """
    try:
        from system.automation.auth.store import (
            AuthStore,
            default_auth_db_path,
            principal_bash_identity,
        )
    except Exception:
        logger.debug("admin principal os_user lookup import failed", exc_info=True)
        return set()
    path = default_auth_db_path()
    if not Path(path).is_file():
        return set()
    owners = list(getattr(cmd_cfg, "workspace_admin_memory_owners", None) or [])
    prefix = str(getattr(cmd_cfg, "bash_os_tenant_user_prefix", "m_") or "m_")
    try:
        store = AuthStore(path)
    except Exception:
        logger.debug("admin principal os_user lookup open failed", exc_info=True)
        return set()
    try:
        rows = store._conn.execute(
            "SELECT principal_id FROM principals WHERE status='active'"
        ).fetchall()
        names: set[str] = set()
        for row in rows:
            name, is_admin = principal_bash_identity(
                store, str(row["principal_id"]), owners, prefix=prefix
            )
            if is_admin and name:
                names.add(name)
        return names
    except Exception:
        logger.debug("admin principal os_user lookup failed", exc_info=True)
        return set()
    finally:
        store.close()


def _linux_user_exists(username: str) -> bool:
    try:
        pwd.getpwnam(username)
    except KeyError:
        return False
    return True


def _run_user_admin(args: List[str]) -> bool:
    proc = subprocess.run(args, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        logger.warning("linux user command failed %s: %s", args, err)
        return False
    return True


def _dir_nbytes(path: Path) -> int:
    if not path.is_dir():
        return 0
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            try:
                total += (Path(root) / name).lstat().st_size
            except OSError:
                continue
    return total


def _park_linux_user(username: str) -> bool:
    """腾出已被占位账号占用的 Principal 用户名，家目录改名为 *.previous。"""
    try:
        pw = pwd.getpwnam(username)
    except KeyError:
        return True
    parked = f"m_park_{hashlib.sha256(username.encode()).hexdigest()[:8]}"
    if parked == username or _linux_user_exists(parked):
        logger.warning("cannot park linux user %s as %s", username, parked)
        return False
    if not _run_user_admin(["usermod", "-l", parked, username]):
        return False
    try:
        gr = grp.getgrgid(pwd.getpwnam(parked).pw_gid)
    except KeyError:
        gr = None
    if gr is not None and gr.gr_name == username:
        _run_user_admin(["groupmod", "-n", parked, username])
    home = Path(pw.pw_dir)
    if home.exists():
        parked_home = home.with_name(home.name + ".previous")
        idx = 2
        while parked_home.exists():
            parked_home = home.with_name(f"{home.name}.previous.{idx}")
            idx += 1
        try:
            home.rename(parked_home)
        except OSError as exc:
            logger.warning("failed to park home %s: %s", home, exc)
            return False
        _run_user_admin(["usermod", "-d", str(parked_home), parked])
    # 撤掉占位/归档账号的 sudo 组和 sudoers drop-in
    if _user_in_group(parked, "sudo"):
        _run_user_admin(["gpasswd", "-d", parked, "sudo"])
    for stale_name in (username, parked):
        dropin = Path("/etc/sudoers.d") / f"macchiato-{re.sub(r'[^a-zA-Z0-9_-]+', '_', stale_name).strip('_')}"
        try:
            dropin.unlink()
        except OSError:
            pass
    return True


def _rename_linux_user(old: str, new: str, home: Path) -> bool:
    if not _run_user_admin(["usermod", "-l", new, old]):
        return False
    try:
        gr = grp.getgrgid(pwd.getpwnam(new).pw_gid)
    except KeyError:
        gr = None
    if gr is not None and gr.gr_name == old:
        _run_user_admin(["groupmod", "-n", new, old])
    if not _run_user_admin(["usermod", "-d", str(home), "-m", new]):
        logger.warning("renamed %s to %s but failed to move home to %s", old, new, home)
    return True


def adopt_principal_linux_user(
    old: str, new: str, home: Path, *, prefix: str = "m_"
) -> bool:
    """把旧频道账号收成 Principal 账号。

    目标名还没人用时直接改名并搬走家目录。两边都在时，保留家目录更大的那一个；
    占位用的 Principal 账号会被改名让路，旧家目录挪到 Principal 路径下。
    """
    previous = (old or "").strip()
    target = (new or "").strip()
    if not target or previous == target:
        return True
    # 返回 True 表示 Linux 用户名已经是 target，调用方可以改数据库。
    # 旧账号还留在原地时必须返回 False，否则 sudo 会跟着一个空账号走。
    managed_prefix = (prefix or "m_").strip() or "m_"
    if previous and not previous.startswith(managed_prefix):
        logger.info("leave non-macchiato linux user %s in place", previous)
        return False
    if not previous or not _linux_user_exists(previous):
        return False
    if _linux_user_exists(target):
        try:
            old_home = Path(pwd.getpwnam(previous).pw_dir)
            new_home = Path(pwd.getpwnam(target).pw_dir)
        except KeyError:
            return False
        if _dir_nbytes(new_home) >= _dir_nbytes(old_home):
            logger.info(
                "principal user %s already holds the larger home; leaving %s",
                target,
                previous,
            )
            return False
        logger.info("adopting %s home into principal user %s", previous, target)
        if not _park_linux_user(target):
            return False
    return _rename_linux_user(previous, target, home)


def migrate_principal_os_identities(cmd_cfg: "CommandToolsConfig") -> None:
    """把已落库的频道 Linux 账号改成 principal_id 对应的账号。仅 root daemon 启动时跑。"""
    if os.geteuid() != 0:
        return
    if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get(
        "MACCHIATO_MIGRATE_PRINCIPAL_OS"
    ) != "1":
        return
    if not getattr(cmd_cfg, "bash_os_user_enabled", False):
        return
    try:
        from system.automation.auth.store import AuthStore, default_auth_db_path
    except Exception:
        logger.debug("principal os migration import failed", exc_info=True)
        return
    path = default_auth_db_path()
    if not Path(path).is_file():
        return
    prefix = str(getattr(cmd_cfg, "bash_os_tenant_user_prefix", "m_") or "m_")
    try:
        store = AuthStore(path)
    except Exception:
        logger.debug("principal os migration open failed", exc_info=True)
        return
    try:
        rows = store._conn.execute(
            "SELECT principal_id, os_user FROM principals WHERE status='active'"
        ).fetchall()
        for row in rows:
            principal_id = str(row["principal_id"])
            canonical = canonical_principal_os_user(principal_id, prefix=prefix)
            current = str(row["os_user"] or "").strip()
            home = resolve_os_user_home(cmd_cfg, canonical)
            if current and current != canonical:
                if not adopt_principal_linux_user(
                    current, canonical, home, prefix=prefix
                ):
                    logger.warning(
                        "principal os migration kept %s for %s",
                        current,
                        principal_id,
                    )
                    continue
            if current != canonical:
                store.assign_principal_os_user(principal_id, canonical)
                logger.info(
                    "principal os user %s: %s -> %s",
                    principal_id,
                    current or "(empty)",
                    canonical,
                )
    except Exception:
        logger.warning("principal os migration failed", exc_info=True)
    finally:
        store.close()


def _existing_managed_sudo_accounts(cmd_cfg: "CommandToolsConfig") -> set[str]:
    """Discover existing macchiato-managed accounts present in sudoers.d or sudo group."""
    found: set[str] = set()
    prefix = (
        getattr(cmd_cfg, "bash_os_tenant_user_prefix", "m_") or "m_"
    ).strip() or "m_"
    sudoers_dir = Path(
        (
            getattr(cmd_cfg, "bash_os_admin_sudoers_dir", "/etc/sudoers.d")
            or "/etc/sudoers.d"
        ).strip()
    ).expanduser()
    try:
        if sudoers_dir.is_dir():
            for item in sudoers_dir.glob("macchiato-*"):
                name = item.name[len("macchiato-") :]
                if name and _POSIX_USERNAME_RE.fullmatch(name):
                    found.add(name)
    except OSError:
        pass
    group_name = (
        getattr(cmd_cfg, "bash_os_admin_sudo_group", "sudo") or "sudo"
    ).strip()
    if group_name:
        try:
            gr = grp.getgrnam(group_name)
            for member in gr.gr_mem or []:
                m = str(member).strip()
                if m and (m.startswith(prefix) or m.startswith("m_park_")):
                    found.add(m)
        except KeyError:
            pass
    return found


def _auth_db_exists() -> bool:
    try:
        from system.automation.auth.store import default_auth_db_path

        return Path(default_auth_db_path()).is_file()
    except Exception:
        return False


def _admin_sudo_subjects(cmd_cfg: "CommandToolsConfig") -> tuple[set[str], set[str]]:
    """返回 (保留 sudo 的账号, 收回 sudo 的旧/已降权账号)。

    存在 principals.db 时以 Principal 管理员集合为唯一权威（即使最后一位管理员被降权，
    也不再回退给旧 logic_names 重新发 sudo）；同时扫描所有历史 principals、sudoers.d
    与 sudo 组中托管账号，确保已合并/删除/降权/parked 的旧管理员均收回 sudo。
    """
    principal_names = _admin_principal_os_users(cmd_cfg)
    logic_names = set(_admin_logic_usernames(cmd_cfg).values())
    legacy_names = {
        user.strip()
        for user in (getattr(cmd_cfg, "bash_os_admin_system_users", {}) or {}).values()
        if user and user.strip()
    }
    stored = _all_principal_os_users()
    managed = _existing_managed_sudo_accounts(cmd_cfg)
    if principal_names or _auth_db_exists():
        retire = (logic_names | legacy_names | stored | managed) - principal_names
        return principal_names, retire
    retire = (legacy_names | stored | managed) - logic_names
    return logic_names, retire


def _all_principal_os_users() -> set[str]:
    """Principals 表中所有（含 active/merged/disabled）Linux 用户名，供 sudo 对账收回。"""
    try:
        from system.automation.auth.store import AuthStore, default_auth_db_path
    except Exception:
        return set()
    path = default_auth_db_path()
    if not Path(path).is_file():
        return set()
    try:
        store = AuthStore(path)
    except Exception:
        return set()
    try:
        rows = store._conn.execute(
            "SELECT os_user FROM principals WHERE os_user IS NOT NULL AND os_user != ''"
        ).fetchall()
    finally:
        store.close()
    return {
        str(row["os_user"] or "").strip()
        for row in rows
        if str(row["os_user"] or "").strip()
    }


def reconcile_admin_sudo_group(cmd_cfg: "CommandToolsConfig") -> None:
    """root daemon 启动时按管理员逻辑用户对账 sudo group 成员。"""
    if not getattr(cmd_cfg, "bash_os_user_enabled", False):
        return
    if not getattr(cmd_cfg, "bash_os_admin_manage_sudo_group", True):
        return
    if os.geteuid() != 0:
        logger.debug("skip reconcile_admin_sudo_group: not running as root")
        return

    group_name = (
        getattr(cmd_cfg, "bash_os_admin_sudo_group", "sudo") or "sudo"
    ).strip()
    if not group_name:
        return

    desired_usernames, legacy_usernames = _admin_sudo_subjects(cmd_cfg)

    for username in sorted(desired_usernames):
        in_group = _user_in_group(username, group_name)
        if not in_group:
            proc = subprocess.run(
                ["usermod", "-aG", group_name, username],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()
                logger.warning(
                    "reconcile_admin_sudo_group: failed to add %s to %s: %s",
                    username,
                    group_name,
                    err,
                )

    for username in sorted(legacy_usernames - desired_usernames):
        if _user_in_group(username, group_name):
            proc = subprocess.run(
                ["gpasswd", "-d", username, group_name],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()
                logger.warning(
                    "reconcile_admin_sudo_group: failed to remove %s from %s: %s",
                    username,
                    group_name,
                    err,
                )


def reconcile_admin_linux_users(cmd_cfg: "CommandToolsConfig") -> None:
    """root daemon 启动时统一对账管理员逻辑用户的 home / sudo group / sudoers drop-in。"""
    if not getattr(cmd_cfg, "bash_os_user_enabled", False):
        return
    if os.geteuid() != 0:
        logger.debug("skip reconcile_admin_linux_users: not running as root")
        return

    migrate_principal_os_identities(cmd_cfg)
    desired_usernames, retire_usernames = _admin_sudo_subjects(cmd_cfg)
    if desired_usernames:
        logger.info(
            "reconcile_admin_linux_users: reconciling %d admin user(s)",
            len(desired_usernames),
        )

    for username in sorted(desired_usernames):
        logger.info("reconcile_admin_linux_users: ensuring %s", username)
        try:
            home = resolve_os_user_home(cmd_cfg, username)
            if getattr(cmd_cfg, "bash_os_auto_provision_users", True):
                provision_system_user(
                    username,
                    system=True,
                    comment="macchiato bash admin",
                    home_dir=home,
                )
            _ensure_admin_home_owned(cmd_cfg, username)
        except Exception as exc:
            logger.warning(
                "reconcile_admin_linux_users: failed to ensure admin logic user %s: %s",
                username,
                exc,
            )

        if getattr(cmd_cfg, "bash_os_admin_manage_sudo_nopasswd", True):
            try:
                _write_admin_sudoers_dropin(cmd_cfg, username)
            except Exception as exc:
                logger.warning(
                    "reconcile_admin_linux_users: failed to write sudoers drop-in for %s: %s",
                    username,
                    exc,
                )

    if getattr(cmd_cfg, "bash_os_admin_manage_sudo_nopasswd", True):
        for username in sorted(retire_usernames):
            _remove_admin_sudoers_dropin(cmd_cfg, username)

    reconcile_admin_sudo_group(cmd_cfg)


def resolve_bash_run_as_user(
    cmd_cfg: "CommandToolsConfig",
    *,
    source: str,
    user_id: str,
    ws_restricted: bool,
    profile: Optional[Any] = None,
    os_user: Optional[str] = None,
) -> Tuple[Optional[str], str]:
    """
    返回 (posix_name, skip_reason)。

    skip_reason 为 ``ok`` 表示应使用 runuser；否则为简短机器可读原因（未启用、非 Linux、无 runuser 等）。
    """
    from agent_core.agent.workspace_paths import is_bash_workspace_admin

    if not getattr(cmd_cfg, "bash_os_user_enabled", False):
        return None, "os_user_disabled"
    if not platform_supports_runuser():
        return None, "not_linux"
    ru = getattr(cmd_cfg, "bash_runuser_path", "/sbin/runuser")
    if not runuser_available(ru):
        logger.warning("bash_os_user_enabled but runuser not executable: %s", ru)
        return None, "runuser_missing"

    admin = is_bash_workspace_admin(cmd_cfg, source, user_id, profile)
    if not ws_restricted and not admin:
        return None, "not_isolated"

    prefix = getattr(cmd_cfg, "bash_os_tenant_user_prefix", "m_")
    return (
        resolve_owner_os_user(
            os_user=os_user,
            source=source,
            user_id=user_id,
            prefix=str(prefix),
        ),
        "ok",
    )
