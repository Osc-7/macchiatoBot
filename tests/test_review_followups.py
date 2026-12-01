"""本轮 review 修复的纯函数行为。"""

import pytest

from agent_core.llm.providers.anthropic_compat import assemble_stream_content_blocks
from agent_core.llm.providers.gemini_native import (
    _gemini_function_args,
    _is_public_http_url,
)
from agent_core.thread import ThreadStore
from frontend.feishu.slash_commands import session_is_inflight
from system.automation.auth import AuthStore, ChannelHello, ExternalIdentity
from system.automation.endpoint import AgentEndpoint
from system.automation.thread_coordinator import ThreadCoordinator
from system.kernel.core_pool import _resolve_core_owner


def test_thread_acquire_keeps_principal_owner() -> None:
    assert _resolve_core_owner("thread:p_abc:t_1", "cli", "root") == (
        "principal",
        "p_abc",
    )
    assert _resolve_core_owner("thread:p_abc:t_1", "principal", "p_abc") == (
        "principal",
        "p_abc",
    )
    # 从飞书进来也不能把 Principal 的工作区改挂到 feishu:{principal_id}。
    assert _resolve_core_owner("thread:p_abc:t_1", "feishu", "p_abc") == (
        "principal",
        "p_abc",
    )
    assert _resolve_core_owner("thread:sp_space:t_1", "feishu", "sp_space") == (
        "feishu",
        "sp_space",
    )


def test_inflight_matches_bare_thread_id() -> None:
    inflight = {"thread:p_abc:t_1": 1}
    assert session_is_inflight(inflight, "t_1")
    assert session_is_inflight(inflight, "thread:p_abc:t_1")
    assert not session_is_inflight(inflight, "t_2")


def test_gemini_function_args_reject_non_objects() -> None:
    assert _gemini_function_args(None) == {}
    assert _gemini_function_args('{"path": "a"}') == {"path": "a"}
    assert _gemini_function_args("not-json") is None
    assert _gemini_function_args("[1]") is None


def test_stream_thinking_keeps_signature() -> None:
    blocks = assemble_stream_content_blocks(
        {
            0: {"type": "thinking", "thinking": "step", "signature": "sig-1"},
            1: {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "bash",
                "input": {"command": "date"},
            },
        }
    )
    assert blocks is not None
    assert blocks[0]["signature"] == "sig-1"
    assert blocks[1]["type"] == "tool_use"


def test_stream_thinking_without_signature_is_not_replayed() -> None:
    assert (
        assemble_stream_content_blocks(
            {0: {"type": "thinking", "thinking": "step", "signature": ""}}
        )
        is None
    )


def test_group_chat_creates_space(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SCHEDULE_AGENT_TEST_DATA_DIR", str(tmp_path))
    auth = AuthStore(str(tmp_path / "auth.db"))
    stores: dict[str, ThreadStore] = {}

    def store_for(owner_ref: str) -> ThreadStore:
        store = stores.get(owner_ref)
        if store is None:
            store = ThreadStore(str(tmp_path / f"{owner_ref}.db"), owner_ref)
            stores[owner_ref] = store
        return store

    async def runner(*_args):
        raise AssertionError("不应执行")

    import os

    endpoint = AgentEndpoint(auth, ThreadCoordinator(), store_for, runner)
    session = endpoint.hello(ChannelHello(channel_id="feishu", peer_uid=os.getuid()))
    ctx = endpoint.authenticate(
        session,
        ExternalIdentity(
            channel_id="feishu",
            external_id="ou_speaker",
            chat_id="oc_room",
            chat_type="group",
        ),
    )
    space = auth.get_space(ctx.owner_ref)
    assert space is not None
    assert space.external_id == "oc_room"
    again = endpoint.authenticate(
        session,
        ExternalIdentity(
            channel_id="feishu",
            external_id="ou_other",
            chat_id="oc_room",
            chat_type="group",
        ),
    )
    assert again.owner_ref == ctx.owner_ref
    with pytest.raises(Exception):
        endpoint.authenticate(
            session,
            ExternalIdentity(
                channel_id="feishu",
                external_id="ou_speaker",
                chat_id="",
                chat_type="group",
            ),
        )
    auth.close()


def test_cron_child_archive_waits_for_bash(monkeypatch) -> None:
    from system.automation import cron_thread_notify

    archived: list[tuple[dict, str]] = []
    monkeypatch.setattr(
        cron_thread_notify,
        "archive_cron_child",
        lambda metadata, memory_owner: archived.append((metadata, memory_owner)),
    )
    monkeypatch.setattr(
        "agent_core.tools.bash_job_notify.session_has_open_jobs",
        lambda session_id: session_id == "thread:p:c",
    )
    cron_thread_notify._DEFERRED_CRON_ARCHIVE.clear()
    cron_thread_notify.note_cron_child_finished(
        "thread:p:c",
        {"child_thread_id": "t_child"},
        "p",
    )
    assert archived == []
    monkeypatch.setattr(
        "agent_core.tools.bash_job_notify.session_has_open_jobs",
        lambda _session_id: False,
    )
    cron_thread_notify.flush_deferred_cron_archive("thread:p:c")
    assert archived == [({"child_thread_id": "t_child"}, "p")]


def test_gemini_image_url_blocks_private_targets() -> None:
    assert not _is_public_http_url("http://127.0.0.1/latest")
    assert not _is_public_http_url("http://169.254.169.254/latest/meta-data")
    assert not _is_public_http_url("http://localhost/x")
    assert not _is_public_http_url("http://10.0.0.5/a.png")
