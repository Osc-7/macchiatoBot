"""文件、命令、技能与工具暴露模板配置模型。"""

from typing import Dict, List, Literal, Optional

from pydantic import Field

from .base import StrictConfigModel


class FileToolsConfig(StrictConfigModel):
    """文件读写工具配置（read_file / write_file / modify_file）。"""

    enabled: bool = Field(
        default=True,
        description="是否注册文件工具",
    )
    read_only: bool = Field(
        default=False,
        description="只读模式：为 True 时 write_file / modify_file 拒绝执行（含 Canvas 下载落盘）",
    )
    base_dir: str = Field(
        default=".",
        description="相对路径的基准目录；绝对路径（如 /etc、~/.config）可访问任意位置",
    )


class CommandToolsConfig(StrictConfigModel):
    """命令执行工具配置（持久化 Bash 会话）"""

    enabled: bool = Field(
        default=True,
        description="是否启用 bash 工具（持久化 Bash 会话）",
    )
    allow_run_for_subagent: bool = Field(
        default=False,
        description="是否允许受限模式（如 subagent）使用 bash；开启后仅可执行 subagent_command_whitelist 内命令，禁止管道/重定向与危险命令",
    )
    subagent_command_whitelist: List[str] = Field(
        default_factory=lambda: [
            "ls",
            "pwd",
            "cat",
            "head",
            "tail",
            "grep",
            "find",
            "echo",
            "which",
            "file",
            "stat",
            "wc",
            "date",
            "whoami",
            "id",
            "env",
            "printenv",
        ],
        description="受限模式（sub）允许的命令白名单（仅非破坏性只读命令；禁止管道、重定向、危险命令）",
    )
    base_dir: str = Field(
        default=".",
        description="bash 会话初始工作目录；开启工作区隔离时仅作未隔离/超级管理员模式下的 cwd",
    )
    workspace_base_dir: str = Field(
        default="./data/workspace",
        description=(
            "每用户数据根（单元格）的父目录：实际路径为 {base}/{frontend}/{user}/；"
            "该目录同时作为隔离 bash 的 cwd、HOME 与 cd 牢笼根（不再嵌套 .sandbox_home）"
        ),
    )
    workspace_isolation_enabled: bool = Field(
        default=True,
        description="为 True 时各 Core 的 bash 初始 cwd 落在对应用户目录，并注入 cd 防护；管理员仅放宽目录权限",
    )
    workspace_admin_memory_owners: List[str] = Field(
        default_factory=list,
        description=(
            "具有 bash 全盘工作目录权限的 memory_owner 列表（形如 cli:root、feishu:ou_xxx）；"
            "亦可对单个 Core 设置 CoreProfile.bash_workspace_admin"
        ),
    )
    bash_extra_write_roots: List[str] = Field(
        default_factory=list,
        description=(
            "全局额外可写路径前缀（已 resolve）；~ 展开；相对路径相对仓库根。"
            "与每用户 data/acl 下持久列表及 jail/tmp 合并后供 bash 与工作区写校验使用"
        ),
    )
    acl_base_dir: str = Field(
        default="./data/acl",
        description="每用户可写前缀持久化目录（writable_roots.json），勿放在 data/workspace 下",
    )
    default_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        description="默认命令超时（秒）",
    )
    max_timeout_seconds: float = Field(
        default=300.0,
        gt=0,
        description="允许的最大 timeout（秒）",
    )
    default_output_limit: int = Field(
        default=12000,
        gt=0,
        description="默认输出限制（stdout+stderr 字符总数）",
    )
    max_output_limit: int = Field(
        default=200000,
        gt=0,
        description="允许的最大输出限制（字符）",
    )
    shell_path: str = Field(
        default="/bin/bash",
        description="bash 可执行文件路径",
    )
    init_commands: List[str] = Field(
        default_factory=list,
        description="bash 启动时执行的初始化命令列表",
    )
    bash_real_home_path_suffixes: List[str] = Field(
        default_factory=list,
        description=(
            "隔离 bash 的「类 Linux 用户」PATH：除内置宿主目录外，追加相对 MACCHIATO_REAL_HOME 的 bin 路径"
            "（目录存在才加入）；用于 pnpm/fnm 等非标准前缀，勿含 .. 或绝对路径"
        ),
    )
    snapshot_enabled: bool = Field(
        default=False,
        description=(
            "Core evict / 手动 restart 时是否写入 bash 环境快照；"
            "同步命令超时重启时始终尝试轻量快照恢复（与该项无关）"
        ),
    )
    snapshot_dir: str = Field(
        default="./data/bash_snapshots",
        description="bash 快照文件存储目录",
    )
    bash_os_user_enabled: bool = Field(
        default=False,
        description=(
            "为 True 且本机为 Linux 且 runuser 可用时，隔离 bash 以对应 Linux 用户运行；"
            "每个逻辑用户自动 useradd + chown 工作区；管理员权限通过 workspace_admin_memory_owners 给同一逻辑用户追加 sudo"
        ),
    )
    bash_runuser_path: str = Field(
        default="/sbin/runuser",
        description="runuser 可执行文件路径（util-linux）",
    )
    bash_os_tenant_user_prefix: str = Field(
        default="m_",
        description="租户 Linux 用户名前缀（须符合 POSIX 用户名规则）",
    )
    bash_os_user_home_base_dir: str = Field(
        default="/home",
        description=(
            "启用 bash_os_user_enabled 时，租户 Linux 用户 home 的父目录。"
            "默认会把 tenant workspace 与 memory 都迁入 {base}/{linux_user}/"
        ),
    )
    bash_os_admin_manage_sudo_group: bool = Field(
        default=True,
        description="root daemon 启动时是否按管理员列表自动对账 sudo group 成员",
    )
    bash_os_admin_sudo_group: str = Field(
        default="sudo",
        description="管理员自动加入/移除的 sudo group 名称",
    )
    bash_os_admin_manage_sudo_nopasswd: bool = Field(
        default=True,
        description="root daemon 启动时是否为管理员逻辑 Linux 用户自动维护 sudoers.d NOPASSWD drop-in",
    )
    bash_os_admin_sudoers_dir: str = Field(
        default="/etc/sudoers.d",
        description="管理员 NOPASSWD drop-in 目录",
    )
    bash_os_auto_provision_users: bool = Field(
        default=True,
        description=(
            "为 True 时租户首次会话对 logic 映射的 Linux 用户执行 useradd（不存在则创建）；"
            "管理员使用同一个 logic Linux 用户，并在 root daemon 对账时补齐 sudo/admin 能力"
        ),
    )
    bash_job_notify_poll_seconds: float = Field(
        default=3.0,
        gt=0,
        description="daemon 后台 bash job 完成通知 watcher 轮询间隔（秒）",
    )
    bash_job_status_min_interval_seconds: float = Field(
        default=5.0,
        gt=0,
        description="同一 bash job_status 查询的最小节流间隔（秒）",
    )
    bash_job_notify_inject_enabled: bool = Field(
        default=True,
        description="是否启用 bash job 完成主动 inject_turn 通知总开关",
    )
    agent_wake_inject_enabled: bool = Field(
        default=True,
        description="是否在定时唤醒/后台通知就绪时通过 daemon watcher 主动 inject_turn。",
    )


class SkillsConfig(StrictConfigModel):
    """可选技能配置（prompts/skills/ + 可选的 Skills CLI 目录）"""

    enabled: List[str] = Field(
        default_factory=list,
        description="启用的技能名列表，对应 prompts/skills/{name}/SKILL.md",
    )
    cli_dir: Optional[str] = Field(
        default="~/.agents/skills",
        description=(
            "Skills CLI 根目录 fallback；开启工作区/OS 用户隔离时实际使用对应 Core HOME 下的 "
            ".agents/skills，管理员也使用自己的逻辑用户 HOME"
        ),
    )


class ToolTemplateConfig(StrictConfigModel):
    """单个工具模板配置。"""

    exposure: Literal["pinned", "empty"] = Field(
        default="pinned",
        description="工具初始暴露模式：pinned=暴露 core_tools+pinned_tools+extra；empty=仅暴露 core_tools+extra",
    )
    extra: List[str] = Field(
        default_factory=list,
        description="该模板专属追加的工具名列表",
    )


def _default_tool_templates() -> Dict[str, "ToolTemplateConfig"]:
    return {
        "default": ToolTemplateConfig(exposure="pinned", extra=[]),
        "shuiyuan": ToolTemplateConfig(
            exposure="empty",
            extra=[
                "shuiyuan_search",
                "shuiyuan_get_topic",
                "shuiyuan_browse_topic",
                "shuiyuan_get_latest",
                "shuiyuan_get_top",
                "shuiyuan_get_categories",
                "shuiyuan_get_category_topics",
                "shuiyuan_post_retort",
                "shuiyuan_post_reply",
                "attach_image_to_reply",
                "notify_owner",
            ],
        ),
        "cron": ToolTemplateConfig(
            exposure="empty",
            extra=[
                "parse_time",
                "add_event",
                "add_task",
                "get_events",
                "get_tasks",
                "update_event",
                "update_task",
                "delete_schedule_data",
                "get_free_slots",
                "plan_tasks",
                "sync_sources",
                "get_sync_status",
                "get_digest",
                "list_notifications",
                "ack_notification",
                "configure_automation_policy",
                "get_automation_activity",
                "create_scheduled_job",
                "list_scheduled_jobs",
                "delete_scheduled_job",
                "notify_owner",
            ],
        ),
    }


class ToolsConfig(StrictConfigModel):
    """工具模板与初始暴露配置。"""

    core_tools: List[str] = Field(
        default_factory=lambda: [
            "search_tools",
            "call_tool",
            "bash",
            "request_permission",
            "ask_user",
        ],
        description="所有 Core 固定携带的核心工具",
    )
    pinned_tools: List[str] = Field(
        default_factory=lambda: [
            "load_skill",
            "web_search",
            "read_file",
            "write_file",
            "modify_file",
            "extract_web_content",
            "attach_media",
            "attach_image_to_reply",
            "attach_file_to_reply",
            "memory_search",
            "memory_store",
            "memory_update",
            "list_scheduled_jobs",
            "delete_scheduled_job",
            "schedule_wake",
            "list_scheduled_wakes",
            "cancel_scheduled_wake",
            "create_subagent",
            "create_parallel_subagents",
            "list_agents",
            "send_message_to_agent",
            "reply_to_message",
            "get_subagent_status",
            "cancel_subagent",
            "wait_subagent",
            "wait_for_agent_message",
            "goal_create",
            "goal_update",
            "goal_complete",
            "goal_cancel",
            "goal_list",
            "switch_workspace",
        ],
        description="默认模板在 exposure=pinned 时额外始终暴露给 LLM 的工具名列表",
    )
    templates: Dict[str, ToolTemplateConfig] = Field(
        default_factory=_default_tool_templates,
        description="按模板名定义的工具暴露与专属工具配置",
    )

    def get_template(self, name: Optional[str]) -> ToolTemplateConfig:
        template_name = (name or "default").strip() or "default"
        return self.templates.get(template_name) or self.templates.get(
            "default", ToolTemplateConfig()
        )

    def resolve_initial_tools(self, template_name: Optional[str]) -> List[str]:
        template = self.get_template(template_name)
        names: List[str] = list(self.core_tools)
        if template.exposure == "pinned":
            names.extend(self.pinned_tools)
        names.extend(template.extra)
        deduped: List[str] = []
        for name in names:
            norm = str(name).strip()
            if norm and norm not in deduped:
                deduped.append(norm)
        return deduped
