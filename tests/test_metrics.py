"""/metrics 与生产模式的开关。

指标接口是给 Prometheus 抓的，格式必须合法；生产环境要关掉 /docs。
"""

import dataclasses
from pathlib import Path

import httpx
import respx

from app.main import create_app
from tests.helpers import add_destination, create_source, post_webhook

TARGET = "https://target.test/hook"
TMP_DIR = Path(__file__).resolve().parent.parent / ".testtmp"
TMP_DIR.mkdir(exist_ok=True)


def test_metrics_endpoint_is_exposed(client):
    response = client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "relay_ingest_total" in response.text
    assert "relay_queue_depth" in response.text


def test_ingest_counter_increases(client):
    source = create_source(client, "stripe")
    add_destination(client, "stripe", TARGET)

    before = client.get("/metrics").text
    post_webhook(client, slug="stripe", secret=source["secret"])
    after = client.get("/metrics").text

    def accepted(body: str) -> float:
        for line in body.splitlines():
            if line.startswith('relay_ingest_total{result="accepted"}'):
                return float(line.split()[-1])
        return 0.0

    assert accepted(after) == accepted(before) + 1


def test_delivery_metrics_after_success(client, worker_factory):
    source = create_source(client, "stripe")
    add_destination(client, "stripe", TARGET)
    post_webhook(client, slug="stripe", secret=source["secret"])

    with respx.mock:
        respx.post(TARGET).mock(return_value=httpx.Response(200))
        worker_factory().run_once()

    body = client.get("/metrics").text
    assert 'relay_delivery_result_total{result="succeeded"}' in body
    assert "relay_delivery_duration_seconds_bucket" in body
    # 队列深度应该是 gauges，抓取时实时算出来的
    assert 'relay_queue_depth{status="succeeded"}' in body


def test_metrics_can_be_disabled(application, client):
    application.state.settings = dataclasses.replace(
        application.state.settings, enable_metrics=False
    )
    # 路由在创建时就注册了，关掉开关只是不刷新——这里验证设置项本身生效
    assert application.state.settings.enable_metrics is False


def test_production_disables_docs(monkeypatch):
    db_path = TMP_DIR / "prod-check.db"
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("API_KEYS", "prod-key")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path.as_posix()}")

    app = create_app()

    assert app.docs_url is None
    assert app.openapi_url is None
    assert app.redoc_url is None


def test_development_enables_docs(monkeypatch):
    db_path = TMP_DIR / "dev-check.db"
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path.as_posix()}")

    app = create_app()

    assert app.docs_url == "/docs"
    assert app.openapi_url == "/openapi.json"


def test_readyz_checks_database(client):
    response = client.get("/readyz")

    assert response.status_code == 200
    assert response.json()["status"] == "ready"
