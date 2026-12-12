"""核心对话链路。"""

from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests._support import FakeEvent, FakePart, FakeReq, FakeResp, ensure_plugin_package, stub_astrbot_logger

stub_astrbot_logger()
ensure_plugin_package()

from astrbot_plugin_natural_chat import rules
from astrbot_plugin_natural_chat.companion_v2_adapter import CompanionV2Adapter
from astrbot_plugin_natural_chat.core import AppConfig, NaturalChatCore
from astrbot_plugin_natural_chat.runtime_state import RuntimeStateStore


class CoreCase(unittest.IsolatedAsyncioTestCase):
    def make_core(self, config: AppConfig | None = None) -> NaturalChatCore:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        cfg = config or AppConfig()
        store = RuntimeStateStore(
            Path(temp_dir.name) / "state.json",
            retention_days=14,
            recent_reply_window=8,
            custom_cliches=cfg.custom_cliches,
        )
        return NaturalChatCore(cfg, store, text_part_factory=FakePart)


class ConversationFlowTest(CoreCase):
    async def test_request_rules_response_and_runtime_hint(self) -> None:
        core = self.make_core()
        event = FakeEvent("在吗")
        request = FakeReq()

        await core.on_llm_request(event, request)
        self.assertIn(rules.STABLE_RULE_MARKER, request.system_prompt)

        tone_request = FakeReq()
        await core.on_llm_request(FakeEvent("这段话润色一下"), tone_request)
        self.assertNotIn(rules.STABLE_RULE_MARKER, tone_request.system_prompt)

        code_request = FakeReq()
        await core.on_llm_request(FakeEvent("这段代码修复一下"), code_request)
        self.assertIn(rules.STABLE_RULE_MARKER, code_request.system_prompt)

        await core.on_llm_response(event, FakeResp("作为AI，我无法确定。"))
        next_request = FakeReq(parts=[])
        await core.on_llm_request(FakeEvent("继续", event.unified_msg_origin), next_request)
        self.assertIn(rules.RUNTIME_HINT_MARKER, next_request.extra_user_content_parts[0].text)
        await core.store.terminate()


class CompanionV2AdapterTest(CoreCase):
    async def test_adapter_injects_rules_tracks_reply_and_isolates_platforms(self) -> None:
        core = self.make_core()
        wires = []

        def build_wire(envelope, **kwargs):
            wire = SimpleNamespace(messages=[{"role": "system", "content": "原人设"}])
            wires.append(wire)
            return wire

        async def generate(instance, envelope):
            provider_module.build_wire(envelope)
            return SimpleNamespace(draft=SimpleNamespace(text="作为AI，我不能替你决定。"), tool_calls=())

        model_wire = types.ModuleType("companion_v2.adapters.astrbot.model_wire")
        provider_module = types.ModuleType("companion_v2.adapters.astrbot.provider")
        model_wire.build_wire = build_wire
        provider_module.build_wire = build_wire
        provider_class = type("AstrBotTextProvider", (), {"generate": generate})
        provider_module.AstrBotTextProvider = provider_class
        adapter = CompanionV2Adapter(core)

        def envelope(platform):
            scope = SimpleNamespace(
                kind=SimpleNamespace(value="private"),
                session_id="42",
                native_scope_id="42",
                platform=platform,
                key=f"{platform}:private:42",
            )
            request = SimpleNamespace(
                output_format="conversation",
                event=SimpleNamespace(scope=scope),
                context=SimpleNamespace(materials=[SimpleNamespace(purpose="current_source", payload="在吗")]),
            )
            return SimpleNamespace(original=request)

        current_envelope = envelope("aiocqhttp-main")
        other_envelope = envelope("telegram-main")
        modules = {
            "companion_v2.adapters.astrbot.model_wire": model_wire,
            "companion_v2.adapters.astrbot.provider": provider_module,
        }

        with mock.patch.dict(sys.modules, modules):
            self.assertTrue(adapter.install())
            await provider_class().generate(current_envelope)
            self.assertIn(rules.STABLE_RULE_MARKER, wires[-1].messages[0]["content"])
            self.assertIn("作为AI", core.store.get("aiocqhttp-main:private:42").avoid_openers)

            other_wire = provider_module.build_wire(other_envelope)
            self.assertNotIn(rules.RUNTIME_HINT_MARKER, other_wire.messages[0]["content"])
            current_wire = provider_module.build_wire(current_envelope)
            self.assertIn(rules.RUNTIME_HINT_MARKER, current_wire.messages[0]["content"])

            def group_envelope(platform):
                scope = SimpleNamespace(
                    kind=SimpleNamespace(value="group"),
                    session_id="42",
                    native_scope_id="42",
                    platform=platform,
                    key=f"{platform}:group:42",
                )
                request = SimpleNamespace(
                    output_format="conversation",
                    event=SimpleNamespace(scope=scope),
                    context=SimpleNamespace(materials=[SimpleNamespace(purpose="current_source", payload="在吗")]),
                )
                return SimpleNamespace(original=request)

            current_group = group_envelope("aiocqhttp-main")
            other_group = group_envelope("telegram-main")
            await provider_class().generate(current_group)
            self.assertIn("作为AI", core.store.get("aiocqhttp-main:group:42").avoid_openers)
            other_group_wire = provider_module.build_wire(other_group)
            self.assertNotIn(rules.RUNTIME_HINT_MARKER, other_group_wire.messages[0]["content"])
            current_group_wire = provider_module.build_wire(current_group)
            self.assertIn(rules.RUNTIME_HINT_MARKER, current_group_wire.messages[0]["content"])

            adapter.uninstall()

        self.assertIs(model_wire.build_wire, build_wire)
        self.assertIs(provider_module.build_wire, build_wire)
        self.assertIs(provider_class.generate, generate)
        await core.store.terminate()
