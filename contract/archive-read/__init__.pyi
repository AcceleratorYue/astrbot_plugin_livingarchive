from typing import Any, Protocol

class ArchiveReadService(Protocol):
    async def search(
        self, query: str, *, session_id: str = "", limit: int = 8
    ) -> dict[str, Any]: ...
    async def recent(
        self, session_id: str, *, limit: int = 20, after: str = "", before: str = ""
    ) -> dict[str, Any]: ...
    async def stats(
        self, session_id: str = "", *, after: str = "", before: str = ""
    ) -> dict[str, Any]: ...
