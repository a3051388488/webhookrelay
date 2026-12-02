"""测试夹具。

刻意不用 pytest 的 tmp_path：它的底层实现依赖 tempfile，在这个环境里
不可用（会在部分沙箱下创建出不可访问的目录）。自己管一个 .testtmp 目录更稳。
"""

import os
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TMP_ROOT = ROOT / ".testtmp"
TMP_ROOT.mkdir(parents=True, exist_ok=True)

# 必须在 import app.main 之前设置：模块级 app = create_app() 会立刻建库
os.environ["DATABASE_URL"] = f"sqlite:///{(TMP_ROOT / 'bootstrap.db').as_posix()}"

from fastapi.testclient import TestClient  # noqa: E402

from app import db as db_module  # noqa: E402
from app.main import create_app  # noqa: E402


@pytest.fixture()
def application():
    db_file = TMP_ROOT / f"test-{uuid.uuid4().hex}.db"
    app = create_app(f"sqlite:///{db_file.as_posix()}")
    try:
        yield app
    finally:
        db_module.get_engine().dispose()
        db_file.unlink(missing_ok=True)


@pytest.fixture()
def client(application):
    with TestClient(application) as test_client:
        yield test_client


@pytest.fixture()
def worker_factory():
    import dataclasses

    import httpx

    from app.config import load_settings
    from app.worker import DeliveryWorker

    clients: list[httpx.Client] = []

    def make(**overrides):
        settings = dataclasses.replace(load_settings(), **overrides)
        http_client = httpx.Client()
        clients.append(http_client)
        return DeliveryWorker(settings=settings, client=http_client)

    yield make

    for http_client in clients:
        http_client.close()
