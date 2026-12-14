"""LLM tools for querying the raw chat archive."""

from __future__ import annotations

from dataclasses import field
from typing import Any

from pydantic.dataclasses import dataclass

from astrbot.api import FunctionTool, ToolExecResult
from astrbot.api.agents import AstrAgentContext, ContextWrapper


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
                    "description": "检索关键词；人名、昵称、QQ 号、引号短语、日期都可以。结果里的发送者会显示成\"昵称（QQ:账号）\"。",
                },
                "limit": {
                    "type": "integer",
                    "description": "返回命中条数，默认 5，最大 20。",
                    "default": 5,
                },
                "sender": {
                    "type": "string",
                    "description": "可选：按发送者过滤。填 QQ 号最稳；填昵称会解析到对应账号，把该账号改过的所有昵称下的消息一起返回（同名账号会分别匹配）。",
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
class ArchiveRangeTool(FunctionTool[AstrAgentContext]):
    """Read a time range of raw archive messages without keyword search."""

    __pydantic_config__ = {"arbitrary_types_allowed": True}

    plugin: Any = None

    name: str = "read_chat_archive_range"
    description: str = (
        "按时间范围读取某一会话的原始聊天记录，不需要关键词。"
        "适合总结/回顾某天、某小时、某个事件时间段内的聊天。"
        "比内置 get_group_message_history 更全：不受当前群最近 500 条限制，支持精确时间范围和分页；"
        "需要统计条数时优先用 archive_chat_stats。"
    )
    parameters: dict[str, Any] = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "会话 UMO；留空使用当前会话。",
                    "default": "",
                },
                "after": {
                    "type": "string",
                    "description": "起始时间，ISO 日期/时间或时间戳。",
                    "default": "",
                },
                "before": {
                    "type": "string",
                    "description": "结束时间，ISO 日期/时间或时间戳。",
                    "default": "",
                },
                "sender": {
                    "type": "string",
                    "description": "可选：按发送者昵称或 ID 过滤。",
                    "default": "",
                },
                "limit": {
                    "type": "integer",
                    "description": "每页条数，默认 50，最大 200。",
                    "default": 50,
                },
                "offset": {
                    "type": "integer",
                    "description": "分页偏移，默认 0。",
                    "default": 0,
                },
            },
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        session_id: str = "",
        after: str = "",
        before: str = "",
        sender: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> ToolExecResult:
        plugin = self.plugin
        if plugin is None:
            return '{"ok":false,"error":"archive plugin is not initialized"}'
        try:
            event = context.context.event
        except Exception:
            return '{"ok":false,"error":"no message event in tool context"}'
        return await plugin.tool_range(
            event,
            session_id=session_id,
            after=after,
            before=before,
            sender=sender,
            limit=limit,
            offset=offset,
        )


@dataclass
class ArchiveStatsTool(FunctionTool[AstrAgentContext]):
    """Count and summarize archive messages in a time range."""

    __pydantic_config__ = {"arbitrary_types_allowed": True}

    plugin: Any = None

    name: str = "archive_chat_stats"
    description: str = (
        "统计某一会话在指定时间段内的消息数量、发送者、角色和起止时间。"
        "用这个接口精确回答「从某条消息到现在有多少条」「今天群里聊了多少」等问题；"
        "需要按小时/按天汇总时，传 bucket=hour 或 bucket=day 一次拿到分桶结果，不要逐小时调用；"
        "内置 get_group_message_history 只读最近 500 条，不能做精确统计。"
    )
    parameters: dict[str, Any] = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "会话 UMO；留空使用当前会话。",
                    "default": "",
                },
                "after": {
                    "type": "string",
                    "description": "起始时间，ISO 日期/时间或时间戳。",
                    "default": "",
                },
                "before": {
                    "type": "string",
                    "description": "结束时间，ISO 日期/时间或时间戳。",
                    "default": "",
                },
                "sender": {
                    "type": "string",
                    "description": "可选：按发送者过滤统计。填 QQ 号最稳；填昵称会按账号归并，同一账号的历次昵称都算，重名账号会分别计入。",
                    "default": "",
                },
                "bucket": {
                    "type": "string",
                    "description": "可选分桶：hour 或 day；一次返回每个时段的条数。",
                    "default": "",
                },
            },
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        session_id: str = "",
        after: str = "",
        before: str = "",
        sender: str = "",
        bucket: str = "",
    ) -> ToolExecResult:
        plugin = self.plugin
        if plugin is None:
            return '{"ok":false,"error":"archive plugin is not initialized"}'
        try:
            event = context.context.event
        except Exception:
            return '{"ok":false,"error":"no message event in tool context"}'
        return await plugin.tool_stats(
            event,
            session_id=session_id,
            after=after,
            before=before,
            sender=sender,
            bucket=bucket,
        )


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
