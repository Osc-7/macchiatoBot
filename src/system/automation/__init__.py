"""Automation subsystem exports."""

from .agent_task import (
    AgentTask,
    ContextPolicy,
    TaskStatus,
    make_cron_task,
)
from .core_gateway import AutomationCoreGateway, SessionCutPolicy
from .ipc import (
    AutomationIPCClient,
    AutomationIPCServer,
    IPCServerPolicy,
    default_socket_path,
)
from .session_registry import SessionRegistry
from .event_bus import AsyncEventBus
from .runtime import AutomationRuntime, get_runtime, reset_runtime
from .scheduler import AutomationScheduler
from .services import (
    NormalizationWriteService,
    NotificationOutboxService,
    SummaryService,
    SyncIngestionService,
)
from .task_queue import AgentTaskQueue
from .usage_stats_db import (
    UsageStatsDB,
    format_usage_stats_text,
    get_usage_stats_db,
    set_usage_stats_db,
)
from .types import (
    AutomationPolicy,
    Digest,
    ExternalItem,
    JobDefinition,
    JobRun,
    JobStatus,
    NotificationOutbox,
    NotificationStatus,
    SourceAccount,
    SyncCursor,
)

__all__ = [
    # Queue-driven architecture (new)
    "AgentTask",
    "AgentTaskQueue",
    "UsageStatsDB",
    "format_usage_stats_text",
    "get_usage_stats_db",
    "set_usage_stats_db",
    "ContextPolicy",
    "TaskStatus",
    "make_cron_task",
    "AutomationCoreGateway",
    "SessionCutPolicy",
    "AutomationIPCClient",
    "AutomationIPCServer",
    "IPCServerPolicy",
    "default_socket_path",
    "SessionRegistry",
    # Event-driven runtime (existing)
    "AsyncEventBus",
    "AutomationRuntime",
    "get_runtime",
    "reset_runtime",
    "AutomationScheduler",
    "SyncIngestionService",
    "NormalizationWriteService",
    "SummaryService",
    "NotificationOutboxService",
    "AutomationPolicy",
    "Digest",
    "ExternalItem",
    "JobDefinition",
    "JobRun",
    "JobStatus",
    "NotificationOutbox",
    "NotificationStatus",
    "SourceAccount",
    "SyncCursor",
]
