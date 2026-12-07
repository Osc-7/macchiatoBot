"""外部集成配置模型（Canvas、SJTU 教务、MCP）。"""

from typing import Dict, List, Literal, Optional

from pydantic import Field, model_validator

from .base import StrictConfigModel


class CanvasIntegrationConfig(StrictConfigModel):
    """Canvas 集成配置"""

    enabled: bool = Field(
        default=False,
        description="是否启用 Canvas 同步工具",
    )
    api_key: Optional[str] = Field(
        default=None,
        description="Canvas API Key（可为空并改用环境变量 CANVAS_API_KEY）",
    )
    base_url: str = Field(
        default="https://oc.sjtu.edu.cn/api/v1",
        description="Canvas API Base URL",
    )
    default_days_ahead: int = Field(
        default=60,
        ge=1,
        description="默认同步未来多少天的数据",
    )
    include_submitted: bool = Field(
        default=False,
        description="默认是否同步已提交作业",
    )


class SjtuJwConfig(StrictConfigModel):
    """上海交通大学教学信息服务网课表同步配置"""

    cookies_path: str = Field(
        default="./data/sjtu_jw_cookies.json",
        description="从浏览器或 Playwright 导出的教学信息服务网 Cookie JSON 文件路径",
    )


class MCPServerConfig(StrictConfigModel):
    """单个 MCP Server 配置。"""

    name: str = Field(..., description="MCP Server 名称，用于工具名前缀和日志定位")
    enabled: bool = Field(default=True, description="是否启用该 MCP Server")
    transport: str = Field(
        default="stdio",
        description="传输类型：stdio | streamable_http（别名 http）| sse",
    )
    command: Optional[str] = Field(
        default=None,
        description="启动 MCP Server 的命令；transport=streamable_http/sse 或 location=remote 时可省略",
    )
    args: List[str] = Field(default_factory=list, description="MCP Server 命令参数")
    env: dict = Field(default_factory=dict, description="传递给 MCP Server 的环境变量")
    cwd: Optional[str] = Field(default=None, description="MCP Server 工作目录")
    url: Optional[str] = Field(
        default=None,
        description="远程 HTTP/SSE MCP Server 地址（transport=streamable_http/sse 时必填）",
    )
    headers: Dict[str, str] = Field(
        default_factory=dict,
        description="HTTP 请求头，支持 ${VAR} 与 ${env:VAR} 环境变量占位符",
    )
    trust_env: bool = Field(
        default=True,
        description="HTTP 传输是否读取系统 HTTP_PROXY/HTTPS_PROXY/NO_PROXY 环境变量",
    )
    tool_name_prefix: Optional[str] = Field(
        default=None,
        description="本地工具名前缀，默认使用 name",
    )
    location: Literal["local", "remote"] = Field(
        default="local",
        description="local=daemon 本机起进程；remote=当前远程工作区 worker 起进程",
    )
    attach_on: Literal["boot", "manual", "remote_use"] = Field(
        default="boot",
        description=(
            "boot: ensure_mcp_connected 时挂上（仅 local）；"
            "remote_use: /remote-use 时自动挂（默认给 remote）；"
            "manual: 仅 /mcp attach"
        ),
    )
    init_timeout_seconds: int = Field(
        default=15,
        ge=1,
        description="初始化和获取工具列表超时时间（秒）",
    )
    init_retries: int = Field(
        default=2,
        ge=0,
        description="初始化失败时的重试次数（0=不重试，仅尝试一次）",
    )
    init_retry_delay_seconds: float = Field(
        default=2.0,
        ge=0,
        description="重试前等待秒数",
    )
    call_timeout_seconds: int = Field(
        default=30,
        ge=1,
        description="工具调用超时时间（秒）",
    )

    @model_validator(mode="after")
    def _validate_location_attach(self) -> "MCPServerConfig":
        raw_transport = (self.transport or "stdio").strip().lower()
        if (
            raw_transport == "stdio"
            and (self.url or "").strip()
            and not (self.command or "").strip()
        ):
            raw_transport = "streamable_http"
        if raw_transport not in {"stdio", "streamable_http", "sse"}:
            raise ValueError(
                f"MCP server {self.name!r}: 不支持的 transport={self.transport!r}"
            )
        object.__setattr__(self, "transport", raw_transport)

        loc = self.location
        attach = self.attach_on
        # remote 默认 attach_on=remote_use（仅当用户未显式设置 attach_on 时回填；显式写了 boot 则报错）
        if loc == "remote" and attach == "boot" and "attach_on" not in self.model_fields_set:
            object.__setattr__(self, "attach_on", "remote_use")
            attach = "remote_use"
        if loc == "local" and attach == "remote_use":
            raise ValueError(
                f"MCP server {self.name!r}: location=local 不能使用 attach_on=remote_use"
            )
        if loc == "remote" and attach == "boot":
            raise ValueError(
                f"MCP server {self.name!r}: location=remote 不能使用 attach_on=boot"
            )
        if loc == "local":
            if raw_transport == "stdio" and not (self.command or "").strip():
                raise ValueError(
                    f"MCP server {self.name!r}: location=local 时 command 必填"
                )
            if raw_transport in {"streamable_http", "sse"} and not (
                self.url or ""
            ).strip():
                raise ValueError(
                    f"MCP server {self.name!r}: transport={raw_transport} 时 url 必填"
                )
        return self


class MCPConfig(StrictConfigModel):
    """MCP 客户端配置。"""

    enabled: bool = Field(default=False, description="是否启用 MCP 客户端")
    inject_builtin_schedule_mcp: bool = Field(
        default=False,
        description=(
            "若为 True：启用 MCP 且 servers 中未配置本地 mcp_server.py 时，"
            "自动追加 schedule_tools stdio（每 AgentCore 一子进程）。"
            "进程内 Agent 默认用 ToolRegistry 即可，无需此项；"
            "仅在为 Claude Desktop 等纯 MCP 宿主暴露日程工具时打开。"
        ),
    )
    call_timeout_seconds: int = Field(
        default=30,
        ge=1,
        description="默认 MCP 工具调用超时时间（秒）",
    )
    servers: List[MCPServerConfig] = Field(
        default_factory=list,
        description="MCP Server 列表",
    )
