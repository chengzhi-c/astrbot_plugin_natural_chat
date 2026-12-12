"""AstrBot 宿主接口边界。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests._support import ensure_plugin_package

ensure_plugin_package()

from astrbot.api.event.filter import PermissionType, PermissionTypeFilter
from astrbot.core.star.star_handler import EventType, star_handlers_registry
from astrbot_plugin_natural_chat import main as main_module
from astrbot_plugin_natural_chat.main import NaturalChatPlugin


class HostContractTest(unittest.TestCase):
    def test_plugin_hooks_and_commands_use_host_registration(self) -> None:
        handlers = star_handlers_registry.get_handlers_by_module_name(NaturalChatPlugin.__module__)
        by_name = {handler.handler_name: handler for handler in handlers}

        self.assertEqual(by_name["on_astrbot_loaded"].event_type, EventType.OnAstrBotLoadedEvent)
        self.assertEqual(by_name["on_llm_request"].event_type, EventType.OnLLMRequestEvent)
        for name in ("natural_on", "natural_off", "natural_reset"):
            permissions = [item for item in by_name[name].event_filters if isinstance(item, PermissionTypeFilter)]
            self.assertEqual([item.permission_type for item in permissions], [PermissionType.ADMIN])

    def test_legacy_data_migration_preserves_source_and_backs_up_bad_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            current_dir = root / "natural_chat"
            legacy_dir = root / "human_chat_quality"
            current_dir.mkdir()
            legacy_dir.mkdir()
            target = current_dir / "runtime_state.json"
            legacy = legacy_dir / "runtime_state.json"
            damaged = '{"sessions": []}'
            migrated = '{"sessions": {"legacy": {"r": "", "a": []}}}'
            target.write_text(damaged, encoding="utf-8")
            legacy.write_text(migrated, encoding="utf-8")

            with mock.patch.object(main_module.StarTools, "get_data_dir", return_value=legacy_dir):
                main_module._migrate_legacy_data_dir(current_dir)

            backup = next(current_dir.glob("runtime_state.corrupt.*.json"))
            self.assertEqual(backup.read_text(encoding="utf-8"), damaged)
            self.assertEqual(target.read_text(encoding="utf-8"), migrated)
            self.assertEqual(legacy.read_text(encoding="utf-8"), migrated)


if __name__ == "__main__":
    unittest.main()
