"""LivingArchive 官方插件间只读服务协议（AstrBot 4.30.4+）。"""

from __future__ import annotations

from typing import Any, Protocol

try:
    from .service_compat import service_contract
except ImportError:  # pragma: no cover
    from service_compat import service_contract  # type: ignore[no-redef]


@service_contract("archive-read")
class ArchiveReadService(Protocol):
    """供其他插件按既有作用域/黑名单策略只读检索群聊归档。"""

    async def search(
        self, query: str, *, session_id: str = "", limit: int = 8
    ) -> dict[str, Any]:
        """按当前会话或全局策略检索聊天归档。"""
        ...

    async def recent(
        self, session_id: str, *, limit: int = 20, after: str = "", before: str = ""
    ) -> dict[str, Any]:
        """读取指定会话的近期归档消息切片。"""
        ...

    async def stats(
        self, session_id: str = "", *, after: str = "", before: str = ""
    ) -> dict[str, Any]:
        """返回会话统计摘要与索引进度。"""
        ...
