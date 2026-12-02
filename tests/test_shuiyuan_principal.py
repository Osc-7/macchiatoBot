"""Regression tests for Shuiyuan isolated Principals and Cron login_bindings lookup."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_core.permissions.broker import PermissionBroker
from agent_core.thread.models import ThreadCheckpoint
from agent_core.thread.store import ThreadStore
from system.automation.auth.models import AuthError, ChannelHello, ExternalIdentity
from system.automation.auth.store import AuthStore
from system.automation.cron_thread_notify import resolve_principal_for_memory_owner
from system.automation.endpoint import AgentEndpoint
from system.automation.thread_coordinator import CommitPayload, ThreadCoordinator
from system.automation.turn_profile import (
    build_owner_context,
    build_thread_core_profile,
    build_turn_profile,
)


def _make_endpoint(tmp_path: Path) -> tuple[AuthStore, AgentEndpoint]:
    auth = AuthStore(str(tmp_path / "principals.db"))
    auth.set_channel_token("shuiyuan", "secret-sy-token")

    def store_for(owner_ref: str) -> ThreadStore:
        owner = auth.get_owner(owner_ref)
        assert owner is not None
        mem = Path(owner.memory_dir)
        mem.mkdir(parents=True, exist_ok=True)
        return ThreadStore(str(mem / "threads.db"), owner_ref)

    async def runner(auth_ctx, thread_id, request, record, base_seq, profile):
        return CommitPayload(
            events=[],
            checkpoint=ThreadCheckpoint(thread_id=thread_id, upto_seq=base_seq),
        )

    return auth, AgentEndpoint(auth, ThreadCoordinator(), store_for, runner)


def test_shuiyuan_users_provision_isolated_principals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCHEDULE_AGENT_TEST_DATA_DIR", str(tmp_path))
    auth, ep = _make_endpoint(tmp_path)
    try:
        # Even if an admin Principal exists, Shuiyuan users (including Osc7) are isolated role='user' Principals.
        admin = auth.ensure_principal(
            display_name="admin",
            memory_dir=str(tmp_path / "admin"),
            role="admin",
            legacy_key="cli:local:1000",
        )
        sess = ep.hello(
            ChannelHello(channel_id="shuiyuan", channel_token="secret-sy-token")
        )
        ctx_osc7 = ep.authenticate(
            sess, ExternalIdentity(channel_id="shuiyuan", external_id="Osc7")
        )
        ctx_alice = ep.authenticate(
            sess, ExternalIdentity(channel_id="shuiyuan", external_id="alice")
        )

        assert ctx_osc7.principal_id != admin.principal_id
        assert ctx_osc7.principal_id != ctx_alice.principal_id
        assert ctx_osc7.role == "user"
        assert ctx_alice.role == "user"
        assert ctx_osc7.os_user != ctx_alice.os_user
        assert ctx_osc7.memory_dir != ctx_alice.memory_dir

        # Re-authenticating reuses the exact same Principal and binding.
        ctx_osc7_again = ep.authenticate(
            sess, ExternalIdentity(channel_id="shuiyuan", external_id="Osc7")
        )
        assert ctx_osc7_again.principal_id == ctx_osc7.principal_id

        # Invalid username segments are rejected.
        with pytest.raises(AuthError):
            ep.authenticate(
                sess, ExternalIdentity(channel_id="shuiyuan", external_id="../evil")
            )

        # TurnProfile & CoreProfile enforce shuiyuan template, unattended mode, and prompt recipe.
        tp = build_turn_profile(ctx_osc7)
        assert tp.unattended is True
        assert tp.prompt_recipe == "shuiyuan"
        assert tp.channel_id == "shuiyuan"

        cfg = SimpleNamespace(
            agent=SimpleNamespace(max_context_tokens=500000, session_expired_seconds=3600),
            command_tools=SimpleNamespace(
                enabled=True,
                allow_run=True,
                workspace_admin_memory_owners=[ctx_osc7.owner_ref],
                bash_os_tenant_user_prefix="m_",
                acl_base_dir=str(tmp_path / "acl"),
                workspace_base_dir=str(tmp_path / "ws"),
            ),
            tools=None,
            permissions=SimpleNamespace(approvals_reviewer="user"),
        )
        cp = build_thread_core_profile(ctx_osc7, config=cfg, auth_store=auth)
        assert cp.frontend_id == "shuiyuan"
        assert cp.tool_template == "shuiyuan"
        assert cp.bash_workspace_admin is False
        assert cp.allow_workspace_switch is False

        owner_ctx = build_owner_context(ctx_osc7, config=cfg, auth_store=auth)
        assert owner_ctx.is_admin is False
        assert owner_ctx.owner_ref == ctx_osc7.owner_ref

        # PermissionBroker recognizes Shuiyuan Principal turn as unattended even though source='principal'.
        assert PermissionBroker._is_unattended_source(
            {"source": "principal", "user_id": ctx_osc7.owner_ref, "_turn_profile": tp}
        )
    finally:
        auth.close()


def test_cron_resolve_principal_uses_login_bindings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth_db = tmp_path / "auth" / "principals.db"
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))
    auth = AuthStore(str(auth_db))
    try:
        principal = auth.ensure_principal(
            display_name="admin",
            memory_dir=str(tmp_path / "mem"),
            role="admin",
            legacy_key="cli:local:1000",
        )
        auth.bind_login(
            principal_id=principal.principal_id,
            channel_id="feishu",
            external_id="ou_bound_via_login",
        )
    finally:
        auth.close()

    found = resolve_principal_for_memory_owner("feishu:ou_bound_via_login")
    assert found is not None
    assert found.principal_id == principal.principal_id

    found_bare = resolve_principal_for_memory_owner("ou_bound_via_login")
    assert found_bare is not None
    assert found_bare.principal_id == principal.principal_id
