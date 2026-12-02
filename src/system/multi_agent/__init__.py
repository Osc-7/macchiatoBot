"""Thread-native multi-agent orchestration (Native, Zed ACP, and Linux Foundation A2A)."""

from .constants import METADATA_KEY_AGENT_MESSAGE, P2P_REQUEST_FRONTEND_TAG
from .manager import SubagentManager
from .models import (
    ExternalAgentInfo,
    RunnerKind,
    RunStatus,
    SubagentArtifact,
    SubagentHandle,
    SubagentOutcome,
    SubagentSpec,
    TERMINAL_RUN_STATUSES,
    WAITABLE_DONE_STATUSES,
)
from .registry import (
    list_thread_agents,
    memory_namespace_key,
    project_thread_row,
)

__all__ = [
    "ExternalAgentInfo",
    "METADATA_KEY_AGENT_MESSAGE",
    "P2P_REQUEST_FRONTEND_TAG",
    "RunStatus",
    "RunnerKind",
    "SubagentArtifact",
    "SubagentHandle",
    "SubagentManager",
    "SubagentOutcome",
    "SubagentSpec",
    "TERMINAL_RUN_STATUSES",
    "WAITABLE_DONE_STATUSES",
    "list_thread_agents",
    "memory_namespace_key",
    "project_thread_row",
]
