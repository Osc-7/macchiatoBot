"""ThreadStore-backed chat history tools."""

from __future__ import annotations

from typing import Any, List

from agent_core.thread.store import ThreadStore
from agent_core.tools.base import BaseTool, ToolDefinition, ToolParameter, ToolResult


class ThreadChatSearchTool(BaseTool):
    def __init__(self, store: ThreadStore) -> None:
        self._store = store

    @property
    def name(self) -> str:
        return "chat_search"

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description="搜索当前身份下其他 Thread 的已提交历史。",
            parameters=[
                ToolParameter(
                    name="query",
                    type="string",
                    description="搜索词",
                    required=True,
                ),
                ToolParameter(
                    name="top_k",
                    type="integer",
                    description="返回条数",
                    required=False,
                ),
            ],
            tags=["memory", "thread"],
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        query = str(kwargs.get("query") or "").strip()
        if not query:
            return ToolResult(success=False, message="缺少 query", error="MISSING_QUERY")
        top_k = int(kwargs.get("top_k") or 5)
        hits = self._store.search(query, top_k=top_k)
        data = [
            {
                "thread_id": hit.thread_id,
                "event_seq": hit.event_seq,
                "created_at": hit.created_at,
                "channel_id": hit.channel_id,
                "role": hit.role,
                "kind": hit.kind,
                "snippet": hit.snippet,
            }
            for hit in hits
        ]
        return ToolResult(success=True, data=data, message=f"找到 {len(data)} 条")


class ThreadChatContextTool(BaseTool):
    def __init__(self, store: ThreadStore) -> None:
        self._store = store

    @property
    def name(self) -> str:
        return "chat_context"

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description="读取某条历史事件前后的 Thread 上下文。",
            parameters=[
                ToolParameter(name="thread_id", type="string", description="Thread", required=True),
                ToolParameter(name="event_seq", type="integer", description="事件序号", required=True),
                ToolParameter(name="n", type="integer", description="前后条数", required=False),
            ],
            tags=["memory", "thread"],
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        events = self._store.context(
            str(kwargs.get("thread_id") or ""),
            int(kwargs.get("event_seq") or 0),
            int(kwargs.get("n") or 5),
        )
        return ToolResult(success=True, data=[_event_dict(item) for item in events], message="ok")


class ThreadChatScrollTool(BaseTool):
    def __init__(self, store: ThreadStore) -> None:
        self._store = store

    @property
    def name(self) -> str:
        return "chat_scroll"

    def get_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description="从某个事件序号向前或向后翻阅 Thread。",
            parameters=[
                ToolParameter(name="thread_id", type="string", description="Thread", required=True),
                ToolParameter(name="event_seq", type="integer", description="事件序号", required=True),
                ToolParameter(name="direction", type="string", description="before 或 after", required=False),
                ToolParameter(name="n", type="integer", description="条数", required=False),
            ],
            tags=["memory", "thread"],
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        events = self._store.scroll(
            str(kwargs.get("thread_id") or ""),
            int(kwargs.get("event_seq") or 0),
            str(kwargs.get("direction") or "before"),
            int(kwargs.get("n") or 5),
        )
        return ToolResult(success=True, data=[_event_dict(item) for item in events], message="ok")


def build_thread_chat_tools(store: ThreadStore) -> List[BaseTool]:
    return [
        ThreadChatSearchTool(store),
        ThreadChatContextTool(store),
        ThreadChatScrollTool(store),
    ]


def _event_dict(event: Any) -> dict[str, Any]:
    return {
        "thread_id": event.thread_id,
        "event_seq": event.seq,
        "created_at": event.created_at,
        "channel_id": event.channel_id,
        "role": event.role,
        "kind": event.kind,
        "text": event.text,
    }
