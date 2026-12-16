import asyncio
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astrbot.core.star.plugin_service import PluginServiceRegistry
from astrbot.core.star.star import StarMetadata
from astrbot.core.utils.plugin_scope import plugin_scope

import astrbot_plugin_livingarchive.main as la_main  # type: ignore


async def _run() -> None:
    reg = PluginServiceRegistry()
    meta = StarMetadata(author="AcceleratorYue", name="astrbot_plugin_livingarchive", version="0.5.4")

    class FakeCtx:
        service = reg
        def register_web_api(self, *a, **k): pass
        def unregister_web_api(self, *a, **k): pass
        def add_llm_tools(self, *a, **k): pass
        def get_config(self, umo=None): return {}

    with tempfile.TemporaryDirectory() as tmp:
        with patch.object(la_main.StarTools, "get_data_dir", return_value=Path(tmp)):
            plugin = la_main.LivingArchivePlugin(FakeCtx(), {"tools": {"enabled": False}})
            with plugin_scope(meta.plugin_id), reg._lifecycle(meta):
                await plugin.initialize()
            for _ in range(50):
                if plugin._initialized:
                    break
                await asyncio.sleep(0.05)
            h = await reg.require("acceleratoryue/astrbot_plugin_livingarchive", "archive-read", timeout=0)
            st = await h.stats("")
            assert st.get("ok") is True, st
            await plugin.terminate()


def main() -> None:
    asyncio.run(_run())
    print("SERVICE_OK")


if __name__ == "__main__":
    main()
