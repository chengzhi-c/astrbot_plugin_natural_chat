from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import shutil
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    logger = None  # type: ignore

from .constants import (
    DAY_SECONDS,
    MAX_AVOID_ITEM_LEN,
    MAX_AVOID_ITEMS,
    MAX_OPENER_LEN,
    MIN_STATE_RETENTION_DAYS,
    OPENER_DELIM,
    OPENER_PREFIXES,
    OPENER_REPEAT_THRESHOLD,
    STATE_SAVE_DEBOUNCE_SECONDS,
)
from .protocols import MessageEventProtocol
from .signal_detectors import signal_names


def _now() -> float:
    """当前时间戳（独立函数，便于测试注入时间轴）。"""
    return time.time()


# 配置文件里的自定义避用词落盘时改用「序号:指纹」标签，避免用户配置的敏感词写进状态文件。
CUSTOM_CLICHE_TAG = "<custom:"
_TAG_INDEX_RE = re.compile(r"<custom:(\d+):([0-9a-f]{8})>")
_BUILTIN_SIGNAL_NAMES = signal_names()
STATE_SCHEMA_VERSION = 1


def _fingerprint(text: str) -> str:
    """内容指纹用于校验标签与配置词的对应关系，状态文件不直接保存词条原文。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


@dataclass
class SessionState:
    avoid_openers: list[str] = field(default_factory=list)
    recent_openers: list[str] = field(default_factory=list)
    last_response_at: float | None = None
    updated_at: float | None = None


class RuntimeStateStore:
    def __init__(
        self,
        state_path: str | Path,
        retention_days: int,
        recent_reply_window: int,
        custom_cliches: Sequence[str] | None = None,
    ) -> None:
        self.state_path = Path(state_path)
        self.retention_days = max(MIN_STATE_RETENTION_DAYS, int(retention_days))
        # 窗口不得小于重复阈值，否则「≥N 次」永远达不到（静默死区）
        self.recent_reply_window = max(OPENER_REPEAT_THRESHOLD, int(recent_reply_window))
        # 群主自定义词（任意位置精确命中即提示）；内置末尾模板另走 DEFAULT_ENDINGS。
        # 超长条目（>MAX_AVOID_ITEM_LEN）在构造期过滤并告警，避免每轮命中又被丢弃的静默无效配置。
        cleaned: list[str] = []
        ignored: dict[str, int] = {}
        for item in custom_cliches or []:
            text = str(item).strip()
            if not text:
                ignored["empty"] = ignored.get("empty", 0) + 1
                continue
            if len(text) > MAX_AVOID_ITEM_LEN:
                ignored["too_long"] = ignored.get("too_long", 0) + 1
                continue
            if text in cleaned:
                ignored["duplicate"] = ignored.get("duplicate", 0) + 1
                continue
            cleaned.append(text)
        self.custom_cliches: tuple[str, ...] = tuple(cleaned)
        self.custom_cliches_ignored_reasons: tuple[tuple[str, int], ...] = tuple(ignored.items())
        self.custom_cliches_ignored = sum(ignored.values())
        # 自定义词原文可能敏感，落盘用序号标签替代；索引与 custom_cliches 同步构建
        self._custom_index: dict[str, int] = {item: index for index, item in enumerate(self.custom_cliches)}
        if logger is not None and self.custom_cliches_ignored:
            logger.warning(f"[NaturalChat] ignored {self.custom_cliches_ignored} invalid custom_cliche entries")
        self.sessions: dict[str, SessionState] = {}
        # 运行时命令（/natural off）写入的禁用会话；与配置键 disabled_sessions（静态黑名单）区分，避免同名歧义
        self.runtime_disabled: set[str] = set()
        self._state_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._generation = 0
        self._saved_generation = 0
        self._save_task: asyncio.Task[None] | None = None
        self._save_waiting = False
        self._save_failed = False
        self._load_failed = False
        self._load()
        if self.has_pending_save and not self._load_failed:
            try:
                self._write_snapshot_sync(self._snapshot_unlocked())
            except Exception as e:
                self._save_failed = True
                if logger is not None:
                    logger.warning(f"[NaturalChat] state save failed ({type(e).__name__})")
            else:
                self._saved_generation = self._generation

    def get(self, session_id: str) -> SessionState:
        return self.sessions.get(session_id, SessionState())

    @property
    def has_pending_save(self) -> bool:
        return self._load_failed or self._generation > self._saved_generation

    async def flush(self) -> bool:
        if self._load_failed:
            return False
        async with self._write_lock:
            async with self._state_lock:
                if not self.has_pending_save:
                    return True
                self._prune_expired()
                generation = self._generation
                payload = self._snapshot_unlocked()
            try:
                await asyncio.to_thread(self._write_snapshot_sync, payload)
            except Exception as e:
                if logger is not None and not self._save_failed:
                    logger.warning(f"[NaturalChat] state save failed ({type(e).__name__})")
                self._save_failed = True
                return False
            async with self._state_lock:
                self._saved_generation = max(self._saved_generation, generation)
            if logger is not None and self._save_failed:
                logger.debug("[NaturalChat] state persistence recovered")
            self._save_failed = False
            return True

    def _schedule_flush(self) -> None:
        if self._save_task is None or self._save_task.done():
            self._save_waiting = True
            self._save_task = asyncio.create_task(self._flush_after_delay())

    async def _flush_after_delay(self) -> None:
        current_task = asyncio.current_task()
        try:
            self._save_waiting = True
            await asyncio.sleep(STATE_SAVE_DEBOUNCE_SECONDS)
            self._save_waiting = False
            while self.has_pending_save:
                if not await self.flush():
                    break
        finally:
            self._save_waiting = False
            if self._save_task is current_task:
                self._save_task = None

    async def terminate(self) -> bool:
        task = self._save_task
        if task is not None and not task.done():
            if self._save_waiting:
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        while self.has_pending_save:
            if not await self.flush():
                return False
        return True

    async def reset(self, session_id: str) -> bool:
        async with self._state_lock:
            if self.sessions.pop(session_id, None) is not None:
                self._generation += 1
            needs_flush = self.has_pending_save
        return await self.flush() if needs_flush else True

    def is_enabled(self, session_id: str) -> bool:
        return session_id not in self.runtime_disabled

    async def set_enabled(self, session_id: str, enabled: bool) -> bool:
        async with self._state_lock:
            not_before = session_id not in self.runtime_disabled
            if enabled != not_before:
                if enabled:
                    self.runtime_disabled.discard(session_id)
                else:
                    self.runtime_disabled.add(session_id)
                self._generation += 1
            needs_flush = self.has_pending_save
        return await self.flush() if needs_flush else True

    def _persisted_name(self, item: str) -> str:
        """自定义词命中后按「序号+内容指纹」落盘，不把用户配置的原文写进状态文件。

        自定义词由群主配置，可能本身就是敏感词；模型回复开头只截 8 字且随保留期过期，风险低得多。
        内置信号名是词表标签本身，照原样保存。
        指纹用来兜住「配置改序或删词后序号指向了另一个词」：对不上就丢弃，绝不把 A 词显示成 B 词。
        """
        index = self._custom_index.get(item)
        return item if index is None else f"{CUSTOM_CLICHE_TAG}{index}:{_fingerprint(item)}>"

    def resolve_name(self, item: str) -> str:
        """把落盘标签还原成可读原文；配置已改、序号越界或指纹不符时丢弃该项。"""
        if not item.startswith(CUSTOM_CLICHE_TAG):
            return item
        match = _TAG_INDEX_RE.fullmatch(item)
        if not match:
            return ""
        index = int(match.group(1))
        if index >= len(self.custom_cliches):
            return ""
        word = self.custom_cliches[index]
        return word if _fingerprint(word) == match.group(2) else ""

    async def record_response(
        self,
        session_id: str,
        response_text: str,
        detected_cliches: Sequence[str] = (),
    ) -> int:
        """接纳一次回复并合并动态提示清单；返回本次新增的避用项数（0 = 无新增或空文本）。

        返回值统计本次新增的避用项数，写盘状态通过 has_pending_save/flush 查询。
        """
        text = re.sub(r"\s+", " ", (response_text or "")).strip()
        if not text:
            return 0

        async with self._state_lock:
            state = self.sessions.get(session_id, SessionState())
            state.last_response_at = _now()
            state.updated_at = state.last_response_at
            opener = extract_opener(text)
            folded_opener = opener.casefold()
            if opener and not any(
                custom.casefold() in folded_opener or folded_opener in custom.casefold()
                for custom in self.custom_cliches
            ):
                state.recent_openers = [opener, *state.recent_openers][: self.recent_reply_window]
            # 两路合并进动态提示清单：① 本轮命中的高置信度信号；② 最近窗口里高频重复的开头。
            # 检测只发生一次（调用方负责），store 只做合并，保证信号不被重复计入。
            # 顺序：detected 优先占名额。调用方已按危害档位预排序，且单轮命中不重入；重复开头依赖窗口
            # 累积、下轮可重入，故名额紧张时让后者先落选（否则窗口一满，档 1 可靠性信号被整体挤出）。
            repeated = repeated_items(state.recent_openers, limit=MAX_AVOID_ITEMS)
            previous = set(state.avoid_openers)
            merged: list[str] = []
            for item in [*detected_cliches, *repeated]:
                # 长度与去重都按原文判定：落盘标签只用于引用词条。
                if not item or len(item) > MAX_AVOID_ITEM_LEN:
                    continue
                persisted = self._persisted_name(item)
                if persisted not in merged:
                    merged.append(persisted)
            state.avoid_openers = merged[:MAX_AVOID_ITEMS]
            new_items = sum(1 for item in state.avoid_openers if item not in previous)

            self.sessions[session_id] = state
            self._generation += 1
        self._schedule_flush()
        return new_items

    def _load(self) -> None:
        """状态加载。损坏策略：顶层损坏（JSON 解析失败/根非对象）备份+全清；
        条目损坏（容器类型错误/单条 session 非 dict）备份+跳过坏键+warning，保留好数据。"""
        try:
            file_mtime = self.state_path.stat().st_mtime
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            if self._backup_corrupt_state_file():
                self._generation += 1
            else:
                self._load_failed = True
            self.sessions = {}
            self.runtime_disabled = set()
            return
        except OSError as e:
            self._load_failed = True
            if logger is not None:
                logger.warning(f"[NaturalChat] state file unreadable; persistence paused ({type(e).__name__})")
            return
        if not isinstance(raw, dict):
            if self._backup_corrupt_state_file():
                self._generation += 1
            else:
                self._load_failed = True
            if logger is not None:
                logger.warning(f"[NaturalChat] state file root is not an object, reset ({type(raw).__name__})")
            self.sessions = {}
            self.runtime_disabled = set()
            return

        sessions = raw.get("sessions", {})
        if not isinstance(sessions, dict):
            if self._backup_corrupt_state_file():
                self._generation += 1
            else:
                self._load_failed = True
            if logger is not None:
                logger.warning(f"[NaturalChat] sessions is not an object, reset ({type(sessions).__name__})")
            self.sessions = {}
            self.runtime_disabled = set()
            return

        migrate_recent_openers = raw.get("schema_version") != STATE_SCHEMA_VERSION
        if migrate_recent_openers:
            self._generation += 1
        state_repaired = False
        try:
            raw_disabled = raw.get("disabled_sessions") or []
            if isinstance(raw_disabled, list):
                self.runtime_disabled = {str(item) for item in raw_disabled}
            else:
                # 条目级畸形：备份现场并跳过，不触发全清（与 sessions 单条容错一致）
                state_repaired = True
                self.runtime_disabled = set()
                if logger is not None:
                    logger.warning(
                        f"[NaturalChat] disabled_sessions malformed ({type(raw_disabled).__name__}), skipped"
                    )
            loaded: dict[str, SessionState] = {}
            skipped = 0
            for session_id, value in sessions.items():
                if not isinstance(value, dict):
                    # 条目级畸形：备份现场一次并跳过坏键，其余会话不受影响
                    state_repaired = True
                    skipped += 1
                    continue
                try:
                    state = _state_from_dict(value, self.recent_reply_window)
                except (AttributeError, TypeError, ValueError):
                    state_repaired = True
                    skipped += 1
                    continue
                if state.updated_at is None and state.last_response_at is None:
                    state.updated_at = file_mtime
                previous_recent_openers = state.recent_openers
                # 旧状态的近期窗口首次升级时清空，避免已删除的自定义词原文残留在窗口里。
                # avoid_openers 中仍有效的自定义词改为标签，否则升级用户的敏感词会一直留在文件里。
                # 改写发生时要标记待落盘，否则 flush 因无变更而跳过，原文继续留在磁盘上。
                tagged = []
                for item in state.avoid_openers:
                    if item in self._custom_index:
                        tagged.append(self._persisted_name(item))
                    elif (
                        item in _BUILTIN_SIGNAL_NAMES
                        or item in OPENER_PREFIXES
                        or (item.startswith(CUSTOM_CLICHE_TAG) and self.resolve_name(item))
                    ):
                        tagged.append(item)
                if migrate_recent_openers:
                    state.recent_openers = []
                else:
                    sensitive_prefixes = tuple(value.casefold() for value in self.custom_cliches)
                    state.recent_openers = [
                        opener
                        for opener in state.recent_openers
                        if not any(
                            value in opener.casefold() or opener.casefold() in value for value in sensitive_prefixes
                        )
                    ]
                if tagged != state.avoid_openers:
                    state.avoid_openers = tagged
                    self._generation += 1
                if state.recent_openers != previous_recent_openers:
                    self._generation += 1
                loaded[str(session_id)] = state
            if skipped and logger is not None:
                logger.warning(f"[NaturalChat] skipped {skipped} malformed session entries")
            self.sessions = loaded
            self._prune_expired()
            if state_repaired:
                if self._backup_corrupt_state_file():
                    self._generation += 1
                else:
                    self._load_failed = True
        except Exception as e:
            self._backup_corrupt_state_file()
            self._load_failed = True
            self.sessions = {}
            self.runtime_disabled = set()
            if logger is not None:
                logger.warning(f"[NaturalChat] state file reset due to load failure ({type(e).__name__})")

    def _snapshot_unlocked(self) -> dict[str, Any]:
        return {
            "disabled_sessions": sorted(self.runtime_disabled),
            "schema_version": STATE_SCHEMA_VERSION,
            "sessions": {
                session_id: _state_to_dict(state, self.recent_reply_window)
                for session_id, state in sorted(self.sessions.items())
            },
        }

    def _write_snapshot_sync(self, payload: dict[str, Any]) -> None:
        """原子写：临时文件 + os.replace；失败清理临时文件后交给 flush() 报告。"""
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self.state_path.with_name(f"{self.state_path.name}.tmp")
        try:
            temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            for attempt in range(3):
                try:
                    os.replace(temp_path, self.state_path)
                    break
                except PermissionError:
                    if attempt == 2:
                        raise
                    time.sleep(0.01)
        except Exception:
            try:
                temp_path.unlink()
            except OSError:
                pass
            raise

    def _prune_expired(self) -> None:
        now = _now()
        cutoff = now - self.retention_days * DAY_SECONDS
        retained: dict[str, SessionState] = {}
        for session_id, state in self.sessions.items():
            timestamp = state.updated_at if state.updated_at is not None else state.last_response_at
            if timestamp is None or timestamp >= cutoff:
                retained[session_id] = state
        if len(retained) != len(self.sessions):
            self._generation += 1
        self.sessions = retained

    def _backup_corrupt_state_file(self) -> bool:
        if not self.state_path.exists():
            return False
        timestamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns()}"
        backup_path = self.state_path.with_name(f"{self.state_path.stem}.corrupt.{timestamp}{self.state_path.suffix}")
        try:
            shutil.copy2(self.state_path, backup_path)
        except OSError:
            return False
        # 只保留最近 5 份损坏备份，防止磁盘被时间戳文件堆满
        # 按 (mtime, name) 双键排序，杜绝同秒低精度文件系统上的排序抖动
        try:
            backups = sorted(
                self.state_path.parent.glob(f"{self.state_path.stem}.corrupt.*{self.state_path.suffix}"),
                key=lambda path: (path.stat().st_mtime, path.name),
            )
            for old in backups[:-5]:
                old.unlink()
        except OSError:
            pass
        return True


# ===== 会话身份与禁用匹配 =====


def unified_origin(event: MessageEventProtocol) -> str:
    """从 event 取统一会话源标识（session_id / group 兜底共用）。"""
    return str(getattr(event, "unified_msg_origin", "") or "").strip()


def match_keys(session_id: str, group_id: str = "") -> frozenset[str]:
    """归一化禁用匹配键：完整来源、群号、group:/GroupMessage: 前缀、# 前后 base。"""
    candidates: set[str] = set()
    session_id = str(session_id or "").strip()
    group_id = str(group_id or "").strip()
    if session_id:
        candidates.add(session_id)
    if group_id:
        candidates.add(group_id)
        candidates.add(f"group:{group_id}")
        candidates.add(f"GroupMessage:{group_id}")
        base_group_id = group_id.split("#", 1)[0].strip()
        if base_group_id and base_group_id != group_id:
            candidates.add(base_group_id)
            candidates.add(f"group:{base_group_id}")
            candidates.add(f"GroupMessage:{base_group_id}")
    return frozenset(c.lower() for c in candidates if c)


def is_session_disabled(disabled: frozenset[str], session_id: str, event: MessageEventProtocol | None = None) -> bool:
    """配置禁用列表是否命中本会话（event 可提供更准的 group_id）。"""
    if not disabled:
        return False
    group_id = group_id_from_event(event) if event is not None else _parse_group_id_from_origin(session_id)
    return not match_keys(session_id, group_id).isdisjoint(disabled)


def group_id_from_event(event: MessageEventProtocol) -> str:
    """从事件提取群号：平台标准接口优先，origin 解析兜底（两级）。

    4.23.x 全部群消息适配器上 get_group_id() 或 unified_msg_origin 至少一条可用；
    旧版按属性名碰运气提取的中间层与其冗余，已移除。
    """
    getter = getattr(event, "get_group_id", None)
    if callable(getter):
        try:
            value = getter()
            if value is not None and str(value).strip():
                return str(value).strip()
        except Exception as e:
            if logger is not None:
                logger.debug(f"[NaturalChat] get_group_id failed ({type(e).__name__})")
    return _parse_group_id_from_origin(unified_origin(event))


def _parse_group_id_from_origin(origin: str) -> str:
    parts = str(origin or "").strip().split(":", 2)
    if len(parts) >= 3 and "group" in parts[1].lower():
        return parts[2].strip()
    if len(parts) == 2 and "group" in parts[0].lower():
        return parts[1].strip()
    return ""


def extract_opener(text: str) -> str:
    text = text.strip()
    if not text:
        return ""
    for prefix in OPENER_PREFIXES:
        if text.startswith(prefix):
            return prefix
    first = OPENER_DELIM.split(text, maxsplit=1)[0].strip()
    if not first:
        return ""
    # 单字开头（我/你/这/就…）噪声大且无重复信号价值，不纳入
    if len(first) <= 1:
        return ""
    return first[:MAX_OPENER_LEN]


def repeated_items(items: list[str], limit: int, threshold: int = OPENER_REPEAT_THRESHOLD) -> list[str]:
    """返回在窗口内出现达 threshold 次的项（保首次重复顺序）。"""
    counts: dict[str, int] = {}
    repeated: list[str] = []
    for item in items:
        counts[item] = counts.get(item, 0) + 1
        if counts[item] == threshold and item not in repeated:
            repeated.append(item)
    return repeated[:limit]


def _state_from_dict(data: dict[str, Any], recent_reply_window: int) -> SessionState:
    """加载单条会话状态。紧凑键：a=避用项，r=近期开头（逗号分隔），t=更新时间戳。"""
    recent_str = data.get("r", "")
    if not isinstance(recent_str, str):
        raise TypeError(f"r must be a string, got {type(recent_str).__name__}")
    return SessionState(
        avoid_openers=_list_of_str(data.get("a", []), MAX_AVOID_ITEMS),
        recent_openers=[item[:MAX_OPENER_LEN] for item in recent_str.split(",") if item][:recent_reply_window],
        last_response_at=None,
        updated_at=_parse_timestamp(data.get("t")),
    )


def _parse_timestamp(value: Any) -> float | None:
    """时间戳只接受有限正数；nan/inf/负数一律当缺失，否则 _prune_expired 的残留判断恒真或恒假。"""
    try:
        timestamp = float(value)
    except (TypeError, ValueError):
        return None
    return timestamp if math.isfinite(timestamp) and timestamp > 0 else None


def _state_to_dict(state: SessionState, recent_reply_window: int) -> dict[str, Any]:
    """保存状态（仅使用新格式）。

    紧凑格式：
    - a = avoid_openers (list)
    - r = recent_openers (comma-separated string)
    - t = updated_at (integer timestamp, seconds)
    """
    timestamp = state.updated_at if state.updated_at is not None else state.last_response_at
    return {
        "a": state.avoid_openers[:MAX_AVOID_ITEMS],
        "r": ",".join(state.recent_openers[:recent_reply_window]),
        "t": int(timestamp) if timestamp else 0,
    }


def _list_of_str(value: Any, limit: int) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item).strip()][:limit]
