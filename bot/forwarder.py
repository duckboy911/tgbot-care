"""频道消息过滤、相册保序聚合与多目标并发搬运引擎。"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import Message

from bot.store import StateStore

logger = logging.getLogger("tgbot_care.forwarder")

COPYABLE_CONTENT_TYPES = frozenset(
    {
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
        "poll",
        "dice",
        "location",
        "venue",
        "contact",
    }
)

MARKUP_ERROR_KEYWORDS = (
    "reply_markup",
    "button",
    "inline keyboard",
    "keyboard",
)


def _content_type_str(message: Message) -> str:
    raw = getattr(message, "content_type", "")
    if hasattr(raw, "value"):
        return str(raw.value).lower()
    return str(raw).lower()


def is_copyable_post(message: Message) -> tuple[bool, str]:
    """判断频道消息是否可安全匿名复制。"""
    content_type = _content_type_str(message)
    if content_type not in COPYABLE_CONTENT_TYPES:
        return False, f"unsupported:{content_type or 'unknown'}"

    if content_type == "poll":
        poll = getattr(message, "poll", None)
        if poll is not None and getattr(poll, "type", None) == "quiz":
            option_ids = getattr(poll, "correct_option_ids", None)
            option_id = getattr(poll, "correct_option_id", None)
            if not option_ids and option_id is None:
                return False, "quiz_without_answer"

    return True, content_type


def _is_markup_bad_request(exc: TelegramBadRequest) -> bool:
    text = str(exc).lower()
    return any(keyword in text for keyword in MARKUP_ERROR_KEYWORDS)


async def notify_admins(bot: Bot, admin_ids: tuple[int, ...], html_text: str) -> None:
    """逐个向管理员发送 HTML 通知，单人失败互不影响。"""
    for admin_id in admin_ids:
        try:
            await bot.send_message(
                chat_id=admin_id,
                text=html_text,
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            logger.exception("向管理员发送通知失败 | admin_id=%d", admin_id)


@dataclass(slots=True)
class PendingBatch:
    """待派发的消息批次（单条消息或聚合中的相册）。"""

    source_chat_id: int
    message_ids: list[int] = field(default_factory=list)
    media_group_id: str | None = None
    reply_markup: Any = None
    ready: bool = False
    timer_task: asyncio.Task[None] | None = None


@dataclass(frozen=True, slots=True)
class CopyJob:
    """发往单个目标队列的复制任务。"""

    source_chat_id: int
    message_ids: tuple[int, ...]
    reply_markup: Any = None
    generation: int = 0


class Forwarder:
    """源频道到多目标频道/群组的无痕搬运引擎。"""

    def __init__(
        self,
        bot: Bot,
        store: StateStore,
        admin_ids: tuple[int, ...],
        *,
        media_group_wait: float = 1.5,
        max_retries: int = 3,
        alert_cooldown: float = 300.0,
    ) -> None:
        self._bot = bot
        self._store = store
        self._admin_ids = admin_ids
        self._media_group_wait = media_group_wait
        self._max_retries = max_retries
        self._alert_cooldown = alert_cooldown

        self._pending: deque[PendingBatch] = deque()
        self._media_groups: dict[tuple[int, str], PendingBatch] = {}
        self._workers: dict[int, tuple[asyncio.Queue[CopyJob | None], asyncio.Task[None]]] = {}
        self._alert_timestamps: dict[int, float] = {}
        self._generation = 0
        self._accepting = True

    def enqueue(self, message: Message) -> bool:
        """同步入队源频道消息，严格保持 update_id FIFO 顺序。"""
        if not self._accepting:
            return False

        state = self._store.state
        if not state.enabled or state.source is None or message.chat.id != state.source.chat_id:
            return False
        if not state.targets:
            return False

        copyable, reason = is_copyable_post(message)
        if not copyable:
            logger.debug(
                "跳过不可复制消息 | message_id=%d | reason=%s",
                message.message_id,
                reason,
            )
            return False

        source_chat_id = message.chat.id
        media_group_id = message.media_group_id

        if media_group_id:
            key = (source_chat_id, media_group_id)
            batch = self._media_groups.get(key)
            if batch is None:
                batch = PendingBatch(
                    source_chat_id=source_chat_id,
                    message_ids=[message.message_id],
                    media_group_id=media_group_id,
                    reply_markup=message.reply_markup,
                    ready=False,
                )
                self._media_groups[key] = batch
                self._pending.append(batch)
                batch.timer_task = asyncio.create_task(self._wait_media_group(key, batch))
            else:
                batch.message_ids.append(message.message_id)
            logger.info(
                "收到相册消息 | media_group_id=%s | message_id=%d",
                media_group_id,
                message.message_id,
            )
            return True

        batch = PendingBatch(
            source_chat_id=source_chat_id,
            message_ids=[message.message_id],
            reply_markup=message.reply_markup,
            ready=True,
        )
        self._pending.append(batch)
        self._drain_ready_batches()
        return True

    async def _wait_media_group(self, key: tuple[int, str], batch: PendingBatch) -> None:
        try:
            await asyncio.sleep(self._media_group_wait)
        except asyncio.CancelledError:
            return

        if self._media_groups.get(key) is batch:
            self._media_groups.pop(key, None)
        batch.timer_task = None
        batch.ready = True
        self._drain_ready_batches()

    def _drain_ready_batches(self) -> None:
        while self._pending and self._pending[0].ready:
            batch = self._pending.popleft()
            self._fanout_batch(batch)

    def _fanout_batch(self, batch: PendingBatch) -> None:
        state = self._store.state
        if (
            not state.enabled
            or state.source is None
            or state.source.chat_id != batch.source_chat_id
        ):
            return

        unique_ids = tuple(sorted(set(batch.message_ids)))
        if not unique_ids:
            return

        job = CopyJob(
            source_chat_id=batch.source_chat_id,
            message_ids=unique_ids,
            reply_markup=batch.reply_markup if len(unique_ids) == 1 else None,
            generation=self._generation,
        )
        for target in state.targets:
            queue = self._ensure_worker(target.chat_id)
            queue.put_nowait(job)

    def _ensure_worker(self, target_chat_id: int) -> asyncio.Queue[CopyJob | None]:
        existing = self._workers.get(target_chat_id)
        if existing is not None:
            queue, task = existing
            if not task.done():
                return queue

        queue = asyncio.Queue()
        task = asyncio.create_task(self._worker_loop(target_chat_id, queue))
        self._workers[target_chat_id] = (queue, task)
        return queue

    async def _worker_loop(
        self,
        target_chat_id: int,
        queue: asyncio.Queue[CopyJob | None],
    ) -> None:
        while True:
            job = await queue.get()
            try:
                if job is None:
                    return
                if job.generation != self._generation:
                    continue
                await self._deliver_job(target_chat_id, job)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("目标 Worker 发生未预期异常 | target=%d", target_chat_id)
            finally:
                queue.task_done()

    def _is_job_still_active(self, target_chat_id: int, job: CopyJob) -> bool:
        if job.generation != self._generation:
            return False
        state = self._store.state
        if not state.enabled or state.source is None or state.source.chat_id != job.source_chat_id:
            return False
        return any(target.chat_id == target_chat_id for target in state.targets)

    async def _deliver_job(self, target_chat_id: int, job: CopyJob) -> None:
        current_markup = job.reply_markup
        retries_used = 0

        while True:
            if not self._is_job_still_active(target_chat_id, job):
                return

            try:
                if len(job.message_ids) == 1:
                    await self._bot.copy_message(
                        chat_id=target_chat_id,
                        from_chat_id=job.source_chat_id,
                        message_id=job.message_ids[0],
                        reply_markup=current_markup,
                    )
                    logger.info(
                        "单条搬运成功 | target=%d | message_id=%d",
                        target_chat_id,
                        job.message_ids[0],
                    )
                else:
                    for start in range(0, len(job.message_ids), 100):
                        chunk = list(job.message_ids[start : start + 100])
                        await self._bot.copy_messages(
                            chat_id=target_chat_id,
                            from_chat_id=job.source_chat_id,
                            message_ids=chunk,
                        )
                    logger.info(
                        "相册搬运成功 | target=%d | 共 %d 条消息",
                        target_chat_id,
                        len(job.message_ids),
                    )
                return
            except TelegramRetryAfter as exc:
                if retries_used >= self._max_retries:
                    logger.error(
                        "搬运重试耗尽 | target=%d | message_ids=%s | retries=%d",
                        target_chat_id,
                        job.message_ids,
                        self._max_retries,
                    )
                    await self._notify_target_failure(
                        target_chat_id,
                        f"触发频率限制，重试 {self._max_retries} 次后仍失败：{exc}",
                    )
                    return

                retries_used += 1
                wait_seconds = float(exc.retry_after) + 0.5
                logger.warning(
                    "搬运触发频率限制 | target=%d | 等待 %.1f 秒后重试 (%d/%d)",
                    target_chat_id,
                    wait_seconds,
                    retries_used,
                    self._max_retries,
                )
                await asyncio.sleep(wait_seconds)
            except TelegramBadRequest as exc:
                if (
                    len(job.message_ids) == 1
                    and current_markup is not None
                    and _is_markup_bad_request(exc)
                ):
                    logger.warning(
                        "按钮无法复制，降级为无按钮重发 | target=%d | message_id=%d | err=%s",
                        target_chat_id,
                        job.message_ids[0],
                        exc,
                    )
                    current_markup = None
                    continue

                logger.error(
                    "搬运失败 (BadRequest) | target=%d | message_ids=%s | err=%s",
                    target_chat_id,
                    job.message_ids,
                    exc,
                )
                await self._notify_target_failure(target_chat_id, str(exc))
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception(
                    "搬运失败 | target=%d | message_ids=%s",
                    target_chat_id,
                    job.message_ids,
                )
                await self._notify_target_failure(target_chat_id, str(exc))
                return

    async def _notify_target_failure(self, target_chat_id: int, reason: str) -> None:
        now = time.monotonic()
        last_sent = self._alert_timestamps.get(target_chat_id)
        if last_sent is not None and (now - last_sent) < self._alert_cooldown:
            return
        self._alert_timestamps[target_chat_id] = now

        target_label = str(target_chat_id)
        for target in self._store.state.targets:
            if target.chat_id == target_chat_id and target.title:
                target_label = f"{target.title} ({target_chat_id})"
                break

        safe_target = html.escape(target_label)
        safe_reason = html.escape(reason[:300])
        text = (
            "⚠️ <b>搬运失败提醒</b>\n"
            f"目标：<code>{safe_target}</code>\n"
            f"原因：<code>{safe_reason}</code>"
        )
        await notify_admins(self._bot, self._admin_ids, text)

    async def clear_all_pending(self) -> None:
        """清空所有在途相册缓冲并取消全部活跃目标 Worker（打断限流睡眠）。"""
        self._generation += 1

        timer_tasks: list[asyncio.Task[None]] = []
        for batch in self._pending:
            if batch.timer_task is not None and not batch.timer_task.done():
                batch.timer_task.cancel()
                timer_tasks.append(batch.timer_task)
        self._pending.clear()
        self._media_groups.clear()

        worker_tasks: list[asyncio.Task[None]] = []
        for _, task in self._workers.values():
            if not task.done():
                task.cancel()
                worker_tasks.append(task)
        self._workers.clear()

        all_tasks = timer_tasks + worker_tasks
        if all_tasks:
            await asyncio.gather(*all_tasks, return_exceptions=True)

    async def remove_target_worker(self, target_chat_id: int) -> None:
        """停止并移除指定目标的 Worker 及告警冷却记录。"""
        self._alert_timestamps.pop(target_chat_id, None)
        worker = self._workers.pop(target_chat_id, None)
        if worker is None:
            return
        _, task = worker
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def shutdown(self, timeout: float = 10.0) -> None:
        """停机优雅刷新：立即刷出在途相册，并在超时上限内排空目标队列。"""
        self._accepting = False

        timer_tasks: list[asyncio.Task[None]] = []
        for batch in self._pending:
            if batch.timer_task is not None and not batch.timer_task.done():
                batch.timer_task.cancel()
                timer_tasks.append(batch.timer_task)
            batch.timer_task = None
            batch.ready = True
        self._media_groups.clear()
        if timer_tasks:
            await asyncio.gather(*timer_tasks, return_exceptions=True)

        self._drain_ready_batches()

        workers = list(self._workers.values())
        tasks: list[asyncio.Task[None]] = []
        for queue, task in workers:
            if not task.done():
                queue.put_nowait(None)
                tasks.append(task)

        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=timeout)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        self._workers.clear()
