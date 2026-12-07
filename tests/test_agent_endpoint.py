"""AgentEndpoint authentication and per-entry Thread selection."""

import pytest

from agent_core.thread import NewEvent, ThreadCheckpoint, ThreadStore
from system.automation.auth import AuthRequired, AuthStore, ChannelHello, ExternalIdentity
from system.automation.endpoint import AgentEndpoint, AgentRequest
from system.automation.thread_coordinator import CommitPayload, ThreadCoordinator


def _world(tmp_path):
    auth = AuthStore(str(tmp_path / "auth.db"))
    principal = auth.ensure_principal(
        display_name="ada",
        memory_dir=str(tmp_path / "memory"),
        role="admin",
        legacy_key="cli:local:1",
    )
    auth.bind_login(principal_id=principal.principal_id, channel_id="cli", external_id="local:1")
    auth.bind_login(principal_id=principal.principal_id, channel_id="feishu", external_id="ou_1")
    auth.set_channel_token("feishu", "secret")
    stores: dict[str, ThreadStore] = {}

    def store_for(owner_ref: str) -> ThreadStore:
        if owner_ref not in stores:
            stores[owner_ref] = ThreadStore(str(tmp_path / f"{owner_ref}.db"), owner_ref)
        return stores[owner_ref]

    calls: list[str] = []

    async def runner(auth_ctx, thread_id, request, _record, _base, _profile):
        calls.append(auth_ctx.channel_id)
        return CommitPayload(
            events=[
                NewEvent(
                    kind="user_input",
                    role="user",
                    text=request.text,
                    payload={"text": request.text},
                    channel_id=auth_ctx.channel_id,
                )
            ],
            checkpoint=ThreadCheckpoint(
                thread_id=thread_id,
                recent_messages=[{"role": "user", "content": request.text}],
            ),
        )

    endpoint = AgentEndpoint(auth, ThreadCoordinator(idle_seconds=0.05), store_for, runner)
    return auth, endpoint, calls, stores


def test_feishu_hello_allows_missing_channel_token(tmp_path):
    auth, endpoint, _calls, _stores = _world(tmp_path)
    with auth._write() as cur:
        cur.execute("DELETE FROM channel_credentials WHERE channel_id=?", ("feishu",))
    session = endpoint.hello(ChannelHello(channel_id="feishu", channel_token=None))
    assert session.channel_id == "feishu"
    with pytest.raises(Exception, match="channel token"):
        auth.set_channel_token("feishu", "secret")
        endpoint.hello(ChannelHello(channel_id="feishu", channel_token=""))
    auth.close()


@pytest.mark.asyncio
async def test_missing_override_rejoins_existing_chat(tmp_path):
    auth, endpoint, calls, stores = _world(tmp_path)
    cli = endpoint.authenticate(
        endpoint.hello(ChannelHello(channel_id="cli", peer_uid=1, host_id="local"))
    )
    first = await endpoint.handle_input(cli, AgentRequest(text="from cli"))
    endpoint._clear_override(cli)
    second = await endpoint.handle_input(cli, AgentRequest(text="still here"))
    assert second.thread_id == first.thread_id
    fresh = endpoint.authenticate(
        endpoint.hello(
            ChannelHello(channel_id="cli", peer_uid=1, host_id="local", endpoint_id="slash")
        )
    )
    endpoint._clear_override(fresh)
    assert endpoint.active_thread(fresh) is None
    assert endpoint.kernel_session_for_chat(fresh) == (
        f"thread:{fresh.owner_ref}:{first.thread_id}"
    )
    store = stores[cli.owner_ref]
    assert [item.thread_id for item in store.list_threads()] == [first.thread_id]
    assert calls == ["cli", "cli"]
    auth.close()


@pytest.mark.asyncio
async def test_new_entry_without_override_joins_latest_chat(tmp_path):
    auth, endpoint, calls, stores = _world(tmp_path)
    cli = endpoint.authenticate(
        endpoint.hello(ChannelHello(channel_id="cli", peer_uid=1, host_id="local"))
    )
    feishu = endpoint.authenticate(
        endpoint.hello(ChannelHello(channel_id="feishu", channel_token="secret")),
        ExternalIdentity(channel_id="feishu", external_id="ou_1", endpoint_id="ou_1"),
    )
    first = await endpoint.handle_input(cli, AgentRequest(text="from cli"))
    second = await endpoint.handle_input(feishu, AgentRequest(text="from feishu"))
    assert first.thread_id == second.thread_id
    assert calls == ["cli", "feishu"]
    store = stores[cli.owner_ref]
    assert [item.thread_id for item in store.list_threads()] == [first.thread_id]
    auth.close()


@pytest.mark.asyncio
async def test_entries_can_explicitly_share_via_follow(tmp_path):
    auth, endpoint, _calls, _stores = _world(tmp_path)
    cli = endpoint.authenticate(
        endpoint.hello(ChannelHello(channel_id="cli", peer_uid=1, host_id="local"))
    )
    feishu = endpoint.authenticate(
        endpoint.hello(ChannelHello(channel_id="feishu", channel_token="secret")),
        ExternalIdentity(channel_id="feishu", external_id="ou_1", endpoint_id="ou_1"),
    )
    cli_home = await endpoint.handle_input(cli, AgentRequest(text="cli home"))
    feishu_thread = endpoint.new_thread(feishu, "飞书")
    feishu_home = await endpoint.handle_input(feishu, AgentRequest(text="feishu home"))
    assert feishu_home.thread_id == feishu_thread
    assert cli_home.thread_id != feishu_home.thread_id

    # Feishu is last-used; CLI opts into sharing that Thread.
    shared = endpoint.follow_default(cli)
    assert shared == feishu_home.thread_id
    joined = await endpoint.handle_input(cli, AgentRequest(text="join feishu thread"))
    assert joined.thread_id == feishu_home.thread_id
    auth.close()


@pytest.mark.asyncio
async def test_switch_is_endpoint_local_and_cli_scope_survives_new_client_id(tmp_path):
    auth, endpoint, _calls, _stores = _world(tmp_path)
    cli_a = endpoint.authenticate(
        endpoint.hello(
            ChannelHello(channel_id="cli", peer_uid=1, host_id="local", endpoint_id="pid-1")
        )
    )
    home = await endpoint.handle_input(cli_a, AgentRequest(text="home"))
    notes = endpoint.new_thread(cli_a, "notes")
    switched = await endpoint.handle_input(cli_a, AgentRequest(text="in notes"))
    assert switched.thread_id == notes

    # New CLI process: different live endpoint_id, same uid scope → sticky override.
    cli_b = endpoint.authenticate(
        endpoint.hello(
            ChannelHello(channel_id="cli", peer_uid=1, host_id="local", endpoint_id="pid-2")
        )
    )
    again = await endpoint.handle_input(cli_b, AgentRequest(text="still notes"))
    assert again.thread_id == notes
    assert again.thread_id != home.thread_id
    auth.close()


@pytest.mark.asyncio
async def test_unauthenticated_request_does_not_run_or_create_events(tmp_path):
    _auth, endpoint, calls, _stores = _world(tmp_path)
    with pytest.raises(AuthRequired):
        endpoint.authenticate(endpoint.hello(ChannelHello(channel_id="cli", peer_uid=99)))
    with pytest.raises(AuthRequired):
        await endpoint.handle_input(None, AgentRequest(text="nope"))
    assert endpoint.core_acquires == 0
    assert calls == []


def test_clear_override_drops_presence_thread(tmp_path):
    auth, endpoint, _calls, _stores = _world(tmp_path)
    cli = endpoint.authenticate(
        endpoint.hello(ChannelHello(channel_id="cli", peer_uid=1, host_id="local"))
    )
    thread_id = endpoint.new_thread(cli, "notes")
    endpoint.note_online(cli, thread_id)
    rows = auth.list_presence(cli.owner_ref)
    assert any(item[2] == thread_id for item in rows)
    endpoint._clear_override(cli)
    rows = auth.list_presence(cli.owner_ref)
    assert all(item[2] != thread_id for item in rows)
    auth.close()


def test_redeem_does_not_steal_existing_binding(tmp_path):
    auth = AuthStore(str(tmp_path / "auth.db"))
    owner = auth.ensure_principal(display_name="owner", memory_dir=str(tmp_path / "a"))
    other = auth.ensure_principal(display_name="other", memory_dir=str(tmp_path / "b"))
    auth.bind_login(
        principal_id=owner.principal_id, channel_id="feishu", external_id="ou_taken"
    )
    code = auth.issue_binding_code(other.principal_id, "feishu")
    with pytest.raises(ValueError, match="不能改挂"):
        auth.redeem_binding_code(code, channel_id="feishu", external_id="ou_taken")
    still = auth.find_binding("feishu", "ou_taken")
    assert still is not None
    assert still.principal_id == owner.principal_id
    auth.close()


def test_request_cannot_choose_principal(tmp_path):
    request = AgentRequest(text="hello", metadata={"principal_id": "p_forged"})
    assert not hasattr(request, "principal_id")
    assert request.metadata["principal_id"] == "p_forged"
