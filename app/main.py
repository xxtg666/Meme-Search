from __future__ import annotations

import hashlib
import html
import importlib
import inspect
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from app.auth import ensure_session_secret
from app.database import init_db
from app.logbuf import setup_logging, shutdown_logging
from app.routers import admin_auth, admin_settings
from app.services.http import close_all_clients
from app.settings import paths

logger = logging.getLogger(__name__)

_STATIC_ATTR_RE = re.compile(r"""(\b(?:href|src)\s*=\s*)(["'])(/static/[^"'?#]+)\2""")
_PLACEHOLDER_RE = re.compile(
    r"\{\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}\}|\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}"
)

_static_hashes: dict[str, str] = {}


class CachedStaticFiles(StaticFiles):
    """为原图与缩略图目录添加一年强缓存头（第 22 节）。"""

    CACHE_CONTROL = b"public, max-age=31536000, immutable"
    CDN_CACHE_CONTROL = b"public, max-age=31536000"

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        async def wrap_send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                status = message.get("status", 500)
                if status in (200, 304):
                    headers = dict(message.get("headers", []))
                    headers[b"cache-control"] = self.CACHE_CONTROL
                    headers[b"cdn-cache-control"] = self.CDN_CACHE_CONTROL
                    message["headers"] = list(headers.items())
            await send(message)

        await super().__call__(scope, receive, wrap_send)


class RevalidatingStaticFiles(StaticFiles):
    """为 /static 静态资源附加 Cache-Control: no-cache，保留 ETag / Last-Modified 304 协商缓存。"""

    CACHE_CONTROL = b"no-cache"

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        async def wrap_send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                status = message.get("status", 500)
                if status in (200, 304):
                    headers = [
                        (k, v)
                        for k, v in message.get("headers", [])
                        if k.lower() != b"cache-control"
                    ]
                    headers.append((b"cache-control", self.CACHE_CONTROL))
                    message["headers"] = headers
            await send(message)

        await super().__call__(scope, receive, wrap_send)


def compute_static_hashes() -> dict[str, str]:
    """扫描 static/ 目录并缓存每个文件的 SHA-256 前 8 位（第 22 节）。"""
    global _static_hashes
    static_dir = paths().static_dir
    computed: dict[str, str] = {}
    if static_dir.is_dir():
        for file_path in static_dir.rglob("*"):
            if file_path.is_file():
                rel = file_path.relative_to(static_dir).as_posix()
                digest = hashlib.sha256(file_path.read_bytes()).hexdigest()[:8]
                computed[f"/static/{rel}"] = digest
    _static_hashes = computed
    return computed


def _get_static_hash(url_path: str) -> str:
    if url_path in _static_hashes:
        return _static_hashes[url_path]
    rel = url_path.removeprefix("/static/")
    candidate = (paths().static_dir / rel).resolve()
    try:
        candidate.relative_to(paths().static_dir.resolve())
    except ValueError:
        return ""
    if candidate.is_file():
        digest = hashlib.sha256(candidate.read_bytes()).hexdigest()[:8]
        _static_hashes[url_path] = digest
        return digest
    return ""


def render_template(name: str, **vars: Any) -> str:
    """轻量模板渲染器（CONVENTIONS 4 / 第 22 节）：
    - 自动为 href/src="/static/..." 追加 ?v=<sha256前8位>
    - {{var}} 做 HTML 转义
    - {{{var}}} 原样插入（meme_json 额外确保 '<' 转义为 '\\u003c'）
    """
    tpl_path = paths().templates_dir / name
    if not tpl_path.is_file():
        raise FileNotFoundError(f"模板文件不存在: {tpl_path}")

    raw_html = tpl_path.read_text(encoding="utf-8")

    def _replace_static(match: re.Match[str]) -> str:
        prefix, quote, static_url = match.group(1), match.group(2), match.group(3)
        ver = _get_static_hash(static_url)
        if ver:
            return f"{prefix}{quote}{static_url}?v={ver}{quote}"
        return match.group(0)

    rendered = _STATIC_ATTR_RE.sub(_replace_static, raw_html)

    def _replace_var(match: re.Match[str]) -> str:
        raw_key = match.group(1)
        escaped_key = match.group(2)
        if raw_key is not None:
            val = "" if vars.get(raw_key) is None else str(vars[raw_key])
            if raw_key == "meme_json":
                val = val.replace("<", "\\u003c")
            return val
        assert escaped_key is not None
        val = "" if vars.get(escaped_key) is None else str(vars[escaped_key])
        return html.escape(val, quote=True)

    return _PLACEHOLDER_RE.sub(_replace_var, rendered)


async def _call_optional_hook(module_path: str, fn_name: str) -> None:
    try:
        mod = importlib.import_module(module_path)
    except ImportError:
        return
    fn = getattr(mod, fn_name, None)
    if not callable(fn):
        return
    res = fn()
    if inspect.isawaitable(res):
        await res


def _collect_registered_paths(routes: Any, prefix: str = "") -> set[str]:
    found: set[str] = set()
    for r in routes:
        p = getattr(r, "path", None)
        if isinstance(p, str):
            found.add(prefix + p if prefix else p)
        orig = getattr(r, "original_router", None)
        if orig is not None:
            sub_prefix = getattr(r, "prefix", "") or ""
            found.update(_collect_registered_paths(getattr(orig, "routes", ()), prefix + sub_prefix))
    return found
def _include_optional_router(app: FastAPI, module_path: str) -> None:
    try:
        mod = importlib.import_module(module_path)
    except ImportError:
        return
    router = getattr(mod, "router", None)
    if router is not None:
        app.include_router(router)


def create_app(*, enable_background_workers: bool = True) -> FastAPI:
    """创建 FastAPI 应用实例（E-03：导入与创建本身无磁盘/数据库副作用）。"""

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # 1. 先执行旧数据迁移（此时尚未创建 data/memes.db 与 data/uploads，保证 9.2 步骤 1-2 正常）
        await _call_optional_hook("app.migrate", "run_migration")
        # 2. 初始化目录、日志、鉴权密钥与数据库
        p = paths()
        p.ensure_dirs()
        setup_logging()
        ensure_session_secret()
        init_db()
        compute_static_hashes()
        # 3. 加载感知哈希内存索引并启动后台 worker 循环
        await _call_optional_hook("app.services.hash_index", "load_from_db")
        if enable_background_workers:
            await _call_optional_hook("app.services.worker", "start")
        logger.info("吊图一堆 服务启动完成")
        try:
            yield
        finally:
            logger.info("吊图一堆 正在关闭...")
            if enable_background_workers:
                await _call_optional_hook("app.services.worker", "stop")
            await close_all_clients()
            shutdown_logging()

    fastapi_app = FastAPI(title="吊图一堆", version="2.0.0", lifespan=lifespan)

    # 注册路由（必选 + 正在并行开发的可选模块路由）
    fastapi_app.include_router(admin_auth.router)
    fastapi_app.include_router(admin_settings.router)
    for mod_name in (
        "app.routers.public",
        "app.routers.admin_memes",
        "app.routers.admin_sources",
        "app.routers.admin_tools",
    ):
        _include_optional_router(fastapi_app, mod_name)

    existing_paths = _collect_registered_paths(fastapi_app.routes)

    if "/" not in existing_paths:

        @fastapi_app.get("/", include_in_schema=False)
        def index_page() -> HTMLResponse:
            try:
                content = render_template("index.html")
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail="前台模板尚未就绪") from exc
            return HTMLResponse(content=content, headers={"Cache-Control": "no-cache"})

    if "/admin" not in existing_paths:

        @fastapi_app.get("/admin", include_in_schema=False)
        def admin_page() -> HTMLResponse:
            try:
                content = render_template("admin.html")
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail="后台模板尚未就绪") from exc
            return HTMLResponse(content=content, headers={"Cache-Control": "no-cache"})

    p = paths()
    fastapi_app.mount(
        "/static", RevalidatingStaticFiles(directory=str(p.static_dir), check_dir=False), name="static"
    )
    fastapi_app.mount(
        "/uploads", CachedStaticFiles(directory=str(p.uploads_dir), check_dir=False), name="uploads"
    )
    fastapi_app.mount(
        "/thumbs", CachedStaticFiles(directory=str(p.thumbs_dir), check_dir=False), name="thumbs"
    )

    return fastapi_app


app = create_app()
