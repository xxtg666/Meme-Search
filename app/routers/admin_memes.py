from __future__ import annotations

from typing import Any, Literal, NoReturn

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth import require_admin
from app.database import get_db
from app.schemas import AdminMemeListOut, AdminMemeOut, MemeEditIn, meme_to_admin_out
from app.services import memes as memes_service
from app.services import search_engine
from app.services.memes import MemeServiceError

router = APIRouter(
    prefix="/api/admin/memes",
    tags=["admin-memes"],
    dependencies=[Depends(require_admin)],
)


def _raise_service_error(exc: MemeServiceError) -> NoReturn:
    raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


def _enrich_conflicts(res: dict[str, Any]) -> dict[str, Any]:
    conflicts = res.get("conflicts")
    if isinstance(conflicts, list) and conflicts:
        enriched = []
        for item in conflicts:
            if isinstance(item, dict) and "index" not in item and "sort_order" in item:
                enriched.append({**item, "index": int(item["sort_order"]) + 1})
            else:
                enriched.append(item)
        return {**res, "conflicts": enriched}
    return res


class ReanalyzeSingleIn(BaseModel):
    force: bool = False


class BatchMemesIn(BaseModel):
    ids: list[int] = Field(default_factory=list)
    action: Literal["delete", "reanalyze", "add_tags", "remove_tags", "set_sensitive"]
    tags: list[str] | None = None
    include_manual: bool = False
    is_spoiler: bool | None = None
    is_nsfw: bool | None = None


class MergeMemesIn(BaseModel):
    ids: list[int]
    keep_analysis: bool = False


class SplitOrDetachIn(BaseModel):
    on_conflict: Literal["merge_into_existing", "abort"] | None = None


class ReorderAssetsIn(BaseModel):
    asset_ids: list[int]


@router.get("", response_model=AdminMemeListOut)
def list_admin_memes(
    status: str | None = Query(default=None),
    source_id: int | None = Query(default=None),
    type: str = Query(default="all"),
    manual_edited: bool | None = Query(default=None),
    outdated_prompt: bool | None = Query(default=None),
    sensitive: str | None = Query(default=None),
    q: str = Query(default=""),
    sort: str | None = Query(default=None),
    seed: str = Query(default=""),
    date_from: str | None = Query(default=None, alias="from"),
    date_to: str | None = Query(default=None, alias="to"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=24, ge=1, le=100),
    db: Session = Depends(get_db),
) -> AdminMemeListOut:
    """后台梗图列表筛选、搜索与真实页码分页（18.2 / 21.3，修复 B-32）。"""
    params = search_engine.SearchParams(
        q=q,
        sort=sort,
        seed=seed,
        type=type,
        source_id=source_id,
        date_from=date_from,
        date_to=date_to,
        page=page,
        page_size=page_size,
        status=status,
        manual_edited=manual_edited,
        outdated_prompt=outdated_prompt,
        sensitive=sensitive,
    )
    res = search_engine.search_memes(db, params, visible_only=False)
    return AdminMemeListOut(
        total=res.total,
        page=res.page,
        page_size=res.page_size,
        has_more=res.has_more,
        items=[meme_to_admin_out(m) for m in res.items],
    )


@router.post("/batch")
def batch_operate_memes(
    body: BatchMemesIn,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """批量操作：永久删除、重新分析、加减标签、设置剧透/NSFW（16.2 / 16.5 / 16.9 / 16.10 / 18.2）。"""
    try:
        return memes_service.batch_memes(
            db,
            body.ids,
            body.action,
            tags=body.tags,
            include_manual=body.include_manual,
            is_spoiler=body.is_spoiler,
            is_nsfw=body.is_nsfw,
        )
    except MemeServiceError as exc:
        _raise_service_error(exc)


@router.post("/merge", response_model=AdminMemeOut)
def merge_memes_endpoint(
    body: MergeMemesIn,
    db: Session = Depends(get_db),
) -> AdminMemeOut:
    """按选择顺序合并多个梗图为多图梗图（16.3 / 18.2）。"""
    try:
        merged = memes_service.merge_memes(
            db, body.ids, keep_analysis=body.keep_analysis
        )
        return meme_to_admin_out(merged)
    except MemeServiceError as exc:
        _raise_service_error(exc)


@router.get("/{meme_id}", response_model=AdminMemeOut)
def get_admin_meme(
    meme_id: int,
    db: Session = Depends(get_db),
) -> AdminMemeOut:
    """读取后台单条梗图完整详情（含所有状态与资产信息）（18.2）。"""
    try:
        meme = memes_service.get_meme(db, meme_id, visible_only=False)
        return meme_to_admin_out(meme)
    except MemeServiceError as exc:
        _raise_service_error(exc)


@router.put("/{meme_id}", response_model=AdminMemeOut)
def edit_admin_meme(
    meme_id: int,
    body: MemeEditIn,
    db: Session = Depends(get_db),
) -> AdminMemeOut:
    """编辑单条梗图字段与标签（16.1 / 18.2，修复 B-16）。"""
    try:
        updated = memes_service.edit_meme(
            db,
            meme_id,
            title=body.title,
            description=body.description,
            text_content=body.text_content,
            tags=body.tags,
            is_spoiler=body.is_spoiler,
            is_nsfw=body.is_nsfw,
        )
        return meme_to_admin_out(updated)
    except MemeServiceError as exc:
        _raise_service_error(exc)


@router.delete("/{meme_id}")
def delete_admin_meme(
    meme_id: int,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """永久删除梗图并写入墓碑（16.2 / 18.2，修复 B-08 / B-14）。"""
    try:
        return memes_service.delete_meme(db, meme_id)
    except MemeServiceError as exc:
        _raise_service_error(exc)


@router.post("/{meme_id}/reanalyze", response_model=AdminMemeOut)
def reanalyze_admin_meme(
    meme_id: int,
    body: ReanalyzeSingleIn = Body(default_factory=ReanalyzeSingleIn),
    db: Session = Depends(get_db),
) -> AdminMemeOut:
    """单张重新加入 AI 分析队列，保留原状态与内容；人工编辑过的需 force=true（16.9 / B-09）。"""
    try:
        meme = memes_service.reanalyze_meme(db, meme_id, force=body.force)
        return meme_to_admin_out(meme)
    except MemeServiceError as exc:
        _raise_service_error(exc)


@router.post("/{meme_id}/split")
def split_admin_meme(
    meme_id: int,
    body: SplitOrDetachIn = Body(default_factory=SplitOrDetachIn),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """拆分多图梗图为单图梗图，支持冲突检测与策略选择（16.4 / 18.2）。"""
    try:
        res = memes_service.split_meme(db, meme_id, on_conflict=body.on_conflict)
        return _enrich_conflicts(res)
    except MemeServiceError as exc:
        _raise_service_error(exc)


@router.put("/{meme_id}/order", response_model=AdminMemeOut)
def reorder_admin_meme_assets(
    meme_id: int,
    body: ReorderAssetsIn,
    db: Session = Depends(get_db),
) -> AdminMemeOut:
    """重排多图梗图内的资产顺序并重算 group_hash（16.7 / 18.2）。"""
    try:
        meme = memes_service.reorder_assets(db, meme_id, body.asset_ids)
        return meme_to_admin_out(meme)
    except MemeServiceError as exc:
        _raise_service_error(exc)


@router.post("/{meme_id}/assets/{asset_id}/detach")
def detach_admin_meme_asset(
    meme_id: int,
    asset_id: int,
    body: SplitOrDetachIn = Body(default_factory=SplitOrDetachIn),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """从多图梗图中单独拆出一张资产（16.8 / 18.2）。"""
    try:
        res = memes_service.detach_asset(
            db, meme_id, asset_id, on_conflict=body.on_conflict
        )
        return _enrich_conflicts(res)
    except MemeServiceError as exc:
        _raise_service_error(exc)
