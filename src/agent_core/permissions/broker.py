"""Shared human permission broker for tools.

Tools call this module when they have already determined the exact operation
that needs human approval. The broker owns the wait/notify/apply-grants flow so
bash, file tools, and the explicit request_permission tool share one behavior.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from agent_core.agent.path_grants import (
    add_ephemeral_path_prefix,
    append_user_path_prefix,
)
from agent_core.config import Config, get_config
from agent_core.permissions.wait_registry import (
    PermissionDecision,
    cancel_permission_wait,
    notify_permission_pending,
    register_permission_wait,
)

AccessMode = Literal["read", "write"]

# 这些渠道没有人类审批 UI。空等 timeout 会让前端 IPC 因无 stream 行而断开。
_UNATTENDED_APPROVAL_SOURCES = frozenset({"shuiyuan"})


@dataclass(frozen=True)
class PathGrant:
    """A path prefix the user may approve for read/write access."""

    path_prefix: str
    access_mode: AccessMode = "write"
    reason: str = ""

    def to_payload(self) -> Dict[str, str]:
        payload = {
            "path_prefix": self.path_prefix,
            "access_mode": self.access_mode,
        }
        if self.reason:
            payload["reason"] = self.reason
        return payload

    @classmethod
    def from_payload(cls, raw: Any) -> Optional["PathGrant"]:
        if not isinstance(raw, dict):
            return None
        pfx = str(raw.get("path_prefix") or "").strip()
        if not pfx:
            return None
        mode = str(raw.get("access_mode") or "write").strip().lower()
        if mode not in ("read", "write"):
            mode = "write"
        return cls(
            path_prefix=pfx,
            access_mode=mode,  # type: ignore[arg-type]
            reason=str(raw.get("reason") or "").strip(),
        )


@dataclass(frozen=True)
class PermissionRequest:
    """Complete description of one human approval request."""

    tool_name: str
    kind: str
    summary: str
    details: Any = None
    command: Optional[str] = None
    cwd: Optional[str] = None
    risk_reasons: List[str] = field(default_factory=list)
    path_grants: List[PathGrant] = field(default_factory=list)
    timeout_seconds: float = 300.0
    auto_execute_after_approval: bool = False
    escalate_to_user: bool = False
    review_permission_id: Optional[str] = None
    exec_ctx: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PermissionBrokerResult:
    """Result returned to the tool that requested approval."""

    allowed: bool
    permission_id: str
    error: Optional[str] = None
    message: str = ""
    clarify_requested: bool = False
    user_instruction: str = ""
    applied_grants: List[PathGrant] = field(default_factory=list)
    persist_acl: bool = False
    note: Optional[str] = None
    approved_command: Optional[str] = None


def _details_to_payload(details: Any) -> Any:
    if isinstance(details, (dict, list)):
        return details
    if isinstance(details, str):
        s = details.strip()
        if not s:
            return None
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            return details
    return details


def _path_grants_from_decision_or_request(
    decision: PermissionDecision,
    request: PermissionRequest,
) -> List[PathGrant]:
    raw_grants = getattr(decision, "path_grants", None)
    grants: List[PathGrant] = []
    if raw_grants:
        for raw in raw_grants:
            grant = PathGrant.from_payload(raw)
            if grant is not None:
                grants.append(grant)
    if not grants and request.path_grants:
        grants.extend(request.path_grants)
    if not grants and decision.path_prefix:
        mode: AccessMode = (
            "read"
            if request.kind
            in (
                "file_read",
                "file_read_outside_workspace",
            )
            else "write"
        )
        grants.append(PathGrant(str(decision.path_prefix), mode))
    return grants


def _source_user(exec_ctx: Dict[str, Any]) -> tuple[str, str]:
    src = str(exec_ctx.get("source") or "cli").strip() or "cli"
    uid = str(exec_ctx.get("user_id") or "root").strip() or "root"
    return src, uid


class PermissionBroker:
    """Request human approval and apply selected path grants."""

    def __init__(self, config: Optional[Config] = None) -> None:
        self._config = config or get_config()

    async def request(self, request: PermissionRequest) -> PermissionBrokerResult:
        if self._is_approval_bypass_enabled(request.exec_ctx):
            persist = False
            grants = list(request.path_grants or [])
            try:
                applied = self._apply_path_grants(grants, request.exec_ctx, persist)
            except Exception as exc:
                return PermissionBrokerResult(
                    allowed=False,
                    permission_id=f"auto-{uuid.uuid4().hex[:12]}",
                    error="ACL_PERSIST_FAILED",
                    message=f"危险放行模式已开启，但应用路径权限失败: {exc}",
                    persist_acl=persist,
                )
            return PermissionBrokerResult(
                allowed=True,
                permission_id=f"auto-{uuid.uuid4().hex[:12]}",
                message="危险放行模式已开启：自动批准本次权限请求",
                applied_grants=applied,
                persist_acl=persist,
                note="auto-approved-by-danger-mode",
            )

        if self._is_auto_review_enabled(request) and not request.escalate_to_user:
            return await self._review_with_model(request)

        if request.escalate_to_user and self._is_auto_review_enabled(request):
            from dataclasses import replace as _replace
            import re as _re

            from agent_core.permissions.auto_review import (
                action_fingerprint,
                consume_review_failure,
            )

            session_id = str((request.exec_ctx or {}).get("session_id") or "")
            fingerprint = action_fingerprint(request.command or "", request.path_grants)
            review_pid = str(request.review_permission_id or "").strip()
            if not review_pid:
                parsed_details = _details_to_payload(request.details)
                if isinstance(parsed_details, dict):
                    for k in ("review_permission_id", "permission_id"):
                        v = str(parsed_details.get(k) or "").strip()
                        if v.startswith("review-"):
                            review_pid = v
                            break
                if not review_pid and request.details:
                    m = _re.search(r"\breview-[0-9a-f]{12}\b", str(request.details))
                    if m:
                        review_pid = m.group(0)
            if self._is_unattended_source(request.exec_ctx):
                src, _uid = _source_user(request.exec_ctx)
                return PermissionBrokerResult(
                    allowed=False,
                    permission_id=f"unattended-{uuid.uuid4().hex[:12]}",
                    error="PERMISSION_DENIED",
                    message=(
                        f"{src} 渠道无人值守，无法把被拒动作升级给人类。"
                        "请换一条不越界的做法。"
                    ),
                    note="unattended-source-auto-deny",
                )
            matched_failure = consume_review_failure(
                session_id,
                fingerprint,
                permission_id=review_pid,
                command=request.command or "",
            )
            if matched_failure is None:
                return PermissionBrokerResult(
                    allowed=False,
                    permission_id=f"review-{uuid.uuid4().hex[:12]}",
                    error="ESCALATE_WITHOUT_REVIEW",
                    message=(
                        "没有与这次命令或路径匹配的自动审查失败记录，不能直接升级给人类。"
                        "请先调用原工具接受自动审查；未获放行后，再带上 review_permission_id "
                        "及相同命令或路径设置 escalate_to_user=true。"
                    ),
                    note="escalate-without-denial",
                )
            if not request.command and matched_failure.command:
                request = _replace(request, command=matched_failure.command)

        if self._is_unattended_source(request.exec_ctx):
            src, _uid = _source_user(request.exec_ctx)
            return PermissionBrokerResult(
                allowed=False,
                permission_id=f"unattended-{uuid.uuid4().hex[:12]}",
                error="PERMISSION_DENIED",
                message=(
                    f"{src} 渠道无人值守，无法等待人类批准，已拒绝。"
                    "请在当前工作区内执行，或只访问已经授权的路径。"
                ),
                note="unattended-source-auto-deny",
            )

        timeout = max(0.1, float(request.timeout_seconds or 300.0))
        pid, fut = register_permission_wait()
        payload = self._build_payload(pid, request, timeout)
        notify_permission_pending(pid, payload)

        try:
            decision: PermissionDecision = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            cancel_permission_wait(pid, reason="timeout")
            return PermissionBrokerResult(
                allowed=False,
                permission_id=pid,
                error="PERMISSION_TIMEOUT",
                message="等待人类批准超时，视为拒绝",
            )
        except asyncio.CancelledError as exc:
            cancel_permission_wait(pid, reason=str(exc) or "cancelled")
            raise

        if getattr(decision, "clarify_requested", False):
            ui = str(getattr(decision, "user_instruction", None) or "").strip()
            msg = "用户未批准本次权限。"
            if ui:
                msg += "补充说明：\n" + ui
            return PermissionBrokerResult(
                allowed=False,
                permission_id=pid,
                error="PERMISSION_CLARIFY",
                message=msg,
                clarify_requested=True,
                user_instruction=ui,
                note=decision.note,
            )

        if not decision.allowed:
            return PermissionBrokerResult(
                allowed=False,
                permission_id=pid,
                error="PERMISSION_DENIED",
                message=decision.note or "人类拒绝了该权限请求",
                note=decision.note,
            )

        persist = bool(getattr(decision, "persist_acl", False))
        grants = _path_grants_from_decision_or_request(decision, request)
        try:
            applied = self._apply_path_grants(grants, request.exec_ctx, persist)
        except Exception as exc:
            return PermissionBrokerResult(
                allowed=False,
                permission_id=pid,
                error="ACL_PERSIST_FAILED",
                message=f"批准但应用路径权限失败: {exc}",
                persist_acl=persist,
                note=decision.note,
            )

        return PermissionBrokerResult(
            allowed=True,
            permission_id=pid,
            message="已批准",
            applied_grants=applied,
            persist_acl=persist,
            note=decision.note,
            approved_command=request.command,
        )

    def _is_auto_review_enabled(self, request: PermissionRequest) -> bool:
        """会话里的 /auto 优先于配置文件默认值。"""
        reviewer = str((request.exec_ctx or {}).get("approvals_reviewer") or "").strip()
        if reviewer not in ("user", "auto_review"):
            perms = getattr(self._config, "permissions", None)
            reviewer = str(getattr(perms, "approvals_reviewer", "user") or "user")
        return reviewer == "auto_review"

    async def _review_with_model(
        self, request: PermissionRequest
    ) -> PermissionBrokerResult:
        from agent_core.permissions.auto_review import review_request

        permission_id = f"review-{uuid.uuid4().hex[:12]}"
        decision = await review_request(
            request, config=self._config, permission_id=permission_id
        )
        if not decision.allowed:
            return PermissionBrokerResult(
                allowed=False,
                permission_id=permission_id,
                error=decision.error,
                message=decision.message,
                note=decision.note,
            )
        # 自动审查只批准当前动作。把 grants 交还调用方作本次局部校验，
        # 不登记到 owner 级进程白名单，也不修改持久 ACL。
        return PermissionBrokerResult(
            allowed=True,
            permission_id=permission_id,
            message=decision.message,
            applied_grants=list(request.path_grants or []),
            persist_acl=False,
            note=decision.note,
        )

    @staticmethod
    def _is_approval_bypass_enabled(exec_ctx: Dict[str, Any]) -> bool:
        return bool(exec_ctx.get("approval_bypass_enabled", False))

    @staticmethod
    def _is_unattended_source(exec_ctx: Dict[str, Any]) -> bool:
        turn_profile = exec_ctx.get("_turn_profile")
        if turn_profile is not None:
            if getattr(turn_profile, "unattended", False):
                return True
            tp_ch = str(getattr(turn_profile, "channel_id", "") or "").strip().lower()
            if tp_ch in _UNATTENDED_APPROVAL_SOURCES:
                return True
        fe = str(exec_ctx.get("frontend_id") or "").strip().lower()
        if fe in _UNATTENDED_APPROVAL_SOURCES:
            return True
        src, _uid = _source_user(exec_ctx)
        return src in _UNATTENDED_APPROVAL_SOURCES

    def _build_payload(
        self,
        pid: str,
        request: PermissionRequest,
        timeout: float,
    ) -> Dict[str, Any]:
        exec_ctx = dict(request.exec_ctx or {})
        payload: Dict[str, Any] = {
            "summary": request.summary,
            "kind": request.kind,
            "details": _details_to_payload(request.details),
            "timeout_seconds": timeout,
            "memory_owner": exec_ctx.get("memory_owner"),
            "session_id": exec_ctx.get("session_id"),
            "source": exec_ctx.get("source"),
            "user_id": exec_ctx.get("user_id"),
            "tool_name": request.tool_name,
            "auto_execute_after_approval": request.auto_execute_after_approval,
            "permission_id": pid,
        }
        if request.command:
            payload["command"] = request.command
        if request.cwd:
            payload["cwd"] = request.cwd
        if request.risk_reasons:
            payload["risk_reasons"] = list(request.risk_reasons)
        if request.path_grants:
            payload["path_grants"] = [g.to_payload() for g in request.path_grants]
            payload["path_prefix"] = request.path_grants[0].path_prefix
        feishu_cid = str(exec_ctx.get("feishu_chat_id") or "").strip()
        if feishu_cid:
            payload["feishu_chat_id"] = feishu_cid
        return payload

    def _apply_path_grants(
        self,
        grants: List[PathGrant],
        exec_ctx: Dict[str, Any],
        persist: bool,
    ) -> List[PathGrant]:
        if not grants:
            return []
        src, uid = _source_user(exec_ctx)
        owner_ref = str(exec_ctx.get("owner_ref") or "").strip() or None
        os_user = str(exec_ctx.get("os_user") or "").strip() or None
        memory_owner_dir = str(exec_ctx.get("memory_owner_dir") or "").strip() or None
        applied: List[PathGrant] = []
        for grant in grants:
            pfx = str(Path(grant.path_prefix).expanduser().resolve())
            normalized = PathGrant(
                path_prefix=pfx,
                access_mode=grant.access_mode,
                reason=grant.reason,
            )
            if persist:
                append_user_path_prefix(
                    self._config.command_tools.acl_base_dir,
                    src,
                    uid,
                    pfx,
                    access_mode=grant.access_mode,
                    config=self._config,
                    owner_ref=owner_ref,
                    os_user=os_user,
                    memory_owner_dir=memory_owner_dir,
                )
            else:
                add_ephemeral_path_prefix(
                    src,
                    uid,
                    pfx,
                    access_mode=grant.access_mode,
                    config=self._config,
                    owner_ref=owner_ref,
                    os_user=os_user,
                    memory_owner_dir=memory_owner_dir,
                )
            applied.append(normalized)
        return applied
