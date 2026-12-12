"""Bridge Natural Chat into Companion V2's conversation model wire."""

from __future__ import annotations

import logging
import sys
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from types import SimpleNamespace
from typing import Any

from .core import NaturalChatCore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ConversationEvent:
    unified_msg_origin: str
    message_str: str
    group_id: str

    def get_group_id(self) -> str:
        return self.group_id


def _conversation_event(envelope: Any) -> _ConversationEvent | None:
    request = getattr(envelope, "original", None)
    if getattr(request, "output_format", None) != "conversation":
        return None
    source_event = getattr(request, "event", None)
    scope = getattr(source_event, "scope", None)
    kind = getattr(getattr(scope, "kind", None), "value", None)
    session_id = str(getattr(scope, "session_id", "") or "").strip()
    if kind not in {"private", "group"} or not session_id:
        return None
    session_id = scope.key
    materials = getattr(getattr(request, "context", None), "materials", ())
    current_text = "\n".join(
        material.payload
        for material in materials
        if (material.purpose == "current_source" or material.purpose.startswith("merged_input:"))
        and isinstance(material.payload, str)
    )
    group_id = str(getattr(scope, "native_scope_id", "") or "") if kind == "group" else ""
    return _ConversationEvent(session_id, current_text, group_id)


class CompanionV2Adapter:
    def __init__(self, core: NaturalChatCore) -> None:
        self.core = core
        self._inside_generate: ContextVar[bool] = ContextVar("natural_chat_companion_v2_generate", default=False)
        self._modules: tuple[Any, Any] | None = None
        self._provider_class: Any | None = None
        self._original_builders: tuple[Any, Any] | None = None
        self._original_generate: Any | None = None
        self._patched_build_wire: Any | None = None
        self._patched_generate: Any | None = None

    def install(self) -> bool:
        if self._modules is not None:
            return True
        model_wire = sys.modules.get("companion_v2.adapters.astrbot.model_wire")
        provider = sys.modules.get("companion_v2.adapters.astrbot.provider")
        provider_class = getattr(provider, "AstrBotTextProvider", None)
        model_builder = getattr(model_wire, "build_wire", None)
        provider_builder = getattr(provider, "build_wire", None)
        original_generate = getattr(provider_class, "generate", None)
        if not all((model_wire, provider, provider_class, model_builder, provider_builder, original_generate)):
            return False

        @wraps(provider_builder)
        def build_wire(envelope: Any, *args: Any, **kwargs: Any) -> Any:
            wire = provider_builder(envelope, *args, **kwargs)
            try:
                self._adapt_wire(envelope, wire, track_request=self._inside_generate.get())
            except Exception as error:  # noqa: BLE001
                logger.warning("[NaturalChat] Companion V2 prompt adaptation skipped (%s)", type(error).__name__)
            return wire

        @wraps(original_generate)
        async def generate(instance: Any, envelope: Any, *args: Any, **kwargs: Any) -> Any:
            token = self._inside_generate.set(True)
            try:
                response = await original_generate(instance, envelope, *args, **kwargs)
            finally:
                self._inside_generate.reset(token)
            try:
                await self._record_response(envelope, response)
            except Exception as error:  # noqa: BLE001
                logger.warning("[NaturalChat] Companion V2 response tracking skipped (%s)", type(error).__name__)
            return response

        self._modules = model_wire, provider
        self._provider_class = provider_class
        self._original_builders = model_builder, provider_builder
        self._original_generate = original_generate
        self._patched_build_wire = build_wire
        self._patched_generate = generate
        model_wire.build_wire = build_wire
        provider.build_wire = build_wire
        provider_class.generate = generate
        logger.info("[NaturalChat] Companion V2 conversation adapter enabled")
        return True

    def uninstall(self) -> None:
        if self._modules is None or self._original_builders is None or self._provider_class is None:
            return
        model_wire, provider = self._modules
        model_builder, provider_builder = self._original_builders
        if model_wire.build_wire is self._patched_build_wire:
            model_wire.build_wire = model_builder
        if provider.build_wire is self._patched_build_wire:
            provider.build_wire = provider_builder
        if self._provider_class.generate is self._patched_generate:
            self._provider_class.generate = self._original_generate
        self._modules = None

    def _adapt_wire(self, envelope: Any, wire: Any, *, track_request: bool) -> None:
        event = _conversation_event(envelope)
        messages = getattr(wire, "messages", None)
        if event is None or not isinstance(messages, list) or not messages:
            return
        system_message = messages[0]
        if system_message.get("role") != "system" or not isinstance(system_message.get("content"), str):
            return
        request = SimpleNamespace(
            system_prompt=system_message["content"],
            contexts=[],
            extra_user_content_parts=[],
        )
        self.core.prepare_request(event, request, track_request=track_request)
        system_message["content"] = request.system_prompt
        for part in request.extra_user_content_parts:
            system_message["content"] += "\n\n" + part.text

    async def _record_response(self, envelope: Any, response: Any) -> None:
        event = _conversation_event(envelope)
        draft = getattr(response, "draft", None)
        if event is None or draft is None or getattr(response, "tool_calls", ()):
            return
        await self.core.on_llm_response(event, SimpleNamespace(completion_text=draft.text))
