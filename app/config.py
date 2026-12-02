"""运行时配置：全部从环境变量读取，方便本地跑和 Docker 部署共用一套代码。"""

import os
from dataclasses import dataclass


def _int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def _float(name: str, default: float) -> float:
    return float(os.getenv(name, str(default)))


def _bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _str_list(name: str) -> tuple[str, ...]:
    raw = os.getenv(name, "")
    return tuple(item.strip() for item in raw.split(",") if item.strip())


@dataclass(frozen=True)
class Settings:
    database_url: str
    replay_tolerance_seconds: int
    max_body_bytes: int
    http_timeout_seconds: float
    max_attempts: int
    backoff_base_seconds: float
    backoff_cap_seconds: float
    poll_interval_seconds: float
    user_agent: str
    # 仅本地开发用：允许把转发目标指向 127.0.0.1 / 内网。
    # 生产环境必须保持关闭，否则任何能调管理接口的人都能拿你当跳板打内网。
    allow_private_destinations: bool
    # 管理接口的 API Key（逗号分隔）。为空表示不校验——只适合本地开发。
    api_keys: tuple[str, ...]
    # worker 认领一条任务后，多久没结果就认为它挂了，把任务打回去重投。
    # 必须明显大于 HTTP 超时，否则会把正常投递误判成僵死。
    lease_seconds: int
    # development / production：生产环境会关掉 /docs 等调试入口
    environment: str
    enable_metrics: bool
    # 死信数量超过这个值就打 ERROR 日志（真实项目应该接告警通道）
    dead_letter_alert_threshold: int
    log_json: bool
    # 本地/测试自动建表。生产关掉，改用 `alembic upgrade head`，
    # 否则 create_all 会掩盖迁移漏掉的情况。
    auto_create_schema: bool
    # 每个来源每分钟最多接收多少条 webhook。0 = 不限流。
    ingest_rate_limit_per_minute: int

    @property
    def is_production(self) -> bool:
        return self.environment.strip().lower() in {"production", "prod"}

    @property
    def docs_enabled(self) -> bool:
        # 生产环境默认不暴露接口文档
        return not self.is_production


def load_settings() -> Settings:
    return Settings(
        database_url=os.getenv("DATABASE_URL", "sqlite:///./relay.db"),
        # 签名时间戳允许的偏差，用来挡重放攻击
        replay_tolerance_seconds=_int("REPLAY_TOLERANCE_SECONDS", 300),
        max_body_bytes=_int("MAX_BODY_BYTES", 1_048_576),
        http_timeout_seconds=_float("HTTP_TIMEOUT_SECONDS", 10.0),
        # 一条投递最多尝试几次，超过进死信
        max_attempts=_int("MAX_ATTEMPTS", 8),
        backoff_base_seconds=_float("BACKOFF_BASE_SECONDS", 2.0),
        backoff_cap_seconds=_float("BACKOFF_CAP_SECONDS", 3600.0),
        poll_interval_seconds=_float("POLL_INTERVAL_SECONDS", 1.0),
        user_agent=os.getenv("USER_AGENT", "webhook-relay/0.1"),
        allow_private_destinations=_bool("ALLOW_PRIVATE_DESTINATIONS", False),
        api_keys=_str_list("API_KEYS"),
        lease_seconds=_int("LEASE_SECONDS", 300),
        environment=os.getenv("ENVIRONMENT", "development"),
        enable_metrics=_bool("ENABLE_METRICS", True),
        dead_letter_alert_threshold=_int("DEAD_LETTER_ALERT_THRESHOLD", 10),
        log_json=_bool("LOG_JSON", False),
        auto_create_schema=_bool("AUTO_CREATE_SCHEMA", True),
        ingest_rate_limit_per_minute=_int("INGEST_RATE_LIMIT_PER_MINUTE", 0),
    )
