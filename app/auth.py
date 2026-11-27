from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path

from fastapi import HTTPException, Request, Response

from app.settings import get_admin_key, paths

COOKIE_NAME = "ms_session"
COOKIE_MAX_AGE = 400 * 24 * 60 * 60  # 400 天（浏览器上限，SEC-02）

_auth_lock = threading.RLock()
_cached_secret: str | None = None
_cached_admin_key_hash: str | None = None
_cached_secret_path: Path | None = None


def _hash_admin_key(admin_key: str) -> str:
    return hashlib.sha256(admin_key.encode("utf-8")).hexdigest()


def _write_secret_file(secret_path: Path, secret: str, admin_key_hash: str) -> None:
    secret_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = secret_path.with_suffix(".secret.tmp")
    payload = json.dumps({"secret": secret, "admin_key_hash": admin_key_hash}, indent=2)
    tmp_path.write_text(payload + "\n", encoding="utf-8")
    os.replace(tmp_path, secret_path)
    try:
        os.chmod(secret_path, 0o600)
    except OSError:
        pass


def ensure_session_secret() -> str:
    """读取或初始化会话签名密钥（SEC-04）：管理密钥哈希变化时自动轮换 secret 使旧会话失效。"""
    global _cached_secret, _cached_admin_key_hash, _cached_secret_path
    admin_key = get_admin_key()
    expected_hash = _hash_admin_key(admin_key)
    secret_path = paths().secret_path

    with _auth_lock:
        if (
            _cached_secret is not None
            and _cached_secret_path == secret_path
            and _cached_admin_key_hash == expected_hash
            and secret_path.is_file()
        ):
            return _cached_secret

        if secret_path.is_file():
            try:
                raw = json.loads(secret_path.read_text(encoding="utf-8"))
                stored_secret = raw.get("secret")
                stored_hash = raw.get("admin_key_hash")
                if (
                    isinstance(stored_secret, str)
                    and len(stored_secret) >= 32
                    and stored_hash == expected_hash
                ):
                    _cached_secret = stored_secret
                    _cached_admin_key_hash = expected_hash
                    _cached_secret_path = secret_path
                    return stored_secret
            except (ValueError, OSError, TypeError):
                pass

        new_secret = secrets.token_hex(32)
        _write_secret_file(secret_path, new_secret, expected_hash)
        _cached_secret = new_secret
        _cached_admin_key_hash = expected_hash
        _cached_secret_path = secret_path
        return new_secret


def rotate_session_secret() -> str:
    """重新生成会话签名 secret（POST /api/admin/logout-all，SEC-04），使所有设备 Cookie 立即失效。"""
    global _cached_secret, _cached_admin_key_hash, _cached_secret_path
    admin_key = get_admin_key()
    expected_hash = _hash_admin_key(admin_key)
    secret_path = paths().secret_path

    with _auth_lock:
        new_secret = secrets.token_hex(32)
        while new_secret == _cached_secret:
            new_secret = secrets.token_hex(32)
        _write_secret_file(secret_path, new_secret, expected_hash)
        _cached_secret = new_secret
        _cached_admin_key_hash = expected_hash
        _cached_secret_path = secret_path
        return new_secret


def reset_auth_state() -> None:
    """清空内存中的会话签名缓存（供测试切换环境使用）。"""
    global _cached_secret, _cached_admin_key_hash, _cached_secret_path
    with _auth_lock:
        _cached_secret = None
        _cached_admin_key_hash = None
        _cached_secret_path = None


def verify_admin_key_value(candidate: str | None) -> bool:
    """常数时间校验管理密钥（SEC-01 / SEC-02）。"""
    if not candidate or not isinstance(candidate, str):
        return False
    actual = get_admin_key()
    return secrets.compare_digest(candidate.encode("utf-8"), actual.encode("utf-8"))


def issue_session_token(issued_at: int | None = None) -> str:
    """签发 Cookie 值：v1.{issued_at}.{hmac_sha256(secret, 'v1.'+issued_at)}（SEC-02）。"""
    secret = ensure_session_secret()
    ts = str(int(time.time()) if issued_at is None else int(issued_at))
    prefix = f"v1.{ts}"
    sig = hmac.new(secret.encode("utf-8"), prefix.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{prefix}.{sig}"


def verify_session_token(token: str | None) -> bool:
    """校验 Cookie 签名，不校验过期时间（SEC-03）。"""
    if not token or not isinstance(token, str):
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    version, issued_at, sig = parts
    if version != "v1" or not issued_at.isdigit() or len(sig) != 64:
        return False
    secret = ensure_session_secret()
    prefix = f"v1.{issued_at}"
    expected_sig = hmac.new(secret.encode("utf-8"), prefix.encode("utf-8"), hashlib.sha256).hexdigest()
    return secrets.compare_digest(sig, expected_sig)


def is_https_request(request: Request) -> bool:
    """判断请求是否为 HTTPS（配合 uvicorn proxy_headers + FORWARDED_ALLOW_IPS）。"""
    return request.url.scheme.lower() == "https"


def set_session_cookie(response: Response, request: Request, token: str | None = None) -> str:
    """写入或续期 ms_session Cookie（HttpOnly, SameSite=Strict, Path=/, Max-Age=400d）。"""
    tok = token if token is not None else issue_session_token()
    response.set_cookie(
        key=COOKIE_NAME,
        value=tok,
        max_age=COOKIE_MAX_AGE,
        path="/",
        httponly=True,
        samesite="strict",
        secure=is_https_request(request),
    )
    return tok


def clear_session_cookie(response: Response, request: Request) -> None:
    """清除当前浏览器的 ms_session Cookie（SEC-04）。"""
    response.delete_cookie(
        key=COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="strict",
        secure=is_https_request(request),
    )


def require_admin(request: Request) -> str:
    """所有管理接口统一的鉴权依赖（SEC-01）：优先校验 Cookie，其次接受 X-Admin-Key 请求头。"""
    cookie_token = request.cookies.get(COOKIE_NAME)
    if verify_session_token(cookie_token):
        return "cookie"

    header_key = request.headers.get("X-Admin-Key")
    if verify_admin_key_value(header_key):
        return "header"

    raise HTTPException(status_code=401, detail="未登录或鉴权已失效")
