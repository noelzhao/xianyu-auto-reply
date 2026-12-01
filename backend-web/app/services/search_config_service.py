"""搜索账号配置服务。

配置存在 `xy_user_settings`（key=`search_account_config`），按用户隔离：
不新增表结构，也不改动 `xy_accounts`。

配置作用：
1. `account_ids`：只允许这些账号参与搜索（专用搜索号白名单）。空数组 = 不限制（沿用旧行为）。
2. 节奏参数（`batch_size` / `interval_seconds` / `batch_cooldown_minutes`）：由分析师侧读取，
   网关不强制，但会随接口回显，便于 UI 与采集脚本保持一致。
3. `daily_quota_per_account`：单账号日请求上限，当前用于 UI 提示与后续配额校验。

白名单的关键语义：**配了名单就只用名单里的账号，名单里的账号都不可用时返回 42001，
绝不回退到回复账号**。这是「搜索与回复隔离」的硬保证。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from common.models.user_setting import UserSetting

CONFIG_KEY = "search_account_config"

DEFAULT_CONFIG: dict[str, Any] = {
    "account_ids": [],
    "batch_size": 200,
    "interval_seconds": 5,
    "batch_cooldown_minutes": 25,
    "daily_quota_per_account": 350,
    "night_window": "22:00-03:00",
    "updated_at": None,
}

# 字段 -> (下限, 上限)，越界按区间夹紧，避免前端传入异常值把采集侧节奏打乱
INT_LIMITS: dict[str, tuple[int, int]] = {
    "batch_size": (1, 200),
    "interval_seconds": (1, 120),
    "batch_cooldown_minutes": (0, 240),
    "daily_quota_per_account": (1, 5000),
}


def normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """
    把前端提交的配置收敛到已知字段并夹紧范围。

    Args:
        raw: 前端提交的原始配置，允许缺字段或类型不规范。
    Returns:
        完整配置字典（含 `updated_at`）。
    """
    payload = raw or {}
    config: dict[str, Any] = dict(DEFAULT_CONFIG)

    account_ids = payload.get("account_ids") or []
    if isinstance(account_ids, str):
        account_ids = account_ids.split(",")
    config["account_ids"] = sorted(
        {str(item).strip() for item in account_ids if str(item).strip()}
    )

    for field, (low, high) in INT_LIMITS.items():
        try:
            number = int(payload.get(field, DEFAULT_CONFIG[field]))
        except (TypeError, ValueError):
            number = int(DEFAULT_CONFIG[field])
        config[field] = max(low, min(high, number))

    window = str(payload.get("night_window") or DEFAULT_CONFIG["night_window"]).strip()
    config["night_window"] = window or str(DEFAULT_CONFIG["night_window"])
    config["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    return config


async def load_config(session: AsyncSession, owner_id: int) -> dict[str, Any]:
    """
    读取用户搜索配置，未配置时返回默认值。

    Args:
        session: 数据库会话。
        owner_id: 用户 ID。
    Returns:
        配置字典；`updated_at` 为空表示从未保存过。
    """
    row = (
        await session.execute(
            select(UserSetting)
            .where(UserSetting.user_id == owner_id, UserSetting.key == CONFIG_KEY)
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return dict(DEFAULT_CONFIG)

    try:
        stored = json.loads(row.value or "{}")
    except (TypeError, ValueError):
        stored = {}
    config = dict(DEFAULT_CONFIG)
    if isinstance(stored, dict):
        config.update({key: stored[key] for key in stored if key in config})
    return config


async def save_config(
    session: AsyncSession, owner_id: int, raw: dict[str, Any] | None
) -> dict[str, Any]:
    """
    保存用户搜索配置（存在则更新，不存在则新增）。

    Args:
        session: 数据库会话。
        owner_id: 用户 ID。
        raw: 前端提交的原始配置。
    Returns:
        规范化后实际保存的配置。
    """
    config = normalize_config(raw)
    value = json.dumps(config, ensure_ascii=False)

    row = (
        await session.execute(
            select(UserSetting)
            .where(UserSetting.user_id == owner_id, UserSetting.key == CONFIG_KEY)
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        session.add(
            UserSetting(
                user_id=owner_id,
                key=CONFIG_KEY,
                value=value,
                description="稀缺券分析：专用搜索账号白名单与采集节奏",
            )
        )
    else:
        row.value = value
    await session.commit()
    return config


async def load_config_account_ids(
    session: AsyncSession, owner_id: int | None
) -> list[str]:
    """
    取白名单账号 ID，供搜索网关过滤账号池。

    Args:
        session: 数据库会话。
        owner_id: 用户 ID；None 表示不按用户隔离（内部批量场景），直接返回空列表。
    Returns:
        白名单账号 ID 列表；空列表表示不限制。
    """
    if owner_id is None:
        return []
    config = await load_config(session, owner_id)
    return [str(item) for item in (config.get("account_ids") or [])]


__all__ = [
    "CONFIG_KEY",
    "DEFAULT_CONFIG",
    "INT_LIMITS",
    "load_config",
    "load_config_account_ids",
    "normalize_config",
    "save_config",
]
