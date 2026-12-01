"""Feishu bind-code redemption is exposed through the authenticated IPC front door."""

from __future__ import annotations

import pytest

from system.automation.auth import AuthStore
from system.automation.ipc import AutomationIPCClient, AutomationIPCServer


class _Gateway:
    async def inject_message(self, command, hooks=None):  # type: ignore[no-untyped-def]
        raise AssertionError("binding must not execute an AgentCore turn")


@pytest.mark.asyncio
async def test_feishu_binding_code_can_be_redeemed_over_ipc(tmp_path, monkeypatch):
    auth_db = tmp_path / "auth.db"
    auth = AuthStore(str(auth_db))
    principal = auth.ensure_principal(
        display_name="ada", memory_dir=str(tmp_path / "memory"), role="admin"
    )
    code = auth.issue_binding_code(principal.principal_id, "feishu")
    auth.set_channel_token("feishu", "secret")
    auth.close()
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))
    monkeypatch.setenv("FEISHU_VERIFICATION_TOKEN", "secret")

    socket_path = str(tmp_path / "automation.sock")
    server = AutomationIPCServer(
        _Gateway(), owner_id="root", source="cli", socket_path=socket_path
    )
    await server.start()
    client = AutomationIPCClient(
        owner_id="root", source="feishu", socket_path=socket_path, timeout_seconds=5
    )
    try:
        result = await client.thread_redeem_feishu(code, external_id="ou_1")
        assert result["principal_id"] == principal.principal_id
        check = AuthStore(str(auth_db))
        assert check.find_binding("feishu", "ou_1") is not None
        check.close()
    finally:
        await client.close()
        await server.stop()


@pytest.mark.asyncio
async def test_feishu_bind_slash_works_before_login_and_blocks_group_chat(
    tmp_path, monkeypatch
):
    from frontend.feishu.ipc_bridge import FeishuIPCBridge, try_handle_slash_command_via_ipc

    auth_db = tmp_path / "auth.db"
    auth = AuthStore(str(auth_db))
    principal = auth.ensure_principal(
        display_name="ada", memory_dir=str(tmp_path / "memory"), role="admin"
    )
    code = auth.issue_binding_code(principal.principal_id, "feishu")
    auth.set_channel_token("feishu", "secret")
    auth.close()
    monkeypatch.setenv("MACCHIATO_AUTH_DB", str(auth_db))
    monkeypatch.setenv("FEISHU_VERIFICATION_TOKEN", "secret")

    socket_path = str(tmp_path / "automation.sock")
    server = AutomationIPCServer(
        _Gateway(), owner_id="root", source="cli", socket_path=socket_path
    )
    await server.start()
    try:
        # 1. Unbound normal message returns friendly guidance (NOT unhandled crash)
        bridge = FeishuIPCBridge(socket_path=socket_path, ipc_timeout_seconds=5)
        res_unbound = await bridge.send_message(
            session_id="feishu:user:ou_new",
            text="你好",
            metadata={"feishu_open_id": "ou_new", "feishu_chat_type": "p2p"},
        )
        assert "飞书尚未绑定" in res_unbound.output_text

        # 2. /bind in group chat MUST be rejected to avoid leaking code
        grp_reply = await try_handle_slash_command_via_ipc(
            session_id="feishu:chat:oc_g1",
            text=f"/bind {code}",
            socket_path=socket_path,
            feishu_chat_type="group",
            feishu_chat_id="oc_g1",
            feishu_open_id="ou_new",
        )
        assert grp_reply and "私聊" in grp_reply

        # 3. /bind in p2p MUST succeed BEFORE login (breaks chicken-and-egg deadlock!)
        bind_reply = await try_handle_slash_command_via_ipc(
            session_id="feishu:user:ou_new",
            text=f"/bind {code}",
            socket_path=socket_path,
            feishu_chat_type="p2p",
            feishu_chat_id="oc_dm",
            feishu_open_id="ou_new",
        )
        assert bind_reply and "飞书绑定成功" in bind_reply

        # 4. After binding, /thread new, /thread list, /session list all work cleanly!
        new_reply = await try_handle_slash_command_via_ipc(
            session_id="feishu:user:ou_new",
            text="/thread new 测试话题",
            socket_path=socket_path,
            feishu_chat_type="p2p",
            feishu_chat_id="oc_dm",
            feishu_open_id="ou_new",
        )
        assert new_reply and "已创建并切换到新 Thread" in new_reply

        list_reply = await try_handle_slash_command_via_ipc(
            session_id="feishu:user:ou_new",
            text="/thread list",
            socket_path=socket_path,
            feishu_chat_type="p2p",
            feishu_chat_id="oc_dm",
            feishu_open_id="ou_new",
        )
        assert list_reply and "测试话题" in list_reply

        sess_list = await try_handle_slash_command_via_ipc(
            session_id="feishu:user:ou_new",
            text="/session list",
            socket_path=socket_path,
            feishu_chat_type="p2p",
            feishu_chat_id="oc_dm",
            feishu_open_id="ou_new",
        )
        assert sess_list and "t_" in sess_list
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_cli_thread_commands_sync_active_session_and_handle_empty_follow() -> None:
    from types import SimpleNamespace

    from frontend.cli.thread_commands import handle_thread_command

    agent = SimpleNamespace(active_session_id="cli:root")
    emitted: list[str] = []

    async def fake_call(method: str, *args):
        if method == "thread_new":
            return {"thread_id": "t_new1"}
        if method == "thread_switch":
            return {"thread_id": args[0]}
        if method == "thread_follow":
            return {"thread_id": None}
        return {}

    assert await handle_thread_command(agent, "thread new demo", emitted.append, fake_call)
    assert agent.active_session_id == "t_new1"

    assert await handle_thread_command(agent, "thread switch t_other", emitted.append, fake_call)
    assert agent.active_session_id == "t_other"

    emitted.clear()
    assert await handle_thread_command(agent, "thread follow", emitted.append, fake_call)
    assert any("没有可跟随的 Thread" in line for line in emitted)
    assert agent.active_session_id == "t_other"
