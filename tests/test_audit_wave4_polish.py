"""Wave 4 regression tests: LLM, MCP, cleanup/importer, CLI, P2P & registry polish."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from agent_core.config import MCPConfig, MCPServerConfig
from agent_core.llm.capabilities import Capabilities
from agent_core.llm.error_info import (
    KIND_AUTH,
    KIND_CONTEXT_OVERFLOW,
    KIND_FORBIDDEN,
    KIND_QUOTA,
    KIND_UNKNOWN,
    classify_llm_error,
)
from agent_core.llm.http_client import build_async_client
from agent_core.llm.providers.anthropic_compat import (
    AnthropicCompatProvider,
    _merge_adjacent_tool_result_user_messages,
    assemble_stream_content_blocks,
)
from agent_core.llm.providers.codex_oauth_provider import (
    CodexOAuthProvider,
    TokenState,
    _CodexAPIError,
    _parse_sse_stream,
)
from agent_core.llm.providers.openai_compat import OpenAICompatProvider
from agent_core.mcp.client import MCPClientManager
from agent_core.mcp.http_transport import (
    _MCPHttpHtmlResponseError,
    connect_http_mcp_with_retries,
)
from agent_core.mcp.pool import SharedMCPPool
from agent_core.thread.maintenance import merge_principal_threads
from agent_core.thread.store import ThreadStore
from macchiato_bot_cli.thread_admin import main_thread_admin
from system.automation.auth.cleanup import cleanup_principals_db
from system.automation.auth.store import AuthStore
from system.multi_agent.registry import memory_namespace_key
from system.tools.subagent_tools import ReplyToMessageTool, SendMessageToAgentTool


# ---------------------------------------------------------------------------
# 1. AnthropicCompat: consecutive same-role merge, redacted_thinking, UTF-8 SSE
# ---------------------------------------------------------------------------


def test_anthropic_merge_adjacent_same_role_and_redacted_thinking() -> None:
    msgs = [
        {"role": "user", "content": "first"},
        {"role": "user", "content": [{"type": "text", "text": "second"}]},
        {"role": "assistant", "content": "part1"},
        {"role": "assistant", "content": [{"type": "text", "text": "part2"}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
        {"role": "user", "content": "follow-up"},
    ]
    merged = _merge_adjacent_tool_result_user_messages(msgs)
    assert len(merged) == 3
    assert [m["role"] for m in merged] == ["user", "assistant", "user"]
    assert merged[0]["content"] == [
        {"type": "text", "text": "first"},
        {"type": "text", "text": "second"},
    ]
    assert merged[1]["content"] == [
        {"type": "text", "text": "part1"},
        {"type": "text", "text": "part2"},
    ]
    assert merged[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
        {"type": "text", "text": "follow-up"},
    ]

    blocks = assemble_stream_content_blocks(
        {
            0: {"type": "redacted_thinking", "data": "opaque_blob_xyz"},
            1: {"type": "text", "text": "hello"},
        }
    )
    assert blocks == [
        {"type": "redacted_thinking", "data": "opaque_blob_xyz"},
        {"type": "text", "text": "hello"},
    ]


@pytest.mark.asyncio
async def test_anthropic_sse_decodes_split_utf8_and_redacted_thinking() -> None:
    cjk_text = "你好世界🎉"
    sse_payload = (
        'event: content_block_start\n'
        'data: {"type":"content_block_start","index":0,"content_block":{"type":"redacted_thinking","data":"enc123"}}\n\n'
        'event: content_block_start\n'
        'data: {"type":"content_block_start","index":1,"content_block":{"type":"text","text":""}}\n\n'
        'event: content_block_delta\n'
        f'data: {{"type":"content_block_delta","index":1,"delta":{{"type":"text_delta","text":"{cjk_text}"}}}}\n\n'
        'event: message_delta\n'
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n'
    ).encode("utf-8")

    # Split right inside a multi-byte CJK character
    cjk_pos = sse_payload.index("你好".encode("utf-8"))
    chunks = [sse_payload[: cjk_pos + 1], sse_payload[cjk_pos + 1 : cjk_pos + 4], sse_payload[cjk_pos + 4 :]]

    class _FakeResp:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_bytes(self):
            for ch in chunks:
                yield ch

    class _FakeClient:
        headers: dict[str, str] = {}

        def stream(self, *args, **kwargs):
            return _FakeResp()

    provider = AnthropicCompatProvider(
        name="anthropic_test",
        api_key="test-key",
        base_url="https://api.anthropic.com",
        model="claude-sonnet-4-20250514",
        capabilities=Capabilities(),
        stream=True,
    )
    provider._http_client = _FakeClient()
    resp = await provider.chat_with_tools(messages=[{"role": "user", "content": "hi"}])
    assert resp.content == cjk_text
    assert "\ufffd" not in (resp.content or "")
    assert resp.anthropic_message_content == [
        {"type": "redacted_thinking", "data": "enc123"},
        {"type": "text", "text": cjk_text},
    ]


# ---------------------------------------------------------------------------
# 2. Codex OAuth SSE failed event, split UTF-8, and 401 refresh preservation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_sse_failed_event_status_none_and_split_utf8() -> None:
    # 2a: response.failed carries nested response.error and sets status_code=None
    fail_bytes = (
        'event: response.failed\n'
        'data: {"type":"response.failed","response":{"error":{"message":"context_length_exceeded: too many tokens"}}}\n\n'
    ).encode("utf-8")

    class _FailResp:
        status_code = 200

        async def aiter_bytes(self):
            yield fail_bytes

    with pytest.raises(_CodexAPIError) as exc_info:
        await _parse_sse_stream(_FailResp())
    err = exc_info.value
    assert err.status_code is None
    assert "context_length_exceeded" in str(err)
    classified = classify_llm_error(err)
    assert classified.kind != KIND_UNKNOWN

    # 2b: split UTF-8 CJK chunk across aiter_bytes boundaries
    cjk = "测试流式解码"
    ok_bytes = (
        f'event: response.output_text.delta\n'
        f'data: {{"type":"response.output_text.delta","delta":"{cjk}"}}\n\n'
        f'event: response.completed\n'
        f'data: {{"type":"response.completed","response":{{"status":"completed","output":[],"usage":{{"input_tokens":1,"output_tokens":2,"total_tokens":3}}}}}}\n\n'
    ).encode("utf-8")
    pos = ok_bytes.index("流式".encode("utf-8"))

    class _OkResp:
        status_code = 200

        async def aiter_bytes(self):
            yield ok_bytes[: pos + 1]
            yield ok_bytes[pos + 1 :]

    parsed, _ = await _parse_sse_stream(_OkResp())
    assert parsed.content == cjk
    assert "\ufffd" not in (parsed.content or "")


@pytest.mark.asyncio
async def test_codex_401_retry_preserves_refresh_token(tmp_path: Path) -> None:
    provider = CodexOAuthProvider(
        name="codex_test",
        auth_file=str(tmp_path / "auth.json"),
        model="gpt-5-codex",
        capabilities=Capabilities(),
    )
    provider._token_state = TokenState(
        access_token="expired_tok",
        refresh_token="keep_my_refresh_token",
        expires_at=9999999999.0,
    )

    calls = 0

    async def _fake_make_request(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _CodexAPIError("unauthorized", status_code=401)
        return SimpleNamespace(content="ok", tool_calls=[], finish_reason="stop", usage=None)

    provider._make_request = _fake_make_request  # type: ignore[assignment]
    res = await provider._do_chat([{"role": "user", "content": "hi"}], "inst", None, None)
    assert res.content == "ok"
    assert calls == 2
    assert provider._token_state is not None
    assert provider._token_state.refresh_token == "keep_my_refresh_token"
    assert provider._token_state.expires_at == 0


# ---------------------------------------------------------------------------
# 3. OpenAICompat: build_async_client + trailing filter_state pending flush
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openai_compat_uses_build_async_client_and_flushes_tail() -> None:
    with patch(
        "agent_core.llm.http_client.build_async_client",
        wraps=build_async_client,
    ) as spy_build:
        provider = OpenAICompatProvider(
            name="openai_test",
            api_key="sk-test",
            base_url="https://api.example.com/v1",
            model="gpt-4o-mini",
            capabilities=Capabilities(),
            stream=True,
        )
    spy_build.assert_called_once()

    # Stream ends with "<th" (prefix of "<think>") which stays buffered in filter_state["pending"]
    async def _fake_stream():
        for text in ["hello ", "<th"]:
            yield SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content=text, reasoning_content=None, tool_calls=None
                        ),
                        finish_reason=None,
                    )
                ],
                usage=None,
            )

    provider._create_completion = AsyncMock(return_value=_fake_stream())  # type: ignore[assignment]
    received: list[str] = []
    resp = await provider._chat_with_tools_stream(
        {"model": "gpt-4o-mini", "messages": []},
        on_content_delta=received.append,
    )
    assert "".join(received) == "hello <th"
    assert resp.content == "hello <th"
    await provider.close()


# ---------------------------------------------------------------------------
# 4. http_client env proxy keepalive + error_info httpx.HTTPStatusError & 413
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_http_client_disables_keepalive_on_env_proxy(monkeypatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    client = build_async_client(timeout=10.0, trust_env=True)
    try:
        proxy_pools = [
            getattr(tr, "_pool", None)
            for tr in client._mounts.values()
            if "Proxy" in type(getattr(tr, "_pool", None)).__name__
        ]
        assert proxy_pools, "expected at least one env Proxy pool"
        for pool in proxy_pools:
            assert getattr(pool, "_max_keepalive_connections", None) == 0
    finally:
        await client.aclose()


def test_error_info_classifies_httpx_http_status_error_and_413() -> None:
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")

    resp_429 = httpx.Response(
        429,
        request=req,
        json={"error": {"type": "rate_limit_error", "message": "quota exceeded for org"}},
    )
    info_429 = classify_llm_error(httpx.HTTPStatusError("429", request=req, response=resp_429))
    assert info_429.kind == KIND_QUOTA

    resp_403_html = httpx.Response(
        403,
        request=req,
        text="<!doctype html><html><body>CloudFront blocked</body></html>",
    )
    info_403 = classify_llm_error(httpx.HTTPStatusError("403", request=req, response=resp_403_html))
    assert info_403.kind == KIND_FORBIDDEN

    resp_400_long = httpx.Response(
        400,
        request=req,
        json={"error": {"type": "invalid_request_error", "message": "prompt is too long: 250000 tokens"}},
    )
    info_400 = classify_llm_error(httpx.HTTPStatusError("400", request=req, response=resp_400_long))
    assert info_400.kind == KIND_CONTEXT_OVERFLOW

    resp_413 = httpx.Response(413, request=req, text="Payload Too Large")
    info_413 = classify_llm_error(httpx.HTTPStatusError("413", request=req, response=resp_413))
    assert info_413.kind == KIND_CONTEXT_OVERFLOW

    resp_401 = httpx.Response(401, request=req, json={"error": {"message": "invalid x-api-key"}})
    info_401 = classify_llm_error(httpx.HTTPStatusError("401", request=req, response=resp_401))
    assert info_401.kind == KIND_AUTH


# ---------------------------------------------------------------------------
# 5. MCP HTML no-retry, connect_server failure flag, close isolation, pool lock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_http_html_not_retried_and_client_close_tolerates_errors() -> None:
    srv = MCPServerConfig(
        name="html_srv",
        url="https://example.com/mcp",
        init_retries=3,
        init_retry_delay_seconds=0.01,
    )
    spawn_mock = AsyncMock(side_effect=_MCPHttpHtmlResponseError("got html 502"))
    with patch("agent_core.mcp.http_transport._spawn_http_owner_once", new=spawn_mock):
        res = await connect_http_mcp_with_retries(srv)
    assert res is None
    assert spawn_mock.await_count == 1

    # connect_server must not set _connected=True if _connect_one_server failed
    mgr = MCPClientManager(MCPConfig(enabled=True, servers=[srv]))
    with patch.object(mgr, "_connect_one_server", new=AsyncMock()):
        tools = await mgr.connect_server("html_srv")
    assert tools == []
    assert mgr._connected is False

    # close() continues releasing remaining stacks even when one raises
    bad_stack = MagicMock()
    bad_stack.aclose = AsyncMock(side_effect=RuntimeError("cross-task cancel scope"))
    good_stack = MagicMock()
    good_stack.aclose = AsyncMock()
    mgr._connected = True
    mgr._server_stacks = [bad_stack, good_stack]
    await mgr.close()
    bad_stack.aclose.assert_awaited_once()
    good_stack.aclose.assert_awaited_once()
    assert mgr._connected is False


@pytest.mark.asyncio
async def test_shared_mcp_pool_release_waits_for_inflight_call_and_prunes_lock() -> None:
    pool = SharedMCPPool()
    srv = MCPServerConfig(name="demo", url="https://example.com/mcp")
    events: list[str] = []
    call_started = asyncio.Event()
    allow_call_finish = asyncio.Event()

    fake_session = SimpleNamespace(
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=[]))
    )

    async def _aclose() -> None:
        events.append("closed")

    fake_handle = SimpleNamespace(aclose=_aclose)
    fake_runtime = SimpleNamespace(config=srv, session=fake_session)

    with patch(
        "agent_core.mcp.pool.connect_http_mcp_with_retries",
        new=AsyncMock(return_value=(fake_handle, fake_runtime)),
    ):
        acquired = await pool.acquire(srv)
    assert acquired is not None
    key = acquired[0]
    assert key in pool._key_locks

    async def _in_flight() -> None:
        async with pool.locked_session_call(key):
            events.append("call_start")
            call_started.set()
            await allow_call_finish.wait()
            events.append("call_end")

    call_task = asyncio.create_task(_in_flight())
    await call_started.wait()

    rel_task = asyncio.create_task(pool.release(key))
    await asyncio.sleep(0.02)
    assert events == ["call_start"], "aclose must wait for in-flight call_lock"

    allow_call_finish.set()
    await asyncio.gather(call_task, rel_task)
    assert events == ["call_start", "call_end", "closed"]
    assert key not in pool._entries
    assert key not in pool._key_locks


# ---------------------------------------------------------------------------
# 6. Cleanup & Importer & thread_admin hardening
# ---------------------------------------------------------------------------


def test_cleanup_hardening_backups_transitive_admin_active_threads_and_codes(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "principals.db"
    auth = AuthStore(str(db_path))

    # Normal users cli:2 and feishu:u42 MUST NOT be dropped by default
    p_cli2 = auth.ensure_principal(
        display_name="cli:2", memory_dir=str(tmp_path / "c2"), legacy_key="cli:2"
    )
    p_u42 = auth.ensure_principal(
        display_name="feishu:u42", memory_dir=str(tmp_path / "u42"), legacy_key="feishu:u42"
    )

    # Transitive admin merge chain: A(admin) -> B(merged) -> C(user)
    p_a = auth.ensure_principal(
        display_name="a", memory_dir=str(tmp_path / "a"), role="admin", legacy_key="cli:a"
    )
    p_b = auth.ensure_principal(
        display_name="b", memory_dir=str(tmp_path / "b"), role="user", legacy_key="cli:b"
    )
    p_c = auth.ensure_principal(
        display_name="c", memory_dir=str(tmp_path / "c"), role="user", legacy_key="cli:c"
    )
    with auth._write() as cur:
        cur.execute(
            "UPDATE principals SET status='merged', merged_into=? WHERE principal_id=?",
            (p_b.principal_id, p_a.principal_id),
        )
        cur.execute(
            "UPDATE principals SET status='merged', merged_into=? WHERE principal_id=?",
            (p_c.principal_id, p_b.principal_id),
        )

    # Noise principal with a pending binding_code
    noise = auth.ensure_principal(
        display_name="noise", memory_dir=str(tmp_path / "n"), legacy_key="subagent:1"
    )
    auth.issue_binding_code(noise.principal_id, channel_id="feishu")

    # Feishu group wrongly stored as Principal, AND Space already exists with active_threads row!
    grp_mem = tmp_path / "grp_old"
    grp_mem.mkdir()
    space_mem = tmp_path / "grp_space"
    space_mem.mkdir()
    existing_space = auth.ensure_space(
        channel_id="feishu", external_id="oc_dup", memory_dir=str(space_mem)
    )
    auth.set_active_thread(existing_space.space_id, "t_space_existing")

    grp_p = auth.ensure_principal(
        display_name="feishu:oc_dup",
        memory_dir=str(grp_mem),
        legacy_key="feishu:oc_dup",
    )
    auth.set_active_thread(grp_p.principal_id, "t_old_grp")
    auth.issue_binding_code(grp_p.principal_id, channel_id="feishu")

    tstore = ThreadStore(str(grp_mem / "threads.db"), grp_p.principal_id)
    th = tstore.create_thread(title="migrated group")
    tstore.close()
    auth.close()

    report = cleanup_principals_db(db_path, apply=True)
    assert (p_c.principal_id, "cli:c") in report.promoted_admins
    assert not any(pid in {p_cli2.principal_id, p_u42.principal_id} for pid, _ in report.removed_principals)

    # Verify threads.db backup created and thread merged into existing Space's memory_dir
    backups = list(grp_mem.glob("threads.db.bak.*"))
    assert len(backups) == 1
    sstore = ThreadStore(str(space_mem / "threads.db"), existing_space.space_id)
    assert sstore.get_thread(th.thread_id) is not None
    sstore.close()

    check = AuthStore(str(db_path))
    try:
        assert check.get_principal(p_cli2.principal_id) is not None
        assert check.get_principal(p_u42.principal_id) is not None
        c_row = check.get_principal(p_c.principal_id)
        assert c_row is not None and c_row.role == "admin"
        assert check.get_active_thread(existing_space.space_id) == "t_space_existing"
        assert check.get_active_thread(grp_p.principal_id) is None
        # No dangling binding_codes left for noise or converted group principal
        leftover_codes = check._conn.execute(
            "SELECT COUNT(*) FROM binding_codes WHERE principal_id IN (?, ?)",
            (noise.principal_id, grp_p.principal_id),
        ).fetchone()[0]
        assert leftover_codes == 0
    finally:
        check.close()


def test_merge_principal_threads_same_db_collision_and_cli_merge_guards(
    tmp_path: Path,
) -> None:
    # 1. Same-DB merge updates owner_ref in place
    shared_db = tmp_path / "shared.db"
    s1 = ThreadStore(str(shared_db), "p_old")
    t1 = s1.create_thread(title="same db thread")
    s1.close()

    moved = merge_principal_threads(
        shared_db, shared_db, source_owner="p_old", target_owner="p_new"
    )
    assert moved == 1
    s2 = ThreadStore(str(shared_db), "p_new")
    assert s2.get_thread(t1.thread_id) is not None
    s2.close()

    # 2. Cross-DB merge with colliding legacy_session_id succeeds cleanly
    src_db = tmp_path / "src.db"
    dst_db = tmp_path / "dst.db"
    st_src = ThreadStore(str(src_db), "p_src")
    ts = st_src.create_thread(title="src", legacy_session_id="cli:root")
    st_src.close()
    st_dst = ThreadStore(str(dst_db), "p_dst")
    st_dst.create_thread(title="dst", legacy_session_id="cli:root")
    st_dst.close()

    copied = merge_principal_threads(
        src_db, dst_db, source_owner="p_src", target_owner="p_dst"
    )
    assert copied == 1
    st_check = ThreadStore(str(dst_db), "p_dst")
    got = st_check.get_thread(ts.thread_id)
    assert got is not None and got.legacy_session_id is None
    st_check.close()

    # 3. CLI principal merge rejects self-merge and already-merged principals
    auth_db = tmp_path / "auth.db"
    auth = AuthStore(str(auth_db))
    p1 = auth.ensure_principal(display_name="p1", memory_dir=str(tmp_path / "m1"))
    p2 = auth.ensure_principal(display_name="p2", memory_dir=str(tmp_path / "m2"))
    p3 = auth.ensure_principal(display_name="p3", memory_dir=str(tmp_path / "m3"))
    auth.mark_merged(p2.principal_id, p3.principal_id)
    auth.close()

    assert (
        main_thread_admin(
            ["principal", "merge", "--from", p1.principal_id, "--into", p1.principal_id, "--auth-db", str(auth_db)]
        )
        == 1
    )
    assert (
        main_thread_admin(
            ["principal", "merge", "--from", p2.principal_id, "--into", p1.principal_id, "--auth-db", str(auth_db)]
        )
        == 1
    )


# ---------------------------------------------------------------------------
# 7. Multi-agent registry evicted parent & P2P cross-principal boundary
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_registry_evicted_thread_parent_and_p2p_cross_principal_blocked() -> None:
    fake_pool = MagicMock()
    child_entry = SimpleNamespace(
        parent_session_id="thread:p_alice:t_1",
        profile=SimpleNamespace(frontend_id="sub", dialog_window_id="x"),
    )
    # Parent thread entry evicted -> get_entry returns None
    fake_pool.get_entry.return_value = None
    assert memory_namespace_key("thread:p_alice:t_child", child_entry, fake_pool) == (
        "principal",
        "p_alice",
    )

    fake_scheduler = MagicMock()
    fake_scheduler._core_pool = fake_pool
    fake_scheduler.has_p2p_reply_waiter.return_value = False

    send_tool = SendMessageToAgentTool(scheduler=fake_scheduler)
    reply_tool = ReplyToMessageTool(scheduler=fake_scheduler)

    # Cross-principal Thread -> Thread blocked
    res = await send_tool.execute(
        session_id="thread:p_bob:t_2",
        content="inject me",
        require_reply=False,
        __execution_context__={"session_id": "thread:p_alice:t_1"},
    )
    assert res.success is False
    assert res.error == "FORBIDDEN_CROSS_PRINCIPAL_P2P"
    fake_scheduler.inject_turn.assert_not_called()

    # Non-thread session -> Thread blocked
    res2 = await send_tool.execute(
        session_id="thread:p_bob:t_2",
        content="inject me",
        require_reply=False,
        __execution_context__={"session_id": "cli:root"},
    )
    assert res2.success is False
    assert res2.error == "FORBIDDEN_CROSS_PRINCIPAL_P2P"

    # Cross-principal ReplyToMessage blocked
    res3 = await reply_tool.execute(
        correlation_id="fake-corr",
        sender_session_id="thread:p_bob:t_2",
        content="spoofed reply",
        __execution_context__={"session_id": "thread:p_alice:t_1"},
    )
    assert res3.success is False
    assert res3.error == "FORBIDDEN_CROSS_PRINCIPAL_P2P"

    # Same-principal Thread -> Thread allowed
    with patch(
        "system.tools.subagent_tools.deliver_thread_inbox",
        return_value=True,
    ) as mock_deliver, patch(
        "system.tools.subagent_tools.wake_thread_inbox_if_pending"
    ):
        res_ok = await send_tool.execute(
            session_id="thread:p_alice:t_2",
            content="same principal hello",
            require_reply=False,
            __execution_context__={"session_id": "thread:p_alice:t_1"},
        )
    assert res_ok.success is True
    mock_deliver.assert_called_once()
