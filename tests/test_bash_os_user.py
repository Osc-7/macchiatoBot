"""bash_os_user：逻辑用户到 Linux 用户名与 runuser 解析。"""

import grp
import sys
from types import SimpleNamespace

import pytest

from agent_core.bash_os_user import (
    logic_os_user_name,
    memory_owner_key,
    reconcile_admin_linux_users,
    reconcile_admin_sudo_group,
    resolve_admin_system_user,
    resolve_os_user_home,
    resolve_bash_run_as_user,
)
from agent_core.config import CommandToolsConfig
from agent_core.kernel_interface.profile import CoreProfile


def test_memory_owner_key() -> None:
    assert memory_owner_key("cli", "root") == "cli:root"
    assert memory_owner_key("feishu", "ou_abc") == "feishu:ou_abc"


def test_logic_os_user_name_short() -> None:
    n = logic_os_user_name("cli", "alice", prefix="m_")
    assert n.startswith("m_")
    assert "cli" in n or "alice" in n
    assert len(n) <= 31


def test_logic_os_user_name_long_user_id_stable() -> None:
    long_uid = "u" * 100
    a = logic_os_user_name("feishu", long_uid, prefix="m_")
    b = logic_os_user_name("feishu", long_uid, prefix="m_")
    assert a == b
    assert len(a) <= 31


def test_resolve_os_user_home_uses_configured_base(tmp_path) -> None:
    cfg = CommandToolsConfig(
        bash_os_user_enabled=True,
        bash_os_user_home_base_dir=str(tmp_path / "homes"),
    )
    home = resolve_os_user_home(cfg, "m_cli_alice")
    assert home == (tmp_path / "homes" / "m_cli_alice").resolve()


def test_resolve_bash_run_as_user_disabled() -> None:
    cfg = CommandToolsConfig(bash_os_user_enabled=False)
    u, reason = resolve_bash_run_as_user(
        cfg, source="cli", user_id="x", ws_restricted=True, profile=None
    )
    assert u is None
    assert reason == "os_user_disabled"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runuser path Linux-only")
def test_resolve_bash_run_as_user_tenant_when_enabled() -> None:
    cfg = CommandToolsConfig(
        bash_os_user_enabled=True,
        workspace_isolation_enabled=True,
        workspace_admin_memory_owners=[],
    )
    u, reason = resolve_bash_run_as_user(
        cfg, source="cli", user_id="bob", ws_restricted=True, profile=None
    )
    if reason == "runuser_missing":
        pytest.skip("no /sbin/runuser in environment")
    assert reason == "ok"
    assert u is not None
    assert u.startswith("m_")


def test_resolve_bash_run_as_user_admin_uses_logic_user() -> None:
    cfg = CommandToolsConfig(
        bash_os_user_enabled=True,
        workspace_isolation_enabled=True,
        workspace_admin_memory_owners=["cli:root"],
    )
    u, reason = resolve_bash_run_as_user(
        cfg,
        source="cli",
        user_id="root",
        ws_restricted=False,
        profile=None,
    )
    if not sys.platform.startswith("linux"):
        assert u is None
        return
    if reason == "runuser_missing":
        pytest.skip("no /sbin/runuser in environment")
    assert reason == "ok"
    assert u == "m_cli_root"


def test_resolve_bash_run_as_user_admin_needs_no_legacy_mapping() -> None:
    from agent_core.bash_os_user import runuser_available

    if not sys.platform.startswith("linux") or not runuser_available("/sbin/runuser"):
        pytest.skip("need Linux with runuser")
    cfg = CommandToolsConfig(
        bash_os_user_enabled=True,
        workspace_isolation_enabled=True,
        workspace_admin_memory_owners=["cli:root"],
        bash_os_admin_system_users={},
    )
    u, reason = resolve_bash_run_as_user(
        cfg,
        source="cli",
        user_id="root",
        ws_restricted=False,
        profile=None,
    )
    assert u == "m_cli_root"
    assert reason == "ok"


def test_resolve_bash_run_as_user_profile_admin() -> None:
    cfg = CommandToolsConfig(
        bash_os_user_enabled=True,
        workspace_isolation_enabled=True,
        workspace_admin_memory_owners=[],
    )
    u, reason = resolve_bash_run_as_user(
        cfg,
        source="cli",
        user_id="alice",
        ws_restricted=True,
        profile=CoreProfile(bash_workspace_admin=True),
    )
    if not sys.platform.startswith("linux"):
        assert u is None
        return
    if reason == "runuser_missing":
        pytest.skip("no /sbin/runuser in environment")
    assert reason == "ok"
    assert u == "m_cli_alice"


def test_resolve_admin_system_user() -> None:
    cfg = CommandToolsConfig(
        bash_os_admin_system_users={"cli:root": "mac_admin"},
    )
    assert resolve_admin_system_user(cfg, source="cli", user_id="root") == "mac_admin"
    assert resolve_admin_system_user(cfg, source="cli", user_id="alice") is None


def test_reconcile_admin_sudo_group(monkeypatch) -> None:
    cfg = CommandToolsConfig(
        bash_os_user_enabled=True,
        bash_os_admin_manage_sudo_group=True,
        bash_os_admin_sudo_group="sudo",
        workspace_admin_memory_owners=["cli:root"],
        bash_os_admin_system_users={
            "cli:root": "mac_admin",
            "cli:old": "old_admin",
        },
    )

    called: list[list[str]] = []

    monkeypatch.setenv("MACCHIATO_AUTH_DB", "/tmp/macchiato-missing-principals.db")
    monkeypatch.setattr("agent_core.bash_os_user.os.geteuid", lambda: 0)
    monkeypatch.setattr(
        "agent_core.bash_os_user.pwd.getpwnam",
        lambda user: SimpleNamespace(pw_gid=100 if user == "m_cli_root" else 101),
    )
    monkeypatch.setattr(
        "agent_core.bash_os_user.grp.getgrnam",
        lambda group: SimpleNamespace(
            gr_gid=999,
            gr_mem=["mac_admin", "old_admin"],
        ),
    )

    def _run(args, capture_output, text, timeout):
        called.append(args)
        return SimpleNamespace(returncode=0, stderr="", stdout="")

    monkeypatch.setattr("agent_core.bash_os_user.subprocess.run", _run)

    reconcile_admin_sudo_group(cfg)

    assert ["usermod", "-aG", "sudo", "m_cli_root"] in called
    assert ["gpasswd", "-d", "mac_admin", "sudo"] in called
    assert ["gpasswd", "-d", "old_admin", "sudo"] in called


def test_reconcile_admin_linux_users_repairs_home_and_sudoers(tmp_path, monkeypatch) -> None:
    cfg = CommandToolsConfig(
        bash_os_user_enabled=True,
        bash_os_user_home_base_dir=str(tmp_path / "homes"),
        bash_os_admin_manage_sudo_group=False,
        bash_os_admin_manage_sudo_nopasswd=True,
        bash_os_admin_sudoers_dir=str(tmp_path / "sudoers.d"),
        workspace_admin_memory_owners=["cli:root"],
        bash_os_admin_system_users={"cli:root": "mac_admin"},
    )

    home = tmp_path / "homes" / "m_cli_root"
    chowned: list[str] = []
    provisioned: list[tuple[str, str]] = []

    monkeypatch.setenv("MACCHIATO_AUTH_DB", "/tmp/macchiato-missing-principals.db")
    monkeypatch.setattr("agent_core.bash_os_user.os.geteuid", lambda: 0)
    monkeypatch.setattr(
        "agent_core.bash_os_user.pwd.getpwnam",
        lambda user: SimpleNamespace(
            pw_gid=1000,
            pw_uid=1000,
            pw_dir=str(home),
        ),
    )
    monkeypatch.setattr(
        "agent_core.bash_os_user.chown_tree_to_user",
        lambda paths, username: chowned.extend(str(p) for p in paths),
    )
    monkeypatch.setattr(
        "agent_core.bash_os_user.provision_system_user",
        lambda username, system, comment, home_dir: provisioned.append(
            (username, str(home_dir))
        ),
    )

    reconcile_admin_linux_users(cfg)

    assert ("m_cli_root", str(home)) in provisioned
    assert str(home) in chowned
    sudoers = tmp_path / "sudoers.d" / "macchiato-m_cli_root"
    assert sudoers.read_text(encoding="utf-8") == "m_cli_root ALL=(ALL) NOPASSWD:ALL\n"
    assert oct(sudoers.stat().st_mode & 0o777) == "0o440"


def test_reconcile_admin_linux_users_removes_stale_sudoers(tmp_path, monkeypatch) -> None:
    cfg = CommandToolsConfig(
        bash_os_user_enabled=True,
        bash_os_admin_manage_sudo_group=False,
        bash_os_admin_manage_sudo_nopasswd=True,
        bash_os_admin_sudoers_dir=str(tmp_path / "sudoers.d"),
        workspace_admin_memory_owners=[],
        bash_os_admin_system_users={"cli:root": "mac_admin"},
    )
    sudoers = tmp_path / "sudoers.d" / "macchiato-mac_admin"
    sudoers.parent.mkdir(parents=True, exist_ok=True)
    sudoers.write_text("stale\n", encoding="utf-8")

    monkeypatch.setenv("MACCHIATO_AUTH_DB", "/tmp/macchiato-missing-principals.db")
    monkeypatch.setattr("agent_core.bash_os_user.os.geteuid", lambda: 0)

    reconcile_admin_linux_users(cfg)

    assert not sudoers.exists()


def test_reconcile_admin_sudo_follows_principal_os_user(tmp_path, monkeypatch) -> None:
    from system.automation.auth.store import AuthStore

    auth_db = tmp_path / "principals.db"
    store = AuthStore(str(auth_db))
    store.ensure_principal(
        display_name="owner",
        memory_dir=str(tmp_path / "mem"),
        os_user="m_principal_owner",
        legacy_key="feishu:ou_owner",
    )
    store.close()
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))

    cfg = CommandToolsConfig(
        bash_os_user_enabled=True,
        bash_os_user_home_base_dir=str(tmp_path / "homes"),
        bash_os_admin_manage_sudo_group=False,
        bash_os_admin_manage_sudo_nopasswd=True,
        bash_os_admin_sudoers_dir=str(tmp_path / "sudoers.d"),
        workspace_admin_memory_owners=["feishu:ou_owner"],
        bash_os_admin_system_users={},
    )
    home = tmp_path / "homes" / "m_principal_owner"
    monkeypatch.setattr("agent_core.bash_os_user.os.geteuid", lambda: 0)
    monkeypatch.setattr(
        "agent_core.bash_os_user.pwd.getpwnam",
        lambda user: SimpleNamespace(pw_gid=1000, pw_uid=1000, pw_dir=str(home)),
    )
    monkeypatch.setattr("agent_core.bash_os_user.chown_tree_to_user", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "agent_core.bash_os_user.provision_system_user", lambda *_a, **_k: None
    )

    reconcile_admin_linux_users(cfg)

    dropin = tmp_path / "sudoers.d" / "macchiato-m_principal_owner"
    assert dropin.read_text(encoding="utf-8") == (
        "m_principal_owner ALL=(ALL) NOPASSWD:ALL\n"
    )


def test_migrate_principal_os_user_renames_channel_account(tmp_path, monkeypatch) -> None:
    from agent_core.bash_os_user import (
        canonical_principal_os_user,
        migrate_principal_os_identities,
    )
    from system.automation.auth.store import AuthStore

    auth_db = tmp_path / "principals.db"
    store = AuthStore(str(auth_db))
    principal = store.ensure_principal(
        display_name="owner",
        memory_dir=str(tmp_path / "mem"),
        os_user="m_feishu_old",
        legacy_key="feishu:ou_old",
    )
    store.close()
    canonical = canonical_principal_os_user(principal.principal_id)
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))
    monkeypatch.setenv("MACCHIATO_MIGRATE_PRINCIPAL_OS", "1")
    monkeypatch.setattr("agent_core.bash_os_user.os.geteuid", lambda: 0)

    users = {"m_feishu_old"}

    def getpwnam(name: str):
        if name not in users:
            raise KeyError(name)
        return SimpleNamespace(pw_uid=4, pw_gid=4, pw_dir=f"/home/{name}", pw_name=name)

    calls: list[list[str]] = []

    def run(args, capture_output, text, timeout):
        calls.append(list(args))
        if list(args[:2]) == ["usermod", "-l"]:
            users.discard(args[3])
            users.add(args[2])
        return SimpleNamespace(returncode=0, stderr="", stdout="")

    monkeypatch.setattr("agent_core.bash_os_user.pwd.getpwnam", getpwnam)
    monkeypatch.setattr(
        "agent_core.bash_os_user.grp.getgrgid",
        lambda gid: SimpleNamespace(gr_name="m_feishu_old", gr_gid=gid),
    )
    monkeypatch.setattr("agent_core.bash_os_user.subprocess.run", run)

    migrate_principal_os_identities(
        CommandToolsConfig(
            bash_os_user_enabled=True,
            bash_os_user_home_base_dir=str(tmp_path / "homes"),
        )
    )

    assert ["usermod", "-l", canonical, "m_feishu_old"] in calls
    checked = AuthStore(str(auth_db))
    saved = checked.get_principal(principal.principal_id)
    checked.close()
    assert saved is not None
    assert saved.os_user == canonical


def test_migrate_keeps_os_user_when_rename_fails(tmp_path, monkeypatch) -> None:
    from agent_core.bash_os_user import migrate_principal_os_identities
    from system.automation.auth.store import AuthStore

    auth_db = tmp_path / "principals.db"
    store = AuthStore(str(auth_db))
    principal = store.ensure_principal(
        display_name="owner",
        memory_dir=str(tmp_path / "mem"),
        os_user="m_feishu_old",
        legacy_key="feishu:ou_old",
    )
    store.close()
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))
    monkeypatch.setenv("MACCHIATO_MIGRATE_PRINCIPAL_OS", "1")
    monkeypatch.setattr("agent_core.bash_os_user.os.geteuid", lambda: 0)

    def getpwnam(name: str):
        if name != "m_feishu_old":
            raise KeyError(name)
        return SimpleNamespace(pw_uid=4, pw_gid=4, pw_dir=f"/home/{name}", pw_name=name)

    def run(args, capture_output, text, timeout):
        return SimpleNamespace(returncode=1, stderr="busy", stdout="")

    monkeypatch.setattr("agent_core.bash_os_user.pwd.getpwnam", getpwnam)
    monkeypatch.setattr(
        "agent_core.bash_os_user.grp.getgrgid",
        lambda gid: SimpleNamespace(gr_name="m_feishu_old", gr_gid=gid),
    )
    monkeypatch.setattr("agent_core.bash_os_user.subprocess.run", run)

    migrate_principal_os_identities(
        CommandToolsConfig(
            bash_os_user_enabled=True,
            bash_os_user_home_base_dir=str(tmp_path / "homes"),
        )
    )

    checked = AuthStore(str(auth_db))
    saved = checked.get_principal(principal.principal_id)
    checked.close()
    assert saved is not None
    assert saved.os_user == "m_feishu_old"


def test_demoted_admin_principal_retires_sudo(tmp_path, monkeypatch) -> None:
    from agent_core.bash_os_user import _admin_sudo_subjects
    from system.automation.auth.store import AuthStore

    auth_db = tmp_path / "principals.db"
    store = AuthStore(str(auth_db))
    store.ensure_principal(
        display_name="active_admin",
        memory_dir=str(tmp_path / "mem1"),
        os_user="m_p_admin",
        role="admin",
        legacy_key="feishu:ou_admin",
    )
    store.ensure_principal(
        display_name="demoted_user",
        memory_dir=str(tmp_path / "mem2"),
        os_user="m_p_demoted",
        role="user",
        legacy_key="feishu:ou_demoted",
    )
    store.close()
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))

    cfg = CommandToolsConfig(
        bash_os_user_enabled=True,
        workspace_admin_memory_owners=["feishu:ou_admin"],
        bash_os_admin_system_users={},
    )
    keep, retire = _admin_sudo_subjects(cfg)
    assert keep == {"m_p_admin"}
    assert "m_p_demoted" in retire


def test_minimal_subprocess_env_for_runuser_never_leaks_root_user(tmp_path, monkeypatch) -> None:
    from agent_core.bash_os_user import minimal_subprocess_env_for_runuser

    monkeypatch.setenv("USER", "root")
    env_explicit = minimal_subprocess_env_for_runuser(
        cwd=tmp_path,
        project_root=tmp_path,
        macchiato_real_home=tmp_path,
        target_user="m_p_tenant",
    )
    assert env_explicit["USER"] == "m_p_tenant"
    assert env_explicit["LOGNAME"] == "m_p_tenant"

    env_default = minimal_subprocess_env_for_runuser(
        cwd=tmp_path,
        project_root=tmp_path,
        macchiato_real_home=tmp_path,
    )
    assert env_default["USER"] != "root"
    assert env_default["LOGNAME"] != "root"


def test_should_use_os_home_requires_workspace_isolation() -> None:
    from agent_core.bash_os_user import should_use_os_home_for_logic_user

    cfg_off = CommandToolsConfig(
        bash_os_user_enabled=True,
        workspace_isolation_enabled=False,
    )
    assert should_use_os_home_for_logic_user(cfg_off, source="cli", user_id="root") is False


def test_memory_and_workspace_paths_align_for_explicit_os_user(tmp_path) -> None:
    from agent_core.agent.memory_paths import resolve_memory_owner_paths
    from agent_core.agent.workspace_paths import resolve_workspace_owner_dir
    from agent_core.config import Config, LLMConfig, MemoryConfig

    cfg = Config(
        llm=LLMConfig(api_key="test", model="test"),
        command_tools=CommandToolsConfig(
            workspace_isolation_enabled=True,
            bash_os_user_enabled=True,
            bash_os_user_home_base_dir=str(tmp_path / "homes"),
        ),
        memory=MemoryConfig(memory_base_dir=str(tmp_path / "data" / "memory")),
    )
    ws_dir = resolve_workspace_owner_dir(
        cfg.command_tools, "p_abc", source="thread", os_user="m_p_custom"
    )
    mem_paths = resolve_memory_owner_paths(
        cfg.memory, "p_abc", config=cfg, source="thread", os_user="m_p_custom"
    )
    assert ws_dir == str((tmp_path / "homes" / "m_p_custom").resolve())
    assert mem_paths["chat_history_db_path"].startswith(ws_dir)
