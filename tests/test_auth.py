from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.auth import COOKIE_NAME, reset_auth_state
from app.logbuf import append_log
from app.main import create_app
from app.settings import LEGACY_DEFAULT_ADMIN_KEY, get_admin_key


def test_admin_key_generation_and_legacy_default_interception(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """7.4 / B-06：未设置或等于旧默认值时自动生成 32 字节随机密钥并保存到 data/.admin_key。"""
    monkeypatch.setenv("ADMIN_SECRET_KEY", LEGACY_DEFAULT_ADMIN_KEY)
    generated = get_admin_key()
    assert generated != LEGACY_DEFAULT_ADMIN_KEY
    assert len(generated) >= 32

    key_file = isolated_data_dir / ".admin_key"
    assert key_file.is_file()
    assert key_file.read_text(encoding="utf-8").strip() == generated


def test_wrong_key_login_rejected(client: TestClient, admin_key: str) -> None:
    """T-09 / B-01：错误密钥或空密钥登录返回 401，不下发 Cookie。"""
    resp_wrong = client.post("/api/admin/login", json={"key": admin_key + "-wrong"})
    assert resp_wrong.status_code == 401
    assert COOKIE_NAME not in resp_wrong.cookies

    resp_empty = client.post("/api/admin/login", json={"key": ""})
    assert resp_empty.status_code == 401
    assert COOKIE_NAME not in resp_empty.cookies


def test_login_cookie_attributes_and_session_renewal(
    isolated_data_dir: Path,
    admin_key: str,
) -> None:
    """T-09 / SEC-02 / SEC-03：HTTP 与 HTTPS 下 Cookie 属性正确，访问 /session 自动续期，支持 X-Admin-Key。"""
    app = create_app(enable_background_workers=False)

    with TestClient(app, base_url="http://testserver") as http_client:
        login_resp = http_client.post("/api/admin/login", json={"key": admin_key})
        assert login_resp.status_code == 200
        set_cookie_hdr = login_resp.headers.get("set-cookie", "").lower()
        assert "httponly" in set_cookie_hdr
        assert "samesite=strict" in set_cookie_hdr
        assert "max-age=34560000" in set_cookie_hdr
        assert "secure" not in set_cookie_hdr

        session_resp = http_client.get("/api/admin/session")
        assert session_resp.status_code == 200
        assert session_resp.json()["authenticated"] is True
        assert COOKIE_NAME in session_resp.headers.get("set-cookie", "")

    with TestClient(app, base_url="https://testserver") as https_client:
        login_https = https_client.post("/api/admin/login", json={"key": admin_key})
        assert login_https.status_code == 200
        assert "secure" in login_https.headers.get("set-cookie", "").lower()

    # SEC-01：脚本使用 X-Admin-Key 请求头鉴权
    with TestClient(app) as header_client:
        hdr_resp = header_client.get("/api/admin/settings", headers={"X-Admin-Key": admin_key})
        assert hdr_resp.status_code == 200


def test_tampered_cookie_rejected(admin_client: TestClient) -> None:
    """T-09：Cookie 被篡改（签名、时间戳、版本号、格式损坏）均返回 401。"""
    valid_token = admin_client.cookies.get(COOKIE_NAME)
    assert valid_token is not None
    version, issued_at, sig = valid_token.split(".")

    flipped_char = "0" if sig[-1] != "0" else "1"
    tampered_tokens = [
        f"{version}.{issued_at}.{sig[:-1]}{flipped_char}",
        f"{version}.{int(issued_at) + 1}.{sig}",
        f"v2.{issued_at}.{sig}",
        "invalid-cookie-value",
        "",
    ]

    app = create_app(enable_background_workers=False)
    for bad_token in tampered_tokens:
        with TestClient(app) as c:
            if bad_token:
                c.cookies.set(COOKIE_NAME, bad_token)
            resp = c.get("/api/admin/session")
            assert resp.status_code == 401, f"篡改 token 未被拦截: {bad_token}"


def test_logout_and_logout_all_invalidation(isolated_data_dir: Path, admin_key: str) -> None:
    """T-09 / SEC-04：logout 只清当前会话；logout-all 轮换 secret 使所有旧 Cookie 立即失效。"""
    app = create_app(enable_background_workers=False)

    with TestClient(app) as client_a, TestClient(app) as client_b:
        r_a = client_a.post("/api/admin/login", json={"key": admin_key})
        r_b = client_b.post("/api/admin/login", json={"key": admin_key})
        assert r_a.status_code == 200
        assert r_b.status_code == 200
        saved_cookie_b = client_b.cookies.get(COOKIE_NAME)
        assert saved_cookie_b is not None

        # 单设备 logout：client_a 退出后 client_b 仍有效
        out_resp = client_a.post("/api/admin/logout")
        assert out_resp.status_code == 200
        assert client_a.get("/api/admin/session").status_code == 401
        assert client_b.get("/api/admin/session").status_code == 200

        # 重新登录 client_a 后执行 logout-all：之前保存的 saved_cookie_b 即使重放也失效
        assert client_a.post("/api/admin/login", json={"key": admin_key}).status_code == 200
        saved_cookie_a = client_a.cookies.get(COOKIE_NAME)
        assert saved_cookie_a is not None

        out_all = client_a.post("/api/admin/logout-all")
        assert out_all.status_code == 200

        with TestClient(app) as replay_client:
            replay_client.cookies.set(COOKIE_NAME, saved_cookie_b)
            assert replay_client.get("/api/admin/session").status_code == 401
            replay_client.cookies.set(COOKIE_NAME, saved_cookie_a)
            assert replay_client.get("/api/admin/session").status_code == 401


def test_admin_key_rotation_invalidates_old_cookies(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-09 / SEC-04：管理密钥变化后（重启或重新校验），旧 Cookie 立即失效。"""
    monkeypatch.setenv("ADMIN_SECRET_KEY", "old-admin-secret-key-11111")
    app1 = create_app(enable_background_workers=False)
    with TestClient(app1) as c1:
        login_resp = c1.post("/api/admin/login", json={"key": "old-admin-secret-key-11111"})
        assert login_resp.status_code == 200
        old_cookie = c1.cookies.get(COOKIE_NAME)
        assert old_cookie is not None
        assert c1.get("/api/admin/session").status_code == 200

    # 模拟修改管理密钥并重启应用
    monkeypatch.setenv("ADMIN_SECRET_KEY", "new-admin-secret-key-22222")
    reset_auth_state()
    app2 = create_app(enable_background_workers=False)
    with TestClient(app2) as c2:
        c2.cookies.set(COOKIE_NAME, old_cookie)
        assert c2.get("/api/admin/session").status_code == 401
        assert c2.get("/api/admin/settings").status_code == 401


def test_public_endpoints_do_not_expose_logs_or_legacy_triggers(
    client: TestClient,
    admin_key: str,
) -> None:
    """T-09 / SEC-05 / SEC-06 / 第二轮第 2 节：公开接口（含 /api/status）不暴露日志或密钥，旧触发接口保持 404。"""
    from app.settings import save_settings

    secret_marker = "SENSITIVE_INTERNAL_LOG_MARKER_9981"
    openai_secret = "sk-super-secret-openai-key-999999"
    discord_secret = "discord-bot-secret-token-888888"
    save_settings(
        {
            "OPENAI_API_KEY": openai_secret,
            "DISCORD_BOT_TOKEN": discord_secret,
        }
    )
    append_log("ERROR", secret_marker)

    # 旧暴露接口不存在
    assert client.get("/api/progress").status_code == 404
    assert client.get("/api/trigger-fetch").status_code == 404
    assert client.get("/api/trigger-retry").status_code == 404

    # 公开实时进度接口免登录返回 200，含必要进度与 ETA 字段，且严禁暴露 logs / pause_reason / 内部条目 / 密钥
    status_resp = client.get("/api/status", headers={"Origin": "https://evil.example.com"})
    assert status_resp.status_code == 200
    status_data = status_resp.json()
    for required_key in ("fetch", "ai", "maintenance", "summary"):
        assert required_key in status_data
    assert "rate_per_min" in status_data["ai"]
    assert "eta_s" in status_data["ai"]
    assert "eta_s" in status_data["maintenance"]

    assert "logs" not in status_data
    assert "latest_seq" not in status_data
    assert "pause_reason" not in status_data.get("ai", {})
    assert "current" not in status_data.get("ai", {})

    # 公开接口不返回内部日志、配置密钥或管理密钥，且无 CORS * 头
    for path in ("/healthz", "/api/stats", "/api/status", "/"):
        resp = client.get(path, headers={"Origin": "https://evil.example.com"})
        assert secret_marker not in resp.text
        assert openai_secret not in resp.text
        assert discord_secret not in resp.text
        assert admin_key not in resp.text
        assert resp.headers.get("access-control-allow-origin") != "*"


def test_all_admin_routes_require_authentication(isolated_data_dir: Path) -> None:
    """T-09：遍历应用上注册的全部 /api/admin/* 管理接口（除 /api/admin/login 外），未登录一律返回 401。"""
    app = create_app(enable_background_workers=False)
    checked = 0

    with TestClient(app) as unauth_client:
        openapi_paths = app.openapi().get("paths", {})
        for path, methods_map in openapi_paths.items():
            if not path.startswith("/api/admin"):
                continue
            if path == "/api/admin/login":
                continue

            # 将路径参数替换为占位值，验证鉴权依赖优先拦截并返回 401
            concrete_path = (
                path.replace("{kind}", "single")
                .replace("{meme_id}", "1")
                .replace("{id}", "1")
                .replace("{asset_id}", "1")
                .replace("{source_id}", "1")
            )
            for method in methods_map:
                m = method.upper()
                if m in ("HEAD", "OPTIONS"):
                    continue
                resp = unauth_client.request(m, concrete_path, json={})
                assert resp.status_code == 401, f"{m} {concrete_path} 未登录返回了 {resp.status_code}"
                checked += 1

    assert checked >= 8
