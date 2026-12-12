"""环境变量加载与校验。"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})


@dataclass(frozen=True, slots=True)
class Config:
    """应用运行配置。"""

    bot_token: str
    admin_ids: tuple[int, ...]
    state_file: Path = Path("./data/state.json")
    media_group_wait: float = 1.5
    max_retries: int = 3
    log_level: str = "INFO"
    initial_source_id: int | None = None
    initial_target_ids: tuple[int, ...] = ()


def _parse_positive_ids(raw: str, var_name: str) -> tuple[int, ...]:
    items = [part.strip() for part in raw.split(",") if part.strip()]
    if not items:
        raise ValueError(f"{var_name} 不能为空")

    seen: set[int] = set()
    result: list[int] = []
    for item in items:
        try:
            value = int(item)
        except ValueError as exc:
            raise ValueError(f"{var_name} 包含无效整数: {item}") from exc
        if value <= 0:
            raise ValueError(f"{var_name} 必须为正整数用户 ID: {item}")
        if value not in seen:
            seen.add(value)
            result.append(value)
    return tuple(result)


def _parse_optional_chat_id(raw: str, var_name: str) -> int | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        value = int(cleaned)
    except ValueError as exc:
        raise ValueError(f"{var_name} 必须为整数 ID: {cleaned}") from exc
    if value >= 0:
        raise ValueError(f"{var_name} 必须为负数频道/群组 ID: {cleaned}")
    return value


def _parse_optional_chat_ids(raw: str, var_name: str) -> tuple[int, ...]:
    cleaned = raw.strip()
    if not cleaned:
        return ()

    seen: set[int] = set()
    result: list[int] = []
    for part in cleaned.split(","):
        item = part.strip()
        if not item:
            continue
        chat_id = _parse_optional_chat_id(item, var_name)
        if chat_id is not None and chat_id not in seen:
            seen.add(chat_id)
            result.append(chat_id)
    return tuple(result)


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """加载并校验运行配置；传入 env 时不读取 .env 文件。"""
    if env is None:
        load_dotenv(override=False)
        source_env: Mapping[str, str] = os.environ
    else:
        source_env = env

    bot_token = source_env.get("BOT_TOKEN", "").strip()
    if not bot_token or ":" not in bot_token or any(ch.isspace() for ch in bot_token):
        raise ValueError("BOT_TOKEN 未配置或格式无效")

    raw_admins = source_env.get("ADMIN_IDS", "").strip()
    admin_var = "ADMIN_IDS"
    if not raw_admins:
        raw_admins = source_env.get("ADMIN_ID", "").strip()
        admin_var = "ADMIN_ID"
    if not raw_admins:
        raise ValueError("请在环境变量中配置 ADMIN_IDS（或 ADMIN_ID）")
    admin_ids = _parse_positive_ids(raw_admins, admin_var)

    raw_state_file = source_env.get("STATE_FILE", "").strip() or "./data/state.json"
    state_file = Path(raw_state_file)

    raw_wait = source_env.get("MEDIA_GROUP_WAIT", "").strip() or "1.5"
    try:
        media_group_wait = float(raw_wait)
    except ValueError as exc:
        raise ValueError(f"MEDIA_GROUP_WAIT 必须为数字: {raw_wait}") from exc
    if not math.isfinite(media_group_wait) or media_group_wait < 0:
        raise ValueError(f"MEDIA_GROUP_WAIT 必须为有限非负数: {raw_wait}")

    raw_retries = source_env.get("MAX_RETRIES", "").strip() or "3"
    try:
        max_retries = int(raw_retries)
    except ValueError as exc:
        raise ValueError(f"MAX_RETRIES 必须为整数: {raw_retries}") from exc
    if max_retries < 0:
        raise ValueError(f"MAX_RETRIES 不能为负数: {raw_retries}")

    log_level = (source_env.get("LOG_LEVEL", "").strip() or "INFO").upper()
    if log_level not in VALID_LOG_LEVELS:
        raise ValueError(f"LOG_LEVEL 无效: {log_level}")

    raw_source = source_env.get("SOURCE_CHAT_ID", "").strip()
    source_var = "SOURCE_CHAT_ID"
    if not raw_source:
        raw_source = source_env.get("SOURCE_GROUP_ID", "").strip()
        source_var = "SOURCE_GROUP_ID"
    initial_source_id = _parse_optional_chat_id(raw_source, source_var)

    raw_targets = source_env.get("TARGET_CHAT_IDS", "").strip()
    target_var = "TARGET_CHAT_IDS"
    if not raw_targets:
        raw_targets = source_env.get("TARGET_GROUP_ID", "").strip()
        target_var = "TARGET_GROUP_ID"
    initial_target_ids = _parse_optional_chat_ids(raw_targets, target_var)

    return Config(
        bot_token=bot_token,
        admin_ids=admin_ids,
        state_file=state_file,
        media_group_wait=media_group_wait,
        max_retries=max_retries,
        log_level=log_level,
        initial_source_id=initial_source_id,
        initial_target_ids=initial_target_ids,
    )
