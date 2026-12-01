"""搜索账号按时段轮换（D9 口径②：按天轮换）。

背景：`load_search_accounts` 按 `account_id` 排序返回，`search_once` 顺序遍历，
稳态流量全部压在排序靠前的账号上（2026-12-01 实测 6/6 落在 `2221119500321`），
第二个专用号只在第一个进冷却时才顶上——单号仍承担主力，先撞验证态。

口径：**同一天固定一个号，跨天换号**。
- 同一批采集（同一天、几十到上百次搜索）走同一个账号，结果集口径一致（方案 §13 R4）；
- 两个专用号按天分摊请求量，单号日请求量减半；
- 冷却/风控语义不变：首选号不可用时，按轮换后的顺序试下一个号。

本模块保持纯函数，不依赖 DB 与日志，便于单测。
关闭开关：环境变量 `XY_SEARCH_ROTATION=off|0|false` → 恢复「排序后顺序遍历」。
"""

from __future__ import annotations

import os
from datetime import date, datetime
from typing import Any, Sequence

ROTATION_ENV = "XY_SEARCH_ROTATION"
_FALSY = {"off", "0", "false", "no", "disable", "disabled"}


def rotation_enabled(raw: str | None = None) -> bool:
    """读开关：默认开启，显式关闭值才返回 False。"""
    value = (raw if raw is not None else os.getenv(ROTATION_ENV, "")).strip().lower()
    return value not in _FALSY


def _day_of(day: Any = None) -> date:
    """把 date / datetime / None 统一成日期；None 取本地当天。"""
    if isinstance(day, datetime):
        return day.date()
    if isinstance(day, date):
        return day
    return date.today()


def rotation_offset(day: Any, size: int) -> int:
    """当日轮换起点：用日期序数取模，保证「同一天固定、跨天移动一位」。

    Args:
        day: 日期（date/datetime）；None 表示今天。
        size: 候选账号数。
    Returns:
        起点下标；size <= 1 时恒为 0。
    """
    if size <= 1:
        return 0
    return _day_of(day).toordinal() % size


def rotate_accounts(
    accounts: Sequence[Any],
    *,
    day: Any = None,
    enabled: bool = True,
) -> list[Any]:
    """按当天偏移重排候选账号，首位即当日首选号。

    Args:
        accounts: 已按固定规则（account_id）排序的账号列表。
        day: 日期；None 用今天。
        enabled: False 时原样返回（保留主备语义）。
    Returns:
        新列表（不修改入参）。空列表/单账号直接返回副本。
    """
    ordered = list(accounts)
    if not enabled or len(ordered) <= 1:
        return ordered
    offset = rotation_offset(day, len(ordered))
    return ordered[offset:] + ordered[:offset]


__all__ = [
    "ROTATION_ENV",
    "rotate_accounts",
    "rotation_enabled",
    "rotation_offset",
]
