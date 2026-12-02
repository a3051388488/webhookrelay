"""管理接口的鉴权。

设计取舍：
  * 用固定 API Key（X-API-Key），不做用户体系——这个服务的调用方是运维/内部系统，
    不需要登录态。
  * 支持配置多个 key，目的是**可轮换**：先加新 key，通知调用方切换，
    观察旧 key 流量归零后再删掉旧 key。这是生产环境换密钥的标准做法。
  * API_KEYS 为空时不校验，但只在开发环境允许；生产环境启动时会警告并拒绝。
"""

import hmac
from typing import Annotated

from fastapi import Header, HTTPException, Request

API_KEY_HEADER = "X-API-Key"


def require_api_key(
    request: Request,
    x_api_key: Annotated[str | None, Header(alias=API_KEY_HEADER)] = None,
) -> None:
    settings = request.app.state.settings

    if not settings.api_keys:
        # 没配置 = 开发模式，任何请求放行
        return

    if x_api_key:
        # 用 compare_digest 而不是 == ：避免时序侧信道
        for key in settings.api_keys:
            if hmac.compare_digest(x_api_key, key):
                return

    raise HTTPException(
        status_code=401,
        detail="invalid or missing X-API-Key",
        headers={"WWW-Authenticate": "ApiKey"},
    )
