"""Agent task message model for queue-driven automation."""

from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Any, Optional
from uuid import uuid4

from pydantic import BaseModel, Field


class ContextPolicy(str, Enum):
    EPHEMERAL = "ephemeral"
    PERSISTENT = "persistent"


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"


class AgentTask(BaseModel):
    task_id: str = Field(default_factory=lambda: f"task-{uuid4().hex[:10]}")
    source: str
    """
    指令来源标识，格式约定：
      - 定时任务:  cron:{job_name}
      - CLI 用户:  cli:{user_id}
      - 社交平台:  social:{platform}:{user_id}
      - API/webhook: api:{name}
    """
    user_id: str = "default"
    session_id: str
    """
    上下文隔离 key，格式约定：
      - 定时任务:  cron:{job_name}:{date}   (每次唯一，ephemeral CorePool session)
      - CLI 用户:  cli:{user_id}            (固定复用，persistent)
      - 社交平台:  social:{platform}:{uid}  (固定复用，persistent)

    注意：cron 的 session_id 只是 CorePool 生命周期键，不是 chat Thread。
    持久副作用走 memory_owner（Principal 记忆）与可选的主 Thread inbox。
    """
    instruction: str
    metadata: dict[str, Any] | None = None
    context_policy: ContextPolicy = ContextPolicy.EPHEMERAL
    status: TaskStatus = TaskStatus.PENDING
    result: Optional[str] = None
    error: Optional[str] = None
    created_at: datetime = Field(default_factory=datetime.utcnow)
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None

    @property
    def id(self) -> str:
        return self.task_id


def make_cron_task(
    job_name: str,
    instruction: str,
    *,
    user_id: str = "default",
    memory_owner: str | None = None,
    core_mode: str | None = None,
    tool_template: str | None = None,
    feishu_chat_id: str | None = None,
    write_recent_topic: bool = False,
    notify_thread: bool | None = None,
    notify_thread_id: str | None = None,
    remote_login: str | None = None,
    remote_path: str | None = None,
    remote_profile: str | None = None,
    remote_ttl_seconds: int | None = None,
    remote_required: bool | None = None,
) -> AgentTask:
    """构造定时任务 AgentTask（ephemeral Core 会话，不是 chat Thread）。"""
    today = date.today().isoformat()
    source = f"cron:{job_name}"
    metadata: dict = {}
    if memory_owner:
        metadata["memory_owner"] = memory_owner
    if core_mode:
        metadata["core_mode"] = core_mode
    if tool_template:
        metadata["tool_template"] = tool_template
    if feishu_chat_id:
        metadata["feishu_chat_id"] = feishu_chat_id
    if write_recent_topic:
        metadata["write_recent_topic"] = True
    if notify_thread is not None:
        metadata["notify_thread"] = bool(notify_thread)
    if notify_thread_id:
        metadata["notify_thread_id"] = str(notify_thread_id).strip()
    if remote_login:
        metadata["remote_login"] = remote_login
        metadata["remote_path"] = (remote_path or "~").strip() or "~"
        metadata["remote_profile"] = (remote_profile or "dev").strip() or "dev"
        metadata["remote_required"] = (
            True if remote_required is None else bool(remote_required)
        )
        if remote_ttl_seconds is not None:
            metadata["remote_ttl_seconds"] = int(remote_ttl_seconds)

    session_id = f"{source}:{today}:{uuid4().hex[:8]}"
    try:
        from system.automation.cron_thread_notify import open_cron_child_session

        opened = open_cron_child_session(
            memory_owner=memory_owner or "",
            job_name=job_name,
            notify_thread_id=metadata.get("notify_thread_id"),
        )
    except Exception:
        opened = None
    if opened is not None:
        session_id, parent_thread_id, child_thread_id = opened
        metadata["parent_thread_id"] = parent_thread_id
        metadata["child_thread_id"] = child_thread_id
    return AgentTask(
        source=source,
        user_id=user_id,
        session_id=session_id,
        instruction=instruction,
        context_policy=ContextPolicy.EPHEMERAL,
        metadata=metadata,
    )


def make_user_task(
    instruction: str,
    *,
    channel: str = "cli",
    user_id: str = "root",
) -> AgentTask:
    """构造一个用户会话 AgentTask（persistent，session_id 按渠道固定）。"""
    return AgentTask(
        source=channel,
        user_id=user_id,
        session_id=f"{channel}:{user_id}",
        instruction=instruction,
        context_policy=ContextPolicy.PERSISTENT,
    )
