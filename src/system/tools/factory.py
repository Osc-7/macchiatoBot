"""
工具工厂 — 根据配置构建 Agent 可用的默认工具列表。

所有前端 / daemon 共享此工厂，避免各入口重复实例化逻辑。
"""

from __future__ import annotations

import os
from typing import List, Optional

from agent_core.config import Config
from agent_core.tools.base import BaseTool
from agent_core.memory import MemoryCorpus

from .parse_time import ParseTimeTool
from .planner_tools import GetFreeSlotsTool, PlanTasksTool
from .storage_tools import (
    AddEventTool,
    AddTaskTool,
    GetEventsTool,
    GetTasksTool,
    UpdateEventTool,
    UpdateTaskTool,
    DeleteScheduleDataTool,
)
from .file_tools import ReadFileTool, WriteFileTool, ModifyFileTool
from .load_skill_tool import LoadSkillTool
from .memory_tools import (
    MemorySearchTool,
    MemoryStoreTool,
    MemoryUpdateTool,
)
from .media_tools import AttachMediaTool, AttachImageToReplyTool, AttachFileToReplyTool
from .canvas_tools import (
    SyncCanvasTool,
    FetchCanvasOverviewTool,
    FetchCanvasCourseContentTool,
    FetchCanvasCourseAssignmentsTool,
    FetchCanvasAssignmentDetailTool,
    FetchCanvasSubmissionTool,
    FetchCanvasAssignmentAttachmentsTool,
    DownloadCanvasFileTool,
)
from .automation_tools import (
    SyncSourcesTool,
    GetSyncStatusTool,
    GetDigestTool,
    ListNotificationsTool,
    AckNotificationTool,
    ConfigureAutomationPolicyTool,
    GetAutomationActivityTool,
    CreateScheduledJobTool,
    ListScheduledJobsTool,
    DeleteScheduledJobTool,
    NotifyOwnerTool,
)
from .sjtu_jw_tools import FetchSjtuUndergradScheduleTool
from .shuiyuan_tools import (
    ShuiyuanSearchTool,
    ShuiyuanGetTopicTool,
    ShuiyuanRetortTool,
    ShuiyuanPostReplyTool,
    ShuiyuanGetLatestTool,
    ShuiyuanGetTopTool,
    ShuiyuanGetCategoriesTool,
    ShuiyuanGetCategoryTopicsTool,
    ShuiyuanBrowseTopicTool,
)
from .switch_workspace_tool import SwitchWorkspaceTool


def get_default_tools(
    config: Optional[Config] = None,
    *,
    user_id: Optional[str] = None,
    source: Optional[str] = None,
    os_user: Optional[str] = None,
    memory_owner_dir: Optional[str] = None,
) -> List[BaseTool]:
    """
    根据配置构建默认工具列表。

    Args:
        config: 配置对象，用于判断是否启用网页抓取、文件读写等工具
        user_id: 记忆工具所属用户 ID，默认读取 SCHEDULE_USER_ID 环境变量（fallback: root）
        source: 记忆工具的来源标识，默认读取 SCHEDULE_SOURCE 环境变量（fallback: cli）

    Returns:
        工具实例列表
    """
    tools: List[BaseTool] = [
        ParseTimeTool(),
        AddEventTool(),
        AddTaskTool(),
        GetEventsTool(),
        GetTasksTool(),
        UpdateEventTool(),
        UpdateTaskTool(),
        DeleteScheduleDataTool(),
        GetFreeSlotsTool(),
        PlanTasksTool(planning_config=config.planning if config else None),
    ]

    if config and config.file_tools.enabled:
        tools.append(ReadFileTool(config=config))
        tools.append(WriteFileTool(config=config))
        tools.append(ModifyFileTool(config=config))

    # BashTool 由 AgentCore.__aenter__ 自注册，不再在 factory 中装配

    if config and (
        (config.skills.enabled or []) or getattr(config.skills, "cli_dir", None)
    ):
        tools.append(LoadSkillTool(config=config))

    if config and config.memory.enabled:
        from agent_core.agent.memory_paths import resolve_memory_owner_paths

        mem_cfg = config.memory
        resolved_user_id = (user_id or os.getenv("SCHEDULE_USER_ID", "root")).strip() or "root"
        resolved_source = (source or os.getenv("SCHEDULE_SOURCE", "cli")).strip() or "cli"
        paths = resolve_memory_owner_paths(
            mem_cfg,
            resolved_user_id,
            config=config,
            source=resolved_source,
            os_user=os_user,
            owner_dir_override=memory_owner_dir,
        )

        corpus = MemoryCorpus(
            corpus_dir=paths["corpus_dir"],
            qmd_enabled=mem_cfg.qmd_enabled,
            qmd_command=mem_cfg.qmd_command,
        )
        top_n = mem_cfg.recall_top_n
        tools.append(MemorySearchTool(corpus, top_n))
        tools.append(MemoryStoreTool(corpus))
        tools.append(MemoryUpdateTool(config))

    if config and config.multimodal.enabled:
        tools.append(AttachMediaTool())
        tools.append(AttachImageToReplyTool(config=config))
        tools.append(AttachFileToReplyTool(config=config))

    tools.append(SyncCanvasTool(config=config))
    tools.append(FetchCanvasOverviewTool(config=config))
    tools.append(FetchCanvasCourseContentTool(config=config))
    tools.append(FetchCanvasCourseAssignmentsTool(config=config))
    tools.append(FetchCanvasAssignmentDetailTool(config=config))
    tools.append(FetchCanvasSubmissionTool(config=config))
    tools.append(FetchCanvasAssignmentAttachmentsTool(config=config))
    tools.append(DownloadCanvasFileTool(config=config))

    if config is not None:
        tools.append(
            FetchSjtuUndergradScheduleTool(
                cookies_path=config.sjtu_jw.cookies_path,
                config=config.sjtu_jw,
            )
        )
    else:
        tools.append(FetchSjtuUndergradScheduleTool())

    tools.append(SyncSourcesTool())
    tools.append(GetSyncStatusTool())

    if config and config.shuiyuan.enabled:
        tools.append(ShuiyuanSearchTool(config=config))
        tools.append(ShuiyuanGetTopicTool(config=config))
        tools.append(ShuiyuanRetortTool(config=config))
        tools.append(ShuiyuanPostReplyTool(config=config))
        tools.append(ShuiyuanGetLatestTool(config=config))
        tools.append(ShuiyuanGetTopTool(config=config))
        tools.append(ShuiyuanGetCategoriesTool(config=config))
        tools.append(ShuiyuanGetCategoryTopicsTool(config=config))
        tools.append(ShuiyuanBrowseTopicTool(config=config))

    from agent_core.kernel_interface.profile import may_switch_workspace

    switch_source = (source or os.getenv("SCHEDULE_SOURCE", "cli")).strip() or "cli"
    if may_switch_workspace(source=switch_source):
        tools.append(SwitchWorkspaceTool())
    tools.append(GetDigestTool())
    tools.append(NotifyOwnerTool(config=config))
    tools.append(ListNotificationsTool())
    tools.append(AckNotificationTool())
    tools.append(ConfigureAutomationPolicyTool())
    tools.append(GetAutomationActivityTool())
    tools.append(CreateScheduledJobTool())
    tools.append(ListScheduledJobsTool())
    tools.append(DeleteScheduledJobTool())

    return tools
