"""公开搜索账号配置接口。

功能：
1. `POST /external/search-config/read`：读取当前用户的搜索账号白名单与采集节奏。
2. `POST /external/search-config/write`：保存配置（白名单 + 节奏参数）。

设计说明：
- 与其它公开接口一致，用分销秘钥鉴权，HTTP 恒 200，业务状态放在 `code`。
- 只读写 `xy_user_settings` 里的一条配置，不触碰 `xy_accounts`；账号本身仍由扫码登录产生。
- 前端可以双击打开的本地 HTML 调用（本机 file:// → 127.0.0.1:8089，后端 CORS=* 已允许）。
"""

from __future__ import annotations

from typing import Any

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
from app.services.search_config_service import (
    load_config,
    normalize_config,
    save_config,
)
from common.models.user import User

router = APIRouter(
    prefix="/external/search-config",
    tags=["公开搜索配置"],
    route_class=ExternalApiRoute,
)


class ConfigReadRequest(BaseModel):
    """读取配置请求。"""

    secret_key: str = Field(
        ..., max_length=128, description="个人设置-分销管理中的分销秘钥"
    )


class ConfigWriteRequest(ConfigReadRequest):
    """写入配置请求。"""

    config: dict[str, Any] = Field(default_factory=dict, description="白名单与采集节奏")


async def _resolve_owner_id(session: AsyncSession, secret_key: str) -> int | None:
    """按分销秘钥定位所属用户 ID。"""
    return (
        await session.execute(
            select(User.id).where(User.secret_key == secret_key.strip()).limit(1)
        )
    ).scalar_one_or_none()


@router.post("/read", response_model=ExternalApiResponse)
async def read_search_config(
    request: ConfigReadRequest,
    session: AsyncSession = Depends(get_db_session),
) -> ExternalApiResponse:
    """
    读取搜索账号配置。

    Args:
        request: 含分销秘钥的请求体。
        session: 数据库会话。
    Returns:
        统一响应，data 内含 config 与 is_default（从未保存过为 True）。
    """
    secret_key, error = validate_secret_key(request.secret_key)
    if error:
        return error

    owner_id = await _resolve_owner_id(session, secret_key)
    if owner_id is None:
        return external_error(40003, "秘钥无效")

    try:
        config = await load_config(session, owner_id)
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"读取搜索账号配置失败: {exc}")
        return external_error(42006, "读取配置失败，请稍后重试")

    return ExternalApiResponse(
        success=True,
        code=0,
        message="读取成功",
        data={"config": config, "is_default": config.get("updated_at") is None},
    )


@router.post("/write", response_model=ExternalApiResponse)
async def write_search_config(
    request: ConfigWriteRequest,
    session: AsyncSession = Depends(get_db_session),
) -> ExternalApiResponse:
    """
    保存搜索账号配置。

    Args:
        request: 含分销秘钥与配置的请求体。
        session: 数据库会话。
    Returns:
        统一响应，data.config 为规范化后实际保存的内容。
    """
    secret_key, error = validate_secret_key(request.secret_key)
    if error:
        return error

    owner_id = await _resolve_owner_id(session, secret_key)
    if owner_id is None:
        return external_error(40003, "秘钥无效")

    if not isinstance(request.config, dict):
        return external_error(40008, "config 必须是对象")

    try:
        config = await save_config(session, owner_id, request.config)
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"保存搜索账号配置失败: {exc}")
        return external_error(42006, "保存配置失败，请稍后重试")

    logger.info(
        f"搜索账号配置已更新: owner_id={owner_id}, "
        f"account_ids={config.get('account_ids')}, batch_size={config.get('batch_size')}"
    )
    return ExternalApiResponse(
        success=True,
        code=0,
        message="保存成功",
        data={"config": normalize_config(config)},
    )


__all__ = ["router"]
