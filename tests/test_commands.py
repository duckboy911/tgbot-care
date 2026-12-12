"""配置、命令路由、权限校验、转发查 ID 与启动自检单元测试。"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.methods import (
    GetChat,
    GetChatMember,
    GetMe,
    SendMessage,
    SetMyCommands,
    TelegramMethod,
)
from aiogram.types import (
    Chat,
    Message,
    MessageOriginChannel,
    MessageOriginChat,
    MessageOriginUser,
    Update,
    User,
)

from bot.config import Config, load_config
from bot.forwarder import Forwarder
from bot.main import build_dispatcher, parse_chat_identifier
from bot.store import ChatEntry, StateStore


class FakeSession(BaseSession):
    """不发真实网络请求的 aiogram 测试 Session。"""

    def __init__(self) -> None:
        super().__init__()
        self.sent_messages: list[SendMessage] = []
        self.set_commands_calls: list[SetMyCommands] = []
        self.chats: dict[int | str, Any] = {}
        self.members: dict[int, Any] = {}
        self.bot_user = SimpleNamespace(id=999999, is_bot=True, first_name="TestBot")
        self.fail_commands_for: set[int] = set()
        self.fail_send_for: set[int] = set()

    async def close(self) -> None:
        return None

    async def stream_content(
        self,
        url: str,
        headers: dict[str, Any] | None = None,
        timeout: int = 30,
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ) -> AsyncGenerator[bytes, None]:
        if False:  # pragma: no cover
            yield b""

    async def make_request(
        self,
        bot: Bot,
        method: TelegramMethod[Any],
        timeout: int | None = None,
    ) -> Any:
        if isinstance(method, GetMe):
            return self.bot_user
        if isinstance(method, GetChat):
            return self.chats[method.chat_id]
        if isinstance(method, GetChatMember):
            return self.members[method.chat_id]
        if isinstance(method, SetMyCommands):
            self.set_commands_calls.append(method)
            scope = method.scope
            if scope is not None and getattr(scope, "chat_id", None) in self.fail_commands_for:
                raise RuntimeError("chat not found")
            return True
        if isinstance(method, SendMessage):
            if method.chat_id in self.fail_send_for:
                raise RuntimeError("bot blocked")
            self.sent_messages.append(method)
            return SimpleNamespace(message_id=len(self.sent_messages))
        return True


def _private_update(
    *,
    update_id: int,
    user_id: int,
    text: str | None = None,
    forward_origin: Any = None,
    media_group_id: str | None = None,
) -> Update:
    now = datetime.now(tz=UTC)
    message = Message(
        message_id=update_id,
        date=now,
        chat=Chat(id=user_id, type=ChatType.PRIVATE),
        from_user=User(id=user_id, is_bot=False, first_name="Admin"),
        text=text,
        forward_origin=forward_origin,
        media_group_id=media_group_id,
    )
    return Update(update_id=update_id, message=message)


def test_load_config_valid_and_legacy_admin_id() -> None:
    cfg = load_config(
        {
            "BOT_TOKEN": "123456:ABCDEF",
            "ADMIN_ID": "10001",
            "SOURCE_GROUP_ID": "-1001",
            "TARGET_GROUP_ID": "-1002,-1003",
            "MEDIA_GROUP_WAIT": "2.0",
            "MAX_RETRIES": "4",
            "LOG_LEVEL": "debug",
        }
    )
    assert cfg.admin_ids == (10001,)
    assert cfg.initial_source_id == -1001
    assert cfg.initial_target_ids == (-1002, -1003)
    assert cfg.media_group_wait == 2.0
    assert cfg.max_retries == 4
    assert cfg.log_level == "DEBUG"


def test_load_config_validation_errors() -> None:
    with pytest.raises(ValueError, match="BOT_TOKEN"):
        load_config({"BOT_TOKEN": "invalid-token", "ADMIN_IDS": "10001"})

    with pytest.raises(ValueError, match="正整数"):
        load_config({"BOT_TOKEN": "123:ABC", "ADMIN_IDS": "-1001"})

    with pytest.raises(ValueError, match="LOG_LEVEL"):
        load_config({"BOT_TOKEN": "123:ABC", "ADMIN_IDS": "10001", "LOG_LEVEL": "NOPE"})


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("-1001234567890", -1001234567890),
        ("-4123456789", -4123456789),
        ("@abcd", "@abcd"),
        ("t.me/my_chan", "@my_chan"),
        ("https://t.me/my_chan/42?single", "@my_chan"),
        ("https://www.t.me/s/my_chan/99", "@my_chan"),
        ("https://telegram.dog/my_chan/", "@my_chan"),
        ("https://t.me/c/123456789/7", -100123456789),
        ("https://t.me/c/123456789/2/77", -100123456789),
    ],
)
def test_parse_chat_identifier_valid(raw: str, expected: int | str) -> None:
    assert parse_chat_identifier(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "0",
        "12345",
        "@ab",
        "https://t.me/+abcdef123",
        "https://t.me/joinchat/abcdef123",
        "https://t.me/addstickers/pack",
        "https://example.com/my_chan",
    ],
)
def test_parse_chat_identifier_invalid(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_chat_identifier(raw)


async def test_admin_whitelist_and_forwarded_command_not_hijacked(tmp_path: Path) -> None:
    session = FakeSession()
    bot = Bot(token="123456:TESTTOKEN", session=session)
    config = Config(
        bot_token="123456:TESTTOKEN",
        admin_ids=(10001,),
        state_file=tmp_path / "s.json",
    )
    store = StateStore(config.state_file)
    store.load()
    forwarder = Forwarder(bot, store, config.admin_ids)
    dp = build_dispatcher(config, store, forwarder)

    # 非白名单用户静默忽略
    await dp.feed_update(bot, _private_update(update_id=1, user_id=20002, text="/status"))
    assert session.sent_messages == []

    # 转发以 /off 开头的频道帖查 ID：不应执行 /off，而应进入查 ID 回复
    origin = MessageOriginChannel(
        date=datetime.now(tz=UTC),
        chat=Chat(id=-100555, type=ChatType.CHANNEL, title="测试源频道"),
        message_id=88,
    )
    await dp.feed_update(
        bot,
        _private_update(update_id=2, user_id=10001, text="/off", forward_origin=origin),
    )
    assert store.state.enabled is True
    assert len(session.sent_messages) == 1
    assert "-100555" in session.sent_messages[0].text
    assert "/add_target_channel -100555" in session.sent_messages[0].text


async def test_commands_set_source_add_channel_add_group_and_del_target(tmp_path: Path) -> None:
    session = FakeSession()
    session.chats[-1001] = SimpleNamespace(
        id=-1001, type=ChatType.CHANNEL, title="源频道A", username="src_a"
    )
    session.members[-1001] = SimpleNamespace(status=ChatMemberStatus.ADMINISTRATOR)

    session.chats[-1002] = SimpleNamespace(
        id=-1002, type=ChatType.CHANNEL, title="目标频道B", username="dst_b"
    )
    session.members[-1002] = SimpleNamespace(
        status=ChatMemberStatus.ADMINISTRATOR, can_post_messages=True
    )

    session.chats[-1003] = SimpleNamespace(
        id=-1003,
        type=ChatType.SUPERGROUP,
        title="目标群C",
        username=None,
        is_forum=True,
        permissions=None,
    )
    session.members[-1003] = SimpleNamespace(status=ChatMemberStatus.ADMINISTRATOR)

    session.chats[-1004] = SimpleNamespace(
        id=-1004,
        type=ChatType.GROUP,
        title="受限群D",
        username=None,
        is_forum=False,
        permissions=SimpleNamespace(can_send_messages=False),
    )
    session.members[-1004] = SimpleNamespace(status=ChatMemberStatus.MEMBER)

    bot = Bot(token="123456:TESTTOKEN", session=session)
    config = Config(
        bot_token="123456:TESTTOKEN",
        admin_ids=(10001,),
        state_file=tmp_path / "s.json",
    )
    store = StateStore(config.state_file)
    store.load()
    forwarder = Forwarder(bot, store, config.admin_ids)
    dp = build_dispatcher(config, store, forwarder)

    # 1. /set_source 拒绝群组、接受频道
    await dp.feed_update(bot, _private_update(update_id=1, user_id=10001, text="/set_source -1003"))
    assert "源只能是频道" in session.sent_messages[-1].text

    await dp.feed_update(bot, _private_update(update_id=2, user_id=10001, text="/set_source -1001"))
    assert store.state.source is not None and store.state.source.chat_id == -1001

    # 2. /add_target_chanel 别名可用，拒绝群组、接受有发帖权限的频道
    await dp.feed_update(
        bot, _private_update(update_id=3, user_id=10001, text="/add_target_chanel -1003")
    )
    assert "/add_target_group" in session.sent_messages[-1].text

    await dp.feed_update(
        bot, _private_update(update_id=4, user_id=10001, text="/add_target_chanel -1002")
    )
    assert [t.chat_id for t in store.state.targets] == [-1002]

    # 3. /add_target_group 先校验类型（即便未加管理员也能提示改用 /add_target_channel）
    session.chats["@pub_chan"] = SimpleNamespace(
        id=-100999, type=ChatType.CHANNEL, title="公开频道", username="pub_chan"
    )
    await dp.feed_update(
        bot, _private_update(update_id=5, user_id=10001, text="/add_target_group @pub_chan")
    )
    assert "/add_target_channel" in session.sent_messages[-1].text

    await dp.feed_update(
        bot, _private_update(update_id=6, user_id=10001, text="/add_target_group -1004")
    )
    assert "禁止普通成员发言" in session.sent_messages[-1].text

    await dp.feed_update(
        bot, _private_update(update_id=7, user_id=10001, text="/add_target_group -1003")
    )
    assert "General" in session.sent_messages[-1].text
    assert [t.chat_id for t in store.state.targets] == [-1002, -1003]

    # /start 幂等补注册命令菜单
    await dp.feed_update(bot, _private_update(update_id=13, user_id=10001, text="/start"))
    assert len(session.set_commands_calls) == 1
    assert "命令列表" in session.sent_messages[-1].text

    # 4. /status、/off、/on、/del_target 0 与正常移除
    await dp.feed_update(bot, _private_update(update_id=8, user_id=10001, text="/status"))
    status_text = session.sent_messages[-1].text
    assert "[频道]" in status_text and "[群组]" in status_text

    await dp.feed_update(bot, _private_update(update_id=9, user_id=10001, text="/off"))
    assert store.state.enabled is False
    await dp.feed_update(bot, _private_update(update_id=10, user_id=10001, text="/on"))
    assert store.state.enabled is True

    await dp.feed_update(bot, _private_update(update_id=11, user_id=10001, text="/del_target 0"))
    assert "序号超出范围" in session.sent_messages[-1].text
    assert len(store.state.targets) == 2

    await dp.feed_update(bot, _private_update(update_id=12, user_id=10001, text="/del_target 1"))
    assert [t.chat_id for t in store.state.targets] == [-1003]


async def test_forwarded_group_user_and_album_dedup(tmp_path: Path) -> None:
    session = FakeSession()
    bot = Bot(token="123456:TESTTOKEN", session=session)
    config = Config(
        bot_token="123456:TESTTOKEN",
        admin_ids=(10001,),
        state_file=tmp_path / "s.json",
    )
    store = StateStore(config.state_file)
    store.load()
    forwarder = Forwarder(bot, store, config.admin_ids)
    dp = build_dispatcher(config, store, forwarder)

    # 相册转发去重：同 media_group_id 只回一次
    ch_origin = MessageOriginChannel(
        date=datetime.now(tz=UTC),
        chat=Chat(id=-100888, type=ChatType.CHANNEL, title="相册频道"),
        message_id=1,
    )
    await dp.feed_update(
        bot,
        _private_update(update_id=1, user_id=10001, forward_origin=ch_origin, media_group_id="mg1"),
    )
    await dp.feed_update(
        bot,
        _private_update(update_id=2, user_id=10001, forward_origin=ch_origin, media_group_id="mg1"),
    )
    assert len(session.sent_messages) == 1

    # 群匿名管理员转发识别为群组
    grp_origin = MessageOriginChat(
        date=datetime.now(tz=UTC),
        sender_chat=Chat(id=-100777, type=ChatType.SUPERGROUP, title="匿名群"),
    )
    await dp.feed_update(
        bot,
        _private_update(update_id=3, user_id=10001, forward_origin=grp_origin),
    )
    assert "/add_target_group -100777" in session.sent_messages[-1].text

    # 普通用户转发给出 t.me/c/ 提示
    user_origin = MessageOriginUser(
        date=datetime.now(tz=UTC),
        sender_user=User(id=55555, is_bot=False, first_name="Someone"),
    )
    await dp.feed_update(
        bot,
        _private_update(update_id=4, user_id=10001, forward_origin=user_origin),
    )
    assert "t.me/c/" in session.sent_messages[-1].text


async def test_on_startup_notifies_each_admin_independently(tmp_path: Path) -> None:
    session = FakeSession()
    session.fail_commands_for.add(10001)
    session.fail_send_for.add(10001)
    bot = Bot(token="123456:TESTTOKEN", session=session)
    config = Config(
        bot_token="123456:TESTTOKEN",
        admin_ids=(10001, 10002),
        state_file=tmp_path / "s.json",
    )
    store = StateStore(config.state_file)
    store.load()
    forwarder = Forwarder(bot, store, config.admin_ids)
    dp = build_dispatcher(config, store, forwarder)

    await dp.emit_startup(bot=bot)
    assert len(session.set_commands_calls) == 2
    assert len(session.sent_messages) == 1
    assert session.sent_messages[0].chat_id == 10002
    assert "机器人已启动" in session.sent_messages[0].text


async def test_channel_post_routes_to_forwarder_and_shutdown_flushes(tmp_path: Path) -> None:
    session = FakeSession()
    bot = Bot(token="123456:TESTTOKEN", session=session)
    config = Config(
        bot_token="123456:TESTTOKEN",
        admin_ids=(10001,),
        state_file=tmp_path / "s.json",
    )
    store = StateStore(config.state_file)
    store.load()
    await store.set_source(ChatEntry(chat_id=-1001, title="源频道A"))
    await store.add_target(ChatEntry(chat_id=-1002, title="目标频道B"))

    forwarder = Forwarder(bot, store, config.admin_ids)
    dp = build_dispatcher(config, store, forwarder)

    copied: list[Any] = []
    orig_make_request = session.make_request

    async def _capture_copy(b: Bot, method: TelegramMethod[Any], timeout: int | None = None) -> Any:
        if method.__api_method__ == "copyMessage":
            copied.append(method)
            return SimpleNamespace(message_id=77)
        return await orig_make_request(b, method, timeout)

    session.make_request = _capture_copy  # type: ignore[method-assign]

    post = Message(
        message_id=321,
        date=datetime.now(tz=UTC),
        chat=Chat(id=-1001, type=ChatType.CHANNEL, title="源频道A"),
        text="带 #标签 的测试帖",
    )
    await dp.feed_update(bot, Update(update_id=99, channel_post=post))
    await dp.emit_shutdown(bot=bot)

    assert len(copied) == 1
    assert copied[0].chat_id == -1002
    assert copied[0].from_chat_id == -1001
    assert copied[0].message_id == 321


async def test_run_calls_delete_webhook_drop_pending_updates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bot import main as main_mod

    fake_bot = SimpleNamespace(
        delete_webhook=AsyncMock(),
        session=SimpleNamespace(close=AsyncMock()),
    )
    fake_dp = SimpleNamespace(start_polling=AsyncMock())

    monkeypatch.setattr(
        main_mod,
        "load_config",
        lambda: Config(
            bot_token="123456:TESTTOKEN",
            admin_ids=(10001,),
            state_file=tmp_path / "state.json",
        ),
    )
    monkeypatch.setattr(main_mod, "create_bot", lambda _cfg: fake_bot)
    monkeypatch.setattr(main_mod, "build_dispatcher", lambda _c, _s, _f: fake_dp)

    await main_mod.run()

    fake_bot.delete_webhook.assert_awaited_once_with(drop_pending_updates=True)
    fake_dp.start_polling.assert_awaited_once_with(
        fake_bot,
        allowed_updates=["channel_post", "message"],
    )
    fake_bot.session.close.assert_awaited_once()
