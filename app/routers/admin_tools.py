from __future__ import annotations

import asyncio
from collections.abc import Iterator
import functools
import json
from typing import Any, Literal, NoReturn

import anyio
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.auth import require_admin
from app.database import get_db, session_scope
from app.models import Meme, MemeSource, TagAlias, Tombstone
from app.schemas import asset_to_admin_out, iso_z, meme_to_admin_out, utcnow
from app.services import memes as memes_service
from app.services import worker
from app.services.memes import MemeServiceError
from app.settings import SETTINGS, get_setting

router = APIRouter(
    prefix="/api/admin",
    tags=["admin-tools"],
    dependencies=[Depends(require_admin)],
)

EXPORT_BATCH_SIZE = 200


def _run_async(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """在普通 def 路由线程中桥接调用 async 服务函数（E-02）。"""
    call = functools.partial(fn, *args, **kwargs)
    try:
        return anyio.from_thread.run(call)
    except RuntimeError:
        return asyncio.run(call())


def _raise_service_error(exc: MemeServiceError) -> NoReturn:
    raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


class RenameTagIn(BaseModel):
    from_tag: str | None = None
    to_tag: str | None = None
    source_tag: str | None = None
    target_tag: str | None = None
    # 兼容前端同时传 {from, to}
    model_config = {"extra": "allow"}


class DeleteTagIn(BaseModel):
    tag: str
    drop_future: bool = False


class ResolveDuplicateIn(BaseModel):
    asset_a: int
    asset_b: int
    keep: Literal["left", "right"] | int | str
    merge_tags: bool = False


class DismissDuplicateIn(BaseModel):
    asset_a: int
    asset_b: int


# ---------------------------------------------------------------------------
# 标签与别名治理（16.5 / 18.2 / 21.5）
# ---------------------------------------------------------------------------


@router.get("/tags")
def list_admin_tags(
    sort: Literal["count", "name"] = Query(default="count"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    items = memes_service.list_tags(db, sort=sort)
    return {"items": items}


@router.post("/tags/rename")
def rename_admin_tag(
    payload: RenameTagIn,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    extra = payload.model_extra or {}
    raw_from = payload.from_tag or payload.source_tag or extra.get("from") or ""
    raw_to = payload.to_tag or payload.target_tag or extra.get("to") or ""
    try:
        return memes_service.rename_tag(db, str(raw_from), str(raw_to))
    except MemeServiceError as exc:
        _raise_service_error(exc)


@router.post("/tags/delete")
def delete_admin_tag(
    body: DeleteTagIn,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        return memes_service.delete_tag(
            db, body.tag, drop_future=body.drop_future
        )
    except MemeServiceError as exc:
        _raise_service_error(exc)


@router.get("/tag-aliases")
def list_admin_tag_aliases(
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return {"items": memes_service.list_tag_aliases(db)}


@router.delete("/tag-aliases")
def delete_admin_tag_alias_query(
    source_tag: str | None = Query(default=None),
    body: dict[str, Any] | None = Body(default=None),
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    target = source_tag or (str(body.get("source_tag") or "") if isinstance(body, dict) else "")
    if not target:
        raise HTTPException(status_code=400, detail="缺少 source_tag 参数")
    if not memes_service.delete_tag_alias(db, target):
        raise HTTPException(status_code=404, detail="标签别名不存在")
    return {"ok": True}


@router.delete("/tag-aliases/{source_tag:path}")
def delete_admin_tag_alias_path(
    source_tag: str,
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    if not memes_service.delete_tag_alias(db, source_tag):
        raise HTTPException(status_code=404, detail="标签别名不存在")
    return {"ok": True}


# ---------------------------------------------------------------------------
# 疑似重复对比与裁决（16.6 / 18.2 / 21.5）
# ---------------------------------------------------------------------------


@router.get("/duplicates")
def list_admin_duplicates(
    threshold: int | None = Query(default=None, ge=0, le=12),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    rows = memes_service.list_duplicates(db, threshold=threshold)
    items: list[dict[str, Any]] = []
    for row in rows:
        left_asset_out = asset_to_admin_out(row["left_asset"])
        right_asset_out = asset_to_admin_out(row["right_asset"])
        left_meme_out = meme_to_admin_out(row["left_meme"])
        right_meme_out = meme_to_admin_out(row["right_meme"])
        items.append(
            {
                "asset_a": row["asset_a"],
                "asset_b": row["asset_b"],
                "phash_dist": row["phash_dist"],
                "dhash_dist": row["dhash_dist"],
                "status": row["status"],
                "left": {
                    "asset_id": row["asset_a"],
                    "meme_id": left_meme_out.id,
                    "asset": left_asset_out,
                    "meme": left_meme_out,
                },
                "right": {
                    "asset_id": row["asset_b"],
                    "meme_id": right_meme_out.id,
                    "asset": right_asset_out,
                    "meme": right_meme_out,
                },
            }
        )
    return {"items": items}


@router.post("/duplicates/resolve")
def resolve_admin_duplicate(
    body: ResolveDuplicateIn,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        return memes_service.resolve_duplicate(
            db,
            asset_a=body.asset_a,
            asset_b=body.asset_b,
            keep=body.keep,
            merge_tags=body.merge_tags,
        )
    except MemeServiceError as exc:
        _raise_service_error(exc)


@router.post("/duplicates/dismiss")
def dismiss_admin_duplicate(
    body: DismissDuplicateIn,
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    if not memes_service.dismiss_duplicate(
        db, asset_a=body.asset_a, asset_b=body.asset_b
    ):
        raise HTTPException(status_code=404, detail="疑似重复对不存在")
    return {"ok": True}


# ---------------------------------------------------------------------------
# 墓碑记录管理（18.2 / 21.5）
# ---------------------------------------------------------------------------


@router.get("/tombstones")
def list_admin_tombstones(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=200, ge=1, le=500),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    res = memes_service.list_tombstones(db, page=page, page_size=page_size)
    items = [
        {
            "id": t.id,
            "discord_item_id": t.discord_item_id,
            "sha256": t.sha256,
            "meme_title": t.meme_title or "",
            "created_at": iso_z(t.created_at),
        }
        for t in res["items"]
    ]
    return {
        "total": res["total"],
        "page": res["page"],
        "page_size": res["page_size"],
        "has_more": res["has_more"],
        "items": items,
    }


@router.delete("/tombstones/{tombstone_id}")
def delete_admin_tombstone(
    tombstone_id: int,
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    if not memes_service.delete_tombstone(db, tombstone_id):
        raise HTTPException(status_code=404, detail="墓碑记录不存在")
    return {"ok": True}


# ---------------------------------------------------------------------------
# 维护任务（14.4 / 18.2 / 21.5）
# ---------------------------------------------------------------------------


@router.post("/maintenance/{kind}")
def trigger_admin_maintenance(
    kind: Literal["backfill", "similar", "reindex", "orphans"],
    body: dict[str, Any] | None = Body(default=None),
) -> dict[str, Any]:
    """触发单通道维护任务；orphans 支持先扫描数量与大小（dry_run / mode='scan'）再确认删除（21.5）。"""
    payload = body or {}
    if kind == "orphans":
        is_scan_only = (
            payload.get("dry_run") is True
            or payload.get("mode") == "scan"
            or payload.get("confirm") is False
        )
        if is_scan_only:
            scan = worker.scan_orphan_files()
            return {
                "status": "ok",
                "mode": "scan",
                "count": scan["count"],
                "total_bytes": scan["total_bytes"],
                "files": scan["files"],
            }

    res = worker.trigger_maintenance(kind)
    if res.get("status") == "stopped":
        return _run_async(worker.run_maintenance, kind)
    return res


# ---------------------------------------------------------------------------
# 元数据流式导出（第 23 节，严禁包含任何 secret 配置）
# ---------------------------------------------------------------------------


def _serialize_meme_for_export(m: Meme) -> dict[str, Any]:
    ordered_assets = sorted(m.assets or [], key=lambda a: a.sort_order)
    return {
        "id": m.id,
        "source_type": m.source_type,
        "source_id": m.source_id,
        "title": m.title or "",
        "description": m.description or "",
        "text_content": m.text_content or "",
        "tags": list(m.tags or []),
        "group_hash": m.group_hash,
        "discord_url": m.discord_url,
        "original_url": m.original_url,
        "discord_message_id": m.discord_message_id,
        "message_text": m.message_text or "",
        "is_spoiler": bool(m.is_spoiler),
        "is_nsfw": bool(m.is_nsfw),
        "posted_at": iso_z(m.posted_at),
        "created_at": iso_z(m.created_at),
        "analysis_status": m.analysis_status,
        "next_attempt_at": iso_z(m.next_attempt_at),
        "retry_count": int(m.retry_count or 0),
        "error_message": m.error_message or "",
        "is_manual_edited": bool(m.is_manual_edited),
        "prompt_version": m.prompt_version or "",
        "assets": [
            {
                "id": a.id,
                "sort_order": a.sort_order,
                "filename": a.filename,
                "thumb_filename": a.thumb_filename,
                "preview_filename": a.preview_filename,
                "mime_type": a.mime_type,
                "is_animated": bool(a.is_animated),
                "width": a.width,
                "height": a.height,
                "file_size": a.file_size,
                "sha256": a.sha256,
                "phash": a.phash,
                "dhash": a.dhash,
                "discord_item_id": a.discord_item_id,
                "discord_message_id": a.discord_message_id,
            }
            for a in ordered_assets
        ],
    }


def _stream_export_json(exported_at_iso: str) -> Iterator[str]:
    non_secret_settings = {
        key: get_setting(key)
        for key, spec in SETTINGS.items()
        if not spec.secret
    }

    yield (
        "{\n"
        '  "format": "meme-search-export",\n'
        '  "version": 1,\n'
        f'  "exported_at": {json.dumps(exported_at_iso)},\n'
        f'  "settings": {json.dumps(non_secret_settings, ensure_ascii=False)},\n'
    )

    with session_scope() as session:
        sources = list(
            session.scalars(select(MemeSource).order_by(MemeSource.id.asc())).all()
        )
        sources_out = [
            {
                "id": s.id,
                "parent_source_id": s.parent_source_id,
                "channel_id": s.channel_id,
                "guild_id": s.guild_id,
                "kind": s.kind,
                "name": s.name or "",
                "note": s.note or "",
                "enabled": s.enabled,
                "merge_message_images": s.merge_message_images,
                "is_nsfw": s.is_nsfw,
                "last_message_id": s.last_message_id,
                "last_synced_at": iso_z(s.last_synced_at),
                "last_error": s.last_error or "",
                "created_at": iso_z(s.created_at),
            }
            for s in sources
        ]
        yield f'  "sources": {json.dumps(sources_out, ensure_ascii=False)},\n'

        yield '  "memes": ['
        last_id = 0
        first_meme = True
        while True:
            batch = list(
                session.scalars(
                    select(Meme)
                    .where(Meme.id > last_id)
                    .order_by(Meme.id.asc())
                    .limit(EXPORT_BATCH_SIZE)
                    .options(selectinload(Meme.assets))
                ).all()
            )
            if not batch:
                break
            for m in batch:
                prefix = "\n    " if first_meme else ",\n    "
                first_meme = False
                yield prefix + json.dumps(
                    _serialize_meme_for_export(m), ensure_ascii=False
                )
            last_id = batch[-1].id
            session.expunge_all()
        yield ("\n  ],\n" if not first_meme else "],\n")

        aliases = list(
            session.scalars(
                select(TagAlias).order_by(TagAlias.source_tag.asc())
            ).all()
        )
        aliases_out = [
            {"source_tag": a.source_tag, "target_tag": a.target_tag}
            for a in aliases
        ]
        yield f'  "tag_aliases": {json.dumps(aliases_out, ensure_ascii=False)},\n'

        tombstones = list(
            session.scalars(
                select(Tombstone).order_by(Tombstone.id.asc())
            ).all()
        )
        tombstones_out = [
            {
                "id": t.id,
                "discord_item_id": t.discord_item_id,
                "sha256": t.sha256,
                "meme_title": t.meme_title or "",
                "created_at": iso_z(t.created_at),
            }
            for t in tombstones
        ]
        yield f'  "tombstones": {json.dumps(tombstones_out, ensure_ascii=False)}\n'

    yield "}\n"


@router.get("/export.json")
def export_metadata_json() -> StreamingResponse:
    """流式导出全部元数据 JSON，不含任何 secret 配置（第 23 节 / 18.2 / T-11）。"""
    now = utcnow()
    date_str = now.strftime("%Y-%m-%d")
    exported_at = iso_z(now)
    headers = {
        "Content-Disposition": f"attachment; filename=meme-search-export-{date_str}.json"
    }
    return StreamingResponse(
        _stream_export_json(exported_at),
        media_type="application/json; charset=utf-8",
        headers=headers,
    )
