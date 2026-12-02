"""Abstract runner protocol and execution context for Thread-native subagents."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Optional, Protocol

from system.multi_agent.models import (
    ExternalAgentInfo,
    RunnerKind,
    SubagentOutcome,
    SubagentSpec,
)

if TYPE_CHECKING:
    from agent_core.config import Config
    from agent_core.thread.store import ThreadStore
    from system.automation.thread_coordinator import ThreadCoordinator
    from system.kernel.core_pool import CorePool
    from system.kernel.scheduler import KernelScheduler


ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass
class RunnerContext:
    """All immutable & runtime context passed to a SubagentRunner."""

    owner_ref: str
    parent_session_id: str
    parent_thread_id: str
    child_thread_id: str
    child_session_id: str
    thread_store: "ThreadStore"
    spec: SubagentSpec
    caller_role: str = "user"
    caller_os_user: Optional[str] = None
    caller_memory_dir: Optional[str] = None
    caller_channel_id: str = "cli"
    feishu_chat_id: Optional[str] = None
    core_pool: Optional["CorePool"] = None
    scheduler: Optional["KernelScheduler"] = None
    coordinator: Optional["ThreadCoordinator"] = None
    config: Optional["Config"] = None
    on_progress: Optional[ProgressCallback] = None
    extra: dict[str, Any] = field(default_factory=dict)


class SubagentRunner(Protocol):
    """Unified execution backend interface (Native / Zed ACP / Linux Foundation A2A)."""

    kind: RunnerKind

    async def run(self, ctx: RunnerContext) -> SubagentOutcome:
        """Execute the initial subagent task for ``ctx.child_thread_id``."""
        ...

    async def send_followup(
        self, ctx: RunnerContext, message: str
    ) -> SubagentOutcome:
        """Send a follow-up turn to an existing child Thread session."""
        ...

    async def cancel(self, child_thread_id: str) -> bool:
        """Best-effort cancel of an active run on ``child_thread_id``."""
        ...

    async def describe_agents(
        self, *, caller_role: str = "admin"
    ) -> list[ExternalAgentInfo]:
        """List external agents exposed by this runner authorized for ``caller_role``."""
        ...

    async def close(self) -> None:
        """Release any warm subprocesses or HTTP connections on daemon shutdown."""
        ...
