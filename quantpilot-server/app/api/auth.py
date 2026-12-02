"""可选 Bearer Token 鉴权 —— 默认关闭，开启即全站强制。

设计取舍：
  * 默认关闭（``QP_AUTH_ENABLED=false``）：离线 demo、H5 本地预览、端到端测试
    都不该被登录挡住；鉴权是部署决策，不是本地开发的默认负担。
  * 开启后：除 health 探针（供容器/网关/K8s 探活）外，所有 ``/api/v1/*``
    都要求 ``Authorization: Bearer <QP_AUTH_TOKEN>``。
  * 常量时间比较（hmac.compare_digest），避免按响应耗时逐字节猜 token。
  * 缺 token / token 错误统一 401，并带 ``WWW-Authenticate: Bearer``，
    让客户端和 OpenAPI 文档都能识别这是 Bearer 鉴权。

token 只从环境变量注入（``QP_AUTH_TOKEN``），绝不写进代码或文档。
"""

from __future__ import annotations

import hmac
import logging

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import settings

logger = logging.getLogger(__name__)

# auto_error=False：让缺失凭证走我们自己的 401（带 WWW-Authenticate），
# 而不是 HTTPBearer 默认那句 "Not authenticated"，语义更清楚。
_bearer = HTTPBearer(auto_error=False)


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="缺少或无效的 Bearer Token",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def require_auth(
    request: Request,
    credential: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> None:
    """全局依赖：鉴权关闭时放行；开启时校验 Bearer token。

    health 探针豁免 —— 否则 K8s/网关拿不到 token 会把服务判为不健康。
    """
    if not settings.auth_enabled:
        return
    if request.url.path.endswith("/health"):
        return
    # Fail closed：开了鉴权却没配 token 是部署错误。此时任何凭证都不该通过，
    # 否则 `Authorization: Bearer `（空串）会因 compare_digest("", "") 而放行。
    if not settings.auth_token:
        logger.error("QP_AUTH_ENABLED=true 但未配置 QP_AUTH_TOKEN，拒绝所有非探针请求")
        raise _unauthorized()
    if credential is None or not hmac.compare_digest(
        credential.credentials, settings.auth_token
    ):
        raise _unauthorized()
