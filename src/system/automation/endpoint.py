"""Authenticated front door in front of AgentCore."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from agent_core.thread.models import TurnInput
from agent_core.thread.store import ThreadStore

from .auth.models import (
    AuthContext,
    AuthError,
    AuthRequired,
    ChannelHello,
    ChannelSession,
    ExternalIdentity,
)
from .auth.store import AuthStore
from .thread_coordinator import CommitPayload, Runner, ThreadCoordinator
from .turn_profile import TurnProfile, build_turn_profile

logger = logging.getLogger(__name__)

StoreFactory = Callable[[str], ThreadStore]
TurnRunner = Callable[
    [AuthContext, str, "AgentRequest", Any, int, TurnProfile],
    Awaitable[CommitPayload],
]

DEFAULT_MAIN_THREAD_TITLE = "主对话"

_CHANNEL_HOME_TITLE = {
    "cli": "CLI",
    "feishu": "飞书",
    "dsh": "DSH",
    "shuiyuan": "水源",
    "web": "Web",
}


@dataclass
class AgentRequest:
    text: str
    thread_id: str | None = None
    content_refs: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    runtime_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class AgentRunHandle:
    thread_id: str
    head_seq: int
    profile: TurnProfile
    output_text: str = ""
    attachments: list[dict[str, Any]] = field(default_factory=list)
    result_metadata: dict[str, Any] = field(default_factory=dict)


class AgentEndpoint:
    """Stateless entry. Connection state stays on the IPC session."""

    def __init__(
        self,
        auth_store: AuthStore,
        coordinator: ThreadCoordinator,
        store_for: StoreFactory,
        runner: TurnRunner,
    ) -> None:
        self._auth = auth_store
        self._coordinator = coordinator
        self._store_for = store_for
        self._runner = runner
        self.core_acquires = 0

    @staticmethod
    def _default_memory_base_dir() -> str:
        import os
        from pathlib import Path

        test_dir = os.environ.get("SCHEDULE_AGENT_TEST_DATA_DIR", "").strip()
        if test_dir:
            return str(Path(test_dir) / "memory")
        try:
            from agent_core.config import get_config

            return get_config().memory.memory_base_dir or "data/memory"
        except Exception:
            return "data/memory"

    def _ensure_group_space(self, channel_id: str, chat_id: str):
        from pathlib import Path

        from agent_core.agent.memory_paths import validate_logic_namespace_segment

        ch = (channel_id or "").strip()
        cid = (chat_id or "").strip()
        try:
            validate_logic_namespace_segment(ch, what="channel_id")
            validate_logic_namespace_segment(cid, what="chat_id")
        except ValueError as exc:
            raise AuthRequired("群会话缺少合法 chat_id") from exc
        space = self._auth.get_space_by_external(ch, cid)
        if space is not None:
            return space
        memory_dir = Path(self._default_memory_base_dir()) / ch / cid
        memory_dir.mkdir(parents=True, exist_ok=True)
        return self._auth.ensure_space(
            channel_id=ch,
            external_id=cid,
            memory_dir=str(memory_dir),
        )

    def _ensure_shuiyuan_principal(self, username: str):
        """Provision or fetch an isolated ``role='user'`` Principal for a Shuiyuan user."""
        from pathlib import Path

        from agent_core.agent.memory_paths import validate_logic_namespace_segment
        from agent_core.bash_os_user import canonical_principal_os_user

        uname = (username or "").strip()
        try:
            validate_logic_namespace_segment(uname, what="shuiyuan_username")
        except ValueError as exc:
            raise AuthError(f"非法水源用户名: {uname}") from exc
        binding = self._auth.find_binding("shuiyuan", uname)
        if binding is not None:
            return self._require_principal(binding.principal_id), binding

        legacy_key = f"shuiyuan:{uname}"
        existing = self._auth.get_principal_by_legacy(legacy_key)
        if existing is not None and existing.status == "active":
            os_user = self._auth.resolve_principal_os_user(existing)
            if not existing.os_user:
                existing = self._auth.set_principal_os_user(
                    existing.principal_id, os_user
                ) or existing
            binding = self._auth.bind_login(
                principal_id=existing.principal_id,
                channel_id="shuiyuan",
                external_id=uname,
            )
            return existing, binding

        memory_dir = Path(self._default_memory_base_dir()) / "shuiyuan" / uname
        memory_dir.mkdir(parents=True, exist_ok=True)
        principal = self._auth.ensure_principal(
            display_name=f"shuiyuan:{uname}",
            memory_dir=str(memory_dir),
            os_user=None,
            role="user",
            legacy_key=legacy_key,
        )
        os_user = canonical_principal_os_user(principal.principal_id)
        principal = (
            self._auth.set_principal_os_user(principal.principal_id, os_user)
            or principal
        )
        binding = self._auth.bind_login(
            principal_id=principal.principal_id,
            channel_id="shuiyuan",
            external_id=uname,
        )
        return principal, binding

    def _ensure_web_principal(
        self,
        username: str,
        *,
        is_admin_hint: bool = False,
        peer_uid: int | None = None,
        host_id: str = "local",
    ):
        """Provision or fetch a Principal for an authenticated Dashboard web user."""
        from pathlib import Path

        from agent_core.agent.memory_paths import validate_logic_namespace_segment
        from agent_core.bash_os_user import canonical_principal_os_user

        uname = (username or "").strip()
        try:
            validate_logic_namespace_segment(uname, what="web_username")
        except ValueError as exc:
            raise AuthError(f"非法 Dashboard 用户名: {uname}") from exc

        binding = self._auth.find_binding("web", uname)
        if binding is not None:
            return self._require_principal(binding.principal_id), binding

        if is_admin_hint:
            # Prefer binding web admin to the existing active admin Principal (shared Threads/memory).
            admin_principal = None
            if peer_uid is not None:
                cli_binding = self._auth.find_binding("cli", f"{host_id}:{peer_uid}")
                if cli_binding is not None:
                    cand = self._auth.get_principal(cli_binding.principal_id)
                    if cand is not None and cand.status == "active" and cand.role == "admin":
                        admin_principal = cand
            if admin_principal is None:
                row = self._auth._conn.execute(
                    "SELECT principal_id FROM principals WHERE status='active' AND role='admin' ORDER BY created_at ASC LIMIT 1"
                ).fetchone()
                if row is not None:
                    admin_principal = self._auth.get_principal(str(row["principal_id"]))
            if admin_principal is not None:
                binding = self._auth.bind_login(
                    principal_id=admin_principal.principal_id,
                    channel_id="web",
                    external_id=uname,
                )
                return admin_principal, binding

        memory_dir = Path(self._default_memory_base_dir()) / "web" / uname
        memory_dir.mkdir(parents=True, exist_ok=True)
        role = "admin" if is_admin_hint else "user"
        principal = self._auth.ensure_principal(
            display_name=f"web:{uname}",
            memory_dir=str(memory_dir),
            os_user=None,
            role=role,
            legacy_key=f"web:{uname}",
        )
        os_user = canonical_principal_os_user(principal.principal_id)
        principal = (
            self._auth.set_principal_os_user(principal.principal_id, os_user)
            or principal
        )
        binding = self._auth.bind_login(
            principal_id=principal.principal_id,
            channel_id="web",
            external_id=uname,
        )
        return principal, binding

    def hello(self, hello: ChannelHello) -> ChannelSession:
        import os

        channel = (hello.channel_id or "").strip()
        if channel in {"feishu", "dsh", "shuiyuan", "web"}:
            trusted_peer = hello.peer_uid is None or hello.peer_uid in {
                0,
                os.getuid(),
            }
            if not self._auth.verify_channel_token(
                channel,
                hello.channel_token,
                allow_unconfigured=trusted_peer,
            ):
                raise AuthError("channel token 无效")
        elif channel != "cli":
            raise AuthError("未知 channel")
        return ChannelSession(
            channel_id=channel,
            peer_uid=hello.peer_uid,
            host_id=hello.host_id or "local",
            endpoint_id=(hello.endpoint_id or "").strip(),
        )

    def authenticate(
        self,
        session: ChannelSession,
        identity: ExternalIdentity | None = None,
    ) -> AuthContext:
        if session.channel_id == "cli":
            if session.peer_uid is None:
                raise AuthRequired("未登录")
            external_id = f"{session.host_id}:{session.peer_uid}"
            live_endpoint = (session.endpoint_id or "").strip() or external_id
            binding = self._auth.find_binding("cli", external_id)
            if binding is None:
                raise AuthRequired("未登录")
            principal = self._require_principal(binding.principal_id)
            return AuthContext(
                principal_id=principal.principal_id,
                owner_ref=principal.principal_id,
                channel_id="cli",
                endpoint_id=live_endpoint,
                binding_id=binding.binding_id,
                role=principal.role,
                author_ref=principal.principal_id,
                os_user=self._auth.resolve_principal_os_user(principal),
                memory_dir=principal.memory_dir,
                thread_scope_id=external_id,
            )
        if session.channel_id == "shuiyuan":
            if identity is None or not (identity.external_id or "").strip():
                raise AuthRequired("缺少水源用户名")
            if (identity.channel_id or "").strip() != "shuiyuan":
                raise AuthError("身份频道与连接频道不匹配")
            uname = identity.external_id.strip()
            principal, binding = self._ensure_shuiyuan_principal(uname)
            live_endpoint = (identity.endpoint_id or "").strip() or uname
            return AuthContext(
                principal_id=principal.principal_id,
                owner_ref=principal.principal_id,
                channel_id="shuiyuan",
                endpoint_id=live_endpoint,
                binding_id=binding.binding_id,
                role="user",
                author_ref=principal.principal_id,
                os_user=self._auth.resolve_principal_os_user(principal),
                memory_dir=principal.memory_dir,
                thread_scope_id=uname,
            )
        if session.channel_id == "dsh":
            if identity is not None and (identity.channel_id or "").strip() != "dsh":
                raise AuthError("身份频道与连接频道不匹配")
            if identity is not None and identity.chat_type != "p2p":
                chat_id = (identity.chat_id or "").strip()
                if not chat_id:
                    raise AuthRequired("群会话缺少 chat_id")
                space = self._ensure_group_space(identity.channel_id, chat_id)
                binding = self._auth.find_binding(
                    identity.channel_id, identity.external_id
                )
                author = (
                    binding.principal_id
                    if binding is not None
                    else f"ext:{identity.channel_id}:{identity.external_id}"
                )
                return AuthContext(
                    principal_id=author,
                    owner_ref=space.space_id,
                    channel_id=identity.channel_id,
                    endpoint_id=chat_id,
                    binding_id=binding.binding_id if binding is not None else "",
                    role="user",
                    author_ref=author,
                    os_user=space.os_user,
                    memory_dir=space.memory_dir,
                    thread_scope_id=chat_id,
                )
            ext = (identity.external_id if identity is not None else "").strip()
            binding = self._auth.find_binding("dsh", ext) if ext else None
            if binding is None and session.peer_uid is not None:
                cli_ext = f"{session.host_id}:{session.peer_uid}"
                binding = self._auth.find_binding("cli", cli_ext)
                if not ext:
                    ext = cli_ext
            if binding is None:
                raise AuthRequired("未登录")
            principal = self._require_principal(binding.principal_id)
            scope = ext or f"{session.host_id}:{session.peer_uid or 'local'}"
            live_endpoint = (
                (identity.endpoint_id if identity is not None else "").strip()
                or (session.endpoint_id or "").strip()
                or scope
            )
            return AuthContext(
                principal_id=principal.principal_id,
                owner_ref=principal.principal_id,
                channel_id="dsh",
                endpoint_id=live_endpoint,
                binding_id=binding.binding_id,
                role=principal.role,
                author_ref=principal.principal_id,
                os_user=self._auth.resolve_principal_os_user(principal),
                memory_dir=principal.memory_dir,
                thread_scope_id=scope,
            )
        if session.channel_id == "web":
            if identity is None or not (identity.external_id or "").strip():
                raise AuthRequired("未登录")
            if (identity.channel_id or "").strip() != "web":
                raise AuthError("身份频道与连接频道不匹配")
            uname = identity.external_id.strip()
            meta = dict(getattr(identity, "metadata", None) or {})
            is_admin_hint = (
                str(meta.get("dashboard_role") or "").strip().lower() == "admin"
                or uname == "admin"
            )
            principal, binding = self._ensure_web_principal(
                uname,
                is_admin_hint=is_admin_hint,
                peer_uid=session.peer_uid,
                host_id=session.host_id,
            )
            live_endpoint = (
                (identity.endpoint_id or "").strip()
                or (session.endpoint_id or "").strip()
                or uname
            )
            return AuthContext(
                principal_id=principal.principal_id,
                owner_ref=principal.principal_id,
                channel_id="web",
                endpoint_id=live_endpoint,
                binding_id=binding.binding_id,
                role=principal.role,
                author_ref=principal.principal_id,
                os_user=self._auth.resolve_principal_os_user(principal),
                memory_dir=principal.memory_dir,
                thread_scope_id=uname,
            )
        if identity is None:
            raise AuthRequired("未登录")
        if (identity.channel_id or "").strip() != session.channel_id:
            raise AuthError("身份频道与连接频道不匹配")
        if identity.chat_type != "p2p":
            chat_id = (identity.chat_id or "").strip()
            if not chat_id:
                raise AuthRequired("群会话缺少 chat_id")
            space = self._ensure_group_space(identity.channel_id, chat_id)
            binding = self._auth.find_binding(identity.channel_id, identity.external_id)
            author = (
                binding.principal_id
                if binding is not None
                else f"ext:{identity.channel_id}:{identity.external_id}"
            )
            scope = (identity.chat_id or "").strip()
            return AuthContext(
                principal_id=author,
                owner_ref=space.space_id,
                channel_id=identity.channel_id,
                endpoint_id=scope,
                binding_id=binding.binding_id if binding is not None else "",
                role="user",
                author_ref=author,
                os_user=space.os_user,
                memory_dir=space.memory_dir,
                thread_scope_id=scope,
            )
        binding = self._auth.find_binding(identity.channel_id, identity.external_id)
        if binding is None:
            raise AuthRequired("未登录")
        principal = self._require_principal(binding.principal_id)
        scope = (identity.external_id or "").strip()
        live_endpoint = (identity.endpoint_id or "").strip() or scope
        return AuthContext(
            principal_id=principal.principal_id,
            owner_ref=principal.principal_id,
            channel_id=identity.channel_id,
            endpoint_id=live_endpoint,
            binding_id=binding.binding_id,
            role=principal.role,
            author_ref=principal.principal_id,
            os_user=self._auth.resolve_principal_os_user(principal),
            memory_dir=principal.memory_dir,
            thread_scope_id=scope,
        )

    async def handle_input(self, auth: AuthContext | None, request: AgentRequest) -> AgentRunHandle:
        if auth is None:
            raise AuthRequired("未登录")
        store = self._store_for(auth.owner_ref)
        thread_id = self._resolve_thread(auth, request.thread_id, store)
        profile = build_turn_profile(auth)
        self.core_acquires += 1
        result_holder: dict[str, CommitPayload] = {}

        async def runner(record: Any, base_seq: int) -> CommitPayload:
            self._coordinator.note_ask_user(thread_id, auth.endpoint_id)
            # ThreadStore、turn fencing 信息和 profile 只在 daemon 内部传递给
            # runner，不写入 TurnInput.metadata，避免把运行时对象持久化进 SQLite。
            runner_request = AgentRequest(
                text=request.text,
                thread_id=thread_id,
                content_refs=list(request.content_refs),
                metadata={
                    **request.metadata,
                    **request.runtime_metadata,
                    "_thread_store": store,
                    "_thread_id": thread_id,
                    "_thread_owner_ref": auth.owner_ref,
                    "_thread_turn_id": record.turn_id,
                    "_thread_base_seq": base_seq,
                    "_thread_profile": profile,
                    "_thread_author_ref": auth.author_ref,
                    "_thread_channel_id": auth.channel_id,
                    "_thread_endpoint_id": auth.endpoint_id,
                },
            )
            payload = await self._runner(
                auth, thread_id, runner_request, record, base_seq, profile
            )
            result_holder["payload"] = payload
            return payload

        head = await self._coordinator.submit(
            store,
            thread_id,
            TurnInput(text=request.text, content_refs=request.content_refs, metadata=request.metadata),
            runner,
            channel_id=auth.channel_id,
            endpoint_id=auth.endpoint_id,
            author_ref=auth.author_ref,
        )
        # Principal-level pointer = last used anywhere (cron/inbox hint), not entry default.
        self._auth.set_active_thread(auth.owner_ref, thread_id)
        self.note_online(auth, thread_id)
        payload = result_holder.get("payload")
        return AgentRunHandle(
            thread_id=thread_id,
            head_seq=head,
            profile=profile,
            output_text=payload.output_text if payload is not None else "",
            attachments=list(payload.attachments) if payload is not None else [],
            result_metadata=dict(payload.result_metadata) if payload is not None else {},
        )

    def switch_thread(self, auth: AuthContext, thread_id: str) -> str:
        store = self._store_for(auth.owner_ref)
        self._require_owned_thread(store, thread_id)
        self._set_override(auth, thread_id)
        self.note_online(auth, thread_id)
        return thread_id

    def main_thread(self, auth: AuthContext) -> str | None:
        """Return the owner's unique open ``is_main=True`` chat Thread id, if set."""
        store = self._store_for(auth.owner_ref)
        main = store.get_main_thread()
        return main.thread_id if main is not None else None

    def switch_to_main(self, auth: AuthContext) -> str:
        """Clear this entry's topic override and return the owner's main Thread id."""
        store = self._store_for(auth.owner_ref)
        main = store.get_main_thread()
        if main is not None:
            self._clear_override(auth)
            self.note_online(auth, main.thread_id)
            return main.thread_id
        self._clear_override(auth)
        tid = self._resolve_thread(auth, None, store)
        self.note_online(auth, tid)
        return tid

    def promote_main_thread(
        self,
        auth: AuthContext,
        thread_id: str,
        *,
        title: str | None = DEFAULT_MAIN_THREAD_TITLE,
        reset_channels: tuple[str, ...] = ("cli", "feishu"),
    ) -> dict[str, Any]:
        """Promote an owned open chat Thread to the Principal's unified main Thread."""
        store = self._store_for(auth.owner_ref)
        tid = (thread_id or "").strip() or self.active_thread(auth) or ""
        if not tid:
            raise ValueError("thread_id 不能为空")
        self._require_owned_thread(store, tid)
        updated = store.set_main_thread(tid, title=title, lock_title=True)
        cleared = 0
        wanted = {str(ch).strip().lower() for ch in (reset_channels or ()) if str(ch).strip()}
        if wanted:
            for ch, ep, ov_tid in self._auth.list_endpoint_overrides(auth.owner_ref):
                if ch.strip().lower() in wanted and ov_tid != updated.thread_id:
                    self._auth.clear_endpoint_override(auth.owner_ref, ch, ep)
                    cleared += 1
        self._auth.set_active_thread(auth.owner_ref, updated.thread_id)
        return {
            "thread_id": updated.thread_id,
            "title": updated.title,
            "is_main": bool((updated.meta or {}).get("is_main")),
            "cleared_overrides": cleared,
        }

    def follow_default(self, auth: AuthContext) -> str | None:
        """Explicitly share the Principal's last-used Thread on this entry.

        Default behavior is per-entry home Threads (concurrent). ``/thread follow``
        opts into the shared last-used pointer.
        """
        active = self._auth.get_active_thread(auth.owner_ref)
        if not active:
            return None
        store = self._store_for(auth.owner_ref)
        meta = store.get_thread(active)
        if meta is None or meta.status != "open":
            return None
        self._set_override(auth, active)
        self.note_online(auth, active)
        return active

    def new_thread(self, auth: AuthContext, title: str | None = None) -> str:
        store = self._store_for(auth.owner_ref)
        thread = store.create_thread(title=title, kind="chat")
        self._set_override(auth, thread.thread_id)
        self.note_online(auth, thread.thread_id)
        return thread.thread_id

    def fork_thread(
        self,
        auth: AuthContext,
        source_thread_id: str,
        *,
        title: str | None = None,
    ) -> dict[str, Any]:
        store = self._store_for(auth.owner_ref)
        src_id = (source_thread_id or "").strip() or self.active_thread(auth) or ""
        if not src_id:
            raise ValueError("source_thread_id 不能为空")
        self._require_owned_thread(store, src_id)
        child = store.fork_thread(src_id, title=title)
        self._set_override(auth, child.thread_id)
        self.note_online(auth, child.thread_id)
        return {
            "thread_id": child.thread_id,
            "parent_thread_id": src_id,
            "title": child.title,
            "head_seq": child.head_seq,
        }

    def list_threads(self, auth: AuthContext, limit: int = 20) -> list[dict[str, Any]]:
        store = self._store_for(auth.owner_ref)
        current = self.active_thread(auth)
        default_reviewer = "user"
        try:
            from agent_core.config import get_config

            perms = getattr(get_config(), "permissions", None)
            cand = getattr(perms, "approvals_reviewer", None)
            if cand in ("user", "auto_review"):
                default_reviewer = cand
        except Exception:
            pass
        rows: list[dict[str, Any]] = []
        for item in store.list_threads(limit=limit):
            reviewer, bypass = store.get_runtime_prefs(item.thread_id)
            eff_reviewer = (
                reviewer if reviewer in ("user", "auto_review") else default_reviewer
            )
            effective_mode = (
                "yolo"
                if bypass is True
                else ("auto" if eff_reviewer == "auto_review" else "ask")
            )
            rows.append(
                {
                    "thread_id": item.thread_id,
                    "title": item.title,
                    "title_locked": bool((item.meta or {}).get("title_locked")),
                    "is_main": bool((item.meta or {}).get("is_main")),
                    "kind": item.kind,
                    "head_seq": item.head_seq,
                    "created_at": getattr(item, "created_at", item.updated_at),
                    "updated_at": item.updated_at,
                    "current": item.thread_id == current,
                    "remote_workspace": (item.meta or {}).get("remote_workspace"),
                    "effective_mode": effective_mode,
                }
            )
        return rows

    def rename_thread(
        self, auth: AuthContext, thread_id: str, title: str
    ) -> dict[str, Any]:
        from system.automation.thread_titler import strip_remote_workspace_badge

        store = self._store_for(auth.owner_ref)
        tid = (thread_id or "").strip() or self.active_thread(auth) or ""
        if not tid:
            raise ValueError("thread_id 不能为空")
        existing = store.get_thread(tid)
        if existing is None:
            raise AuthError("THREAD_FORBIDDEN")
        rw = (existing.meta or {}).get("remote_workspace")
        active_login = rw.get("login") if isinstance(rw, dict) else None
        clean_title = strip_remote_workspace_badge(title, active_login=active_login)
        updated = store.rename_thread(
            tid,
            clean_title,
            lock=True,
            touch_updated_at=False,
        )
        return {
            "thread_id": updated.thread_id,
            "title": updated.title,
            "title_locked": bool((updated.meta or {}).get("title_locked")),
        }

    async def auto_title_thread(
        self,
        auth: AuthContext,
        thread_id: str | None = None,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        from system.automation.thread_titler import ThreadTitler, get_thread_titler

        store = self._store_for(auth.owner_ref)
        tid = (thread_id or "").strip() or self.active_thread(auth) or ""
        if not tid:
            raise ValueError("thread_id 不能为空")
        existing = store.get_thread(tid)
        if existing is None or existing.status != "open":
            raise AuthError("THREAD_FORBIDDEN")
        titler = get_thread_titler() or ThreadTitler()
        generated = await titler.title_thread_now(store, tid, force=force)
        latest = store.get_thread(tid) or existing
        return {
            "thread_id": tid,
            "title": latest.title,
            "updated": bool(generated),
            "title_locked": bool((latest.meta or {}).get("title_locked")),
        }

    async def cancel_thread(
        self, auth: AuthContext, thread_id: str | None = None
    ) -> bool:
        store = self._store_for(auth.owner_ref)
        tid = (thread_id or "").strip() or self.active_thread(auth) or ""
        if not tid:
            return False
        if store.get_thread(tid) is None:
            raise AuthError("THREAD_FORBIDDEN")
        return await self._coordinator.cancel_running_turn(tid)

    def steer_thread(
        self,
        auth: AuthContext,
        thread_id: str | None,
        text: str,
        *,
        core_pool: Any,
    ) -> dict[str, Any]:
        """把用户插话并入该 Thread 正在运行的回合（不打断、不排队成新回合）。

        返回 ``accepted=False`` 时（没有运行中的回合，或回合正在收尾），调用方应按普通输入开新回合。
        """
        clean = str(text or "").strip()
        if not clean:
            raise ValueError("插话内容不能为空")
        store = self._store_for(auth.owner_ref)
        tid = (thread_id or "").strip() or self.active_thread(auth) or ""
        if not tid:
            return {"accepted": False, "thread_id": "", "reason": "no_thread"}
        if store.get_thread(tid) is None:
            raise AuthError("THREAD_FORBIDDEN")
        if not self._coordinator.is_running(tid):
            return {"accepted": False, "thread_id": tid, "reason": "not_running"}
        get_entry = getattr(core_pool, "get_live_entry", None)
        entry = get_entry(f"thread:{auth.owner_ref}:{tid}") if callable(get_entry) else None
        agent = getattr(entry, "agent", None) if entry is not None else None
        enqueue = getattr(agent, "enqueue_steer", None)
        if not callable(enqueue):
            return {"accepted": False, "thread_id": tid, "reason": "no_core"}
        accepted = bool(enqueue(clean))
        return {
            "accepted": accepted,
            "thread_id": tid,
            "reason": "" if accepted else "closing",
        }

    def whoami(self, auth: AuthContext) -> dict[str, Any]:
        info = auth.as_dict()
        info["active_thread_id"] = (
            self.active_thread(auth) or self.existing_chat_thread(auth) or ""
        )
        info["main_thread_id"] = self.main_thread(auth) or ""
        if auth.owner_ref == auth.principal_id:
            try:
                bindings = self._auth.list_bindings(auth.principal_id)
                info["bindings"] = [
                    {
                        "binding_id": b.binding_id,
                        "channel_id": b.channel_id,
                        "external_id": b.external_id,
                    }
                    for b in bindings
                ]
            except Exception:
                info["bindings"] = []
        else:
            info["bindings"] = []
        return info

    def list_messages(
        self,
        auth: AuthContext,
        thread_id: str | None = None,
        limit: int = 100,
        after_seq: int = 0,
    ) -> list[dict[str, Any]]:
        """Return visible user/assistant chat messages from an owned Thread."""
        store = self._store_for(auth.owner_ref)
        tid = (thread_id or "").strip() or self.existing_chat_thread(auth) or ""
        if not tid:
            return []
        meta = store.get_thread(tid)
        if meta is None:
            raise AuthError("THREAD_FORBIDDEN")
        events = store.events_after(tid, max(0, int(after_seq or 0)))
        rows: list[dict[str, Any]] = []
        for ev in events:
            if ev.kind in ("user_input", "user_message"):
                text = str(
                    ev.text
                    or ev.payload.get("text")
                    or ev.payload.get("content")
                    or ""
                )
                if not text.strip():
                    continue
                rows.append(
                    {
                        "seq": ev.seq,
                        "role": "user",
                        "channel_id": str(ev.channel_id or "").strip(),
                        "content": text,
                        "timestamp": ev.created_at,
                    }
                )
            elif ev.kind == "assistant_message":
                text = str(
                    ev.text
                    or ev.payload.get("content")
                    or ev.payload.get("text")
                    or ""
                )
                if not text.strip():
                    continue
                rows.append(
                    {
                        "seq": ev.seq,
                        "role": "assistant",
                        "content": text,
                        "timestamp": ev.created_at,
                    }
                )
            elif ev.kind == "cron_result":
                text = str(
                    ev.text
                    or ev.payload.get("text")
                    or ev.payload.get("content")
                    or ""
                )
                if not text.strip():
                    continue
                rows.append(
                    {
                        "seq": ev.seq,
                        "role": "assistant",
                        "kind": "cron_result",
                        "category": "cron",
                        "job_name": str(ev.payload.get("job_name") or "定时任务").strip() or "定时任务",
                        "status": str(ev.payload.get("status") or "finished").strip() or "finished",
                        "content": text,
                        "timestamp": ev.created_at,
                    }
                )
            elif ev.kind == "digest_card":
                payload = ev.payload if isinstance(ev.payload, dict) else {}
                summary = str(payload.get("summary") or ev.text or "").strip()
                title = str(payload.get("title") or "摘要").strip() or "摘要"
                raw_bullets = payload.get("bullets")
                bullets = (
                    [str(b).strip() for b in raw_bullets if str(b).strip()]
                    if isinstance(raw_bullets, list)
                    else []
                )
                body_text = str(ev.text or summary).strip()
                if not body_text and not bullets:
                    continue
                rows.append(
                    {
                        "seq": ev.seq,
                        "role": "assistant",
                        "kind": "digest_card",
                        "category": str(payload.get("category") or "topic").strip() or "topic",
                        "title": title,
                        "summary": summary or title,
                        "bullets": bullets,
                        "status": str(payload.get("status") or "finished").strip() or "finished",
                        "source_thread_id": str(payload.get("source_thread_id") or "").strip(),
                        "source_ref": str(payload.get("source_ref") or "").strip(),
                        "digest_key": str(payload.get("digest_key") or "").strip(),
                        "seq_range": payload.get("seq_range") if isinstance(payload.get("seq_range"), list) else [],
                        "content": body_text,
                        "timestamp": ev.created_at,
                    }
                )
        cap = max(1, min(1000, int(limit or 100)))
        return rows[-cap:]

    def active_thread(self, auth: AuthContext) -> str | None:
        """Thread currently selected on this entry (override or entry home)."""
        store = self._store_for(auth.owner_ref)
        override = self._get_override(auth)
        if override:
            meta = store.get_thread(override)
            if meta is not None and meta.status == "open":
                return override
        return None

    def existing_chat_thread(self, auth: AuthContext) -> str | None:
        """Read-only lookup of the best existing open chat thread without creating one."""
        current = self.active_thread(auth)
        if current:
            return current
        store = self._store_for(auth.owner_ref)
        main = store.get_main_thread()
        if main is not None:
            return main.thread_id
        active = self._auth.get_active_thread(auth.owner_ref)
        if active:
            meta = store.get_thread(active)
            if meta is not None and meta.status == "open" and meta.kind == "chat":
                return active
        chats = store.list_threads(limit=1, kinds=["chat"])
        if chats:
            return chats[0].thread_id
        return None

    def kernel_session_for_chat(self, auth: AuthContext) -> str:
        """内核会话 id：和普通消息同一个 Thread，不看这条 IPC 连接自己记的旧会话。"""
        store = self._store_for(auth.owner_ref)
        thread_id = self._resolve_thread(auth, None, store)
        return f"thread:{auth.owner_ref}:{thread_id}"

    def delete_thread(self, auth: AuthContext, thread_id: str) -> bool:
        """Archive a non-active thread and clear endpoint override / active pointer if needed."""
        current = self.active_thread(auth)
        if current and current == thread_id:
            return False
        return self.archive_thread(auth, thread_id)

    def archive_thread(self, auth: AuthContext, thread_id: str) -> bool:
        """Archive any owned thread (including the currently active one) and update pointers."""
        store = self._store_for(auth.owner_ref)
        ok = store.archive_thread(thread_id)
        if ok:
            override = self._get_override(auth)
            if override == thread_id:
                self._clear_override(auth)
            if self._auth.get_active_thread(auth.owner_ref) == thread_id:
                main = store.get_main_thread()
                if main is not None:
                    self._auth.set_active_thread(auth.owner_ref, main.thread_id)
                else:
                    remaining = store.list_threads(limit=1, kinds=["chat"])
                    if remaining:
                        self._auth.set_active_thread(auth.owner_ref, remaining[0].thread_id)
                    else:
                        with self._auth._write() as cur:
                            cur.execute(
                                "DELETE FROM active_threads WHERE owner_ref=?",
                                (auth.owner_ref,),
                            )
        return ok

    def _resolve_thread(
        self, auth: AuthContext, requested: str | None, store: ThreadStore
    ) -> str:
        if requested:
            self._require_owned_thread(store, requested)
            return requested
        override = self._get_override(auth)
        if override:
            current = store.get_thread(override)
            if current is not None and current.status == "open":
                return override
            if current is not None:
                self._clear_override(auth)
        # Override 丢失时先回到已有对话，避免静默新建空 home。
        adopted = self._adopt_open_chat(auth, store)
        if adopted:
            return adopted
        return self._ensure_home_thread(auth, store)

    def _adopt_open_chat(self, auth: AuthContext, store: ThreadStore) -> str | None:
        # 优先落到 Principal 的唯一主对话，实现飞书 / CLI / Web 无感共用同一主线。
        main = store.get_main_thread()
        if main is not None:
            return main.thread_id
        active = self._auth.get_active_thread(auth.owner_ref)
        if active:
            meta = store.get_thread(active)
            if meta is not None and meta.status == "open" and meta.kind == "chat":
                self._set_override(auth, active)
                return active
        chats = store.list_threads(limit=1, kinds=["chat"])
        if chats:
            self._set_override(auth, chats[0].thread_id)
            return chats[0].thread_id
        return None

    def _ensure_home_thread(self, auth: AuthContext, store: ThreadStore) -> str:
        is_personal = auth.owner_ref == auth.principal_id
        if is_personal:
            created = store.create_thread(
                title=DEFAULT_MAIN_THREAD_TITLE,
                kind="chat",
                meta={"is_main": True, "title_locked": True},
            )
            return created.thread_id
        title = _CHANNEL_HOME_TITLE.get(auth.channel_id, auth.channel_id or "chat")
        created = store.create_thread(title=title, kind="chat")
        self._set_override(auth, created.thread_id)
        return created.thread_id

    def note_online(self, auth: AuthContext, thread_id: str | None = None) -> None:
        """Remember which Thread this entry is on, and that it was just seen.

        Presence is bookkeeping. A failure here must not discard a finished turn.
        """
        tid = (thread_id or "").strip() or (self._get_override(auth) or "")
        try:
            self._auth.touch_presence(
                auth.owner_ref,
                auth.channel_id,
                self._scope(auth),
                thread_id=tid or None,
            )
        except Exception:
            logger.exception(
                "note_online failed owner=%s channel=%s thread=%s",
                auth.owner_ref,
                auth.channel_id,
                tid,
            )

    def _scope(self, auth: AuthContext) -> str:
        return (auth.thread_scope_id or auth.endpoint_id or "").strip() or auth.endpoint_id

    def _get_override(self, auth: AuthContext) -> str | None:
        return self._auth.get_endpoint_override(
            auth.owner_ref, auth.channel_id, self._scope(auth)
        )

    def _set_override(self, auth: AuthContext, thread_id: str) -> None:
        self._auth.set_endpoint_override(
            auth.owner_ref, auth.channel_id, self._scope(auth), thread_id
        )

    def _clear_override(self, auth: AuthContext) -> None:
        self._auth.clear_endpoint_override(
            auth.owner_ref, auth.channel_id, self._scope(auth)
        )

    def _require_principal(self, principal_id: str):
        principal = self._auth.get_principal(principal_id)
        if principal is None or principal.status != "active":
            raise AuthRequired("未登录")
        return principal

    @staticmethod
    def _require_owned_thread(store: ThreadStore, thread_id: str) -> None:
        meta = store.get_thread(thread_id)
        if meta is None or meta.status != "open":
            raise AuthError("THREAD_FORBIDDEN")
