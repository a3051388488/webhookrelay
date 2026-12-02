"""SSRF 防护的行为约定。

默认必须拒绝内网地址；只有显式打开 ALLOW_PRIVATE_DESTINATIONS 才放行。
这个测试是防止有人「顺手」把开关默认改成 true。
"""

import dataclasses

from tests.helpers import create_source


def test_localhost_destination_rejected_by_default(client):
    create_source(client, "stripe")

    response = client.post(
        "/api/sources/stripe/destinations", json={"url": "http://127.0.0.1:9000/hook"}
    )

    assert response.status_code == 400
    assert "private" in response.json()["detail"] or "localhost" in response.json()["detail"]


def test_private_ip_destination_rejected_by_default(client):
    create_source(client, "stripe")

    response = client.post(
        "/api/sources/stripe/destinations", json={"url": "http://10.0.0.5/hook"}
    )

    assert response.status_code == 400


def test_public_destination_accepted(client):
    create_source(client, "stripe")

    response = client.post(
        "/api/sources/stripe/destinations", json={"url": "https://example.com/hook"}
    )

    assert response.status_code == 201


def test_private_destination_allowed_when_dev_flag_on(application, client):
    create_source(client, "stripe")
    application.state.settings = dataclasses.replace(
        application.state.settings, allow_private_destinations=True
    )

    response = client.post(
        "/api/sources/stripe/destinations", json={"url": "http://127.0.0.1:9000/hook"}
    )

    assert response.status_code == 201


def test_scheme_check_survives_dev_flag(application, client):
    """即使开了开发开关，也只允许 http(s)，不能是 file:// 之类。"""
    create_source(client, "stripe")
    application.state.settings = dataclasses.replace(
        application.state.settings, allow_private_destinations=True
    )

    response = client.post(
        "/api/sources/stripe/destinations", json={"url": "file:///etc/passwd"}
    )

    assert response.status_code == 400
