from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
from typing import Any

from app.services import discord_client
from app.services.discord_client import (
    MAX_ASSET_BYTES,
    DiscordAccessError,
    DiscordAssetNotFoundError,
    DiscordAuthError,
    DiscordConfigError,
    DiscordError,
    DiscordPermanentAssetError,
    DiscordTemporaryError,
    format_message_link,
    map_channel_type,
    parse_discord_timestamp,
    parse_link,
    resolve_channel_nsfw,
)

logger = logging.getLogger(__name__)

_IMAGE_EXTENSIONS = (
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
    ".tiff",
    ".tif",
    ".apng",
)


@dataclass(slots=True)
class ExtractedMedia:
    discord_item_id: str
    url: str
    is_spoiler: bool = False
    filename: str = ""
    size: int = 0


@dataclass(slots=True)
class ExtractedMessage:
    message_id: str
    posted_at: datetime
    message_text: str
    items: list[ExtractedMedia] = field(default_factory=list)
    skipped_oversize: int = 0


@dataclass
class _LocalFetchProgress:
    running: bool = False
    source_index: int = 0
    source_total: int = 0
    source_name: str = ""
    batch_done: int = 0
    batch_total: int = 0
    messages_scanned: int = 0
    created: int = 0
    skipped: int = 0
    errors: int = 0
    configured: bool = True


def _utcnow() -> datetime:
    try:
        from app.schemas import utcnow

        return utcnow()
    except Exception:
        return datetime.now(timezone.utc).replace(tzinfo=None)


def _get_download_concurrency() -> int:
    try:
        from app.settings import get_setting

        val = int(get_setting("DOWNLOAD_CONCURRENCY") or 8)
        return max(1, min(32, val))
    except Exception:
        return 8


def effective_enabled(source: Any, parent: Any | None = None) -> bool:
    if source.enabled is not None:
        return bool(source.enabled)
    if parent is not None and parent.enabled is not None:
        return bool(parent.enabled)
    return True


def effective_merge(source: Any, parent: Any | None = None) -> bool:
    if source.merge_message_images is not None:
        return bool(source.merge_message_images)
    if parent is not None and parent.merge_message_images is not None:
        return bool(parent.merge_message_images)
    return False


def effective_nsfw(source: Any, parent: Any | None = None) -> bool:
    if source.is_nsfw is not None:
        return bool(source.is_nsfw)
    if parent is not None and parent.is_nsfw is not None:
        return bool(parent.is_nsfw)
    return False


def resolve_effective_settings(source: Any, parent: Any | None = None) -> dict[str, bool]:
    return {
        "enabled": effective_enabled(source, parent),
        "merge_message_images": effective_merge(source, parent),
        "is_nsfw": effective_nsfw(source, parent),
    }


def _looks_like_image_path(name_or_url: str) -> bool:
    if not name_or_url:
        return False
    clean = name_or_url.split("?", 1)[0].split("#", 1)[0].strip().lower()
    return clean.endswith(_IMAGE_EXTENSIONS)


def extract_message_media(
    msg: dict[str, Any],
    *,
    max_bytes: int = MAX_ASSET_BYTES,
) -> ExtractedMessage:
    """从单条 Discord 消息（含转发的 message_snapshots）提取候选图片（12.4）。"""
    msg_id = str(msg.get("id") or "")
    posted_at = parse_discord_timestamp(msg.get("timestamp"), fallback_snowflake=msg_id)

    text_parts: list[str] = []
    outer_content = str(msg.get("content") or "").strip()
    if outer_content:
        text_parts.append(outer_content)

    payloads: list[dict[str, Any]] = [msg]
    for snap in msg.get("message_snapshots") or []:
        if not isinstance(snap, dict):
            continue
        snap_msg = snap.get("message")
        if isinstance(snap_msg, dict):
            payloads.append(snap_msg)
            snap_content = str(snap_msg.get("content") or "").strip()
            if snap_content and snap_content not in text_parts:
                text_parts.append(snap_content)

    message_text = "\n".join(text_parts)
    items: list[ExtractedMedia] = []
    seen_item_ids: set[str] = set()
    skipped_oversize = 0
    embed_idx = 0

    for payload in payloads:
        for att in payload.get("attachments") or []:
            if not isinstance(att, dict):
                continue
            att_id = str(att.get("id") or "")
            url = str(att.get("url") or att.get("proxy_url") or "")
            filename = str(att.get("filename") or "")
            ctype = str(att.get("content_type") or "").strip().lower()

            if ctype:
                is_image = ctype.startswith("image/")
            else:
                is_image = _looks_like_image_path(filename) or _looks_like_image_path(url)

            if not is_image or not att_id or not url:
                continue

            size = int(att.get("size") or 0)
            if size > max_bytes:
                logger.warning(
                    "跳过超过 30MB 的 Discord 附件: msg=%s att=%s size=%d",
                    msg_id,
                    att_id,
                    size,
                )
                skipped_oversize += 1
                continue

            if att_id in seen_item_ids:
                continue
            seen_item_ids.add(att_id)

            flags = int(att.get("flags") or 0)
            is_spoiler = filename.startswith("SPOILER_") or bool(flags & (1 << 3))
            items.append(
                ExtractedMedia(
                    discord_item_id=att_id,
                    url=url,
                    is_spoiler=is_spoiler,
                    filename=filename,
                    size=size,
                )
            )

        for embed in payload.get("embeds") or []:
            cur_embed_idx = embed_idx
            embed_idx += 1
            if not isinstance(embed, dict):
                continue
            etype = str(embed.get("type") or "").strip().lower()
            if etype in ("gifv", "video"):
                continue
            if etype == "image":
                thumb = embed.get("thumbnail") if isinstance(embed.get("thumbnail"), dict) else {}
                url = str(embed.get("url") or thumb.get("url") or "")
            else:
                img_obj = embed.get("image") if isinstance(embed.get("image"), dict) else {}
                url = str(img_obj.get("url") or "")

            if not url:
                continue
            item_id = f"embed:{msg_id}:{cur_embed_idx}"
            if item_id in seen_item_ids:
                continue
            seen_item_ids.add(item_id)
            items.append(
                ExtractedMedia(
                    discord_item_id=item_id,
                    url=url,
                    is_spoiler=False,
                )
            )

    return ExtractedMessage(
        message_id=msg_id,
        posted_at=posted_at,
        message_text=message_text,
        items=items,
        skipped_oversize=skipped_oversize,
    )


def group_message_items(
    items: list[ExtractedMedia],
    *,
    merge: bool,
) -> list[list[ExtractedMedia]]:
    """按来源有效的 merge_message_images 开关对单条消息内的图片分组（12.4）。"""
    if not items:
        return []
    if merge:
        return [list(items)]
    return [[it] for it in items]


def _apply_l0_and_backfill(
    *,
    source_id: int,
    msg_id: str,
    discord_url: str,
    message_text: str,
    posted_at: datetime,
    group_items: list[ExtractedMedia],
) -> list[ExtractedMedia]:
    """执行 L0（discord_item_id 资产与墓碑查重）并在命中旧迁移记录时按 9.3 补全字段。"""
    if not group_items:
        return []

    from sqlalchemy import select
    from app.database import session_scope
    from app.models import Meme, MemeAsset, Tombstone

    item_ids = [it.discord_item_id for it in group_items]
    with session_scope() as session:
        existing_assets = session.scalars(
            select(MemeAsset).where(MemeAsset.discord_item_id.in_(item_ids))
        ).all()
        tombstone_ids = set(
            session.scalars(
                select(Tombstone.discord_item_id).where(
                    Tombstone.discord_item_id.in_(item_ids)
                )
            ).all()
        )
        asset_map = {a.discord_item_id: a for a in existing_assets if a.discord_item_id}

        remaining: list[ExtractedMedia] = []
        for it in group_items:
            asset = asset_map.get(it.discord_item_id)
            if asset is not None:
                meme = session.get(Meme, asset.meme_id)
                if meme is not None and not meme.discord_message_id:
                    meme.discord_message_id = msg_id
                    meme.discord_url = discord_url
                    meme.message_text = message_text
                    meme.source_id = source_id
                    meme.posted_at = posted_at
                    asset.discord_message_id = msg_id
                elif not asset.discord_message_id:
                    asset.discord_message_id = msg_id
                continue

            if it.discord_item_id in tombstone_ids:
                continue

            remaining.append(it)

        return remaining


class _MessageRefreshCache:
    """同一批次内按 message_id 缓存刷新后的附件 URL，避免多图同消息重复请求。"""

    def __init__(self, channel_id: str) -> None:
        self.channel_id = channel_id
        self._cache: dict[str, dict[str, ExtractedMedia] | None] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def get_refreshed_url(self, msg_id: str, discord_item_id: str) -> str | None:
        lock = self._locks.setdefault(msg_id, asyncio.Lock())
        async with lock:
            if msg_id not in self._cache:
                try:
                    fresh_msg = await discord_client.get_message(self.channel_id, msg_id)
                    extracted = extract_message_media(fresh_msg)
                    self._cache[msg_id] = {m.discord_item_id: m for m in extracted.items}
                except DiscordAccessError as exc:
                    logger.warning(
                        "刷新附件签名时无法读取原消息 (%s/%s): %s",
                        self.channel_id,
                        msg_id,
                        exc,
                    )
                    self._cache[msg_id] = None
        mapping = self._cache.get(msg_id)
        if not mapping:
            return None
        item = mapping.get(discord_item_id)
        return item.url if item else None


async def _download_item_with_refresh(
    item: ExtractedMedia,
    *,
    msg_id: str,
    refresh_cache: _MessageRefreshCache,
    sem: asyncio.Semaphore,
) -> bytes | None:
    """下载单个图片字节；遇 403/404 签名过期则刷新消息重试一次，仍失败返回 None（永久失败）。"""
    async with sem:
        try:
            return await discord_client.download_asset(item.url)
        except DiscordAssetNotFoundError:
            pass
        except DiscordPermanentAssetError as exc:
            logger.warning(
                "跳过永久失败附件 (msg=%s item=%s): %s",
                msg_id,
                item.discord_item_id,
                exc,
            )
            return None

    # 签名可能过期：拉取最新消息获取新 URL 重试一次（12.4）
    new_url = await refresh_cache.get_refreshed_url(msg_id, item.discord_item_id)
    if not new_url:
        logger.warning(
            "附件签名刷新后仍无有效链接，跳过 (msg=%s item=%s)",
            msg_id,
            item.discord_item_id,
        )
        return None

    async with sem:
        try:
            return await discord_client.download_asset(new_url)
        except DiscordPermanentAssetError as exc:
            logger.warning(
                "附件刷新签名后下载仍失败，按永久失败跳过 (msg=%s item=%s): %s",
                msg_id,
                item.discord_item_id,
                exc,
            )
            return None


def _set_source_error(source_id: int, error_msg: str) -> None:
    from app.database import session_scope
    from app.models import MemeSource

    with session_scope() as session:
        src = session.get(MemeSource, source_id)
        if src is not None:
            src.last_error = error_msg


def _mark_source_synced(source_id: int) -> None:
    from app.database import session_scope
    from app.models import MemeSource

    with session_scope() as session:
        src = session.get(MemeSource, source_id)
        if src is not None:
            src.last_error = ""
            src.last_synced_at = _utcnow()


def _advance_source_cursor(source_id: int, last_message_id: str) -> None:
    from app.database import session_scope
    from app.models import MemeSource

    with session_scope() as session:
        src = session.get(MemeSource, source_id)
        if src is not None:
            src.last_message_id = str(last_message_id)


async def _resolve_unknown_source(source_id: int) -> str | None:
    """对 kind=='unknown' 的来源调用 GET /channels/{id} 补全信息（12.4）。返回解析后的 kind。"""
    from sqlalchemy import select
    from app.database import session_scope
    from app.models import MemeSource

    with session_scope() as session:
        src = session.get(MemeSource, source_id)
        if src is None:
            return None
        if src.kind != "unknown":
            return src.kind
        channel_id = src.channel_id

    ch = await discord_client.get_channel(channel_id)
    kind = map_channel_type(ch.get("type")) or "channel"
    resolved_nsfw = await resolve_channel_nsfw(ch)
    guild_id = str(ch["guild_id"]) if ch.get("guild_id") else None
    parent_channel_id = str(ch["parent_id"]) if ch.get("parent_id") else None
    name = str(ch.get("name") or "")

    with session_scope() as session:
        src = session.get(MemeSource, source_id)
        if src is None:
            return None
        src.kind = kind
        if name:
            src.name = name
        if guild_id:
            src.guild_id = guild_id
        if kind == "thread" and parent_channel_id and src.parent_source_id is None:
            parent_forum = session.scalar(
                select(MemeSource).where(
                    MemeSource.channel_id == parent_channel_id,
                    MemeSource.kind == "forum",
                )
            )
            if parent_forum is not None:
                src.parent_source_id = parent_forum.id
        if src.is_nsfw is None and src.parent_source_id is None:
            src.is_nsfw = resolved_nsfw
        return src.kind


async def sync_forum_threads(forum_source_id: int) -> list[int]:
    """枚举 Forum 父来源下的活跃与公开归档子帖，登记缺失的子来源（12.3）。

    返回该 Forum 下所有子来源的 ID 列表。
    """
    from sqlalchemy import select
    from app.database import session_scope
    from app.models import MemeSource

    with session_scope() as session:
        forum = session.get(MemeSource, forum_source_id)
        if forum is None or forum.kind != "forum":
            return []
        forum_channel_id = forum.channel_id
        guild_id = forum.guild_id

    if not guild_id:
        ch = await discord_client.get_channel(forum_channel_id)
        guild_id = str(ch["guild_id"]) if ch.get("guild_id") else None
        ch_name = str(ch.get("name") or "")
        with session_scope() as session:
            forum = session.get(MemeSource, forum_source_id)
            if forum is not None:
                if guild_id:
                    forum.guild_id = guild_id
                if ch_name and not forum.name:
                    forum.name = ch_name

    active_threads = (
        await discord_client.get_active_threads(guild_id, parent_id=forum_channel_id)
        if guild_id
        else []
    )
    archived_threads = await discord_client.get_public_archived_threads(forum_channel_id)

    merged_by_id: dict[str, dict[str, Any]] = {}
    for t in (*archived_threads, *active_threads):
        tid = str(t.get("id") or "")
        if not tid:
            continue
        if t.get("parent_id") and str(t["parent_id"]) != str(forum_channel_id):
            continue
        merged_by_id[tid] = t

    sorted_tids = sorted(
        merged_by_id.keys(),
        key=lambda x: int(x) if x.isdigit() else 0,
    )

    with session_scope() as session:
        forum = session.get(MemeSource, forum_source_id)
        if forum is None:
            return []

        existing_sources = session.scalars(select(MemeSource)).all()
        by_channel_id = {s.channel_id: s for s in existing_sources}

        for tid in sorted_tids:
            tdata = merged_by_id[tid]
            tname = str(tdata.get("name") or "")
            tguild = str(tdata.get("guild_id") or guild_id or "") or None
            existing = by_channel_id.get(tid)
            if existing is None:
                child = MemeSource(
                    parent_source_id=forum.id,
                    channel_id=tid,
                    guild_id=tguild,
                    kind="thread",
                    name=tname,
                    note="",
                    enabled=None,
                    merge_message_images=None,
                    is_nsfw=None,
                    created_at=_utcnow(),
                )
                session.add(child)
                session.flush()
                by_channel_id[tid] = child
            else:
                if existing.parent_source_id is None:
                    existing.parent_source_id = forum.id
                if tname and existing.name != tname:
                    existing.name = tname
                if tguild and not existing.guild_id:
                    existing.guild_id = tguild

        forum.last_error = ""
        forum.last_synced_at = _utcnow()

        child_ids = list(
            session.scalars(
                select(MemeSource.id)
                .where(MemeSource.parent_source_id == forum.id)
                .order_by(MemeSource.id.asc())
            ).all()
        )
        return child_ids


@dataclass(slots=True)
class _BatchGroupPlan:
    msg_id: str
    discord_url: str
    message_text: str
    posted_at: datetime
    remaining_items: list[ExtractedMedia]


async def _sync_leaf_source(source_id: int, progress: Any) -> None:
    """增量同步单个叶子来源（channel / thread）（12.4）。"""
    from app.database import session_scope
    from app.models import MemeSource
    from app.services.ingest import IngestImage, IngestMeta, ingest_meme

    with session_scope() as session:
        src = session.get(MemeSource, source_id)
        if src is None:
            return
        parent = (
            session.get(MemeSource, src.parent_source_id)
            if src.parent_source_id is not None
            else None
        )
        channel_id = src.channel_id
        guild_id = src.guild_id or (parent.guild_id if parent else None)
        cursor = src.last_message_id or "0"
        eff = resolve_effective_settings(src, parent)
        merge_images = eff["merge_message_images"]
        is_nsfw = eff["is_nsfw"]

    concurrency = _get_download_concurrency()

    try:
        while True:
            raw_messages = await discord_client.get_messages(
                channel_id,
                after=cursor,
                limit=100,
            )
            if not raw_messages:
                break

            sorted_messages = sorted(raw_messages, key=lambda m: int(m["id"]))
            progress.messages_scanned += len(sorted_messages)

            plans: list[_BatchGroupPlan] = []
            oversize_skipped = 0

            for msg in sorted_messages:
                extracted = extract_message_media(msg)
                oversize_skipped += extracted.skipped_oversize
                if not extracted.items:
                    continue
                msg_guild_id = (
                    str(msg["guild_id"]) if msg.get("guild_id") else guild_id
                )
                msg_url = format_message_link(
                    msg_guild_id,
                    channel_id,
                    extracted.message_id,
                )
                groups = group_message_items(extracted.items, merge=merge_images)
                for grp in groups:
                    remaining = await asyncio.to_thread(
                        _apply_l0_and_backfill,
                        source_id=source_id,
                        msg_id=extracted.message_id,
                        discord_url=msg_url,
                        message_text=extracted.message_text,
                        posted_at=extracted.posted_at,
                        group_items=grp,
                    )
                    plans.append(
                        _BatchGroupPlan(
                            msg_id=extracted.message_id,
                            discord_url=msg_url,
                            message_text=extracted.message_text,
                            posted_at=extracted.posted_at,
                            remaining_items=remaining,
                        )
                    )

            progress.skipped += oversize_skipped
            progress.batch_done = 0
            progress.batch_total = len(plans)

            sem = asyncio.Semaphore(concurrency)
            refresh_cache = _MessageRefreshCache(channel_id)

            # 对本批所有需下载的图片并发启动下载任务（受 DOWNLOAD_CONCURRENCY 限制）
            plan_tasks: list[list[tuple[ExtractedMedia, asyncio.Task[bytes | None]]]] = []
            all_tasks: list[asyncio.Task[bytes | None]] = []
            for plan in plans:
                group_tasks: list[tuple[ExtractedMedia, asyncio.Task[bytes | None]]] = []
                for item in plan.remaining_items:
                    t = asyncio.create_task(
                        _download_item_with_refresh(
                            item,
                            msg_id=plan.msg_id,
                            refresh_cache=refresh_cache,
                            sem=sem,
                        )
                    )
                    group_tasks.append((item, t))
                    all_tasks.append(t)
                plan_tasks.append(group_tasks)

            try:
                for plan, group_tasks in zip(plans, plan_tasks):
                    if not group_tasks:
                        progress.skipped += 1
                        progress.batch_done += 1
                        continue

                    ingest_images: list[IngestImage] = []
                    for item, task in group_tasks:
                        data = await task
                        if data is not None:
                            ingest_images.append(
                                IngestImage(
                                    data=data,
                                    discord_item_id=item.discord_item_id,
                                    discord_message_id=plan.msg_id,
                                    is_spoiler=item.is_spoiler,
                                )
                            )

                    if not ingest_images:
                        # 组内所有图片均为永久下载失败（如 404），记错误但不阻塞游标
                        progress.errors += 1
                        progress.batch_done += 1
                        continue

                    meta = IngestMeta(
                        source_type="discord",
                        manual=False,
                        source_id=source_id,
                        discord_message_id=plan.msg_id,
                        discord_url=plan.discord_url,
                        message_text=plan.message_text,
                        posted_at=plan.posted_at,
                        is_nsfw=is_nsfw,
                        is_spoiler=any(img.is_spoiler for img in ingest_images),
                    )
                    res = await ingest_meme(ingest_images, meta)
                    if res.kind == "created":
                        progress.created += 1
                    elif res.kind in ("exists", "skipped"):
                        progress.skipped += 1
                    else:
                        logger.warning(
                            "Discord 图片解码校验失败，按永久失败跳过 (msg=%s): %s",
                            plan.msg_id,
                            getattr(res, "message", ""),
                        )
                        progress.errors += 1

                    progress.batch_done += 1
            except BaseException:
                for t in all_tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*all_tasks, return_exceptions=True)
                raise

            # 本批全部完成，推进游标为本批最大 snowflake ID 并提交（12.4）
            max_msg_id = str(sorted_messages[-1]["id"])
            await asyncio.to_thread(_advance_source_cursor, source_id, max_msg_id)
            cursor = max_msg_id

            if len(raw_messages) < 100:
                break

        await asyncio.to_thread(_mark_source_synced, source_id)
    except DiscordAccessError as exc:
        logger.warning("来源访问被拒绝或不存在 (source_id=%d): %s", source_id, exc)
        await asyncio.to_thread(_set_source_error, source_id, exc.message)
        progress.errors += 1
    except DiscordTemporaryError as exc:
        logger.error("来源同步遇到临时错误，保留当前游标停止本来源 (source_id=%d): %s", source_id, exc)
        await asyncio.to_thread(_set_source_error, source_id, exc.message)
        progress.errors += 1


def _summary_from_progress(progress: Any) -> dict[str, Any]:
    return {
        "messages_scanned": int(getattr(progress, "messages_scanned", 0)),
        "created": int(getattr(progress, "created", 0)),
        "skipped": int(getattr(progress, "skipped", 0)),
        "errors": int(getattr(progress, "errors", 0)),
        "configured": bool(getattr(progress, "configured", True)),
    }


async def sync_all(progress: Any | None = None) -> dict[str, Any]:
    """依次增量同步全部有效启用的来源（含未知类型解析与 Forum 子帖枚举）。"""
    prog = progress if progress is not None else _LocalFetchProgress(running=True)
    if not discord_client.is_discord_configured():
        prog.configured = False
        return _summary_from_progress(prog)
    prog.configured = True

    from sqlalchemy import select
    from app.database import session_scope
    from app.models import MemeSource

    # 1. 先解析有效启用的 unknown 来源
    with session_scope() as session:
        all_sources = session.scalars(
            select(MemeSource).order_by(MemeSource.id.asc())
        ).all()
        by_id = {s.id: s for s in all_sources}
        unknown_ids = [
            s.id
            for s in all_sources
            if s.kind == "unknown"
            and effective_enabled(s, by_id.get(s.parent_source_id) if s.parent_source_id else None)
        ]

    for uid in unknown_ids:
        try:
            await _resolve_unknown_source(uid)
        except DiscordAuthError as exc:
            logger.error("Discord Token 鉴权失败: %s", exc)
            await asyncio.to_thread(_set_source_error, uid, exc.message)
            prog.errors += 1
            return _summary_from_progress(prog)
        except DiscordError as exc:
            logger.warning("解析未知类型来源失败 (source_id=%d): %s", uid, exc)
            await asyncio.to_thread(_set_source_error, uid, exc.message)
            prog.errors += 1

    # 2. 枚举所有有效启用的 Forum 父来源下的帖子
    with session_scope() as session:
        forum_ids = [
            s.id
            for s in session.scalars(
                select(MemeSource)
                .where(MemeSource.kind == "forum")
                .order_by(MemeSource.id.asc())
            ).all()
            if effective_enabled(s, None)
        ]

    for fid in forum_ids:
        try:
            await sync_forum_threads(fid)
        except DiscordAuthError as exc:
            logger.error("Discord Token 鉴权失败: %s", exc)
            await asyncio.to_thread(_set_source_error, fid, exc.message)
            prog.errors += 1
            return _summary_from_progress(prog)
        except DiscordError as exc:
            logger.warning("枚举 Forum 子帖失败 (source_id=%d): %s", fid, exc)
            await asyncio.to_thread(_set_source_error, fid, exc.message)
            prog.errors += 1

    # 3. 收集所有有效启用的叶子来源（channel / thread），依次同步
    with session_scope() as session:
        all_sources = session.scalars(
            select(MemeSource).order_by(MemeSource.id.asc())
        ).all()
        by_id = {s.id: s for s in all_sources}
        leaf_targets: list[tuple[int, str]] = []
        for s in all_sources:
            if s.kind not in ("channel", "thread"):
                continue
            parent = by_id.get(s.parent_source_id) if s.parent_source_id else None
            if not effective_enabled(s, parent):
                continue
            display_name = s.note or s.name or s.channel_id
            leaf_targets.append((s.id, display_name))

    prog.source_total = len(leaf_targets)
    for idx, (sid, sname) in enumerate(leaf_targets, start=1):
        prog.source_index = idx
        prog.source_name = sname
        prog.batch_done = 0
        prog.batch_total = 0
        try:
            await _sync_leaf_source(sid, prog)
        except DiscordAuthError as exc:
            logger.error("Discord Token 鉴权失败: %s", exc)
            await asyncio.to_thread(_set_source_error, sid, exc.message)
            prog.errors += 1
            break

    return _summary_from_progress(prog)


async def sync_source(source_id: int, progress: Any | None = None) -> dict[str, Any]:
    """同步指定单个来源（若为 Forum 则先枚举子帖再同步其启用的子帖）。"""
    prog = progress if progress is not None else _LocalFetchProgress(running=True)
    if not discord_client.is_discord_configured():
        prog.configured = False
        return _summary_from_progress(prog)
    prog.configured = True

    from app.database import session_scope
    from app.models import MemeSource

    with session_scope() as session:
        src = session.get(MemeSource, source_id)
        if src is None:
            return _summary_from_progress(prog)
        kind = src.kind
        sname = src.note or src.name or src.channel_id

    if kind == "unknown":
        try:
            resolved = await _resolve_unknown_source(source_id)
            kind = resolved or "channel"
        except DiscordError as exc:
            await asyncio.to_thread(_set_source_error, source_id, exc.message)
            prog.errors += 1
            return _summary_from_progress(prog)

    if kind == "forum":
        try:
            child_ids = await sync_forum_threads(source_id)
        except DiscordError as exc:
            await asyncio.to_thread(_set_source_error, source_id, exc.message)
            prog.errors += 1
            return _summary_from_progress(prog)

        leaf_targets: list[tuple[int, str]] = []
        with session_scope() as session:
            forum = session.get(MemeSource, source_id)
            for cid in child_ids:
                child = session.get(MemeSource, cid)
                if child is not None and effective_enabled(child, forum):
                    leaf_targets.append((child.id, child.note or child.name or child.channel_id))

        prog.source_total = len(leaf_targets)
        for idx, (cid, cname) in enumerate(leaf_targets, start=1):
            prog.source_index = idx
            prog.source_name = cname
            prog.batch_done = 0
            prog.batch_total = 0
            try:
                await _sync_leaf_source(cid, prog)
            except DiscordAuthError as exc:
                await asyncio.to_thread(_set_source_error, cid, exc.message)
                prog.errors += 1
                break
        return _summary_from_progress(prog)

    prog.source_total = 1
    prog.source_index = 1
    prog.source_name = sname
    prog.batch_done = 0
    prog.batch_total = 0
    try:
        await _sync_leaf_source(source_id, prog)
    except DiscordAuthError as exc:
        await asyncio.to_thread(_set_source_error, source_id, exc.message)
        prog.errors += 1
    return _summary_from_progress(prog)


def reset_source_cursor(source_id: int) -> bool:
    """重置来源游标（Forum 同时重置所有子来源游标）。不存在时返回 False。"""
    from sqlalchemy import select
    from app.database import session_scope
    from app.models import MemeSource

    with session_scope() as session:
        src = session.get(MemeSource, source_id)
        if src is None:
            return False
        src.last_message_id = None
        if src.kind == "forum":
            children = session.scalars(
                select(MemeSource).where(MemeSource.parent_source_id == source_id)
            ).all()
            for child in children:
                child.last_message_id = None
        return True


async def rescan(source_id: int, progress: Any | None = None) -> dict[str, Any]:
    """重置指定来源游标并执行全量扫描（12.6）。"""
    ok = await asyncio.to_thread(reset_source_cursor, source_id)
    if not ok:
        prog = progress if progress is not None else _LocalFetchProgress()
        return _summary_from_progress(prog)
    return await sync_source(source_id, progress)


def _clear_tombstones_by_discord_item_ids(item_ids: list[str]) -> None:
    if not item_ids:
        return
    try:
        from sqlalchemy import delete
        from app.database import session_scope
        from app.models import Tombstone

        with session_scope() as session:
            session.execute(
                delete(Tombstone).where(Tombstone.discord_item_id.in_(item_ids))
            )
    except Exception:
        pass


async def import_message(
    url: str,
    *,
    merge: bool = True,
    tags: list[str] | None = None,
    is_spoiler: bool = False,
    is_nsfw: bool = False,
) -> list[dict[str, Any]]:
    """导入单条 Discord 消息中的图片（12.7，供 POST /api/admin/import/message 调用）。"""
    from sqlalchemy import select
    from app.database import session_scope
    from app.models import MemeSource
    from app.services.ingest import IngestImage, IngestMeta, ingest_meme

    guild_id, channel_id, message_id = parse_link(url)
    if not channel_id or not message_id:
        return [
            {
                "index": 0,
                "kind": "invalid",
                "meme_id": None,
                "message": "无效的 Discord 消息链接（需包含频道 ID 与消息 ID）",
                "unblocked": False,
                "dropped": [],
            }
        ]

    source_id: int | None = None
    src_nsfw = False
    with session_scope() as session:
        src = session.scalar(
            select(MemeSource).where(MemeSource.channel_id == channel_id)
        )
        if src is not None:
            source_id = src.id
            if not guild_id and src.guild_id:
                guild_id = src.guild_id
            parent = (
                session.get(MemeSource, src.parent_source_id)
                if src.parent_source_id is not None
                else None
            )
            src_nsfw = effective_nsfw(src, parent)

    try:
        msg = await discord_client.get_message(channel_id, message_id)
    except DiscordError as exc:
        return [
            {
                "index": 0,
                "kind": "invalid",
                "meme_id": None,
                "message": exc.message,
                "unblocked": False,
                "dropped": [],
            }
        ]

    if not guild_id and msg.get("guild_id"):
        guild_id = str(msg["guild_id"])
    if not guild_id:
        try:
            ch = await discord_client.get_channel(channel_id)
            if ch.get("guild_id"):
                guild_id = str(ch["guild_id"])
            if source_id is None:
                src_nsfw = await resolve_channel_nsfw(ch)
        except DiscordError:
            pass

    extracted = extract_message_media(msg)
    if not extracted.items:
        return [
            {
                "index": 0,
                "kind": "invalid",
                "meme_id": None,
                "message": "该消息中没有可导入的图片",
                "unblocked": False,
                "dropped": [],
            }
        ]

    sem = asyncio.Semaphore(_get_download_concurrency())
    refresh_cache = _MessageRefreshCache(channel_id)
    downloaded_tasks = [
        asyncio.create_task(
            _download_item_with_refresh(
                it,
                msg_id=extracted.message_id,
                refresh_cache=refresh_cache,
                sem=sem,
            )
        )
        for it in extracted.items
    ]
    raw_bytes_list = await asyncio.gather(*downloaded_tasks)

    msg_link = format_message_link(guild_id, channel_id, extracted.message_id)
    initial_tags = list(tags or [])
    final_nsfw = bool(is_nsfw or src_nsfw)

    if merge:
        ingest_imgs: list[IngestImage] = []
        used_item_ids: list[str] = []
        for it, data in zip(extracted.items, raw_bytes_list):
            if data is not None:
                ingest_imgs.append(
                    IngestImage(
                        data=data,
                        discord_item_id=it.discord_item_id,
                        discord_message_id=extracted.message_id,
                        is_spoiler=bool(is_spoiler or it.is_spoiler),
                    )
                )
                used_item_ids.append(it.discord_item_id)
        if not ingest_imgs:
            return [
                {
                    "index": 0,
                    "kind": "invalid",
                    "meme_id": None,
                    "message": "消息中的图片下载失败",
                    "unblocked": False,
                    "dropped": [],
                }
            ]
        meta = IngestMeta(
            source_type="discord",
            manual=True,
            source_id=source_id,
            discord_message_id=extracted.message_id,
            discord_url=msg_link,
            message_text=extracted.message_text,
            posted_at=extracted.posted_at,
            is_nsfw=final_nsfw,
            is_spoiler=any(img.is_spoiler for img in ingest_imgs),
            initial_tags=initial_tags,
        )
        res = await ingest_meme(ingest_imgs, meta)
        if res.kind == "created":
            await asyncio.to_thread(_clear_tombstones_by_discord_item_ids, used_item_ids)
        if hasattr(res, "to_dict"):
            return [res.to_dict(index=0)]
        return [
            {
                "index": 0,
                "kind": res.kind,
                "meme_id": getattr(res, "meme_id", None),
                "message": getattr(res, "message", ""),
                "unblocked": bool(getattr(res, "unblocked", False)),
                "dropped": [
                    d.to_dict() if hasattr(d, "to_dict") else d
                    for d in (getattr(res, "dropped", None) or [])
                ],
            }
        ]

    results: list[dict[str, Any]] = []
    for idx, (it, data) in enumerate(zip(extracted.items, raw_bytes_list)):
        if data is None:
            results.append(
                {
                    "index": idx,
                    "kind": "invalid",
                    "meme_id": None,
                    "message": f"第 {idx + 1} 张图片下载失败",
                    "unblocked": False,
                    "dropped": [],
                }
            )
            continue
        item_spoiler = bool(is_spoiler or it.is_spoiler)
        meta = IngestMeta(
            source_type="discord",
            manual=True,
            source_id=source_id,
            discord_message_id=extracted.message_id,
            discord_url=msg_link,
            message_text=extracted.message_text,
            posted_at=extracted.posted_at,
            is_nsfw=final_nsfw,
            is_spoiler=item_spoiler,
            initial_tags=initial_tags,
        )
        res = await ingest_meme(
            [
                IngestImage(
                    data=data,
                    discord_item_id=it.discord_item_id,
                    discord_message_id=extracted.message_id,
                    is_spoiler=item_spoiler,
                )
            ],
            meta,
        )
        if res.kind == "created":
            await asyncio.to_thread(
                _clear_tombstones_by_discord_item_ids,
                [it.discord_item_id],
            )
        if hasattr(res, "to_dict"):
            results.append(res.to_dict(index=idx))
        else:
            results.append(
                {
                    "index": idx,
                    "kind": res.kind,
                    "meme_id": getattr(res, "meme_id", None),
                    "message": getattr(res, "message", ""),
                    "unblocked": bool(getattr(res, "unblocked", False)),
                    "dropped": [
                        d.to_dict() if hasattr(d, "to_dict") else d
                        for d in (getattr(res, "dropped", None) or [])
                    ],
                }
            )
    return results
