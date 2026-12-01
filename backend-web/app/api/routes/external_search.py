"""
公开商品搜索接口

功能：
1. 通过分销秘钥鉴权，按关键词执行单页 mtop 搜索，不需要系统登录态。
2. 内部走账号池网关（search_gateway），自动选号、冷却过滤、风控换号。
3. 面向 service-to-service 调用（分析师服务），返回解析后的商品列表。

与 /search/items（Playwright 版）的区别：
- 本接口走 mtop 直连，亚秒级返回，适合批量关键词；Playwright 版用于人工检索。
- 本接口只返回单页结果，不翻页；调用方按 has_next_page 自行决定是否请求第 2 页。
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db_session
from app.api.routes.external_api_route import ExternalApiRoute
from app.api.routes.external_shared import (
    ExternalApiResponse,
    external_error,
    validate_secret_key,
)
from app.services.search_gateway import (
    SearchGatewayError,
    load_search_accounts,
    search_once,
)
from common.models.user import User

router = APIRouter(
    prefix="/external/search",
    tags=["公开商品搜索"],
    route_class=ExternalApiRoute,
)


class ExternalSearchRequest(BaseModel):
    """公开搜索请求。"""

    secret_key: str = Field(
        ..., max_length=128, description="个人设置-分销管理中的分销秘钥"
    )
    keyword: str = Field(
        ..., min_length=1, max_length=100, description="搜索关键词，通常为品牌名"
    )
    page: int = Field(default=1, ge=1, le=50, description="页码，从 1 开始")
    rows_per_page: int = Field(
        default=30, ge=1, le=100, description="每页条数，接口上限 30"
    )
    sort: str = Field(
        default="default", pattern="^(default|new|price_drop)$", description="排序口径"
    )
    price_min: Optional[float] = Field(
        default=None, ge=0, description="价格下限，None 表示不限"
    )
    price_max: Optional[float] = Field(
        default=None, ge=0, description="价格上限，None 表示不限"
    )
    publish_days: Optional[int] = Field(
        default=None, ge=1, le=365, description="仅看最近 N 天上新"
    )
    personal_only: bool = Field(
        default=True,
        description="是否只搜个人闲置（quickFilter:filterPersonal）。判定竞争强度时应传 false",
    )


async def _resolve_owner_id(session: AsyncSession, secret_key: str) -> Optional[int]:
    """按分销秘钥定位所属用户 ID，秘钥不存在时返回 None。"""
    return (
        await session.execute(
            select(User.id).where(User.secret_key == secret_key.strip()).limit(1)
        )
    ).scalar_one_or_none()


@router.post("", response_model=ExternalApiResponse)
async def external_search(
    request: ExternalSearchRequest,
    session: AsyncSession = Depends(get_db_session),
) -> ExternalApiResponse:
    """
    公开搜索单页商品。

    Args:
        request: 分销秘钥、关键词与可选过滤条件。
        session: 数据库会话。
    Returns:
        统一业务响应，data 内含 items、total、has_next_page、account_id、fetched_at。
    """
    secret_key, error = validate_secret_key(request.secret_key)
    if error:
        return error

    owner_id = await _resolve_owner_id(session, secret_key)
    if owner_id is None:
        return external_error(40003, "秘钥无效")

    accounts = await load_search_accounts(session, owner_id)
    if not accounts:
        return external_error(
            42001,
            "无可用搜索账号：请先在 /accounts 页面把专用搜索号标记为「仅搜索」"
            "（该账号需为启用状态且 Cookie 有效）",
        )

    try:
        result = await search_once(
            session,
            keyword=request.keyword.strip(),
            page=request.page,
            rows_per_page=request.rows_per_page,
            sort=request.sort,
            price_min=request.price_min,
            price_max=request.price_max,
            publish_days=request.publish_days,
            personal_only=request.personal_only,
            owner_id=owner_id,
        )
    except SearchGatewayError as exc:
        logger.warning(
            f"公开搜索失败: keyword={request.keyword}, code={exc.code}, message={exc.message}"
        )
        error_response = external_error(exc.code, exc.message)
        if exc.retry_after:
            error_response.data = {"retry_after": exc.retry_after}
        return error_response
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"公开搜索异常: keyword={request.keyword}, error={exc}")
        return external_error(42006, "搜索服务内部错误，请稍后重试")

    return ExternalApiResponse(success=True, code=0, message="搜索成功", data=result)


__all__ = ["router"]
