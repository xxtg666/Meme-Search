from __future__ import annotations

import asyncio
import importlib
import inspect
from typing import Any, Literal

import anyio
from fastapi import APIRouter, Body, Depends, HTTPException

from app.auth import require_admin
from app.settings import (
    get_builtin_prompt,
    get_effective_prompt,
    get_settings_for_admin,
    save_settings,
)

router = APIRouter(
    prefix="/api/admin/settings",
    tags=["admin-settings"],
    dependencies=[Depends(require_admin)],
)


def _call_service_fn(module_path: str, fn_names: tuple[str, ...]) -> dict[str, Any]:
    try:
        mod = importlib.import_module(module_path)
    except ImportError as exc:
        raise HTTPException(status_code=501, detail=f"服务模块尚未就绪: {module_path}") from exc

    fn = None
    for name in fn_names:
        candidate = getattr(mod, name, None)
        if callable(candidate):
            fn = candidate
            break
    if fn is None:
        raise HTTPException(status_code=501, detail=f"{module_path} 未提供测试函数 {fn_names[0]}")

    if inspect.iscoroutinefunction(fn):
        try:
            res = anyio.from_thread.run(fn)
        except RuntimeError:
            res = asyncio.run(fn())
    else:
        res = fn()
        if inspect.isawaitable(res):
            try:
                res = anyio.from_thread.run(lambda: res)
            except RuntimeError:
                res = asyncio.run(res)  # type: ignore[arg-type]

    if isinstance(res, dict):
        return res
    return {"ok": True, "result": res}


@router.get("")
def read_settings() -> dict[str, Any]:
    """读取运行配置注册表及当前打码/锁定状态（7.2 / 7.3 / 21.6）。"""
    return get_settings_for_admin()


@router.put("")
def update_settings(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """保存运行配置（支持直接传 {KEY: val} 或 {"values": {KEY: val}}）并触发热生效钩子。"""
    if (
        isinstance(payload.get("values"), dict)
        and set(payload.keys()).issubset({"values"})
    ):
        updates = payload["values"]
    else:
        updates = payload

    try:
        save_settings(updates)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return get_settings_for_admin()


@router.post("/prompts/{kind}/reset")
def reset_prompt(kind: Literal["single", "multi"]) -> dict[str, Any]:
    """清空自定义提示词，恢复内置默认提示词（18.2 / 21.6）。"""
    setting_key = "PROMPT_SINGLE" if kind == "single" else "PROMPT_MULTI"
    try:
        save_settings({setting_key: ""})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    content, version = get_effective_prompt(kind)
    return {
        "ok": True,
        "kind": kind,
        "default_content": get_builtin_prompt(kind),
        "content": content,
        "version": version,
    }


@router.post("/test-discord")
def test_discord_connection() -> dict[str, Any]:
    """测试 Discord Bot Token 与 Message Content Intent（12.8）。"""
    return _call_service_fn("app.services.discord_client", ("test_connection", "test_discord"))


@router.post("/test-ai")
def test_ai_connection() -> dict[str, Any]:
    """发送内置小测试图验证 AI 接口连通性与 JSON 解析（13.5）。"""
    return _call_service_fn("app.services.ai_analyzer", ("test_ai", "test_connection"))
