"""机器人入口、管理员私聊命令、转发查 ID 与生命周期管理。"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import sys
from collections import OrderedDict
from urllib.parse import urlsplit

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatMemberStatus, ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    ChatFullInfo,
    Message,
    MessageOriginChannel,
    MessageOriginChat,
)

from bot import BOT_VERSION
from bot.config import Config, load_config
from bot.forwarder import Forwarder, notify_admins
from bot.store import ChatEntry, StateStore

logger = logging.getLogger("tgbot_care.main")

TELEGRAM_HOSTS = frozenset(
    {
        "t.me",
        "www.t.me",
        "telegram.me",
        "www.telegram.me",
        "telegram.dog",
    }
)
RESERVED_PATHS = frozenset(
    {
        "addemoji",
        "addlist",
        "addstickers",
        "addtheme",
        "bg",
        "boost",
        "giftcode",
        "iv",
        "login",
        "nft",
        "proxy",
        "setlanguage",
        "share",
        "socks",
    }
)
USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
ASCII_INT_RE = re.compile(r"^-?\d+$")
ASCII_POS_INT_RE = re.compile(r"^\d+$")

ADMIN_COMMANDS = [
    BotCommand(command="status", description="查看当前转发状态与列表"),
    BotCommand(command="on", description="开启频道转发"),
    BotCommand(command="off", description="暂停频道转发"),
    BotCommand(command="set_source", description="设置源频道"),
    BotCommand(command="add_target_channel", description="添加目标频道"),
    BotCommand(command="add_target_group", description="添加目标群组"),
    BotCommand(command="del_target", description="移除目标频道或群组"),
    BotCommand(command="help", description="查看命令说明"),
]

HELP_TEXT = (
    "<b>频道无痕搬运机器人</b>\n\n"
    "<b>命令列表：</b>\n"
    "• /status — 查看当前开关、源频道与目标列表\n"
    "• /on — 开启转发\n"
    "• /off — 暂停转发\n"
    "• /set_source &lt;ID|@用户名|链接&gt; — 设置源频道\n"
    "• /add_target_channel &lt;ID|@用户名|链接&gt; — 添加目标频道\n"
    "• /add_target_group &lt;ID|@用户名|链接&gt; — 添加目标群组\n"
    "• /del_target &lt;序号|ID|@用户名|链接&gt; — 移除目标\n"
    "• /help — 显示本说明\n\n"
    "<b>快速获取 ID：</b>直接把频道帖子（或群匿名管理员消息）转发给我，即可获取数字 ID。"
)


def configure_logging(level: str = "INFO") -> None:
    """配置标准输出日志。"""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stdout,
    )
    logging.getLogger("tgbot_care").setLevel(numeric_level)


def create_bot(config: Config) -> Bot:
    """创建直连 aiogram Bot 实例。"""
    return Bot(token=config.bot_token)


def parse_chat_identifier(raw: str) -> int | str:
    """解析频道/群组标识：支持负数 ID、@用户名与常见 t.me 链接。"""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("请提供频道/群组 ID、@用户名或 t.me 链接")

    if ASCII_INT_RE.fullmatch(cleaned):
        value = int(cleaned)
        if value >= 0:
            raise ValueError("频道/群组 ID 必须为负数（例如 -1001234567890）")
        return value

    if cleaned.startswith("@"):
        username = cleaned[1:]
        if not USERNAME_RE.fullmatch(username):
            raise ValueError(f"无效的用户名格式: {cleaned}")
        return f"@{username}"

    url_candidate = cleaned if "://" in cleaned else f"https://{cleaned}"
    parsed = urlsplit(url_candidate)
    host = (parsed.hostname or "").lower()
    if host not in TELEGRAM_HOSTS:
        raise ValueError("无法识别的标识，请传入负数 ID、@用户名或 t.me 链接")

    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if not parts:
        raise ValueError("链接缺少频道或群组路径")

    first = parts[0]
    first_lower = first.lower()
    if first.startswith("+") or first_lower == "joinchat":
        raise ValueError(
            "不支持私密邀请链接，请转发频道/群组消息给 Bot 获取 ID，或直接传入 -100... 数字 ID"
        )

    if first_lower == "c":
        if len(parts) < 2 or len(parts) > 4:
            raise ValueError("无效的私有频道/群组链接格式")
        if not (parts[1].isascii() and parts[1].isdigit()) or int(parts[1]) <= 0:
            raise ValueError("私有链接中的频道/群组数字 ID 无效")
        for extra in parts[2:]:
            if not (extra.isascii() and extra.isdigit()):
                raise ValueError("私有链接中的消息 ID 无效")
        return int(f"-100{parts[1]}")

    if first_lower == "s":
        if len(parts) not in (2, 3):
            raise ValueError("无效的公开预览链接格式")
        if not USERNAME_RE.fullmatch(parts[1]):
            raise ValueError(f"链接中的用户名无效: {parts[1]}")
        if len(parts) == 3 and not (parts[2].isascii() and parts[2].isdigit()):
            raise ValueError("链接中的消息 ID 无效")
        return f"@{parts[1]}"

    if first_lower in RESERVED_PATHS:
        raise ValueError(f"不支持的 Telegram 功能链接: {first}")
    if len(parts) not in (1, 2) or not USERNAME_RE.fullmatch(first):
        raise ValueError("无法识别链接中的频道/群组用户名")
    if len(parts) == 2 and not (parts[1].isascii() and parts[1].isdigit()):
        raise ValueError("链接中的消息 ID 无效")
    return f"@{first}"


def _format_chat_entry(entry: ChatEntry) -> str:
    label = html.escape(entry.title or str(entry.chat_id))
    username_part = f" (@{html.escape(entry.username)})" if entry.username else ""
    return f"{label}{username_part} [<code>{entry.chat_id}</code>]"


def _format_status(store: StateStore) -> str:
    state = store.state
    status_icon = "✅ 运行中" if state.enabled else "⏸ 已暂停"
    source_line = (
        _format_chat_entry(state.source) if state.source else "未设置（请使用 /set_source）"
    )

    lines = [
        f"<b>当前状态：</b>{status_icon}",
        f"<b>源频道：</b>{source_line}",
        f"<b>目标列表（共 {len(state.targets)} 个）：</b>",
    ]
    if not state.targets:
        lines.append("暂无目标，请使用 /add_target_channel 或 /add_target_group 添加")
    else:
        for idx, target in enumerate(state.targets, start=1):
            kind = "频道" if target.chat_type == "channel" else "群组"
            lines.append(f"{idx}. [{kind}] {_format_chat_entry(target)}")
    return "\n".join(lines)


def _chat_type_str(chat: ChatFullInfo) -> str:
    raw = chat.type
    return str(raw.value if hasattr(raw, "value") else raw).lower()


async def _fetch_bot_member(bot: Bot, chat_id: int) -> object:
    me = await bot.get_me()
    return await bot.get_chat_member(chat_id, me.id)


def _check_group_media_warning(permissions: object) -> str:
    if permissions is None:
        return ""
    media_flags = (
        "can_send_photos",
        "can_send_videos",
        "can_send_documents",
        "can_send_audios",
        "can_send_other_messages",
    )
    if any(getattr(permissions, flag, None) is False for flag in media_flags):
        return "\n⚠️ 提示：该群限制了部分媒体发送权限，建议将 Bot 设为群管理员以完整转发全部内容。"
    return "\n💡 提示：建议将 Bot 设为群管理员，避免触发慢速模式限制。"


def build_dispatcher(
    config: Config,
    store: StateStore,
    forwarder: Forwarder,
) -> Dispatcher:
    """装配 aiogram Dispatcher、路由与生命周期钩子。"""
    dp = Dispatcher()
    channel_router = Router(name="channel")
    admin_router = Router(name="admin")
    admin_id_set = set(config.admin_ids)

    admin_router.message.filter(
        F.chat.type == ChatType.PRIVATE,
        F.from_user.id.in_(admin_id_set),
    )

    seen_forward_groups: OrderedDict[str, None] = OrderedDict()

    # ============================================================
    # 频道帖子监听
    # ============================================================
    @channel_router.channel_post()
    async def on_channel_post(message: Message) -> None:
        forwarder.enqueue(message)

    # ============================================================
    # 管理员私聊命令（~F.forward_origin 防止转发帖误触命令）
    # ============================================================
    @admin_router.message(~F.forward_origin, Command("start", "help"))
    async def cmd_help(message: Message, bot: Bot) -> None:
        if message.from_user is not None:
            try:
                await bot.set_my_commands(
                    commands=ADMIN_COMMANDS,
                    scope=BotCommandScopeChat(chat_id=message.from_user.id),
                )
            except Exception as exc:
                logger.warning(
                    "补注册管理员命令菜单失败 | admin_id=%d | err=%s",
                    message.from_user.id,
                    exc,
                )
        await message.answer(HELP_TEXT, parse_mode=ParseMode.HTML)

    @admin_router.message(~F.forward_origin, Command("status"))
    async def cmd_status(message: Message) -> None:
        await message.answer(_format_status(store), parse_mode=ParseMode.HTML)

    @admin_router.message(~F.forward_origin, Command("on"))
    async def cmd_on(message: Message) -> None:
        await store.set_enabled(True)
        await message.answer("✅ 已开启频道无痕转发。", parse_mode=ParseMode.HTML)

    @admin_router.message(~F.forward_origin, Command("off"))
    async def cmd_off(message: Message) -> None:
        await store.set_enabled(False)
        await forwarder.clear_all_pending()
        await message.answer("⏸ 已暂停频道转发并清空在途队列。", parse_mode=ParseMode.HTML)

    @admin_router.message(~F.forward_origin, Command("set_source"))
    async def cmd_set_source(message: Message, command: CommandObject, bot: Bot) -> None:
        raw_arg = (command.args or "").strip()
        if not raw_arg:
            await message.answer(
                "用法：<code>/set_source &lt;频道ID|@用户名|链接&gt;</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        try:
            identifier = parse_chat_identifier(raw_arg)
            chat = await bot.get_chat(identifier)
        except ValueError as exc:
            await message.answer(f"❌ {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
            return
        except TelegramAPIError as exc:
            err_html = html.escape(str(exc))
            await message.answer(
                f"❌ 无法访问该频道，请确认 Bot 已加入并设为管理员：\n<code>{err_html}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        if _chat_type_str(chat) != "channel":
            await message.answer("❌ 源只能是频道，不能是群组。", parse_mode=ParseMode.HTML)
            return

        try:
            member = await _fetch_bot_member(bot, chat.id)
        except TelegramAPIError as exc:
            err_html = html.escape(str(exc))
            await message.answer(
                f"❌ 无法检查 Bot 频道权限，请确认已设为管理员：\n<code>{err_html}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        status = getattr(member, "status", None)
        if status not in {ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR}:
            await message.answer(
                "❌ 请先将 Bot 添加为该源频道的管理员。",
                parse_mode=ParseMode.HTML,
            )
            return

        old_source = store.state.source
        entry = ChatEntry(
            chat_id=chat.id,
            title=chat.title or "",
            username=chat.username,
            chat_type="channel",
        )
        try:
            await store.set_source(entry)
        except ValueError as exc:
            await message.answer(f"❌ {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
            return

        if old_source is not None and old_source.chat_id != entry.chat_id:
            await forwarder.clear_all_pending()

        await message.answer(
            f"✅ 源频道已设置为：{_format_chat_entry(entry)}",
            parse_mode=ParseMode.HTML,
        )

    @admin_router.message(~F.forward_origin, Command("add_target_channel", "add_target_chanel"))
    async def cmd_add_target_channel(message: Message, command: CommandObject, bot: Bot) -> None:
        raw_arg = (command.args or "").strip()
        if not raw_arg:
            await message.answer(
                "用法：<code>/add_target_channel &lt;频道ID|@用户名|链接&gt;</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        try:
            identifier = parse_chat_identifier(raw_arg)
            chat = await bot.get_chat(identifier)
        except ValueError as exc:
            await message.answer(f"❌ {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
            return
        except TelegramAPIError as exc:
            err_html = html.escape(str(exc))
            await message.answer(
                f"❌ 无法访问该频道，请确认 Bot 已设为管理员：\n<code>{err_html}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        if _chat_type_str(chat) != "channel":
            await message.answer(
                "❌ 该目标不是频道；如需添加群组，请使用 <code>/add_target_group</code>。",
                parse_mode=ParseMode.HTML,
            )
            return

        try:
            member = await _fetch_bot_member(bot, chat.id)
        except TelegramAPIError as exc:
            err_html = html.escape(str(exc))
            await message.answer(
                f"❌ 无法检查 Bot 频道权限，请确认已设为管理员：\n<code>{err_html}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        status = getattr(member, "status", None)
        can_post = getattr(member, "can_post_messages", None) is True
        if status != ChatMemberStatus.CREATOR and not (
            status == ChatMemberStatus.ADMINISTRATOR and can_post
        ):
            await message.answer(
                "❌ 请先将 Bot 设为该目标频道管理员并授予「发送消息」权限。",
                parse_mode=ParseMode.HTML,
            )
            return

        entry = ChatEntry(
            chat_id=chat.id,
            title=chat.title or "",
            username=chat.username,
            chat_type="channel",
        )
        try:
            await store.add_target(entry)
        except ValueError as exc:
            await message.answer(f"❌ {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
            return

        await message.answer(
            f"✅ 已添加目标频道：{_format_chat_entry(entry)}",
            parse_mode=ParseMode.HTML,
        )

    @admin_router.message(~F.forward_origin, Command("add_target_group"))
    async def cmd_add_target_group(message: Message, command: CommandObject, bot: Bot) -> None:
        raw_arg = (command.args or "").strip()
        if not raw_arg:
            await message.answer(
                "用法：<code>/add_target_group &lt;群组ID|@用户名|链接&gt;</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        try:
            identifier = parse_chat_identifier(raw_arg)
            chat = await bot.get_chat(identifier)
        except ValueError as exc:
            await message.answer(f"❌ {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
            return
        except TelegramAPIError as exc:
            err_html = html.escape(str(exc))
            await message.answer(
                f"❌ 无法访问该群组，请确认 Bot 已加入群组：\n<code>{err_html}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        chat_type = _chat_type_str(chat)
        if chat_type not in {"group", "supergroup"}:
            await message.answer(
                "❌ 该目标不是群组；如需添加频道，请使用 <code>/add_target_channel</code>。",
                parse_mode=ParseMode.HTML,
            )
            return

        try:
            member = await _fetch_bot_member(bot, chat.id)
        except TelegramAPIError as exc:
            err_html = html.escape(str(exc))
            await message.answer(
                f"❌ 无法检查 Bot 群组权限，请确认 Bot 已加入群组：\n<code>{err_html}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        status = getattr(member, "status", None)
        extra_note = ""
        if status in {ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR}:
            if getattr(chat, "is_forum", False):
                extra_note = "\n💡 提示：该群开启了话题模式，消息将默认发送到 General 话题。"
        elif status == ChatMemberStatus.MEMBER:
            perms = getattr(chat, "permissions", None)
            if perms is not None and getattr(perms, "can_send_messages", None) is False:
                await message.answer(
                    "❌ Bot 当前不是群管理员，且群组禁止普通成员发言。",
                    parse_mode=ParseMode.HTML,
                )
                return
            extra_note = _check_group_media_warning(perms)
        elif status == ChatMemberStatus.RESTRICTED:
            if not (
                getattr(member, "is_member", False)
                and getattr(member, "can_send_messages", False) is True
            ):
                await message.answer(
                    "❌ Bot 在该群组中被禁言或未加入群组，无法发送消息。",
                    parse_mode=ParseMode.HTML,
                )
                return
            extra_note = _check_group_media_warning(member)
        else:
            await message.answer(
                "❌ Bot 当前不在该群组中或已被移出。",
                parse_mode=ParseMode.HTML,
            )
            return

        entry = ChatEntry(
            chat_id=chat.id,
            title=chat.title or "",
            username=chat.username,
            chat_type=chat_type,
        )
        try:
            await store.add_target(entry)
        except ValueError as exc:
            await message.answer(f"❌ {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
            return

        await message.answer(
            f"✅ 已添加目标群组：{_format_chat_entry(entry)}{extra_note}",
            parse_mode=ParseMode.HTML,
        )

    @admin_router.message(~F.forward_origin, Command("del_target"))
    async def cmd_del_target(message: Message, command: CommandObject) -> None:
        raw_arg = (command.args or "").strip()
        if not raw_arg:
            await message.answer(
                "用法：<code>/del_target &lt;序号|ID|@用户名|链接&gt;</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        try:
            if ASCII_POS_INT_RE.fullmatch(raw_arg):
                removed = await store.remove_target(index=int(raw_arg))
            else:
                identifier = parse_chat_identifier(raw_arg)
                if isinstance(identifier, int):
                    removed = await store.remove_target(chat_id=identifier)
                else:
                    removed = await store.remove_target(username=identifier)
        except (ValueError, KeyError) as exc:
            detail = exc.args[0] if isinstance(exc, KeyError) and exc.args else str(exc)
            await message.answer(f"❌ {html.escape(str(detail))}", parse_mode=ParseMode.HTML)
            return

        await forwarder.remove_target_worker(removed.chat_id)
        await message.answer(
            f"🗑 已移除目标：{_format_chat_entry(removed)}",
            parse_mode=ParseMode.HTML,
        )

    # ============================================================
    # 转发消息查 ID 辅助
    # ============================================================
    @admin_router.message(F.forward_origin)
    async def on_forwarded_lookup(message: Message) -> None:
        if message.media_group_id:
            if message.media_group_id in seen_forward_groups:
                return
            seen_forward_groups[message.media_group_id] = None
            while len(seen_forward_groups) > 256:
                seen_forward_groups.popitem(last=False)

        origin = message.forward_origin
        if isinstance(origin, MessageOriginChannel):
            chat = origin.chat
            title = html.escape(chat.title or "未知频道")
            await message.answer(
                f"📣 <b>识别到频道：</b>{title}\n"
                f"ID：<code>{chat.id}</code>\n\n"
                f"设为源频道：<code>/set_source {chat.id}</code>\n"
                f"加为目标频道：<code>/add_target_channel {chat.id}</code>\n"
                "💡 请确认转发的是该频道原创帖（二次转发帖会取到更早原频道的 ID）。",
                parse_mode=ParseMode.HTML,
            )
            return

        if isinstance(origin, MessageOriginChat):
            chat = origin.sender_chat
            title = html.escape(chat.title or "未知群组")
            await message.answer(
                f"👥 <b>识别到群组：</b>{title}\n"
                f"ID：<code>{chat.id}</code>\n\n"
                f"加为目标群组：<code>/add_target_group {chat.id}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        await message.answer(
            "ℹ️ 检测到普通用户转发：Telegram 会隐藏普通群成员转发消息的群组 ID。\n"
            "如需添加私有超级群，请直接复制群内任意消息的 <code>t.me/c/...</code> 链接发给 "
            "<code>/add_target_group</code>。",
            parse_mode=ParseMode.HTML,
        )

    # ============================================================
    # 启动自检通知 & 停机优雅刷新
    # ============================================================
    async def on_startup(bot: Bot) -> None:
        for admin_id in config.admin_ids:
            try:
                await bot.set_my_commands(
                    commands=ADMIN_COMMANDS,
                    scope=BotCommandScopeChat(chat_id=admin_id),
                )
            except Exception as exc:
                logger.warning("注册管理员命令菜单失败 | admin_id=%d | err=%s", admin_id, exc)

        state = store.state
        source_info = _format_chat_entry(state.source) if state.source else "未设置"
        status_label = "运行中" if state.enabled else "已暂停"
        startup_text = (
            f"🚀 <b>机器人已启动 (v{BOT_VERSION})</b>\n"
            f"✅ 状态：{status_label}\n"
            f"📣 源频道：{source_info}\n"
            f"🎯 目标数：{len(state.targets)}"
        )
        await notify_admins(bot, config.admin_ids, startup_text)

    async def on_shutdown(bot: Bot) -> None:
        await forwarder.shutdown(timeout=10.0)

    dp.include_router(channel_router)
    dp.include_router(admin_router)
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)
    return dp


async def run() -> None:
    """应用主异步入口。"""
    config = load_config()
    configure_logging(config.log_level)

    store = StateStore(
        config.state_file,
        initial_source_id=config.initial_source_id,
        initial_target_ids=config.initial_target_ids,
    )
    store.ensure_writable()
    store.load()

    bot = create_bot(config)
    forwarder = Forwarder(
        bot=bot,
        store=store,
        admin_ids=config.admin_ids,
        media_group_wait=config.media_group_wait,
        max_retries=config.max_retries,
    )
    dp = build_dispatcher(config, store, forwarder)

    logger.info("机器人启动中 (v%s)...", BOT_VERSION)
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot, allowed_updates=["channel_post", "message"])
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(run())
