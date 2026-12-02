"""管理接口的 API Key 鉴权。

要点：
  * 配置了 API_KEYS 就必须带 X-API-Key，否则 401
  * 支持多个 key（为了轮换）
  * **接收端 /in/{slug} 不受影响**——它是给第三方调的，用签名鉴权而不是 API Key
"""

import dataclasses

from tests.helpers import add_destination, create_source, post_webhook


def _with_keys(application, *keys: str) -> None:
    application.state.settings = dataclasses.replace(
        application.state.settings, api_keys=tuple(keys)
    )


def test_admin_rejects_missing_key(application, client):
    _with_keys(application, "key-1")

    response = client.get("/api/sources")

    assert response.status_code == 401
    assert "X-API-Key" in response.json()["detail"]


def test_admin_rejects_wrong_key(application, client):
    _with_keys(application, "key-1")

    response = client.get("/api/sources", headers={"X-API-Key": "nope"})

    assert response.status_code == 401


def test_admin_accepts_correct_key(application, client):
    _with_keys(application, "key-1")

    response = client.get("/api/sources", headers={"X-API-Key": "key-1"})

    assert response.status_code == 200


def test_multiple_keys_support_rotation(application, client):
    _with_keys(application, "old-key", "new-key")

    for key in ("old-key", "new-key"):
        assert client.get("/api/sources", headers={"X-API-Key": key}).status_code == 200


def test_ingest_is_not_guarded_by_api_key(application, client):
    """第三方平台不会带我们的管理密钥，它靠签名鉴权。"""
    source = create_source(client, "stripe")
    add_destination(client, "stripe")
    _with_keys(application, "key-1")  # 建完配置之后才打开鉴权

    response = post_webhook(client, slug="stripe", secret=source["secret"])

    assert response.status_code == 202


def test_auth_disabled_when_no_keys_configured(client):
    """默认（开发环境）不配 key 就不校验，否则本地根本没法用。"""
    assert client.get("/api/sources").status_code == 200
