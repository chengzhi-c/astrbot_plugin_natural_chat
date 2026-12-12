"""会话记录与状态文件。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests._support import ensure_plugin_package, stub_astrbot_logger

stub_astrbot_logger()
ensure_plugin_package()

from astrbot_plugin_natural_chat.runtime_state import RuntimeStateStore


class RuntimeStateTest(unittest.IsolatedAsyncioTestCase):
    def make_store(self, path: Path, **kwargs: object) -> RuntimeStateStore:
        return RuntimeStateStore(path, retention_days=14, recent_reply_window=8, **kwargs)

    async def test_state_survives_restart_without_persisting_custom_cliches(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            first = self.make_store(path, custom_cliches=["暗号"])
            await first.record_response("session", "结论是暗号，稍后处理。", ("暗号",))
            await first.set_enabled("other", False)
            await first.flush()

            saved = path.read_text(encoding="utf-8")
            self.assertNotIn("暗号", saved)
            tagged = first.get("session").avoid_openers[0]
            await first.terminate()

            second = self.make_store(path, custom_cliches=["暗号"])
            self.assertEqual(second.get("session").avoid_openers, [tagged])
            self.assertEqual(second.resolve_name(tagged), "暗号")
            self.assertFalse(second.is_enabled("other"))
            await second.terminate()

            legacy_path = Path(temp_dir) / "legacy-state.json"
            legacy_path.write_text(
                '{"sessions":{"session":{"a":["暗号"],"r":"暗号,旧词","t":4102444800}}}',
                encoding="utf-8",
            )
            legacy = self.make_store(legacy_path, custom_cliches=["暗号"])

            self.assertNotIn("暗号", legacy_path.read_text(encoding="utf-8"))
            self.assertEqual(legacy.get("session").recent_openers, [])
            legacy_tag = legacy.get("session").avoid_openers[0]
            self.assertEqual(legacy.resolve_name(legacy_tag), "暗号")
            await legacy.terminate()


if __name__ == "__main__":
    unittest.main()
