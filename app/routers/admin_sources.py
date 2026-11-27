from __future__ import annotations

import asyncio
import functools
import json
from typing import Any, Literal

import anyio
from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, StrictBool
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.auth import require_admin
from app.database import get_db
from app.models import Meme, MemeSource
from app.schemas import iso_z, utcnow
from app.services import discord_client, ingest, sync, worker
from app.services import memes as memes_service
from app.settings import get_internal, set_internal

router = APIRouter(
    prefix="/api/admin",
    tags=["admin-sources"],
    dependencies=[Depends(require_admin)],
)


def _run_async(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """在普通 def 路由线程（Starlette AnyIO 线程池）中安全调用 async 服务函数（E-02）。"""
    call = functools.partial(fn, *args, **kwargs)
    try:
        return anyio.from_thread.run(call)
    except RuntimeError:
        return asyncio.run(call())


def _parse_form_tags(raw_tags: list[str] | None) -> list[str]:
    if not raw_tags:
        return []
    parsed: list[str] = []
    for entry in raw_tags:
        s = (entry or "").strip()
        if not s:
            continue
        if s.startswith("[") and s.endswith("]"):
            try:
                arr = json.loads(s)
                if isinstance(arr, list):
                    parsed.extend(str(x).strip() for x in arr if str(x).strip())
                    continue
            except ValueError:
                pass
        for part in s.replace("，", ",").split(","):
            clean = part.strip()
            if clean:
                parsed.append(clean)
    return parsed


def _serialize_source_node(
    src: MemeSource,
    *,
    parent: MemeSource | None,
    direct_counts: dict[int, int],
    children_nodes: list[dict[str, Any]],
) -> dict[str, Any]:
    eff = sync.resolve_effective_settings(src, parent)
    guild_id = src.guild_id or (parent.guild_id if parent else None)
    own_count = direct_counts.get(src.id, 0)
    total_count = own_count + sum(int(c.get("meme_count", 0)) for c in children_nodes)
    return {
        "id": src.id,
        "parent_source_id": src.parent_source_id,
        "channel_id": src.channel_id,
        "guild_id": src.guild_id,
        "kind": src.kind,
        "name": src.name,
        "note": src.note,
        "url": discord_client.format_channel_link(guild_id, src.channel_id),
        "enabled": src.enabled,
        "merge_message_images": src.merge_message_images,
        "is_nsfw": src.is_nsfw,
        "effective_enabled": eff["enabled"],
        "effective_merge_message_images": eff["merge_message_images"],
        "effective_is_nsfw": eff["is_nsfw"],
        "meme_count": total_count,
        "last_message_id": src.last_message_id,
        "last_synced_at": iso_z(src.last_synced_at),
        "last_error": src.last_error or "",
        "created_at": iso_z(src.created_at),
        "children": children_nodes,
    }


def _build_sources_tree(db: Session) -> list[dict[str, Any]]:
    all_sources = list(
        db.scalars(select(MemeSource).order_by(MemeSource.id.asc())).all()
    )
    if not all_sources:
        return []

    count_rows = db.execute(
        select(Meme.source_id, func.count(Meme.id))
        .where(Meme.source_id.is_not(None))
        .group_by(Meme.source_id)
    ).all()
    direct_counts = {int(sid): int(cnt) for sid, cnt in count_rows if sid is not None}

    by_id = {s.id: s for s in all_sources}
    children_by_parent: dict[int, list[MemeSource]] = {}
    roots: list[MemeSource] = []

    for s in all_sources:
        if s.parent_source_id is not None and s.parent_source_id in by_id:
            children_by_parent.setdefault(s.parent_source_id, []).append(s)
        else:
            roots.append(s)

    tree: list[dict[str, Any]] = []
    for root in roots:
        child_objs = children_by_parent.get(root.id, [])
        child_nodes = [
            _serialize_source_node(
                c,
                parent=root,
                direct_counts=direct_counts,
                children_nodes=[],
            )
            for c in child_objs
        ]
        tree.append(
            _serialize_source_node(
                root,
                parent=None,
                direct_counts=direct_counts,
                children_nodes=child_nodes,
            )
        )
    return tree


class PreviewSourcesIn(BaseModel):
    lines: list[str] | str | None = None
    text: str | None = None


class CreateSourceItemIn(BaseModel):
    channel_id: str | None = None
    url: str | None = None
    guild_id: str | None = None
    parent_channel_id: str | None = None
    parent_source_id: int | None = None
    kind: Literal["channel", "thread", "forum", "unknown"] = "channel"
    name: str = ""
    note: str = ""
    enabled: bool = True
    # 规格 12.2：添加来源时必须显式选择单消息多图合并（开或关，无默认预选）
    merge_message_images: StrictBool
    is_nsfw: bool = False


class PatchSourceIn(BaseModel):
    note: str | None = None
    enabled: bool | None = None
    merge_message_images: bool | None = None
    is_nsfw: bool | None = None


class ImportUrlsIn(BaseModel):
    urls: list[str]
    merge: bool = False
    tags: list[str] = []
    is_spoiler: bool = False
    is_nsfw: bool = False


class ImportMessageIn(BaseModel):
    url: str
    merge: bool = True
    tags: list[str] = []
    is_spoiler: bool = False
    is_nsfw: bool = False


@router.get("/sources")
def list_admin_sources(
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """树形返回 Discord 监控来源、有效设置、梗图数及一次性迁移提示（12.6 / 18.2 / 9.2 第4步）。"""
    tree = _build_sources_tree(db)
    existing_ids = set(db.scalars(select(MemeSource.id)).all())
    raw_notice = get_internal("_migration_notice")
    notice_ids: list[int] = []
    if isinstance(raw_notice, list):
        for item in raw_notice:
            try:
                sid = int(item["id"] if isinstance(item, dict) else item)
            except (TypeError, ValueError, KeyError):
                continue
            if sid in existing_ids and sid not in notice_ids:
                notice_ids.append(sid)

    return {
        "items": tree,
        "migration_notice": notice_ids,
    }


@router.post("/sources/preview")
def preview_admin_sources(
    body: PreviewSourcesIn,
) -> dict[str, Any]:
    """添加来源前批量预检频道信息、类型、NSFW 及权限（12.2 / 18.2）。"""
    lines_input: list[str] | str
    if body.lines is not None:
        lines_input = body.lines
    elif body.text is not None:
        lines_input = body.text
    else:
        lines_input = []
    results = _run_async(discord_client.preview_sources, lines_input)
    return {"items": results}


@router.post("/sources")
def create_admin_sources(
    payload: dict[str, Any] = Body(...),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """确认批量添加来源（按 channel_id 归一化去重；若父 Forum 已登记则挂载为子来源，12.2 / 12.3 / 18.2）。"""
    raw_list: list[Any]
    if isinstance(payload.get("sources"), list):
        raw_list = payload["sources"]
    elif isinstance(payload.get("items"), list):
        raw_list = payload["items"]
    else:
        raw_list = [payload]

    if not raw_list:
        raise HTTPException(status_code=400, detail="未提供待添加的来源")

    items: list[CreateSourceItemIn] = []
    for raw_item in raw_list:
        if not isinstance(raw_item, dict):
            raise HTTPException(status_code=400, detail="来源项格式错误")
        if raw_item.get("merge_message_images") is None:
            raise HTTPException(
                status_code=400,
                detail="添加来源时必须显式选择“单消息多图合并”开关",
            )
        items.append(CreateSourceItemIn.model_validate(raw_item))

    existing_sources = list(db.scalars(select(MemeSource)).all())
    by_channel_id = {s.channel_id: s for s in existing_sources}
    forums_by_channel_id = {
        s.channel_id: s for s in existing_sources if s.kind == "forum"
    }

    created_ids: list[int] = []
    skipped_channels: list[str] = []
    now = utcnow()

    for it in items:
        cid = (it.channel_id or "").strip()
        gid = (it.guild_id or "").strip() or None
        if not cid and it.url:
            parsed_gid, parsed_cid, _ = discord_client.parse_link(it.url)
            cid = parsed_cid or ""
            gid = gid or parsed_gid
        if not cid or not cid.isdigit():
            raise HTTPException(status_code=400, detail=f"无效的频道 ID: {cid or it.url}")

        if cid in by_channel_id:
            skipped_channels.append(cid)
            continue

        parent_source_id = it.parent_source_id
        parent_cid = (it.parent_channel_id or "").strip() or None
        if parent_source_id is None and it.kind == "thread":
            if parent_cid and parent_cid in forums_by_channel_id:
                parent_source_id = forums_by_channel_id[parent_cid].id
            elif (
                parent_cid is None
                and forums_by_channel_id
                and discord_client.is_discord_configured()
            ):
                try:
                    ch_info = _run_async(discord_client.get_channel, cid)
                    fetched_parent = str(ch_info.get("parent_id") or "")
                    if fetched_parent and fetched_parent in forums_by_channel_id:
                        parent_source_id = forums_by_channel_id[fetched_parent].id
                except Exception:
                    pass

        src = MemeSource(
            parent_source_id=parent_source_id,
            channel_id=cid,
            guild_id=gid,
            kind=it.kind,
            name=it.name.strip(),
            note=it.note.strip(),
            enabled=bool(it.enabled),
            merge_message_images=bool(it.merge_message_images),
            is_nsfw=bool(it.is_nsfw),
            created_at=now,
        )
        db.add(src)
        db.flush()
        by_channel_id[cid] = src
        if src.kind == "forum":
            forums_by_channel_id[cid] = src
        created_ids.append(src.id)

    db.commit()
    return {
        "ok": True,
        "created_ids": created_ids,
        "skipped_channel_ids": skipped_channels,
        "items": _build_sources_tree(db),
    }


@router.get("/sources/export")
def export_admin_sources(
    format: Literal["txt", "json"] = Query(default="json"),
    db: Session = Depends(get_db),
) -> Response:
    """导出来源列表（txt：每行一个链接；json：含全部设置）（12.6 / 18.2）。"""
    all_sources = list(
        db.scalars(select(MemeSource).order_by(MemeSource.id.asc())).all()
    )
    by_id = {s.id: s for s in all_sources}

    if format == "txt":
        lines: list[str] = []
        for s in all_sources:
            # Forum 自动枚举的纯继承子帖不单独重复写入 TXT，显式配置过或顶层来源写入
            if (
                s.parent_source_id is not None
                and s.enabled is None
                and s.merge_message_images is None
                and s.is_nsfw is None
            ):
                continue
            parent = by_id.get(s.parent_source_id) if s.parent_source_id else None
            gid = s.guild_id or (parent.guild_id if parent else None)
            lines.append(discord_client.format_channel_link(gid, s.channel_id))
        body_txt = "\n".join(lines) + ("\n" if lines else "")
        return Response(
            content=body_txt,
            media_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": "attachment; filename=meme-sources.txt"
            },
        )

    tree = _build_sources_tree(db)
    return JSONResponse(
        content={"sources": tree},
        headers={
            "Content-Disposition": "attachment; filename=meme-sources.json"
        },
    )


@router.post("/sources/migration-notice/dismiss")
def dismiss_migration_notice() -> dict[str, bool]:
    """关闭 memes.txt 旧来源一次性多图开关确认提示（9.2 第4步 / 18.2）。"""
    set_internal("_migration_notice", None)
    return {"ok": True}


@router.patch("/sources/{source_id}")
def patch_admin_source(
    source_id: int,
    body: PatchSourceIn,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """修改来源启用开关、多图合并开关、NSFW（子来源支持 null 继承）或备注（12.6 / 18.2）。"""
    src = db.get(MemeSource, source_id)
    if src is None:
        raise HTTPException(status_code=404, detail="来源不存在")

    is_child = src.parent_source_id is not None
    fields_set = body.model_fields_set

    for bool_field in ("enabled", "merge_message_images", "is_nsfw"):
        if bool_field in fields_set:
            val = getattr(body, bool_field)
            if val is None and not is_child:
                raise HTTPException(
                    status_code=400,
                    detail=f"顶层来源不支持将 {bool_field} 设为继承 (null)",
                )
            setattr(src, bool_field, val)

    if "note" in fields_set and body.note is not None:
        src.note = body.note.strip()

    db.commit()
    parent = db.get(MemeSource, src.parent_source_id) if is_child else None
    meme_count = int(
        db.scalar(select(func.count(Meme.id)).where(Meme.source_id == src.id)) or 0
    )
    return _serialize_source_node(
        src,
        parent=parent,
        direct_counts={src.id: meme_count},
        children_nodes=[],
    )


@router.delete("/sources/{source_id}")
def delete_admin_source(
    source_id: int,
    with_memes: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """删除来源：with_memes=false 保留梗图并置空 source_id；with_memes=true 永久删除下属梗图并写墓碑（12.6 / 18.2）。"""
    src = db.get(MemeSource, source_id)
    if src is None:
        raise HTTPException(status_code=404, detail="来源不存在")

    child_ids = list(
        db.scalars(
            select(MemeSource.id).where(MemeSource.parent_source_id == source_id)
        ).all()
    )
    target_source_ids = [source_id, *child_ids]

    deleted_memes = 0
    if with_memes:
        meme_ids = list(
            db.scalars(
                select(Meme.id).where(Meme.source_id.in_(target_source_ids))
            ).all()
        )
        if meme_ids:
            del_res = memes_service.delete_memes(db, meme_ids)
            deleted_memes = int(del_res.get("deleted", 0))

    # delete_memes 会提交并 expire_all，重新读取来源并删除
    src_to_del = db.get(MemeSource, source_id)
    if src_to_del is not None:
        if not with_memes:
            db.execute(
                update(Meme)
                .where(Meme.source_id.in_(target_source_ids))
                .values(source_id=None)
            )
        db.delete(src_to_del)
        db.commit()

    raw_notice = get_internal("_migration_notice")
    if isinstance(raw_notice, list):
        remaining_notice = [
            x
            for x in raw_notice
            if (x.get("id") if isinstance(x, dict) else x) not in target_source_ids
        ]
        set_internal(
            "_migration_notice", remaining_notice if remaining_notice else None
        )

    return {
        "ok": True,
        "deleted_id": source_id,
        "with_memes": with_memes,
        "deleted_memes": deleted_memes,
    }


@router.post("/sources/{source_id}/sync")
def sync_admin_source(
    source_id: int,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """立即触发单个来源增量同步；已有抓取运行时返回 busy（12.6 / 14.4 / 18.2）。"""
    src = db.get(MemeSource, source_id)
    if src is None:
        raise HTTPException(status_code=404, detail="来源不存在")

    res = worker.trigger_fetch_source(source_id)
    if res.get("status") == "stopped":
        return _run_async(worker.run_fetch_source, source_id)
    return res


@router.post("/sources/{source_id}/rescan")
def rescan_admin_source(
    source_id: int,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """重置来源游标并触发全量扫描（12.6 / 18.2）。"""
    if not sync.reset_source_cursor(source_id):
        raise HTTPException(status_code=404, detail="来源不存在")

    res = worker.trigger_fetch_source(source_id)
    if res.get("status") == "stopped":
        return _run_async(worker.run_fetch_source, source_id)
    return {**res, "cursor_reset": True}


@router.post("/import/upload")
def import_upload_endpoint(
    files: list[UploadFile] | None = File(default=None),
    files_bracket: list[UploadFile] | None = File(default=None, alias="files[]"),
    merge: bool = Form(default=False),
    tags: list[str] | None = Form(default=None),
    is_spoiler: bool = Form(default=False),
    is_nsfw: bool = Form(default=False),
) -> dict[str, Any]:
    """本地图片批量上传入库，返回逐条结果（10.2 / 18.2）。"""
    upload_list = [*(files or []), *(files_bracket or [])]
    if not upload_list:
        raise HTTPException(status_code=400, detail="请至少上传一个图片文件")

    raw_bytes = [uf.file.read() for uf in upload_list]
    parsed_tags = _parse_form_tags(tags)
    results = _run_async(
        ingest.import_upload_files,
        raw_bytes,
        merge=merge,
        tags=parsed_tags,
        is_spoiler=is_spoiler,
        is_nsfw=is_nsfw,
    )
    return {"items": results}


@router.post("/import/urls")
def import_urls_endpoint(
    body: ImportUrlsIn,
) -> dict[str, Any]:
    """远程直链批量安全下载并入库（单次 <= 10 条，含 SSRF 防护，10.3 / 18.2）。"""
    if not body.urls:
        raise HTTPException(status_code=400, detail="请提供至少一个远程图片链接")
    if len(body.urls) > ingest.MAX_REMOTE_URLS:
        raise HTTPException(
            status_code=400,
            detail=f"单次最多提交 {ingest.MAX_REMOTE_URLS} 个链接",
        )

    results = _run_async(
        ingest.import_remote_urls,
        body.urls,
        merge=body.merge,
        tags=body.tags,
        is_spoiler=body.is_spoiler,
        is_nsfw=body.is_nsfw,
    )
    return {"items": results}


@router.post("/import/message")
def import_discord_message_endpoint(
    body: ImportMessageIn,
) -> dict[str, Any]:
    """导入单条 Discord 消息中的图片（12.7 / 18.2）。"""
    if not body.url.strip():
        raise HTTPException(status_code=400, detail="请提供 Discord 消息链接")

    results = _run_async(
        sync.import_message,
        body.url.strip(),
        merge=body.merge,
        tags=body.tags,
        is_spoiler=body.is_spoiler,
        is_nsfw=body.is_nsfw,
    )
    return {"items": results}
