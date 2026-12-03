from __future__ import annotations

import html
import json
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.models import Meme, MemeSource
from app.schemas import MemeListOut, MemeOut, MemeSimilarOut, meme_to_out, meme_to_similar_out
from app.services import search_engine, worker
from app.services.image_proc import InvalidImageError
from app.settings import get_setting

router = APIRouter(tags=["public"])

MAX_IMAGE_SEARCH_BYTES = 1 * 1024 * 1024  # 1MB（规格 15.5 / 18.1）


def _render_html(template_name: str, **vars: Any) -> str:
    from app.main import render_template

    return render_template(template_name, **vars)


def _resolve_public_base_url(request: Request) -> str:
    configured = str(get_setting("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if configured:
        return configured
    return str(request.base_url).rstrip("/")


def _build_share_404_html() -> str:
    return (
        "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"UTF-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">"
        "<title>404 未找到 - 吊图一堆</title></head>"
        "<body style=\"font-family:system-ui,sans-serif;padding:48px 20px;text-align:center;\">"
        "<h1>404 梗图不存在或暂不可用</h1>"
        "<p><a href=\"/\">返回图库首页</a></p>"
        "</body></html>"
    )


def _build_og_meta(meme: Meme, *, base_url: str, og_title: str) -> str:
    is_sensitive = bool(meme.is_spoiler or meme.is_nsfw)
    og_desc = "（敏感内容，点击查看）" if is_sensitive else (meme.description or "")[:150]
    share_url = f"{base_url}/m/{meme.id}"

    tags: list[str] = [
        f'<meta property="og:title" content="{html.escape(og_title, quote=True)}">',
        f'<meta property="og:description" content="{html.escape(og_desc, quote=True)}">',
        f'<meta property="og:url" content="{html.escape(share_url, quote=True)}">',
        '<meta property="og:type" content="article">',
        '<meta name="twitter:card" content="summary_large_image">',
    ]

    if not is_sensitive:
        ordered_assets = sorted(meme.assets or [], key=lambda a: a.sort_order)
        cover = ordered_assets[0] if ordered_assets else None
        if cover is not None:
            cover_abs_url = f"{base_url}/uploads/{cover.filename}"
            tags.append(
                f'<meta property="og:image" content="{html.escape(cover_abs_url, quote=True)}">'
            )
            tags.append(
                f'<meta property="og:image:width" content="{int(cover.width)}">'
            )
            tags.append(
                f'<meta property="og:image:height" content="{int(cover.height)}">'
            )

    return "\n  ".join(tags)


@router.get("/", include_in_schema=False)
def index_page() -> HTMLResponse:
    """前台搜索页（第 19 / 22 节）。"""
    try:
        content = _render_html("index.html")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="前台模板尚未就绪") from exc
    return HTMLResponse(content=content, headers={"Cache-Control": "no-cache"})


@router.get("/admin", include_in_schema=False)
def admin_page() -> HTMLResponse:
    """管理后台页面（第 21 / 22 节）。"""
    try:
        content = _render_html("admin.html")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="后台模板尚未就绪") from exc
    return HTMLResponse(content=content, headers={"Cache-Control": "no-cache"})


@router.get("/m/{meme_id}", include_in_schema=False)
def share_page(
    meme_id: int,
    request: Request,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """单张梗图分享页，服务端注入 OpenGraph 与 JSON 数据（第 20 节）。"""
    meme = db.scalar(
        select(Meme)
        .where(Meme.id == meme_id)
        .options(selectinload(Meme.assets), selectinload(Meme.source))
    )
    if meme is None or meme.analysis_status != "success":
        return HTMLResponse(
            content=_build_share_404_html(),
            status_code=404,
            headers={"Cache-Control": "no-cache"},
        )

    prefix_parts: list[str] = []
    if meme.is_nsfw:
        prefix_parts.append("[NSFW]")
    if meme.is_spoiler:
        prefix_parts.append("[剧透]")
    prefix = f"{''.join(prefix_parts)} " if prefix_parts else ""

    base_title = meme.title or f"梗图 #{meme.id}"
    og_title = f"{prefix}{base_title}"
    page_title = f"{og_title} - 吊图一堆"

    base_url = _resolve_public_base_url(request)
    og_meta = _build_og_meta(meme, base_url=base_url, og_title=og_title)

    meme_out = meme_to_out(meme)
    meme_json = (
        json.dumps(meme_out.model_dump(mode="json"), ensure_ascii=False)
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )

    try:
        content = _render_html(
            "share.html",
            page_title=page_title,
            og_meta=og_meta,
            meme_json=meme_json,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="分享页模板尚未就绪") from exc

    return HTMLResponse(
        content=content,
        headers={"Cache-Control": "public, max-age=300"},
    )


@router.get("/healthz")
def healthz() -> dict[str, str]:
    """健康检查（18.1）。"""
    return {"status": "ok"}


@router.get("/api/memes", response_model=MemeListOut)
def list_public_memes(
    q: str = Query(default=""),
    sort: str | None = Query(default=None),
    seed: str = Query(default=""),
    type: str = Query(default="all"),
    source_id: int | None = Query(default=None),
    date_from: str | None = Query(default=None, alias="from"),
    date_to: str | None = Query(default=None, alias="to"),
    hide_sensitive: bool = Query(default=False),
    ids: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=24, ge=1, le=100),
    db: Session = Depends(get_db),
) -> MemeListOut:
    """前台梗图列表与搜索（18.1 / 15.3 / 15.4，仅返回 success）。"""
    params = search_engine.SearchParams(
        q=q,
        sort=sort,
        seed=seed,
        type=type,
        source_id=source_id,
        date_from=date_from,
        date_to=date_to,
        hide_sensitive=hide_sensitive,
        ids=ids,
        page=page,
        page_size=page_size,
    )
    res = search_engine.search_memes(db, params, visible_only=True)
    return MemeListOut(
        total=res.total,
        page=res.page,
        page_size=res.page_size,
        has_more=res.has_more,
        items=[meme_to_out(m) for m in res.items],
    )


@router.get("/api/search", response_model=MemeListOut)
def legacy_search_memes(
    q: str = Query(...),
    sort: str | None = Query(default=None),
    seed: str = Query(default=""),
    type: str = Query(default="all"),
    source_id: int | None = Query(default=None),
    date_from: str | None = Query(default=None, alias="from"),
    date_to: str | None = Query(default=None, alias="to"),
    hide_sensitive: bool = Query(default=False),
    ids: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int | None = Query(default=None, ge=1, le=100),
    limit: int | None = Query(default=None, ge=1),
    last_id: int | None = Query(default=None),  # 兼容旧接口：忽略 last_id（18.1）
    db: Session = Depends(get_db),
) -> MemeListOut:
    """兼容旧版搜索接口（18.1）：等同 /api/memes，q 必填，忽略 last_id。"""
    _ = last_id
    effective_page_size = page_size if page_size is not None else min(100, limit or 24)
    params = search_engine.SearchParams(
        q=q,
        sort=sort,
        seed=seed,
        type=type,
        source_id=source_id,
        date_from=date_from,
        date_to=date_to,
        hide_sensitive=hide_sensitive,
        ids=ids,
        page=page,
        page_size=effective_page_size,
    )
    res = search_engine.search_memes(db, params, visible_only=True)
    return MemeListOut(
        total=res.total,
        page=res.page,
        page_size=res.page_size,
        has_more=res.has_more,
        items=[meme_to_out(m) for m in res.items],
    )


@router.get("/api/memes/{meme_id}", response_model=MemeOut)
def get_public_meme(
    meme_id: int,
    db: Session = Depends(get_db),
) -> MemeOut:
    """公开梗图详情：非 success 一律返回 404（18.1，修复 B-13）。"""
    meme = db.scalar(
        select(Meme)
        .where(Meme.id == meme_id)
        .options(selectinload(Meme.assets), selectinload(Meme.source))
    )
    if meme is None or meme.analysis_status != "success":
        raise HTTPException(status_code=404, detail="梗图不存在")
    return meme_to_out(meme)


@router.get("/api/memes/{meme_id}/similar")
def get_similar_memes(
    meme_id: int,
    db: Session = Depends(get_db),
) -> dict[str, list[MemeSimilarOut]]:
    """找相似梗图：两层召回（全资产视觉相似 + IDF 加权标签相似，15.5 / 第二轮第 3 节）。"""
    hits = search_engine.find_similar_memes_detailed(
        db, meme_id, visible_only=True, limit=50
    )
    if hits is None:
        raise HTTPException(status_code=404, detail="梗图不存在")
    items = [
        meme_to_similar_out(
            hit.meme,
            distance=hit.distance,
            match_type=hit.match_type,
            shared_tags=hit.shared_tags,
        )
        for hit in hits
    ]
    return {"items": items}


@router.post("/api/search/image")
def search_by_uploaded_image(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
) -> dict[str, list[MemeSimilarOut]]:
    """以图搜图：接收 <= 1MB 图片，联合感知哈希召回最多 50 个可见梗图（15.5 / 第二轮第 3 节）。"""
    data = file.file.read(MAX_IMAGE_SEARCH_BYTES + 1)
    if not data:
        raise HTTPException(status_code=400, detail="上传图片为空")
    if len(data) > MAX_IMAGE_SEARCH_BYTES:
        raise HTTPException(status_code=413, detail="上传图片大小不能超过 1MB")

    try:
        hits = search_engine.search_by_image(
            db, data, visible_only=True, limit=50
        )
    except InvalidImageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    items = [
        meme_to_similar_out(
            m, distance=dist, match_type="visual", shared_tags=[]
        )
        for m, dist in hits
    ]
    return {"items": items}


@router.get("/api/tags/popular")
def popular_tags(
    limit: int = Query(default=30, ge=1, le=200),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    """热门标签列表（18.1）。"""
    return search_engine.get_popular_tags(db, limit=limit, visible_only=True)


@router.get("/api/tags/suggest")
def suggest_tags(
    prefix: str = Query(default=""),
    limit: int = Query(default=15, ge=1, le=100),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    """标签前缀联想（18.1）。"""
    return search_engine.suggest_tags(db, prefix=prefix, limit=limit, visible_only=True)


@router.get("/api/sources")
def list_public_sources(
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    """前台来源筛选下拉列表：仅返回拥有可见（success）梗图的来源（18.1）。"""
    visible_source_ids = (
        select(Meme.source_id)
        .where(Meme.analysis_status == "success", Meme.source_id.is_not(None))
        .distinct()
    )
    sources = db.scalars(
        select(MemeSource)
        .where(MemeSource.id.in_(visible_source_ids))
        .order_by(MemeSource.id.asc())
    ).all()
    return [
        {"id": src.id, "name": src.note or src.name or src.channel_id}
        for src in sources
    ]


@router.get("/api/stats")
def public_stats(
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """公开统计接口：仅返回可见梗图总数与初始化标记，不暴露内部状态或日志（18.1 / B-20 / SEC-06）。"""
    total = int(
        db.scalar(
            select(func.count(Meme.id)).where(Meme.analysis_status == "success")
        )
        or 0
    )
    return {
        "total": total,
        "initializing": total == 0,
    }


@router.get("/api/status")
def public_status() -> dict[str, Any]:
    """公开实时进度接口（第二轮第 2 节）：免登录可查抓取/AI/维护/概览与 ETA，严格不含日志与错误原文。"""
    return worker.get_public_status()
