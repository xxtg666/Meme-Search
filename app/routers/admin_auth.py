from __future__ import annotations

import asyncio
from typing import Any

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel

from app.auth import (
    clear_session_cookie,
    require_admin,
    rotate_session_secret,
    set_session_cookie,
    verify_admin_key_value,
)
from app.services import worker

router = APIRouter(prefix="/api/admin", tags=["admin-auth"])


def _run_async(fn: Any, *args: Any) -> Any:
    """在普通 def 路由线程（Starlette AnyIO 线程池）中桥接调用异步协程（E-02）。"""
    try:
        return anyio.from_thread.run(fn, *args)
    except RuntimeError:
        return asyncio.run(fn(*args))


class LoginRequest(BaseModel):
    key: str


@router.post("/login")
def admin_login(body: LoginRequest, request: Request, response: Response) -> dict[str, bool]:
    """校验管理密钥并下发长期有效的 HttpOnly 签名会话 Cookie（SEC-02）。"""
    if not verify_admin_key_value(body.key):
        raise HTTPException(status_code=401, detail="管理密钥错误")
    set_session_cookie(response, request)
    return {"ok": True, "authenticated": True}


@router.post("/logout")
def admin_logout(
    request: Request,
    response: Response,
    _admin: str = Depends(require_admin),
) -> dict[str, bool]:
    """登出当前浏览器会话（SEC-04）。"""
    clear_session_cookie(response, request)
    return {"ok": True}


@router.post("/logout-all")
def admin_logout_all(
    request: Request,
    response: Response,
    _admin: str = Depends(require_admin),
) -> dict[str, bool]:
    """轮换签名密钥使全部设备会话立即失效（SEC-04）。"""
    rotate_session_secret()
    clear_session_cookie(response, request)
    return {"ok": True}


@router.get("/session")
def admin_session(
    request: Request,
    response: Response,
    auth_via: str = Depends(require_admin),
) -> dict[str, bool]:
    """校验会话并在 Cookie 方式访问时自动续期 400 天（SEC-03）。"""
    if auth_via == "cookie":
        set_session_cookie(response, request)
    return {"authenticated": True}


@router.get("/status")
def admin_status(
    since: int = Query(default=0, ge=0),
    _admin: str = Depends(require_admin),
) -> dict[str, Any]:
    """增量轮询抓取进度、AI 队列（含 ETA）、维护任务与新日志（14.5 / 18.2 / CONVENTIONS §2）。"""
    return worker.get_status(since=since)


@router.post("/fetch")
def admin_trigger_fetch(
    _admin: str = Depends(require_admin),
) -> dict[str, Any]:
    """立即触发全量来源增量抓取；已有抓取运行时返回 {'status': 'busy'}（14.4 / 18.2，修复 B-04）。"""
    res = worker.trigger_fetch_all()
    if res.get("status") == "stopped":
        return _run_async(worker.run_fetch_all)
    return res


@router.post("/ai/resume")
def admin_resume_ai(
    _admin: str = Depends(require_admin),
) -> dict[str, Any]:
    """恢复因鉴权失败暂停的 AI 分析池（13.4 / 18.2）。"""
    return worker.resume_ai()


@router.post("/ai/reset-failed")
def admin_reset_failed_ai(
    _admin: str = Depends(require_admin),
) -> dict[str, Any]:
    """将全部 failed 梗图重置为 pending 并立即重新入队（14.3 / 18.2）。"""
    res = worker.reset_failed_ai()
    reset_count = int(res.get("reset", 0))
    return {**res, "count": reset_count}
