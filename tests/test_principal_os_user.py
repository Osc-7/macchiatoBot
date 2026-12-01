"""Principal owns one Linux identity across channels."""

from __future__ import annotations

from pathlib import Path

from agent_core.agent.session_capabilities import resolve_session_capabilities
from agent_core.bash_os_user import canonical_principal_os_user, resolve_owner_os_user
from agent_core.config import get_config
from agent_core.thread.models import ThreadCheckpoint
from agent_core.thread.store import ThreadStore
from system.automation.auth.models import ChannelSession, ExternalIdentity, Space
from system.automation.auth.store import AuthStore
from system.automation.endpoint import AgentEndpoint
from system.automation.thread_coordinator import CommitPayload, ThreadCoordinator


def test_resolve_owner_os_user_prefers_explicit_and_legacy() -> None:
    assert resolve_owner_os_user(os_user="m_feishu_alice") == "m_feishu_alice"
    assert resolve_owner_os_user(legacy_key="feishu:ou_abc") == resolve_owner_os_user(
        source="feishu", user_id="ou_abc"
    )
    assert resolve_owner_os_user(legacy_key="cli:local:1000").startswith("m_cli_")
    assert resolve_owner_os_user(
        owner_ref="p_abc", legacy_key="feishu:ou_abc"
    ) == canonical_principal_os_user("p_abc")


def test_session_capabilities_uses_principal_os_user(tmp_path: Path) -> None:
    cfg = get_config()
    cmd = cfg.command_tools.model_copy(
        update={
            "bash_os_user_enabled": True,
            "workspace_isolation_enabled": True,
            "bash_os_user_home_base_dir": str(tmp_path / "homes"),
            "workspace_admin_memory_owners": [],
        }
    )
    config = cfg.model_copy(update={"command_tools": cmd})
    caps_a = resolve_session_capabilities(
        config,
        source="cli",
        user_id="p_shared",
        os_user="m_feishu_ou_alice",
    )
    caps_b = resolve_session_capabilities(
        config,
        source="feishu",
        user_id="p_shared",
        os_user="m_feishu_ou_alice",
    )
    assert caps_a.run_as_user == "m_feishu_ou_alice"
    assert caps_b.run_as_user == "m_feishu_ou_alice"
    assert caps_a.owner_root == caps_b.owner_root
    assert caps_a.owner_root == (tmp_path / "homes" / "m_feishu_ou_alice").resolve()


def test_space_os_user_stable() -> None:
    space = Space(
        space_id="s_1",
        channel_id="feishu",
        external_id="oc_group1",
        memory_dir="/tmp/x",
    )
    assert space.os_user == resolve_owner_os_user(
        source="feishu", user_id="oc_group1"
    )


def test_endpoint_auth_fills_os_user_and_memory_dir(tmp_path: Path) -> None:
    auth_db = tmp_path / "auth.db"
    mem = tmp_path / "mem" / "alice"
    mem.mkdir(parents=True)
    store = AuthStore(str(auth_db))
    principal = store.ensure_principal(
        display_name="alice",
        memory_dir=str(mem),
        os_user="m_feishu_ou_alice",
        legacy_key="feishu:ou_alice",
    )
    store.bind_login(
        principal_id=principal.principal_id,
        channel_id="feishu",
        external_id="ou_alice",
    )
    store.bind_login(
        principal_id=principal.principal_id,
        channel_id="cli",
        external_id="local:1000",
    )

    async def ok_runner(auth, thread_id, request, record, base_seq, profile):
        return CommitPayload(
            events=[],
            checkpoint=ThreadCheckpoint(thread_id=thread_id, upto_seq=0),
        )

    def store_for(owner_ref: str) -> ThreadStore:
        return ThreadStore(str(tmp_path / f"{owner_ref}.db"), owner_ref)

    endpoint = AgentEndpoint(store, ThreadCoordinator(), store_for, ok_runner)

    cli_auth = endpoint.authenticate(
        ChannelSession(
            channel_id="cli", peer_uid=1000, host_id="local", endpoint_id="e1"
        )
    )
    assert cli_auth.os_user == "m_feishu_ou_alice"
    assert cli_auth.memory_dir == str(mem)

    feishu_auth = endpoint.authenticate(
        ChannelSession(
            channel_id="feishu", peer_uid=None, host_id="gw", endpoint_id="chat"
        ),
        ExternalIdentity(
            channel_id="feishu",
            external_id="ou_alice",
            chat_type="p2p",
            endpoint_id="ou_alice",
        ),
    )
    assert feishu_auth.os_user == "m_feishu_ou_alice"
    assert feishu_auth.owner_ref == cli_auth.owner_ref
    store.close()


def test_auth_store_backfills_missing_os_user(tmp_path: Path) -> None:
    store = AuthStore(str(tmp_path / "auth.db"))
    principal = store.ensure_principal(
        display_name="bob",
        memory_dir=str(tmp_path / "bob"),
        os_user=None,
        legacy_key="feishu:ou_bob",
    )
    assert not (principal.os_user or "").strip()
    name = store.resolve_principal_os_user(principal)
    assert name == canonical_principal_os_user(principal.principal_id)
    again = store.get_principal(principal.principal_id)
    assert again is not None
    assert again.os_user == name
    store.close()


def test_principal_bash_identity_keeps_recorded_admin_user(
    tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace

    from system.automation.turn_profile import principal_bash_identity
    from system.kernel.core_pool import CorePool

    store = AuthStore(str(tmp_path / "auth.db"))
    principal = store.ensure_principal(
        display_name="owner",
        memory_dir=str(tmp_path / "mem"),
        os_user="m_feishu_owner",
        legacy_key="feishu:ou_owner",
    )
    store.bind_login(
        principal_id=principal.principal_id,
        channel_id="cli",
        external_id="local:1000",
    )
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(tmp_path / "auth.db"))
    name, is_admin = principal_bash_identity(
        store,
        principal.principal_id,
        ["feishu:ou_owner"],
    )
    assert name == "m_feishu_owner"
    assert is_admin is True

    pool = CorePool(
        config=SimpleNamespace(
            command_tools=SimpleNamespace(
                workspace_admin_memory_owners=["feishu:ou_owner"]
            )
        )
    )
    os_user, profile = pool._fill_principal_bash_identity(
        f"thread:{principal.principal_id}:t1",
        "principal",
        principal.principal_id,
        None,
        SimpleNamespace(bash_workspace_admin=False),
    )
    assert os_user == "m_feishu_owner"
    assert profile is not None
    assert profile.bash_workspace_admin is True
    store.close()
