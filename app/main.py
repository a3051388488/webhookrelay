"""应用工厂。

create_app(database_url=...) 让测试可以指定临时库，不影响默认配置。
"""

import logging
import uuid

from fastapi import FastAPI, HTTPException, Response
from sqlalchemy import text

from app import api_admin, api_ingest, db, metrics
from app.config import load_settings
from app.logging_setup import request_id_var, setup_logging
from app.ratelimit import SlidingWindowLimiter

logger = logging.getLogger(__name__)

_logging_configured = False


def create_app(database_url: str | None = None) -> FastAPI:
    global _logging_configured
    settings = load_settings()

    if not _logging_configured:
        setup_logging(json_format=settings.log_json)
        _logging_configured = True

    if settings.is_production and not settings.api_keys:
        # 生产环境裸奔是不可接受的，启动时就把话说清楚
        logger.error("生产环境未配置 API_KEYS，管理接口将拒绝所有请求")

    app = FastAPI(
        title="Webhook Relay",
        version="0.2.0",
        description="接收 Webhook、验签、幂等去重、带重试地转发到多个下游。",
        # 生产环境默认不暴露接口文档：它等于给攻击者一份说明书
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url="/redoc" if settings.docs_enabled else None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
    )
    app.state.settings = settings
    # 每个来源的接收限流（0 = 不限）
    app.state.limiter = SlidingWindowLimiter(settings.ingest_rate_limit_per_minute)

    db.configure(database_url or settings.database_url)
    if settings.auto_create_schema:
        db.create_all()

    @app.middleware("http")
    async def attach_request_id(request, call_next):
        request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex[:12]
        token = request_id_var.set(request_id)
        try:
            response = await call_next(request)
        finally:
            request_id_var.reset(token)
        response.headers["X-Request-Id"] = request_id
        return response

    app.include_router(api_ingest.router)
    app.include_router(api_admin.router)

    @app.get("/healthz", tags=["ops"])
    def healthz() -> dict:
        """存活探针：只证明进程还在，不碰数据库，必须秒回。"""
        return {"status": "ok"}

    @app.get("/readyz", tags=["ops"])
    def readyz() -> dict:
        """就绪探针：数据库连不上就别接流量。"""
        try:
            with db.session_scope() as session:
                session.execute(text("SELECT 1"))
        except Exception as exc:  # noqa: BLE001
            logger.exception("就绪检查失败")
            raise HTTPException(status_code=503, detail="database unavailable") from exc
        return {"status": "ready"}

    if settings.enable_metrics:

        @app.get("/metrics", tags=["ops"], include_in_schema=False)
        def metrics_endpoint() -> Response:
            payload, media_type = metrics.render_metrics()
            return Response(content=payload, media_type=media_type)

    return app


app = create_app()
