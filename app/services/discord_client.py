from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import logging
import re
import time
from typing import Any, AsyncIterator

import httpx

logger = logging.getLogger(__name__)

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_EPOCH_MS = 1420070400000
MAX_ASSET_BYTES = 30 * 1024 * 1024
MAX_RATE_LIMIT_RETRIES = 5

MESSAGE_CONTENT_INTENT_MASK = (1 << 19) | (1 << 18)
MESSAGE_CONTENT_INTENT_GUIDE = (
    "Discord 开发者后台 → 你的应用 → Bot → "
    "Privileged Gateway Intents → 打开 MESSAGE CONTENT INTENT"
)

_CHANNEL_URL_RE = re.compile(
    r"^(?:https?://)?(?:(?:ptb|canary)\.)?discord(?:app)?\.com/channels/"
    r"(\d+)/(\d+)(?:/threads/(\d+)|/(\d+))?/?$",
    re.IGNORECASE,
)
_DIGITS_RE = re.compile(r"^\d+$")
_MAJOR_ROUTE_RE = re.compile(r"^/(channels|guilds)/\d+")

_CHANNEL_TYPE_MAP: dict[int, str] = {
    0: "channel",
    5: "channel",
    10: "thread",
    11: "thread",
    12: "thread",
    15: "forum",
    16: "forum",
}

_global_reset_at: float = 0.0
_bucket_reset_at: dict[str, float] = {}


class DiscordError(Exception):
    """Discord 客户端基础异常。"""

    def __init__(self, status_code: int | None, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class DiscordConfigError(DiscordError):
    """未配置 Discord Bot Token。"""


class DiscordAuthError(DiscordError):
    """Bot Token 鉴权失败 (401)。"""


class DiscordAccessError(DiscordError):
    """无权限或目标不存在 (403/404)。"""


class DiscordTemporaryError(DiscordError):
    """网络错误、超时、5xx 或限流重试耗尽等临时错误。"""


class DiscordPermanentAssetError(DiscordError):
    """附件永久性错误（超过大小、客户端错误等，不阻塞游标）。"""


class DiscordAssetTooLargeError(DiscordPermanentAssetError):
    """附件超过大小限制。"""


class DiscordAssetNotFoundError(DiscordPermanentAssetError):
    """附件返回 403/404（可能签名过期或已删除）。"""


def reset_rate_limit_state() -> None:
    """重置内存限流状态（供测试隔离使用）。"""
    global _global_reset_at
    _global_reset_at = 0.0
    _bucket_reset_at.clear()


def parse_link(raw: str) -> tuple[str | None, str | None, str | None]:
    """解析 Discord 链接或纯数字 ID，返回 (guild_id, channel_id, message_id)。

    无法识别时返回 (None, None, None)。
    """
    if not isinstance(raw, str):
        return (None, None, None)
    s = raw.strip()
    if not s:
        return (None, None, None)
    if _DIGITS_RE.fullmatch(s):
        return (None, s, None)
    m = _CHANNEL_URL_RE.fullmatch(s)
    if not m:
        return (None, None, None)
    guild_id, channel_id, legacy_thread_id, message_id = m.groups()
    if legacy_thread_id:
        return (guild_id, legacy_thread_id, None)
    return (guild_id, channel_id, message_id)


def format_channel_link(guild_id: str | None, channel_id: str) -> str:
    if guild_id:
        return f"https://discord.com/channels/{guild_id}/{channel_id}"
    return f"https://discord.com/channels/@me/{channel_id}"


def format_message_link(guild_id: str | None, channel_id: str, message_id: str) -> str:
    return f"https://discord.com/channels/{guild_id or '@me'}/{channel_id}/{message_id}"


def snowflake_to_datetime(snowflake: str | int) -> datetime:
    """将 Discord snowflake 解码为 naive UTC datetime。"""
    ms = (int(snowflake) >> 22) + DISCORD_EPOCH_MS
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).replace(tzinfo=None)


def parse_discord_timestamp(
    ts: str | None,
    fallback_snowflake: str | int | None = None,
) -> datetime:
    """将 Discord ISO 时间戳解析为 naive UTC datetime。"""
    if ts:
        try:
            normalized = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
            dt = datetime.fromisoformat(normalized)
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt
        except ValueError:
            pass
    if fallback_snowflake is not None:
        try:
            return snowflake_to_datetime(fallback_snowflake)
        except (ValueError, TypeError):
            pass
    return datetime.now(timezone.utc).replace(tzinfo=None)


def map_channel_type(discord_type: int | None) -> str | None:
    """Discord 频道 type 映射为 channel / thread / forum，不支持返回 None。"""
    if discord_type is None:
        return None
    return _CHANNEL_TYPE_MAP.get(int(discord_type))


def _get_bot_token() -> str:
    try:
        from app.settings import get_setting

        val = get_setting("DISCORD_BOT_TOKEN")
        return str(val).strip() if val else ""
    except Exception:
        return ""


def is_discord_configured() -> bool:
    return bool(_get_bot_token())


@asynccontextmanager
async def _borrow_discord_client() -> AsyncIterator[httpx.AsyncClient]:
    """借用 app.services.http 中的共享 Discord AsyncClient（E-06）。"""
    from app.services.http import discord_client as shared_discord_client

    async with shared_discord_client() as client:
        yield client


def _route_key(method: str, path: str) -> str:
    m = _MAJOR_ROUTE_RE.match(path)
    major = m.group(0) if m else path
    return f"{method.upper()}:{major}"


def _parse_429(resp: httpx.Response) -> tuple[float, bool]:
    retry_after: float | None = None
    json_global = False
    try:
        body = resp.json()
        if isinstance(body, dict):
            if body.get("retry_after") is not None:
                retry_after = float(body["retry_after"])
            json_global = bool(body.get("global"))
    except Exception:
        pass

    if retry_after is None:
        hdr = resp.headers.get("Retry-After") or resp.headers.get("X-RateLimit-Reset-After")
        if hdr is not None:
            try:
                retry_after = float(hdr)
            except ValueError:
                retry_after = 1.0
        else:
            retry_after = 1.0

    hdr_global = resp.headers.get("X-RateLimit-Global", "").strip().lower() in ("true", "1")
    return (max(0.0, retry_after), json_global or hdr_global)


async def discord_request(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    token: str | None = None,
    max_retries: int = MAX_RATE_LIMIT_RETRIES,
) -> Any:
    """带 429 重试、全局限流等待和 Remaining=0 提前等待的 Discord API 请求。"""
    global _global_reset_at

    tok = (token if token is not None else _get_bot_token()).strip()
    if not tok:
        raise DiscordConfigError(None, "未配置 Discord Bot Token")

    url = f"{DISCORD_API_BASE}{path}"
    headers = {"Authorization": f"Bot {tok}"}
    rkey = _route_key(method, path)
    just_slept_429 = False

    for attempt in range(max_retries + 1):
        if not just_slept_429:
            wait_global = _global_reset_at - time.monotonic()
            if wait_global > 0:
                await asyncio.sleep(wait_global)
            wait_bucket = _bucket_reset_at.get(rkey, 0.0) - time.monotonic()
            if wait_bucket > 0:
                await asyncio.sleep(wait_bucket)
        just_slept_429 = False

        try:
            async with _borrow_discord_client() as client:
                resp = await client.request(
                    method.upper(),
                    url,
                    headers=headers,
                    params=params,
                    timeout=30.0,
                )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise DiscordTemporaryError(None, f"Discord 网络请求异常: {exc}") from exc

        if resp.status_code == 429:
            wait_s, is_global = _parse_429(resp)
            if attempt >= max_retries:
                raise DiscordTemporaryError(429, "Discord API 触发限流 (429)，已达最大重试次数")
            if is_global:
                _global_reset_at = max(_global_reset_at, time.monotonic() + wait_s)
            logger.warning(
                "Discord 429 限流 (%s %s, global=%s)，等待 %.2fs 后重试 (%d/%d)",
                method,
                path,
                is_global,
                wait_s,
                attempt + 1,
                max_retries,
            )
            await asyncio.sleep(wait_s)
            just_slept_429 = True
            continue

        if 200 <= resp.status_code < 300:
            if resp.headers.get("X-RateLimit-Remaining") == "0":
                reset_raw = (
                    resp.headers.get("X-RateLimit-Reset-After")
                    or resp.headers.get("Retry-After")
                )
                if reset_raw is not None:
                    try:
                        reset_s = max(0.0, float(reset_raw))
                    except ValueError:
                        reset_s = 0.0
                    if reset_s > 0:
                        _bucket_reset_at[rkey] = time.monotonic() + reset_s
                        try:
                            await asyncio.sleep(reset_s)
                        finally:
                            _bucket_reset_at.pop(rkey, None)
            if resp.status_code == 204 or not resp.content:
                return None
            return resp.json()

        if resp.status_code == 401:
            raise DiscordAuthError(401, "Discord Bot Token 无效或已失效 (401)")
        if resp.status_code == 403:
            raise DiscordAccessError(403, "无权限访问该频道或服务器 (403)")
        if resp.status_code == 404:
            raise DiscordAccessError(404, "目标不存在或 Bot 不在该服务器 (404)")
        if resp.status_code >= 500:
            raise DiscordTemporaryError(
                resp.status_code,
                f"Discord 服务端错误 ({resp.status_code})",
            )
        raise DiscordError(
            resp.status_code,
            f"Discord API 错误 ({resp.status_code}): {resp.text[:200]}",
        )

    raise DiscordTemporaryError(429, "Discord API 触发限流 (429)，已达最大重试次数")


async def get_channel(channel_id: str, *, token: str | None = None) -> dict[str, Any]:
    data = await discord_request("GET", f"/channels/{channel_id}", token=token)
    return data if isinstance(data, dict) else {}


async def get_messages(
    channel_id: str,
    *,
    after: str = "0",
    limit: int = 100,
    token: str | None = None,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"after": str(after), "limit": min(max(1, limit), 100)}
    data = await discord_request(
        "GET",
        f"/channels/{channel_id}/messages",
        params=params,
        token=token,
    )
    return data if isinstance(data, list) else []


async def get_message(
    channel_id: str,
    message_id: str,
    *,
    token: str | None = None,
) -> dict[str, Any]:
    data = await discord_request(
        "GET",
        f"/channels/{channel_id}/messages/{message_id}",
        token=token,
    )
    return data if isinstance(data, dict) else {}


async def get_active_threads(
    guild_id: str,
    *,
    parent_id: str | None = None,
    token: str | None = None,
) -> list[dict[str, Any]]:
    data = await discord_request(
        "GET",
        f"/guilds/{guild_id}/threads/active",
        token=token,
    )
    threads = data.get("threads", []) if isinstance(data, dict) else []
    if parent_id is not None:
        return [t for t in threads if str(t.get("parent_id") or "") == str(parent_id)]
    return list(threads)


async def get_public_archived_threads(
    channel_id: str,
    *,
    token: str | None = None,
) -> list[dict[str, Any]]:
    """分页拉取频道下所有公开归档帖子（12.3）。"""
    all_threads: list[dict[str, Any]] = []
    before: str | None = None
    seen_cursors: set[str] = set()

    while True:
        params: dict[str, Any] = {"limit": 100}
        if before is not None:
            params["before"] = before
        data = await discord_request(
            "GET",
            f"/channels/{channel_id}/threads/archived/public",
            params=params,
            token=token,
        )
        if not isinstance(data, dict):
            break
        batch = data.get("threads") or []
        if not batch:
            break
        all_threads.extend(batch)
        if not data.get("has_more"):
            break
        last = batch[-1]
        meta = last.get("thread_metadata") or {}
        next_before = meta.get("archive_timestamp") or last.get("id")
        if not next_before or str(next_before) in seen_cursors:
            break
        seen_cursors.add(str(next_before))
        before = str(next_before)

    return all_threads


async def get_current_user(*, token: str | None = None) -> dict[str, Any]:
    data = await discord_request("GET", "/users/@me", token=token)
    return data if isinstance(data, dict) else {}


async def get_current_application(*, token: str | None = None) -> dict[str, Any]:
    data = await discord_request("GET", "/applications/@me", token=token)
    return data if isinstance(data, dict) else {}


async def download_asset(
    url: str,
    *,
    max_bytes: int = MAX_ASSET_BYTES,
    max_retries: int = MAX_RATE_LIMIT_RETRIES,
) -> bytes:
    """下载 Discord 附件或 Embed 图片字节（流式限制 30MB，不携带 Bot Token）。"""
    global _global_reset_at

    for attempt in range(max_retries + 1):
        try:
            async with _borrow_discord_client() as client:
                async with client.stream(
                    "GET",
                    url,
                    follow_redirects=True,
                    timeout=60.0,
                ) as resp:
                    if resp.status_code == 429:
                        wait_s, is_global = _parse_429(resp)
                        if attempt >= max_retries:
                            raise DiscordTemporaryError(429, "附件下载触发限流 (429)")
                        if is_global:
                            _global_reset_at = max(_global_reset_at, time.monotonic() + wait_s)
                        await asyncio.sleep(wait_s)
                        continue

                    if resp.status_code in (403, 404):
                        raise DiscordAssetNotFoundError(
                            resp.status_code,
                            f"附件不可访问或签名已过期 ({resp.status_code})",
                        )
                    if resp.status_code >= 500:
                        raise DiscordTemporaryError(
                            resp.status_code,
                            f"附件服务器错误 ({resp.status_code})",
                        )
                    if resp.status_code != 200:
                        raise DiscordPermanentAssetError(
                            resp.status_code,
                            f"附件下载失败 ({resp.status_code})",
                        )

                    cl = resp.headers.get("Content-Length")
                    if cl is not None:
                        try:
                            if int(cl) > max_bytes:
                                raise DiscordAssetTooLargeError(
                                    None,
                                    f"文件超过 30MB 上限 ({cl} bytes)",
                                )
                        except ValueError:
                            pass

                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > max_bytes:
                            raise DiscordAssetTooLargeError(None, "文件超过 30MB 上限")
                        chunks.append(chunk)
                    return b"".join(chunks)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise DiscordTemporaryError(None, f"附件下载网络异常: {exc}") from exc

    raise DiscordTemporaryError(429, "附件下载触发限流 (429)")


async def resolve_channel_nsfw(
    ch: dict[str, Any],
    *,
    parent_cache: dict[str, dict[str, Any]] | None = None,
    token: str | None = None,
) -> bool:
    """解析频道或帖子的 NSFW 标记（12.2：帖子取父频道的 nsfw）。"""
    if ch.get("nsfw"):
        return True
    kind = map_channel_type(ch.get("type"))
    parent_id = str(ch.get("parent_id") or "")
    if kind == "thread" and parent_id:
        parent: dict[str, Any] | None = None
        if parent_cache is not None and parent_id in parent_cache:
            parent = parent_cache[parent_id]
        else:
            try:
                parent = await get_channel(parent_id, token=token)
                if parent_cache is not None:
                    parent_cache[parent_id] = parent
            except DiscordError:
                parent = None
        if parent is not None:
            return bool(parent.get("nsfw", False))
    return bool(ch.get("nsfw", False))


async def test_connection(*, token: str | None = None) -> dict[str, Any]:
    """测试 Discord 连接与 Message Content Intent（12.8，供 admin_settings 调用）。"""
    try:
        user = await get_current_user(token=token)
        app_data = await get_current_application(token=token)
    except DiscordError as exc:
        return {
            "ok": False,
            "bot_id": "",
            "bot_name": "",
            "username": "",
            "application_id": "",
            "flags": 0,
            "message_content_intent": False,
            "warning": "",
            "error": exc.message,
            "message": exc.message,
        }

    username = str(user.get("username") or "")
    discriminator = str(user.get("discriminator") or "")
    global_name = str(user.get("global_name") or "")
    if discriminator and discriminator != "0":
        bot_name = f"{username}#{discriminator}"
    else:
        bot_name = global_name or username

    flags = int(app_data.get("flags") or 0)
    has_intent = bool(flags & MESSAGE_CONTENT_INTENT_MASK)
    warning = "" if has_intent else MESSAGE_CONTENT_INTENT_GUIDE
    msg = (
        f"连接成功：{bot_name}"
        if has_intent
        else f"连接成功：{bot_name}（未开启 Message Content Intent，请前往：{MESSAGE_CONTENT_INTENT_GUIDE}）"
    )
    return {
        "ok": True,
        "bot_id": str(user.get("id") or ""),
        "bot_name": bot_name,
        "username": username,
        "application_id": str(app_data.get("id") or ""),
        "flags": flags,
        "message_content_intent": has_intent,
        "warning": warning,
        "error": "",
        "message": msg,
    }


test_connection.__test__ = False  # type: ignore[attr-defined]


def _load_existing_channel_ids() -> set[str]:
    try:
        from sqlalchemy import select
        from app.database import session_scope
        from app.models import MemeSource

        with session_scope() as session:
            rows = session.scalars(select(MemeSource.channel_id)).all()
            return {str(cid) for cid in rows if cid}
    except Exception:
        return set()


async def preview_sources(
    lines: str | list[str],
    *,
    existing_channel_ids: set[str] | None = None,
    token: str | None = None,
) -> list[dict[str, Any]]:
    """来源批量预检逻辑（12.2，供 admin_sources 的 POST /api/admin/sources/preview 调用）。

    每项返回 status:
      - ok: 可添加
      - exists: channel_id 已存在于来源表（或本批重复）
      - invalid: 无法识别或不支持的频道类型
      - forbidden: 无权限 / Bot 不在服务器 (403/404)
      - message: 消息链接（前端让用户选择监控整个频道或只导入这一条消息）
      - error: 未配置 Token、鉴权失败或网络异常
    """
    raw_lines = (
        [ln.strip() for ln in lines.splitlines()]
        if isinstance(lines, str)
        else [str(ln).strip() for ln in lines]
    )
    raw_lines = [ln for ln in raw_lines if ln]
    existing = (
        set(existing_channel_ids)
        if existing_channel_ids is not None
        else _load_existing_channel_ids()
    )
    seen_in_batch: set[str] = set()
    parent_cache: dict[str, dict[str, Any]] = {}
    channel_cache: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []

    for raw in raw_lines:
        parsed_guild_id, channel_id, message_id = parse_link(raw)
        if not channel_id:
            results.append(
                {
                    "raw": raw,
                    "status": "invalid",
                    "guild_id": None,
                    "channel_id": None,
                    "message_id": None,
                    "parent_channel_id": None,
                    "kind": None,
                    "name": "",
                    "is_nsfw": False,
                    "channel_exists": False,
                    "message": "无法识别的链接或 ID",
                }
            )
            continue

        already_exists = channel_id in existing or channel_id in seen_in_batch
        if already_exists and not message_id:
            results.append(
                {
                    "raw": raw,
                    "status": "exists",
                    "guild_id": parsed_guild_id,
                    "channel_id": channel_id,
                    "message_id": None,
                    "parent_channel_id": None,
                    "kind": None,
                    "name": "",
                    "is_nsfw": False,
                    "channel_exists": True,
                    "message": "该频道或帖子已在来源列表中",
                }
            )
            continue

        try:
            if channel_id in channel_cache:
                ch = channel_cache[channel_id]
            else:
                ch = await get_channel(channel_id, token=token)
                channel_cache[channel_id] = ch
        except DiscordAccessError as exc:
            results.append(
                {
                    "raw": raw,
                    "status": "forbidden",
                    "guild_id": parsed_guild_id,
                    "channel_id": channel_id,
                    "message_id": message_id,
                    "parent_channel_id": None,
                    "kind": None,
                    "name": "",
                    "is_nsfw": False,
                    "channel_exists": already_exists,
                    "message": exc.message,
                }
            )
            continue
        except DiscordError as exc:
            results.append(
                {
                    "raw": raw,
                    "status": "error",
                    "guild_id": parsed_guild_id,
                    "channel_id": channel_id,
                    "message_id": message_id,
                    "parent_channel_id": None,
                    "kind": None,
                    "name": "",
                    "is_nsfw": False,
                    "channel_exists": already_exists,
                    "message": exc.message,
                }
            )
            continue

        kind = map_channel_type(ch.get("type"))
        guild_id = str(ch["guild_id"]) if ch.get("guild_id") else parsed_guild_id
        parent_channel_id = str(ch["parent_id"]) if ch.get("parent_id") else None
        name = str(ch.get("name") or "")

        if kind is None:
            results.append(
                {
                    "raw": raw,
                    "status": "invalid",
                    "guild_id": guild_id,
                    "channel_id": channel_id,
                    "message_id": message_id,
                    "parent_channel_id": parent_channel_id,
                    "kind": None,
                    "name": name,
                    "is_nsfw": False,
                    "channel_exists": already_exists,
                    "message": f"不支持的 Discord 频道类型 (type={ch.get('type')})",
                }
            )
            continue

        is_nsfw = await resolve_channel_nsfw(ch, parent_cache=parent_cache, token=token)

        if message_id:
            results.append(
                {
                    "raw": raw,
                    "status": "message",
                    "guild_id": guild_id,
                    "channel_id": channel_id,
                    "message_id": message_id,
                    "parent_channel_id": parent_channel_id,
                    "kind": kind,
                    "name": name,
                    "is_nsfw": is_nsfw,
                    "channel_exists": already_exists,
                    "message": "识别为单条消息链接：可选择监控整个频道或只导入这一条消息",
                }
            )
        else:
            seen_in_batch.add(channel_id)
            results.append(
                {
                    "raw": raw,
                    "status": "ok",
                    "guild_id": guild_id,
                    "channel_id": channel_id,
                    "message_id": None,
                    "parent_channel_id": parent_channel_id,
                    "kind": kind,
                    "name": name,
                    "is_nsfw": is_nsfw,
                    "channel_exists": False,
                    "message": "可添加",
                }
            )

    return results
