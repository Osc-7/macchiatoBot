"""外部渠道配置模型（水源社区、飞书）。"""

from typing import Dict, List, Literal, Optional

from pydantic import Field

from .base import StrictConfigModel


class ShuiyuanMemoryConfig(StrictConfigModel):
    """水源社区记忆配置（每用户独立 DB，无长期记忆）"""

    chat_limit_per_user: int = Field(
        default=100,
        ge=1,
        le=1000,
        description="每用户保留的最近聊天记录条数",
    )
    thread_posts_count: int = Field(
        default=50,
        ge=10,
        le=200,
        description="回复时读取的该楼最近帖子上文条数",
    )


class ShuiyuanRateLimitConfig(StrictConfigModel):
    """水源社区限流配置"""

    replies_per_minute: int = Field(
        default=5,
        ge=1,
        le=60,
        description="每用户每分钟最多回复次数",
    )


class ShuiyuanConfig(StrictConfigModel):
    """水源社区（上海交通大学 Discourse 论坛）配置"""

    enabled: bool = Field(
        default=False,
        description="是否启用水源社区工具；需配置 user_api_keys（值可写 ${ENV_VAR} 引用 .env）",
    )
    user_api_keys: List[str] = Field(
        default_factory=list,
        description="水源社区 User-Api-Key 列表（可只填一把）；某把 Key 触发日级限流时自动切换到下一把；值可写 ${ENV_VAR}",
    )
    site_url: str = Field(
        default="https://shuiyuan.sjtu.edu.cn",
        description="水源社区站点 URL",
    )
    db_base_dir: str = Field(
        default="./data/shuiyuan",
        description="水源社区数据根目录，每用户 DB 为 {base}/users/{username}/shuiyuan.db",
    )
    memory: ShuiyuanMemoryConfig = Field(
        default_factory=ShuiyuanMemoryConfig,
        description="水源社区记忆配置",
    )
    rate_limit: ShuiyuanRateLimitConfig = Field(
        default_factory=ShuiyuanRateLimitConfig,
        description="水源社区限流配置",
    )
    owner_username: Optional[str] = Field(
        default=None,
        description="主人水源用户名，调用时需被 @ 此用户才触发",
    )
    invocation_trigger: str = Field(
        default="【玛奇朵】",
        description="消息中必须包含此字符串才触发回复（同时需 @ 主人）",
    )
    allowed_topic_ids: List[int] = Field(
        default_factory=list,
        description="仅在这些话题中响应 @。非空时使用 topic 监控模式（解析正文 @owner+trigger），不依赖 user_actions/notifications；为空时使用 user_actions+notifications 模式",
    )


class FeishuConfig(StrictConfigModel):
    """飞书集成配置。

    用于在飞书机器人中接入 macchiatoBot。所有字段均为可选，默认关闭。
    """

    enabled: bool = Field(
        default=False,
        description="是否启用飞书集成（推荐通过 feishu_ws_gateway.py 对外提供服务）",
    )
    app_id: Optional[str] = Field(
        default=None,
        description="飞书应用的 App ID，可通过环境变量 FEISHU_APP_ID 覆盖",
    )
    app_secret: Optional[str] = Field(
        default=None,
        description="飞书应用的 App Secret，可通过环境变量 FEISHU_APP_SECRET 覆盖",
    )
    verification_token: Optional[str] = Field(
        default=None,
        description="飞书事件订阅 Verification Token，可通过环境变量 FEISHU_VERIFICATION_TOKEN 覆盖",
    )
    encrypt_key: Optional[str] = Field(
        default=None,
        description="飞书事件订阅 Encrypt Key（启用加密时必填），可通过环境变量 FEISHU_ENCRYPT_KEY 覆盖",
    )
    base_url: str = Field(
        default="https://open.feishu.cn",
        description="飞书开放平台 Base URL，国际版可配置为 https://open.larksuite.com",
    )
    timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        description="调用飞书开放平台 API 的默认超时时间（秒）。",
    )
    automation_activity_enabled: bool = Field(
        default=False,
        description="是否将 automation_activity.jsonl 中的活动简报推送到飞书。",
    )
    automation_activity_chat_id: Optional[str] = Field(
        default=None,
        description="用于接收 automation 活动通知的飞书 chat_id；仅在 automation_activity_enabled=true 且非空时生效。",
    )
    tool_trace_cards_enabled: bool = Field(
        default=True,
        description="是否在飞书会话中推送每次工具调用的交互卡片（Input/Result），便于对齐 CLI 中间输出。",
    )
    reply_format: str = Field(
        default="markdown_card",
        description="Agent 最终回复格式：plain=纯文本（历史行为）；markdown_card=交互卡片内 Markdown 渲染。",
    )
    assistant_reply_stream: bool = Field(
        default=True,
        description=(
            "reply_format=markdown_card 时，是否在生成过程中用 PATCH 流式更新同一条助手卡片；"
            "关闭则仅在整段生成完成后发一条（与 plain 类似的「一次性」体验）。"
        ),
    )
    assistant_cardkit_stream: bool = Field(
        default=True,
        description=(
            "assistant_reply_stream 时是否使用飞书 CardKit 官方流式（创建卡片实体 + PUT 流式更新文本）；"
            "需应用具备「创建与更新卡片 cardkit:card:write」。失败时自动回退为消息内嵌 JSON + PATCH。"
        ),
    )
    remote_login_approver_open_ids: List[str] = Field(
        default_factory=list,
        description=(
            "允许审批远程登录卡片的飞书 open_id 列表。"
            "用于 macchiato-remote login 的首登批准。"
        ),
    )
    remote_login_approver_user_ids: List[str] = Field(
        default_factory=list,
        description=(
            "允许审批远程登录卡片的飞书 user_id 列表。"
            "与 remote_login_approver_open_ids 任一命中即通过。"
        ),
    )
