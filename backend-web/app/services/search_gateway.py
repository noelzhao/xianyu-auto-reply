"""
公开搜索网关

功能：
1. 从账号池取出可用账号（status=active 且 Cookie 非空），按冷却状态过滤。
2. 逐个账号尝试 mtop 搜索，成功即返回；触发风控的账号加入冷却后换下一个账号。
3. 把 resultList 解析成稳定结构，供外部调用方（分析师服务）直接消费。

设计约束：
- 只读：只调用搜索接口，不写商品、订单、消息。
- 不走远程过风控：外部批处理按关键词批量调用，不消耗按次计费的求解配额，触发风控即换号。
- 账号与 Cookie 的轮换状态由进程内 account_cooldown_manager 统一维护，与监控采集共用一套冷却。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from common.models.xy_account import XYAccount
from common.services.account_cooldown import (
    DEFAULT_COOLDOWN_SECONDS,
    account_cooldown_manager,
)
from common.services.search_account_rotation import (
    rotate_accounts,
    rotation_enabled,
)
from common.services.xianyu_search_client import XianyuSearchClient, parse_search_item
from common.utils.time_utils import get_beijing_now_naive

# 排序口径：default 为综合排序（不传 sortField），new 上新技术，price_drop 降价
SORT_MAP: dict[str, tuple[str, str]] = {
    "default": ("", ""),
    "new": ("create", "desc"),
    "price_drop": ("reduce", "desc"),
}

ROWS_PER_PAGE_MAX = 30

# 业务错误码（与《闲鱼消息回复与搜索能力服务化方案》§4.6 对齐）
CODE_NO_ACCOUNT = 42001
CODE_ALL_COOLING = 42002
CODE_RISK_CONTROL = 42003
CODE_ACCOUNT_INVALID = 42004
CODE_INTERNAL = 42006


class SearchGatewayError(RuntimeError):
    """搜索网关业务异常，路由层转换为统一业务响应。"""

    def __init__(
        self, code: int, message: str, retry_after: Optional[int] = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after = retry_after


async def load_search_accounts(
    session: AsyncSession,
    owner_id: Optional[int] = None,
) -> list[XYAccount]:
    """
    读取可用于搜索的账号。

    Args:
        session: 数据库会话。
        owner_id: 限定账号归属用户；None 表示不限定（内部批量场景）。
    Returns:
        status=active 且 Cookie 非空的账号列表，按 account_id 排序。
    """
    stmt = select(XYAccount).where(XYAccount.status == "active")
    if owner_id is not None:
        stmt = stmt.where(XYAccount.owner_id == owner_id)
    stmt = stmt.order_by(XYAccount.account_id)
    accounts = list((await session.execute(stmt)).scalars().all())
    available = [account for account in accounts if (account.cookie or "").strip()]

    # 账号隔离：搜索只使用「专用搜索号」，**绝不回退到自动回复账号**，
    # 避免搜索风控牵连回复登录态。取号优先级：
    #   1) xy_user_settings.search_account_config.account_ids —— 显式白名单（兼容旧配置）
    #   2) xy_accounts.metadata.search_only == true —— /accounts 页面标记的「仅搜索」账号
    # 两者都没配置时返回空池（路由层给 42001 并提示去 /accounts 标记），不再默认放开全部 active 账号。
    if owner_id is not None:
        whitelist: list[str] = []
        try:
            from app.services.search_config_service import load_config_account_ids

            whitelist = await load_config_account_ids(session, owner_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"【搜索网关】读取搜索账号白名单失败，改用「仅搜索」标记: {exc}"
            )

        if whitelist:
            allowed = set(whitelist)
            available = [
                account for account in available if account.account_id in allowed
            ]
            logger.info(
                f"【搜索网关】按白名单过滤搜索账号: 名单={sorted(allowed)}，"
                f"可用={[a.account_id for a in available]}"
            )
        else:
            marked = [
                account
                for account in available
                if bool((account.metadata_json or {}).get("search_only"))
            ]
            logger.info(
                f"【搜索网关】按「仅搜索」标记选号: active={[a.account_id for a in available]}，"
                f"仅搜索={[a.account_id for a in marked]}"
            )
            available = marked

    return available


async def search_once(
    session: AsyncSession,
    *,
    keyword: str,
    page: int = 1,
    rows_per_page: int = 30,
    sort: str = "default",
    price_min: Optional[float] = None,
    price_max: Optional[float] = None,
    publish_days: Optional[int] = None,
    personal_only: bool = True,
    owner_id: Optional[int] = None,
) -> dict[str, Any]:
    """
    单页搜索，内部完成选号、冷却过滤、失败换号与结果解析。

    Args:
        session: 数据库会话。
        keyword: 搜索关键词（品牌名）。
        page: 页码，从 1 开始。
        rows_per_page: 每页条数，接口上限 30。
        sort: 排序口径，见 SORT_MAP。
        price_min / price_max: 价格区间过滤，None 表示不限。
        publish_days: 仅看最近 N 天上新，None 表示不限。
        personal_only: 是否只搜个人闲置（quickFilter:filterPersonal）。判定竞争强度时应关闭。
        owner_id: 限定账号归属用户。
    Returns:
        {
          "keyword", "page", "items": [解析后的商品], "total": 返回条数,
          "has_next_page": bool, "account_id": 实际使用的账号,
          "fetched_at": 北京时间 ISO 字符串
        }
    Raises:
        SearchGatewayError: 无可用账号、全部冷却、全部风控或全部失败。
    """
    if rows_per_page > ROWS_PER_PAGE_MAX:
        rows_per_page = ROWS_PER_PAGE_MAX
    sort_field, sort_value = SORT_MAP.get(sort, SORT_MAP["default"])

    accounts = await load_search_accounts(session, owner_id)
    if not accounts:
        raise SearchGatewayError(
            CODE_NO_ACCOUNT,
            "无可用搜索账号：请先在 /accounts 页面把专用搜索号标记为「仅搜索」"
            "（该账号需为启用状态且 Cookie 有效）",
        )

    all_ids = [account.account_id for account in accounts]
    available_ids = set(account_cooldown_manager.filter_available(all_ids))
    cooling_accounts = [
        account for account in accounts if account.account_id not in available_ids
    ]
    candidates = [
        account for account in accounts if account.account_id in available_ids
    ]
    # 按天轮换（D9 口径②）：同一天固定一个首选号，跨天换号；
    # 首选号冷却/风控时按轮换后的顺序试下一个号，主备语义保留。
    rotated = rotation_enabled()
    if rotated:
        candidates = rotate_accounts(candidates, enabled=True)
        logger.info(
            f"【搜索网关】按天轮换选号: 顺序={[a.account_id for a in candidates]}"
            "（关闭用环境变量 XY_SEARCH_ROTATION=off）"
        )
    if not candidates:
        retry_after = DEFAULT_COOLDOWN_SECONDS
        raise SearchGatewayError(
            CODE_ALL_COOLING,
            f"全部 {len(accounts)} 个账号处于风控冷却期，请 {retry_after // 60} 分钟后重试",
            retry_after=retry_after,
        )

    errors: list[str] = []
    risk_hit = False
    invalid_hit = False

    for account in candidates:
        client = XianyuSearchClient(
            account.account_id,
            account.cookie,
            owner_id=account.owner_id,
        )
        result = await client.search(
            keyword=keyword,
            page_number=page,
            sort_field=sort_field,
            sort_value=sort_value,
            rows_per_page=rows_per_page,
            price_min=price_min,
            price_max=price_max,
            publish_days=publish_days,
            personal_only=personal_only,
        )
        # 令牌可能已刷新：回写数据库，避免同账号后续调用重复刷新
        if client.cookies_str and client.cookies_str != account.cookie:
            account.cookie = client.cookies_str
            try:
                session.add(account)
                await session.commit()
            except Exception as exc:  # noqa: BLE001
                await session.rollback()
                logger.warning(
                    f"【搜索网关】账号 {account.account_id} Cookie 回写失败: {exc}"
                )

        if result.get("success"):
            items = [
                parsed
                for parsed in (
                    parse_search_item(entry) for entry in result.get("items", [])
                )
                if parsed
            ]
            logger.info(
                f"【搜索网关】keyword={keyword} page={page} 账号={account.account_id} "
                f"返回{len(items)}条 has_next={result.get('has_next_page')}"
            )
            return {
                "keyword": keyword,
                "page": page,
                "items": items,
                "total": len(items),
                "has_next_page": bool(result.get("has_next_page")),
                "account_id": account.account_id,
                "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "cooldown_skipped": len(cooling_accounts),
            }

        error_msg = result.get("error") or "搜索失败"
        errors.append(f"{account.account_id}:{error_msg}")

        # 风控判定必须优先于 account_invalid：
        # FAIL_SYS_USER_VALIDATE / RGV587 / punish 同时会被客户端标记为 account_invalid，
        # 若先走 invalid 分支就漏掉了冷却，实测会把同一批账号连续打 55 次（2026-12-01）。
        if account_cooldown_manager.is_risk_control_error(error_msg):
            risk_hit = True
            account_cooldown_manager.add(account.account_id)
            logger.warning(
                f"【搜索网关】账号 {account.account_id} 触发风控（{error_msg}），"
                f"加入冷却 {DEFAULT_COOLDOWN_SECONDS // 60} 分钟，换下一个账号"
            )
            continue
        if result.get("account_invalid"):
            invalid_hit = True
            # 登录态失效同样加入冷却，避免把失效账号当「可用」反复重试
            account_cooldown_manager.add(account.account_id)
            logger.warning(
                f"【搜索网关】账号 {account.account_id} 登录态失效（{error_msg}），"
                f"加入冷却 {DEFAULT_COOLDOWN_SECONDS // 60} 分钟"
            )
            continue
        logger.warning(
            f"【搜索网关】账号 {account.account_id} 搜索失败: {error_msg}，换下一个账号"
        )

    detail = "; ".join(errors[:3])
    if risk_hit:
        raise SearchGatewayError(
            CODE_RISK_CONTROL,
            f"全部候选账号均触发风控，已加入冷却；明细 {detail}",
            retry_after=DEFAULT_COOLDOWN_SECONDS,
        )
    if invalid_hit:
        raise SearchGatewayError(
            CODE_ACCOUNT_INVALID, f"候选账号登录态失效；明细 {detail}"
        )
    raise SearchGatewayError(CODE_INTERNAL, f"搜索调用失败；明细 {detail}")


def now_text() -> str:
    """当前北京时间的可读文本，供日志与响应复用。"""
    return get_beijing_now_naive().isoformat(timespec="seconds")


__all__ = [
    "CODE_ACCOUNT_INVALID",
    "CODE_ALL_COOLING",
    "CODE_INTERNAL",
    "CODE_NO_ACCOUNT",
    "CODE_RISK_CONTROL",
    "ROWS_PER_PAGE_MAX",
    "SORT_MAP",
    "SearchGatewayError",
    "load_search_accounts",
    "now_text",
    "search_once",
]
