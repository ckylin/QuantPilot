"""鉴权与 CORS 收紧的契约测试。

鉴权默认关闭以保持离线 demo/测试可用；开启后除 health 外全站强制 Bearer。
CORS 不再默认 "*"：显式白名单 + 本机任意端口放行；显式 "*" 时关掉凭证。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.core.config import Settings, settings


@pytest.fixture()
def auth_settings(monkeypatch: pytest.MonkeyPatch):
    """在模块级单例 settings 上临时开关鉴权，用完还原。"""
    monkeypatch.setattr(settings, "auth_enabled", False)
    monkeypatch.setattr(settings, "auth_token", "")
    return settings


@pytest.fixture(autouse=True)
def _isolate_cors(monkeypatch: pytest.MonkeyPatch):
    """测试不受真实 .env 里 CORS 值影响，一律从安全默认起步。"""
    monkeypatch.setattr(
        settings, "cors_origins", "http://localhost:8000,http://127.0.0.1:8000"
    )
    monkeypatch.setattr(settings, "cors_allow_localhost", True)


def test_defaults_are_secure():
    s = Settings(_env_file=None)
    assert s.auth_enabled is False
    assert s.auth_token == ""
    assert "*" not in s.cors_origins.split(",")
    assert s.cors_allow_localhost is True


def test_auth_off_allows_anonymous(auth_settings):
    client = TestClient(create_app())
    assert client.get("/api/v1/health").status_code == 200
    assert client.get("/api/v1/models").status_code == 200


def test_auth_on_missing_token_is_401(auth_settings):
    auth_settings.auth_enabled = True
    auth_settings.auth_token = "s3cret-token"
    r = TestClient(create_app()).get("/api/v1/models")
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert r.json()["detail"] == "缺少或无效的 Bearer Token"


def test_auth_on_wrong_token_is_401(auth_settings):
    auth_settings.auth_enabled = True
    auth_settings.auth_token = "s3cret-token"
    r = TestClient(create_app()).get(
        "/api/v1/models", headers={"Authorization": "Bearer wrong"}
    )
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"


def test_auth_on_valid_token_passes(auth_settings):
    auth_settings.auth_enabled = True
    auth_settings.auth_token = "s3cret-token"
    r = TestClient(create_app()).get(
        "/api/v1/models", headers={"Authorization": "Bearer s3cret-token"}
    )
    assert r.status_code == 200


def test_auth_on_health_is_exempt(auth_settings):
    """探活接口必须匿名可达，否则网关会把服务判为不健康。"""
    auth_settings.auth_enabled = True
    auth_settings.auth_token = "s3cret-token"
    r = TestClient(create_app()).get("/api/v1/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_auth_enabled_without_token_fails_closed(auth_settings):
    """开了鉴权却没配 token 是部署错误，必须拒绝而不是放行空凭证。"""
    auth_settings.auth_enabled = True
    auth_settings.auth_token = ""
    client = TestClient(create_app())
    assert client.get("/api/v1/models").status_code == 401
    assert client.get(
        "/api/v1/models", headers={"Authorization": "Bearer "}
    ).status_code == 401
    assert client.get("/api/v1/health").status_code == 200


# ---- CORS ----

def test_cors_default_allows_localhost_preflight(monkeypatch):
    r = TestClient(create_app()).options(
        "/api/v1/models",
        headers={
            "Origin": "http://127.0.0.1:8766",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "http://127.0.0.1:8766"
    assert r.headers["access-control-allow-credentials"] == "true"


def test_cors_rejects_foreign_origin(monkeypatch):
    r = TestClient(create_app()).options(
        "/api/v1/models",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert r.status_code == 400
    assert "access-control-allow-origin" not in r.headers


def test_cors_explicit_origins_override_localhost(monkeypatch):
    monkeypatch.setattr(settings, "cors_origins", "https://app.example.com")
    monkeypatch.setattr(settings, "cors_allow_localhost", False)
    client = TestClient(create_app())
    ok = client.options(
        "/api/v1/models",
        headers={
            "Origin": "https://app.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert ok.status_code == 200
    assert ok.headers["access-control-allow-origin"] == "https://app.example.com"
    bad = client.options(
        "/api/v1/models",
        headers={
            "Origin": "http://127.0.0.1:8766",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert bad.status_code == 400


def test_cors_wildcard_disables_credentials(monkeypatch):
    monkeypatch.setattr(settings, "cors_origins", "*")
    r = TestClient(create_app()).options(
        "/api/v1/models",
        headers={
            "Origin": "https://any.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") == "*"
    assert "access-control-allow-credentials" not in r.headers
