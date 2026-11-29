"""LLM tools for querying the raw chat archive."""

from __future__ import annotations

from dataclasses import field
from typing import Any

from pydantic.dataclasses import dataclass

from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext


@dataclass
class ArchiveSearchTool(FunctionTool[AstrAgentContext]):
    """Search original chat messages on demand."""

    __pydantic_config__ = {"arbitrary_types_allowed": True}

    plugin: Any = None

    name: str = "search_chat_archive"
    description: str = (
        "查询聊天记录的原文（不是记忆摘要）。"
        "当用户问『原话/具体时间/谁说过/某个细节/某个数字/之前发生过什么』，"
        "或记忆摘要不足以确认事实时，调用本工具检索原始消息。"
        "返回带时间戳、发送者和消息 ID 的原文片段；引用时必须以原文为准。"
        "可以按发送者、时间范围过滤；默认只查当前作用域允许的会话。"
    )
    parameters: dict[str, Any] = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "检索关键词；人名、昵称、QQ 号、引号短语、日期都可以。",
                },
                "limit": {
                    "type": "integer",
                    "description": "返回命中条数，默认 5，最大 20。",
                    "default": 5,
                },
                "sender": {
                    "type": "string",
                    "description": "可选：按发送者昵称或 ID 过滤。",
                    "default": "",
                },
                "after": {
                    "type": "string",
                    "description": "可选：起始时间，ISO 日期或时间戳。",
                    "default": "",
                },
                "before": {
                    "type": "string",
                    "description": "可选：结束时间，ISO 日期或时间戳。",
                    "default": "",
                },
                "context_messages": {
                    "type": "integer",
                    "description": "每条命中前后附带的原文条数，默认 2。",
                    "default": 2,
                },
            },
            "required": ["query"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        query: str,
        limit: int = 5,
        sender: str = "",
        after: str = "",
        before: str = "",
        context_messages: int = 2,
    ) -> ToolExecResult:
        plugin = self.plugin
        if plugin is None:
            return '{"ok":false,"error":"archive plugin is not initialized"}'
        try:
            event = context.context.event
        except Exception:
            return '{"ok":false,"error":"no message event in tool context"}'
        return await plugin.tool_search(
            event,
            query,
            limit=limit,
            sender=sender,
            after=after,
            before=before,
            context=context_messages,
        )


@dataclass
class ArchiveVerifyTool(FunctionTool[AstrAgentContext]):
    """Verify a LivingMemory memory against its raw source messages."""

    __pydantic_config__ = {"arbitrary_types_allowed": True}

    plugin: Any = None

    name: str = "verify_archive_memory"
    description: str = (
        "核对一条 LivingMemory 记忆的摘要/关键事实是否被原始聊天记录支持。"
        "输入 LivingMemory 记忆 ID，返回源窗口原文、Archive 匹配原文和事实命中数。"
        "用于回答『这条记忆是不是记错了/有没有原文依据』。"
    )
    parameters: dict[str, Any] = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "memory_id": {
                    "type": "integer",
                    "description": "LivingMemory 记忆 ID。",
                }
            },
            "required": ["memory_id"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        memory_id: int,
    ) -> ToolExecResult:
        plugin = self.plugin
        if plugin is None:
            return '{"ok":false,"error":"archive plugin is not initialized"}'
        try:
            event = context.context.event
        except Exception:
            return '{"ok":false,"error":"no message event in tool context"}'
        return await plugin.tool_verify(event, int(memory_id))


@dataclass
class ArchiveReadTool(FunctionTool[AstrAgentContext]):
    """Read a specific archived message plus nearby original context."""

    __pydantic_config__ = {"arbitrary_types_allowed": True}

    plugin: Any = None

    name: str = "read_chat_archive"
    description: str = (
        "按消息 ID 读取聊天记录原文及其前后文。"
        "通常先用 search_chat_archive 拿到 message_id，再调用本工具展开完整上下文。"
        "返回的是原始聊天记录，不是摘要。"
    )
    parameters: dict[str, Any] = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "integer",
                    "description": "search_chat_archive 返回的消息 ID。",
                },
                "before": {
                    "type": "integer",
                    "description": "向前展开的条数，默认 2。",
                    "default": 2,
                },
                "after": {
                    "type": "integer",
                    "description": "向后展开的条数，默认 2。",
                    "default": 2,
                },
            },
            "required": ["message_id"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        message_id: int,
        before: int = 2,
        after: int = 2,
    ) -> ToolExecResult:
        plugin = self.plugin
        if plugin is None:
            return '{"ok":false,"error":"archive plugin is not initialized"}'
        try:
            event = context.context.event
        except Exception:
            return '{"ok":false,"error":"no message event in tool context"}'
        return await plugin.tool_read(event, int(message_id), before=before, after=after)
