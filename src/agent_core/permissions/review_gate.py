"""工具执行前预判这次调用会不会进入审查，以及触发原因。

预判只读安全检查，不消费一次性许可，也不调用审查模型。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

_FILE_READ_TOOLS = frozenset({"read_file"})
_FILE_WRITE_TOOLS = frozenset({"write_file", "modify_file"})


@dataclass(frozen=True)
class ReviewGate:
    required: bool
    trigger: str

    @classmethod
    def skip(cls) -> "ReviewGate":
        return cls(False, "")


def preview_review_gate(
    tool_name: str,
    arguments: Any,
    exec_ctx: dict,
    *,
    registry: Any = None,
) -> ReviewGate:
    """返回这次调用会不会进审查，以及命中的规则。失败时不阻断本轮。"""
    try:
        return _preview_review_gate(tool_name, arguments, exec_ctx, registry=registry)
    except Exception:
        logger.exception("review gate failed for tool=%s", tool_name)
        return ReviewGate.skip()


def _preview_review_gate(
    tool_name: str,
    arguments: Any,
    exec_ctx: dict,
    *,
    registry: Any = None,
) -> ReviewGate:
    if bool(exec_ctx.get("approval_bypass_enabled")):
        return ReviewGate.skip()
    name, args = _unwrap_call_tool(tool_name, arguments)
    if name == "bash":
        return _preview_bash(args, exec_ctx, registry)
    if name in _FILE_READ_TOOLS or name in _FILE_WRITE_TOOLS:
        return _preview_file(name, args, exec_ctx)
    return ReviewGate.skip()


def _unwrap_call_tool(tool_name: str, arguments: Any) -> tuple[str, dict]:
    args = arguments if isinstance(arguments, dict) else {}
    if tool_name != "call_tool":
        return tool_name, args
    inner = str(args.get("name") or "").strip()
    inner_args = args.get("arguments")
    if not inner or not isinstance(inner_args, dict):
        return tool_name, args
    return inner, inner_args


def _preview_bash(arguments: dict, exec_ctx: dict, registry: Any) -> ReviewGate:
    command = str(arguments.get("command") or "")
    if not command.strip():
        return ReviewGate.skip()
    tool = registry.get("bash") if registry is not None else None
    if tool is None or not hasattr(tool, "_security_for"):
        return ReviewGate.skip()
    from agent_core.permissions.bash_danger_approvals import has_bash_danger_grant

    remote_state = tool._get_remote_state(exec_ctx)
    check_command = (
        tool._normalize_command_for_security(command, remote_state)
        if remote_state is not None
        else command
    )
    confirmed = has_bash_danger_grant(
        arguments.get("permission_id"),
        check_command,
        session_id=str(exec_ctx.get("session_id") or ""),
    )
    verdict = tool._security_for(exec_ctx, remote_state).check(
        check_command,
        profile=tool._resolve_profile(exec_ctx),
        confirmed=confirmed,
    )
    if not verdict.needs_confirmation:
        return ReviewGate.skip()
    reasons = [str(item).strip() for item in verdict.risk_reasons if str(item).strip()]
    if verdict.path_grants and "需要写入工作区外路径" not in reasons:
        reasons.append("需要写入工作区外路径")
    return ReviewGate(True, "；".join(reasons) or "需要审查")


def _preview_file(tool_name: str, arguments: dict, exec_ctx: dict) -> ReviewGate:
    from agent_core.config import get_config
    from system.tools.file_tools import (
        _is_authorizable_path_error,
        _remote_workspace_session_if_active,
        _resolve_mutation_path_for_file_tool,
        _resolve_read_path_for_file_tool,
    )

    if _remote_workspace_session_if_active(exec_ctx) is not None:
        return ReviewGate.skip()
    path_str = str(arguments.get("path") or "").strip()
    if not path_str:
        return ReviewGate.skip()
    config = get_config()
    ft_cfg = config.file_tools
    if tool_name in _FILE_READ_TOOLS:
        _resolved, err = _resolve_read_path_for_file_tool(
            path_str, exec_ctx, ft_cfg, config
        )
        trigger = "读取允许范围外的路径"
    else:
        _resolved, err = _resolve_mutation_path_for_file_tool(
            path_str, exec_ctx, ft_cfg, config
        )
        trigger = "写入允许范围外的路径"
    if _is_authorizable_path_error(err):
        return ReviewGate(True, trigger)
    return ReviewGate.skip()
