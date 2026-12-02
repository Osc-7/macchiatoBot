"""Channel differences do not rebuild the Core profile."""

from types import SimpleNamespace

from system.automation.auth.models import AuthContext
from system.automation.turn_profile import (
    build_thread_core_profile,
    build_turn_profile,
    needs_profile_rebuild,
)


def _auth(channel: str, author: str | None = None) -> AuthContext:
    return AuthContext(
        principal_id="p_me",
        owner_ref="p_me",
        channel_id=channel,
        endpoint_id=f"{channel}-device",
        binding_id="b1",
        role="user",
        author_ref=author or "p_me",
    )


def test_cli_and_feishu_share_core_profile_key():
    cli = build_turn_profile(_auth("cli"))
    feishu = build_turn_profile(_auth("feishu"))
    assert cli.core_profile_key == feishu.core_profile_key
    assert not needs_profile_rebuild(cli, feishu)
    assert feishu.deny_tools_extra == cli.deny_tools_extra == frozenset()
    assert feishu.ask_user_route == "feishu-device"


def test_feishu_principal_keeps_workspace_admin():
    auth = _auth("feishu")
    cfg = SimpleNamespace(
        agent=SimpleNamespace(max_context_tokens=500000, session_expired_seconds=3600),
        command_tools=SimpleNamespace(
            enabled=True,
            allow_run=True,
            workspace_admin_memory_owners=["feishu:ou_owner"],
        ),
        tools=None,
        permissions=SimpleNamespace(approvals_reviewer="user"),
    )
    profile = build_thread_core_profile(
        auth, legacy_key="feishu:ou_owner", config=cfg
    )
    assert profile.mode == "full"
    assert profile.frontend_id == "principal"
    assert profile.allowed_tools is None
    assert profile.allow_dangerous_commands is True
    assert profile.bash_workspace_admin is True


def test_thread_prefs_override_config_reviewer(tmp_path):
    from agent_core.thread.store import ThreadStore

    auth = _auth("feishu")
    store = ThreadStore(str(tmp_path / "threads.db"), auth.owner_ref)
    thread = store.create_thread(title="飞书")
    store.set_runtime_prefs(
        thread.thread_id,
        approvals_reviewer="auto_review",
        update_reviewer=True,
        approval_bypass=True,
        update_bypass=True,
    )
    cfg = SimpleNamespace(
        agent=SimpleNamespace(max_context_tokens=500000, session_expired_seconds=3600),
        command_tools=SimpleNamespace(
            enabled=True,
            allow_run=True,
            workspace_admin_memory_owners=[],
        ),
        tools=None,
        permissions=SimpleNamespace(approvals_reviewer="user"),
    )
    profile = build_thread_core_profile(
        auth, config=cfg, thread_id=thread.thread_id, thread_store=store
    )
    assert profile.approvals_reviewer == "auto_review"
    assert profile.approval_bypass_enabled is True
    store.close()


def test_admin_role_and_thread_prefs_ignore_legacy_checkpoint_json(tmp_path):
    import json

    from agent_core.thread.store import ThreadStore

    admin_auth = AuthContext(
        principal_id="p_admin",
        owner_ref="p_admin",
        channel_id="feishu",
        endpoint_id="feishu-device",
        binding_id="b1",
        role="admin",
        author_ref="p_admin",
    )
    # Legacy checkpoint.json must NOT override thread prefs (no obsolete compat layer).
    (tmp_path / "checkpoint.json").write_text(
        json.dumps(
            {
                "expired": False,
                "core_profile": {
                    "approvals_reviewer": "auto_review",
                    "approval_bypass_enabled": True,
                },
            }
        ),
        encoding="utf-8",
    )
    store = ThreadStore(str(tmp_path / "threads.db"), admin_auth.owner_ref)
    thread = store.create_thread(title="飞书")
    cfg = SimpleNamespace(
        agent=SimpleNamespace(max_context_tokens=500000, session_expired_seconds=3600),
        command_tools=SimpleNamespace(
            enabled=True,
            allow_run=True,
            workspace_admin_memory_owners=[],
        ),
        tools=None,
        permissions=SimpleNamespace(approvals_reviewer="user"),
    )
    profile = build_thread_core_profile(
        admin_auth, config=cfg, thread_id=thread.thread_id, thread_store=store
    )
    # role == "admin" keeps bash_workspace_admin even when workspace_admin_memory_owners is empty
    assert profile.bash_workspace_admin is True
    assert profile.approvals_reviewer == "user"
    assert profile.approval_bypass_enabled is False
    store.set_runtime_prefs(
        thread.thread_id,
        approvals_reviewer="auto_review",
        update_reviewer=True,
    )
    updated = build_thread_core_profile(
        admin_auth, config=cfg, thread_id=thread.thread_id, thread_store=store
    )
    assert updated.approvals_reviewer == "auto_review"
    store.close()


def test_unbound_author_blocks_side_effects():
    profile = build_turn_profile(_auth("feishu", author="ext:feishu:ou_guest"))
    assert profile.block_side_effects is True
