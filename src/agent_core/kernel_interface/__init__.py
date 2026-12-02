"""
Agent Core 内核协议 — syscall 接口定义与 InternalLoader。

供 AgentCore.run_loop() 使用，供 system.kernel 导入。
"""

from .action import (
    AgentMessage,
    ContextCompressedEvent,
    ContextOverflowAction,
    CoreStatsAction,
    KernelAction,
    KernelEvent,
    KernelRequest,
    KillEvent,
    ReturnAction,
    ToolCallAction,
    ToolResultEvent,
)
from .loader import InternalLoader, LLMPayload
from .owner import OwnerContext, canonical_owner_namespace
from .profile import (
    CoreProfile,
    core_profile_from_checkpoint_dict,
    core_profile_to_checkpoint_dict,
)

__all__ = [
    # Actions (Core → Kernel)
    "KernelAction",
    "ToolCallAction",
    "ReturnAction",
    "ContextOverflowAction",
    "CoreStatsAction",
    # Events (Kernel → Core)
    "KernelEvent",
    "ToolResultEvent",
    "ContextCompressedEvent",
    "KillEvent",
    # Request (Frontend → Kernel)
    "KernelRequest",
    # Agent communication protocol
    "AgentMessage",
    # Loader
    "InternalLoader",
    "LLMPayload",
    # Owner
    "OwnerContext",
    "canonical_owner_namespace",
    # Profile
    "CoreProfile",
    "core_profile_to_checkpoint_dict",
    "core_profile_from_checkpoint_dict",
]
