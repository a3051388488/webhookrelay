"""结构化日志。

本地开发用可读的单行文本；生产用 JSON，方便被 Loki / ELK 直接解析。

每条日志都能带上 request_id —— API 进程用中间件塞进 ContextVar，
worker 进程则把 event_id / delivery_id 显式写进 extra。
"""

import json
import logging
import sys
from contextvars import ContextVar
from datetime import datetime, timezone

# 一次请求的追踪 id，贯穿 接收 -> 落库 -> 投递
request_id_var: ContextVar[str] = ContextVar("request_id", default="")

# 会被自动带进日志的额外字段
EXTRA_FIELDS = ("event_id", "delivery_id", "attempt", "status_code", "duration_ms", "worker_id")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }

        request_id = getattr(record, "request_id", "") or request_id_var.get()
        if request_id:
            payload["request_id"] = request_id

        for field in EXTRA_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value

        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)

        return json.dumps(payload, ensure_ascii=False)


def setup_logging(level: int = logging.INFO, json_format: bool = False) -> None:
    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stdout)
    if json_format:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(name)s %(message)s")
        )
    root.addHandler(handler)

    # uvicorn 的访问日志自带格式，交给它自己的配置，避免重复
    logging.getLogger("uvicorn.access").propagate = False
