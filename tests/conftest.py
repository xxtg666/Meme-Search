from __future__ import annotations

import os
import secrets
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlalchemy.orm import Session

from app.database import get_session_factory, init_db, reset_engine
from app.settings import REPO_ROOT, SETTINGS, get_admin_key, refresh_paths

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

_SESSION_TEMP_DIR: Path | None = None


def pytest_configure(config: pytest.Config) -> None:
    """在沙箱环境下自动为每个 pytest 进程分配独立的临时根目录，避免系统 Temp 权限拒绝与并发冲突。"""
    global _SESSION_TEMP_DIR
    if getattr(config.option, "basetemp", None) is None:
        parent = REPO_ROOT / ".swarm" / ".pytest_tmp"
        parent.mkdir(parents=True, exist_ok=True)
        base = parent / f"run_{os.getpid()}_{secrets.token_hex(4)}"
        config.option.basetemp = str(base)
        _SESSION_TEMP_DIR = base


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """测试会话结束时清理本进程专属的临时目录。"""
    global _SESSION_TEMP_DIR
    reset_engine()
    if _SESSION_TEMP_DIR is not None and _SESSION_TEMP_DIR.exists():
        shutil.rmtree(_SESSION_TEMP_DIR, ignore_errors=True)
        _SESSION_TEMP_DIR = None


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """自动隔离每个测试的 DATA_DIR 到 tmp_path/data，并清理运行时环境变量干扰。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("MEME_ROOT_DIR", str(tmp_path))
    monkeypatch.delenv("ADMIN_SECRET_KEY", raising=False)
    for key in SETTINGS:
        monkeypatch.delenv(key, raising=False)

    refresh_paths()
    reset_engine()
    try:
        from app.auth import reset_auth_state

        reset_auth_state()
    except ImportError:
        pass
    try:
        from app.logbuf import clear_log_buffer

        clear_log_buffer()
    except ImportError:
        pass
    try:
        from app.services.http import reset_clients_for_test

        reset_clients_for_test()
    except ImportError:
        pass
    try:
        from app.services.hash_index import clear as clear_hash_index

        clear_hash_index()
    except ImportError:
        pass

    yield data_dir

    reset_engine()
    try:
        from app.logbuf import shutdown_logging

        shutdown_logging()
    except ImportError:
        pass
    try:
        from app.services.http import reset_clients_for_test

        reset_clients_for_test()
    except ImportError:
        pass


@pytest.fixture()
def admin_key(isolated_data_dir: Path) -> str:
    """获取当前隔离测试环境下的有效管理密钥。"""
    return get_admin_key()


@pytest.fixture()
def db(isolated_data_dir: Path) -> Iterator[Session]:
    """初始化数据库建表与 FTS 触发器，并提供一个 SQLAlchemy Session。"""
    init_db()
    factory = get_session_factory()
    session = factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def client(isolated_data_dir: Path) -> Iterator[TestClient]:
    """提供未登录的 FastAPI TestClient（自动触发 lifespan 迁移与建表）。"""
    from fastapi.testclient import TestClient

    from app.main import create_app

    app = create_app(enable_background_workers=False)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def admin_client(client: TestClient, admin_key: str) -> TestClient:
    """提供已通过 Cookie 登录的管理员 TestClient。"""
    resp = client.post("/api/admin/login", json={"key": admin_key})
    assert resp.status_code == 200, resp.text
    return client
