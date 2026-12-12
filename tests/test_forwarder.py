"""Forwarder 单元测试：全内容过滤、相册保序、按钮透传/降级、RetryAfter 与停机清理。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import CopyMessage
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.forwarder import Forwarder, is_copyable_post
from bot.store import ChatEntry, StateStore


def _make_message(
    *,
    chat_id: int = -1001,
    message_id: int = 1,
    content_type: str = "text",
    media_group_id: str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
    poll: object | None = None,
) -> Any:
    return SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        message_id=message_id,
        content_type=content_type,
        media_group_id=media_group_id,
        reply_markup=reply_markup,
        poll=poll,
    )


def _make_bot_mock() -> Any:
    return SimpleNamespace(
        copy_message=AsyncMock(),
        copy_messages=AsyncMock(),
        send_message=AsyncMock(),
    )


@pytest.mark.parametrize(
    "content_type",
    [
        "text",
        "photo",
        "live_photo",
        "rich_message",
        "video",
        "animation",
        "document",
        "audio",
        "voice",
        "video_note",
        "sticker",
        "dice",
        "location",
        "venue",
        "contact",
    ],
)
def test_is_copyable_post_allows_normal_content(content_type: str) -> None:
    ok, _ = is_copyable_post(_make_message(content_type=content_type))
    assert ok is True


@pytest.mark.parametrize(
    "content_type",
    [
        "pinned_message",
        "new_chat_title",
        "new_chat_photo",
        "delete_chat_photo",
        "paid_media",
        "giveaway",
        "giveaway_winners",
        "invoice",
        "game",
        "widget",
        "checklist",
        "story",
    ],
)
def test_is_copyable_post_skips_service_and_uncopyable(content_type: str) -> None:
    ok, _ = is_copyable_post(_make_message(content_type=content_type))
    assert ok is False


def test_is_copyable_post_quiz_zero_index_and_unknown_answer() -> None:
    unknown_quiz = _make_message(
        content_type="poll",
        poll=SimpleNamespace(type="quiz", correct_option_ids=None, correct_option_id=None),
    )
    assert is_copyable_post(unknown_quiz)[0] is False

    zero_index_quiz = _make_message(
        content_type="poll",
        poll=SimpleNamespace(type="quiz", correct_option_ids=None, correct_option_id=0),
    )
    assert is_copyable_post(zero_index_quiz)[0] is True

    multi_quiz = _make_message(
        content_type="poll",
        poll=SimpleNamespace(type="quiz", correct_option_ids=(0, 2), correct_option_id=None),
    )
    assert is_copyable_post(multi_quiz)[0] is True

    regular_poll = _make_message(
        content_type="poll",
        poll=SimpleNamespace(type="regular", correct_option_ids=None, correct_option_id=None),
    )
    assert is_copyable_post(regular_poll)[0] is True


async def test_single_post_preserves_markup_and_downgrades_on_button_error(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    store.load()
    await store.set_source(ChatEntry(chat_id=-1001, title="源A"))
    await store.add_target(ChatEntry(chat_id=-1002, title="目标B"))

    bot = _make_bot_mock()
    markup = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="链接", url="https://example.com")]]
    )
    method = CopyMessage(chat_id=-1002, from_chat_id=-1001, message_id=10)
    bot.copy_message.side_effect = [
        TelegramBadRequest(method=method, message="Bad Request: BUTTON_TYPE_INVALID"),
        None,
    ]

    forwarder = Forwarder(bot, store, (10001,), media_group_wait=0.05)
    assert forwarder.enqueue(_make_message(message_id=10, reply_markup=markup))
    await forwarder.shutdown(timeout=2.0)

    assert bot.copy_message.await_count == 2
    first_kwargs = bot.copy_message.await_args_list[0].kwargs
    second_kwargs = bot.copy_message.await_args_list[1].kwargs
    assert first_kwargs["reply_markup"] == markup
    assert second_kwargs["reply_markup"] is None
    assert "caption" not in first_kwargs
    assert "parse_mode" not in first_kwargs
    assert bot.send_message.await_count == 0


async def test_media_group_and_single_preserve_strict_fifo_order(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    store.load()
    await store.set_source(ChatEntry(chat_id=-1001, title="源A"))
    await store.add_target(ChatEntry(chat_id=-1002, title="目标B"))

    events: list[tuple[str, object]] = []
    bot = _make_bot_mock()

    async def _rec_single(**kwargs: object) -> None:
        events.append(("single", kwargs["message_id"]))

    async def _rec_album(**kwargs: object) -> None:
        events.append(("album", kwargs["message_ids"]))

    bot.copy_message.side_effect = _rec_single
    bot.copy_messages.side_effect = _rec_album

    forwarder = Forwarder(bot, store, (10001,), media_group_wait=0.08)
    # 相册 1（乱序到达 102, 101）紧跟普通文字 103 和相册 2（104, 105）
    forwarder.enqueue(_make_message(message_id=102, content_type="video", media_group_id="g1"))
    forwarder.enqueue(_make_message(message_id=101, content_type="photo", media_group_id="g1"))
    forwarder.enqueue(_make_message(message_id=103, content_type="text"))
    forwarder.enqueue(_make_message(message_id=104, content_type="document", media_group_id="g2"))
    forwarder.enqueue(_make_message(message_id=105, content_type="live_photo", media_group_id="g2"))

    await asyncio.sleep(0.2)
    await forwarder.shutdown(timeout=2.0)

    assert events == [
        ("album", [101, 102]),
        ("single", 103),
        ("album", [104, 105]),
    ]


async def test_single_item_media_group_routes_to_copy_message_with_markup(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    store.load()
    await store.set_source(ChatEntry(chat_id=-1001, title="源A"))
    await store.add_target(ChatEntry(chat_id=-1002, title="目标B"))

    bot = _make_bot_mock()
    markup = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Go", url="https://example.com")]]
    )
    forwarder = Forwarder(bot, store, (10001,), media_group_wait=0.05)
    forwarder.enqueue(
        _make_message(
            message_id=50,
            content_type="video",
            media_group_id="only1",
            reply_markup=markup,
        )
    )
    await asyncio.sleep(0.1)
    await forwarder.shutdown(timeout=2.0)

    assert bot.copy_messages.await_count == 0
    assert bot.copy_message.await_count == 1
    assert bot.copy_message.await_args.kwargs["reply_markup"] == markup


async def test_retry_after_isolation_and_exhaustion_alert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = StateStore(tmp_path / "state.json")
    store.load()
    await store.set_source(ChatEntry(chat_id=-1001, title="源A"))
    await store.add_target(ChatEntry(chat_id=-1002, title="目标B"))
    await store.add_target(ChatEntry(chat_id=-1003, title="目标C"))

    sleep_calls: list[float] = []
    real_sleep = asyncio.sleep

    async def _fast_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        await real_sleep(0)

    monkeypatch.setattr("bot.forwarder.asyncio.sleep", _fast_sleep)

    bot = _make_bot_mock()
    target_c_calls = 0

    async def _copy_side_effect(**kwargs: object) -> None:
        nonlocal target_c_calls
        if kwargs["chat_id"] == -1003:
            target_c_calls += 1
            method = CopyMessage(chat_id=-1003, from_chat_id=-1001, message_id=7)
            raise TelegramRetryAfter(method=method, message="Flood control", retry_after=1)

    bot.copy_message.side_effect = _copy_side_effect

    forwarder = Forwarder(bot, store, (10001,), max_retries=3, alert_cooldown=300.0)
    forwarder.enqueue(_make_message(message_id=7))
    await forwarder.shutdown(timeout=2.0)

    # 目标 B 正常成功（1 次），目标 C 共尝试 1 次初发 + 3 次重试 = 4 次
    assert target_c_calls == 4
    assert sleep_calls == [1.5, 1.5, 1.5]
    assert bot.copy_message.await_count == 5
    # 重试耗尽向管理员发送告警
    assert bot.send_message.await_count == 1
    alert_text = bot.send_message.await_args.kwargs["text"]
    assert "目标C" in alert_text
    assert "重试 3 次" in alert_text


async def test_non_rate_limit_failure_escapes_html_uses_cooldown_and_keeps_worker_alive(
    tmp_path: Path,
) -> None:
    store = StateStore(tmp_path / "state.json")
    store.load()
    await store.set_source(ChatEntry(chat_id=-1001, title="源A"))
    await store.add_target(ChatEntry(chat_id=-1002, title="A <B> & C"))

    bot = _make_bot_mock()
    bot.copy_message.side_effect = [
        RuntimeError("boom <class 'TimeoutError'>"),
        RuntimeError("second boom"),
        None,
    ]

    forwarder = Forwarder(bot, store, (10001, 10002), alert_cooldown=300.0)
    # 模拟管理员 1 失败不影响管理员 2
    bot.send_message.side_effect = [RuntimeError("admin1 blocked"), None]

    forwarder.enqueue(_make_message(message_id=1))
    forwarder.enqueue(_make_message(message_id=2))
    forwarder.enqueue(_make_message(message_id=3))
    await forwarder.shutdown(timeout=2.0)

    assert bot.copy_message.await_count == 3
    # 冷却生效：两次失败只触发 1 轮通知（2 个管理员各尝试 1 次）
    assert bot.send_message.await_count == 2
    sent_kwargs = bot.send_message.await_args_list[1].kwargs
    assert sent_kwargs["parse_mode"] == ParseMode.HTML
    assert "A &lt;B&gt; &amp; C" in sent_kwargs["text"]
    assert "&lt;class &#x27;TimeoutError&#x27;&gt;" in sent_kwargs["text"]


async def test_clear_all_pending_cancels_inflight_retry_sleep(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    store.load()
    await store.set_source(ChatEntry(chat_id=-1001, title="源A"))
    await store.add_target(ChatEntry(chat_id=-1002, title="目标B"))

    bot = _make_bot_mock()
    entered = asyncio.Event()

    async def _hit_rate_limit(**kwargs: object) -> None:
        entered.set()
        method = CopyMessage(chat_id=-1002, from_chat_id=-1001, message_id=9)
        raise TelegramRetryAfter(method=method, message="Flood", retry_after=60)

    bot.copy_message.side_effect = _hit_rate_limit

    forwarder = Forwarder(bot, store, (10001,), max_retries=3)
    forwarder.enqueue(_make_message(message_id=9))
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    await asyncio.sleep(0.02)

    await asyncio.wait_for(forwarder.clear_all_pending(), timeout=1.0)
    assert bot.copy_message.await_count == 1


async def test_shutdown_flushes_pending_album_immediately(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json")
    store.load()
    await store.set_source(ChatEntry(chat_id=-1001, title="源A"))
    await store.add_target(ChatEntry(chat_id=-1002, title="目标B"))

    bot = _make_bot_mock()
    forwarder = Forwarder(bot, store, (10001,), media_group_wait=30.0)
    forwarder.enqueue(_make_message(message_id=20, content_type="photo", media_group_id="flush"))
    forwarder.enqueue(_make_message(message_id=21, content_type="video", media_group_id="flush"))

    await asyncio.wait_for(forwarder.shutdown(timeout=2.0), timeout=2.0)
    bot.copy_messages.assert_awaited_once_with(
        chat_id=-1002,
        from_chat_id=-1001,
        message_ids=[20, 21],
    )
