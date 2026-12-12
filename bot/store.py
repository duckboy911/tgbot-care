"""运行时 JSON 状态持久化。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

VALID_CHAT_TYPES = frozenset({"channel", "group", "supergroup"})


@dataclass(frozen=True, slots=True)
class ChatEntry:
    """源频道或目标频道/群组信息。"""

    chat_id: int
    title: str = ""
    username: str | None = None
    chat_type: str = "channel"

    def to_dict(self) -> dict[str, Any]:
        return {
            "chat_id": self.chat_id,
            "title": self.title,
            "username": self.username,
            "chat_type": self.chat_type,
        }

    @classmethod
    def from_dict(cls, data: Any) -> ChatEntry:
        if not isinstance(data, dict):
            raise ValueError("频道/群组记录必须为 JSON 对象")

        chat_id = data.get("chat_id")
        if type(chat_id) is not int or chat_id >= 0:
            raise ValueError(f"无效的 chat_id: {chat_id!r}")

        title = data.get("title", "")
        if not isinstance(title, str):
            raise ValueError(f"无效的 title: {title!r}")

        username = data.get("username")
        if username is not None and not isinstance(username, str):
            raise ValueError(f"无效的 username: {username!r}")

        chat_type = data.get("chat_type", "channel")
        if not isinstance(chat_type, str) or chat_type not in VALID_CHAT_TYPES:
            raise ValueError(f"无效的 chat_type: {chat_type!r}")

        return cls(
            chat_id=chat_id,
            title=title,
            username=username,
            chat_type=chat_type,
        )


@dataclass(slots=True)
class BotState:
    """持久化状态快照。"""

    enabled: bool = True
    source: ChatEntry | None = None
    targets: list[ChatEntry] = field(default_factory=list)

    def clone(self) -> BotState:
        return BotState(
            enabled=self.enabled,
            source=self.source,
            targets=list(self.targets),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "source": self.source.to_dict() if self.source is not None else None,
            "targets": [target.to_dict() for target in self.targets],
        }


class StateStore:
    """带原子写入保护的极简 JSON 状态存储。"""

    def __init__(
        self,
        path: str | Path,
        *,
        initial_source_id: int | None = None,
        initial_target_ids: tuple[int, ...] = (),
    ) -> None:
        self._path = Path(path)
        self._initial_source_id = initial_source_id
        self._initial_target_ids = initial_target_ids
        self._lock = asyncio.Lock()
        self._state = BotState()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def state(self) -> BotState:
        return self._state.clone()

    def ensure_writable(self) -> None:
        """启动自检：确认状态文件所在目录存在且可写。"""
        parent = self._path.parent
        parent.mkdir(parents=True, exist_ok=True)
        probe = parent / f".{self._path.name}.probe.{os.getpid()}"
        try:
            with probe.open("w", encoding="utf-8") as handle:
                handle.write("ok")
        finally:
            with contextlib.suppress(OSError):
                probe.unlink()

    def load(self) -> BotState:
        """加载本地状态文件；损坏时直接抛错，不静默覆盖。"""
        if self._path.exists():
            raw_text = self._path.read_text(encoding="utf-8").strip()
            if not raw_text:
                raise ValueError(f"状态文件为空: {self._path}")
            try:
                payload = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"状态文件 JSON 解析失败: {self._path}") from exc
            if not isinstance(payload, dict):
                raise ValueError("状态文件根节点必须为 JSON 对象")

            enabled = payload.get("enabled", True)
            if not isinstance(enabled, bool):
                raise ValueError(f"无效的 enabled 字段: {enabled!r}")

            raw_source = payload.get("source")
            source = ChatEntry.from_dict(raw_source) if raw_source is not None else None

            raw_targets = payload.get("targets", [])
            if not isinstance(raw_targets, list):
                raise ValueError("targets 必须为列表")

            targets: list[ChatEntry] = []
            seen_ids: set[int] = set()
            for item in raw_targets:
                entry = ChatEntry.from_dict(item)
                if entry.chat_id in seen_ids:
                    raise ValueError(f"状态文件包含重复目标 ID: {entry.chat_id}")
                if source is not None and entry.chat_id == source.chat_id:
                    raise ValueError(f"状态文件存在源与目标自环: {entry.chat_id}")
                seen_ids.add(entry.chat_id)
                targets.append(entry)

            self._state = BotState(enabled=enabled, source=source, targets=targets)
            return self.state

        seeded = BotState(enabled=True)
        if self._initial_source_id is not None:
            seeded.source = ChatEntry(chat_id=self._initial_source_id, chat_type="channel")

        seen_seed: set[int] = set()
        for chat_id in self._initial_target_ids:
            if chat_id in seen_seed:
                continue
            if seeded.source is not None and chat_id == seeded.source.chat_id:
                continue
            seen_seed.add(chat_id)
            seeded.targets.append(ChatEntry(chat_id=chat_id, chat_type="channel"))

        if seeded.source is not None or seeded.targets:
            self._write_atomic_sync(seeded)
        self._state = seeded
        return self.state

    def _write_atomic_sync(self, candidate: BotState) -> None:
        parent = self._path.parent
        parent.mkdir(parents=True, exist_ok=True)
        tmp_path = parent / f".{self._path.name}.tmp.{os.getpid()}.{id(candidate)}"
        data = json.dumps(candidate.to_dict(), ensure_ascii=False, indent=2) + "\n"
        try:
            with tmp_path.open("w", encoding="utf-8") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self._path)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise

    async def set_enabled(self, enabled: bool) -> BotState:
        async with self._lock:
            candidate = self._state.clone()
            candidate.enabled = enabled
            self._write_atomic_sync(candidate)
            self._state = candidate
            return self.state

    async def set_source(self, entry: ChatEntry) -> BotState:
        async with self._lock:
            if any(t.chat_id == entry.chat_id for t in self._state.targets):
                raise ValueError("该频道已在目标列表中，请先移除后再设为源频道")
            candidate = self._state.clone()
            candidate.source = entry
            self._write_atomic_sync(candidate)
            self._state = candidate
            return self.state

    async def add_target(self, entry: ChatEntry) -> BotState:
        async with self._lock:
            if self._state.source is not None and self._state.source.chat_id == entry.chat_id:
                raise ValueError("不能将当前源频道添加为目标（防止循环转发）")
            if any(t.chat_id == entry.chat_id for t in self._state.targets):
                raise ValueError("该目标已在转发列表中，无需重复添加")
            candidate = self._state.clone()
            candidate.targets.append(entry)
            self._write_atomic_sync(candidate)
            self._state = candidate
            return self.state

    async def remove_target(
        self,
        *,
        index: int | None = None,
        chat_id: int | None = None,
        username: str | None = None,
    ) -> ChatEntry:
        async with self._lock:
            candidate = self._state.clone()
            removed: ChatEntry | None = None

            if index is not None:
                if not candidate.targets:
                    raise ValueError("当前目标列表为空")
                if not (1 <= index <= len(candidate.targets)):
                    raise ValueError(f"目标序号超出范围（有效范围：1 ~ {len(candidate.targets)}）")
                removed = candidate.targets.pop(index - 1)
            elif chat_id is not None:
                for pos, target in enumerate(candidate.targets):
                    if target.chat_id == chat_id:
                        removed = candidate.targets.pop(pos)
                        break
            elif username is not None:
                normalized = username.lstrip("@").lower()
                for pos, target in enumerate(candidate.targets):
                    if target.username and target.username.lower() == normalized:
                        removed = candidate.targets.pop(pos)
                        break

            if removed is None:
                raise KeyError("未在目标列表中找到对应频道或群组")

            self._write_atomic_sync(candidate)
            self._state = candidate
            return removed
