"""StateStore 单元测试：原子持久化、防自环、边界索引与冷启动导入。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bot.store import ChatEntry, StateStore


def test_store_ensure_writable_and_default_load(tmp_path: Path) -> None:
    state_path = tmp_path / "nested" / "state.json"
    store = StateStore(state_path)
    store.ensure_writable()
    state = store.load()

    assert state.enabled is True
    assert state.source is None
    assert state.targets == []
    assert not state_path.exists()


async def test_store_atomic_save_and_reload(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    store = StateStore(state_path)
    store.load()

    await store.set_enabled(False)
    await store.set_source(ChatEntry(chat_id=-1001, title="源A", username="src_a"))
    await store.add_target(ChatEntry(chat_id=-1002, title="目标B", username="dst_b"))
    await store.add_target(
        ChatEntry(chat_id=-1003, title="目标群C", username=None, chat_type="supergroup")
    )

    reloaded = StateStore(state_path)
    state = reloaded.load()
    assert state.enabled is False
    assert state.source == ChatEntry(chat_id=-1001, title="源A", username="src_a")
    assert len(state.targets) == 2
    assert state.targets[0].chat_id == -1002
    assert state.targets[1].chat_type == "supergroup"


def test_store_corrupt_json_fail_fast(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text("{not valid json", encoding="utf-8")

    store = StateStore(state_path)
    with pytest.raises(ValueError, match="JSON"):
        store.load()


def test_store_invalid_schema_types_fail_fast(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({"enabled": "yes", "source": None, "targets": []}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="enabled"):
        StateStore(state_path).load()

    state_path.write_text(
        json.dumps(
            {
                "enabled": True,
                "source": {"chat_id": True, "title": "bad"},
                "targets": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="chat_id"):
        StateStore(state_path).load()


async def test_store_prevent_self_loop_and_duplicates(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    store.load()

    await store.set_source(ChatEntry(chat_id=-1001, title="源A"))
    with pytest.raises(ValueError, match="循环"):
        await store.add_target(ChatEntry(chat_id=-1001, title="源A"))

    await store.add_target(ChatEntry(chat_id=-1002, title="目标B"))
    with pytest.raises(ValueError, match="重复"):
        await store.add_target(ChatEntry(chat_id=-1002, title="目标B"))

    with pytest.raises(ValueError, match="目标列表中"):
        await store.set_source(ChatEntry(chat_id=-1002, title="目标B"))


async def test_store_remove_target_by_index_id_username_and_zero_guard(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    store.load()
    with pytest.raises(ValueError, match="当前目标列表为空"):
        await store.remove_target(index=1)

    await store.add_target(ChatEntry(chat_id=-1002, title="B", username="TargetB"))
    await store.add_target(ChatEntry(chat_id=-1003, title="C", username="TargetC"))
    await store.add_target(ChatEntry(chat_id=-1004, title="D", username=None))

    with pytest.raises(ValueError, match="序号超出范围"):
        await store.remove_target(index=0)
    with pytest.raises(ValueError, match="序号超出范围"):
        await store.remove_target(index=4)

    removed_by_idx = await store.remove_target(index=1)
    assert removed_by_idx.chat_id == -1002

    removed_by_user = await store.remove_target(username="@targetc")
    assert removed_by_user.chat_id == -1003

    removed_by_id = await store.remove_target(chat_id=-1004)
    assert removed_by_id.chat_id == -1004
    assert store.state.targets == []


async def test_store_write_failure_does_not_mutate_memory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = StateStore(tmp_path / "state.json")
    store.load()
    await store.set_source(ChatEntry(chat_id=-1001, title="源A"))

    def _boom(_self: StateStore, _candidate: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(StateStore, "_write_atomic_sync", _boom)
    with pytest.raises(OSError, match="disk full"):
        await store.add_target(ChatEntry(chat_id=-1002, title="目标B"))

    assert store.state.targets == []


def test_store_cold_start_seeding_only_when_file_missing(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    seeded_store = StateStore(
        state_path,
        initial_source_id=-1001,
        initial_target_ids=(-1001, -1002, -1002, -1003),
    )
    state = seeded_store.load()
    assert state.source is not None and state.source.chat_id == -1001
    assert [t.chat_id for t in state.targets] == [-1002, -1003]
    assert state_path.exists()

    # 已有 state.json 时忽略新的冷启动环境变量
    second = StateStore(state_path, initial_source_id=-1009, initial_target_ids=(-1008,))
    second_state = second.load()
    assert second_state.source is not None and second_state.source.chat_id == -1001
    assert [t.chat_id for t in second_state.targets] == [-1002, -1003]
