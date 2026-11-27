from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx

from app.settings import get_setting, on_change


@dataclass
class _ClientHolder:
    client: httpx.AsyncClient
    config_key: tuple[str, ...]
    loop: asyncio.AbstractEventLoop | None = None
    ref_count: int = 0
    retired: bool = False
    closed: bool = False


class _ManagedClientSlot:
    """支持热替换与在途引用计数的共享 httpx.AsyncClient 槽位（E-06）。"""

    def __init__(
        self,
        name: str,
        config_fn: Callable[[], tuple[str, ...]],
        factory_fn: Callable[[tuple[str, ...]], httpx.AsyncClient],
    ) -> None:
        self.name = name
        self._config_fn = config_fn
        self._factory_fn = factory_fn
        self._lock = threading.Lock()
        self._active: _ClientHolder | None = None
        self._retired: list[_ClientHolder] = []

    def _schedule_close_if_possible(self, holder: _ClientHolder) -> None:
        if holder.closed:
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is not None and (holder.loop is None or holder.loop is running_loop):
            holder.closed = True
            running_loop.create_task(holder.client.aclose())
            return

        if holder.loop is not None and holder.loop.is_running():
            holder.closed = True
            asyncio.run_coroutine_threadsafe(holder.client.aclose(), holder.loop)
            return

        # 当前无运行中的事件循环时，留在 _retired 队列中由下次异步调用或关闭阶段清理
        if holder not in self._retired:
            self._retired.append(holder)

    def invalidate(self) -> None:
        """标记当前客户端退役；若无在途请求则立即调度关闭，否则等最后一个请求退出时关闭。"""
        to_close_now: _ClientHolder | None = None
        with self._lock:
            if self._active is None:
                return
            holder = self._active
            self._active = None
            holder.retired = True
            if holder.ref_count == 0:
                to_close_now = holder
            else:
                self._retired.append(holder)

        if to_close_now is not None:
            self._schedule_close_if_possible(to_close_now)

    async def _drain_idle_retired(self) -> None:
        to_close: list[_ClientHolder] = []
        with self._lock:
            remaining: list[_ClientHolder] = []
            for h in self._retired:
                if h.ref_count == 0 and not h.closed:
                    h.closed = True
                    to_close.append(h)
                elif not h.closed:
                    remaining.append(h)
            self._retired = remaining
        for h in to_close:
            await h.client.aclose()

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[httpx.AsyncClient]:
        await self._drain_idle_retired()
        loop = asyncio.get_running_loop()
        cfg = self._config_fn()
        stale_idle: _ClientHolder | None = None

        with self._lock:
            if self._active is not None and (
                self._active.config_key != cfg
                or self._active.client.is_closed
                or (self._active.loop is not None and self._active.loop is not loop)
            ):
                old = self._active
                self._active = None
                old.retired = True
                if old.ref_count == 0 and not old.closed:
                    old.closed = True
                    stale_idle = old
                elif not old.closed:
                    self._retired.append(old)

            if self._active is None:
                client = self._factory_fn(cfg)
                self._active = _ClientHolder(client=client, config_key=cfg, loop=loop)

            holder = self._active
            holder.ref_count += 1

        if stale_idle is not None:
            await stale_idle.client.aclose()

        try:
            yield holder.client
        finally:
            close_on_exit = False
            with self._lock:
                holder.ref_count -= 1
                if holder.retired and holder.ref_count == 0 and not holder.closed:
                    holder.closed = True
                    if holder in self._retired:
                        self._retired.remove(holder)
                    close_on_exit = True
            if close_on_exit:
                await holder.client.aclose()

    async def close_all(self) -> None:
        to_close: list[_ClientHolder] = []
        with self._lock:
            if self._active is not None:
                self._active.retired = True
                if not self._active.closed:
                    self._active.closed = True
                    to_close.append(self._active)
                self._active = None
            for h in self._retired:
                if not h.closed:
                    h.closed = True
                    to_close.append(h)
            self._retired.clear()
        for h in to_close:
            await h.client.aclose()

    def reset_for_test(self) -> None:
        with self._lock:
            self._active = None
            self._retired.clear()


def _discord_config() -> tuple[str, ...]:
    proxy = str(get_setting("PROXY_URL") or "").strip()
    return (proxy,)


def _build_discord_client(cfg: tuple[str, ...]) -> httpx.AsyncClient:
    (proxy,) = cfg
    return httpx.AsyncClient(
        proxy=proxy or None,
        timeout=httpx.Timeout(60.0, connect=10.0),
        follow_redirects=True,
    )


def _ai_config() -> tuple[str, ...]:
    proxy = str(get_setting("PROXY_URL") or "").strip()
    api_base = str(get_setting("OPENAI_API_BASE") or "https://api.openai.com/v1").strip().rstrip("/")
    return (proxy, api_base)


def _build_ai_client(cfg: tuple[str, ...]) -> httpx.AsyncClient:
    proxy, api_base = cfg
    base_url = (api_base + "/") if api_base else None
    return httpx.AsyncClient(
        base_url=base_url or "",
        proxy=proxy or None,
        timeout=httpx.Timeout(300.0, connect=10.0),
    )


_discord_slot = _ManagedClientSlot("discord", _discord_config, _build_discord_client)
_ai_slot = _ManagedClientSlot("ai", _ai_config, _build_ai_client)


def _on_proxy_changed(_new_val: object = None) -> None:
    _discord_slot.invalidate()
    _ai_slot.invalidate()


def _on_ai_base_changed(_new_val: object = None) -> None:
    _ai_slot.invalidate()


on_change("PROXY_URL", _on_proxy_changed)
on_change("OPENAI_API_BASE", _on_ai_base_changed)


@asynccontextmanager
async def discord_client() -> AsyncIterator[httpx.AsyncClient]:
    """获取共享 Discord httpx.AsyncClient（自动维护在途引用计数与代理热替换）。"""
    async with _discord_slot.acquire() as client:
        yield client


@asynccontextmanager
async def ai_client() -> AsyncIterator[httpx.AsyncClient]:
    """获取共享 AI httpx.AsyncClient（超时 300s/连接 10s，支持代理与 API Base 热替换）。"""
    async with _ai_slot.acquire() as client:
        yield client


get_discord_client = discord_client
get_ai_client = ai_client


async def close_all_clients() -> None:
    """关闭全部共享 HTTP 客户端（lifespan 退出时调用）。"""
    await _discord_slot.close_all()
    await _ai_slot.close_all()


def reset_clients_for_test() -> None:
    """重置客户端槽位引用（供测试隔离使用）。"""
    _discord_slot.reset_for_test()
    _ai_slot.reset_for_test()
