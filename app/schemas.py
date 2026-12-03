from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Annotated, Literal, overload

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, field_validator

if TYPE_CHECKING:
    from app.models import Meme, MemeAsset


def utcnow() -> datetime:
    """返回不带 tzinfo 的当前 UTC 时间（E-08 / CONVENTIONS 4）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


@overload
def iso_z(dt: datetime) -> str: ...


@overload
def iso_z(dt: None) -> None: ...


def iso_z(dt: datetime | None) -> str | None:
    """输出带末尾 'Z' 的 UTC ISO 8601 字符串（E-08 / CONVENTIONS 4）。"""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.isoformat() + "Z"


UtcDatetime = Annotated[
    datetime,
    PlainSerializer(lambda dt: iso_z(dt), return_type=str, when_used="json"),
]
OptionalUtcDatetime = Annotated[
    datetime | None,
    PlainSerializer(lambda dt: iso_z(dt), return_type=str | None, when_used="json"),
]


class MemeContentValidated(BaseModel):
    """13.3 统一字段校验规则（AI 分析输出与后台手动编辑共用）。"""

    title: str = Field(..., min_length=1, max_length=30)
    description: str = Field(..., min_length=1)
    text_content: str = Field(default="")
    tags: list[str] = Field(..., min_length=1, max_length=15)

    @field_validator("title", mode="before")
    @classmethod
    def _normalize_title(cls, v: object) -> str:
        if not isinstance(v, str):
            raise ValueError("标题必须为字符串")
        s = v.strip()
        return s[:30]

    @field_validator("description", mode="before")
    @classmethod
    def _normalize_description(cls, v: object) -> str:
        if not isinstance(v, str):
            raise ValueError("描述必须为字符串")
        return v.strip()

    @field_validator("text_content", mode="before")
    @classmethod
    def _normalize_text_content(cls, v: object) -> str:
        if v is None:
            return ""
        if not isinstance(v, str):
            return str(v).strip()
        return v.strip()

    @field_validator("tags", mode="before")
    @classmethod
    def _normalize_tags(cls, v: object) -> list[str]:
        if not isinstance(v, list):
            raise ValueError("标签必须为列表")
        cleaned = [str(item).strip() for item in v if isinstance(item, str) and item.strip()]
        return cleaned[:15]


class MemeEditIn(MemeContentValidated):
    """后台编辑梗图请求体（16.1）。"""

    is_spoiler: bool | None = None
    is_nsfw: bool | None = None


class SourceBriefOut(BaseModel):
    id: int
    name: str


class AssetOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    url: str
    thumb_url: str
    preview_url: str | None = None
    width: int
    height: int
    mime_type: str
    is_animated: bool


class AdminAssetOut(AssetOut):
    id: int
    sort_order: int
    filename: str
    file_size: int
    sha256: str
    discord_item_id: str | None = None


class MemeOut(BaseModel):
    """公开接口梗图响应模型（18.1）。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    description: str
    text_content: str
    tags: list[str]
    image_count: int
    is_animated: bool
    is_long: bool
    is_spoiler: bool
    is_nsfw: bool
    posted_at: UtcDatetime
    discord_url: str | None = None
    original_url: str | None = None
    source: SourceBriefOut | None = None
    share_url: str
    assets: list[AssetOut]


class MemeSimilarOut(MemeOut):
    """以图搜图 / 找相似响应项（15.5 / 18.1 / 第二轮第 3 节）。"""

    distance: int | None = None
    match_type: Literal["visual", "tag"] = "visual"
    shared_tags: list[str] = Field(default_factory=list)


class AdminMemeOut(MemeOut):
    """管理接口梗图响应模型（18.2）。"""

    analysis_status: str
    error_message: str
    retry_count: int
    next_attempt_at: OptionalUtcDatetime = None
    prompt_version: str
    is_manual_edited: bool
    created_at: UtcDatetime
    message_text: str = ""
    source_type: str = ""
    assets: list[AdminAssetOut]


class MemeListOut(BaseModel):
    total: int
    page: int
    page_size: int
    has_more: bool
    items: list[MemeOut]


class AdminMemeListOut(BaseModel):
    total: int
    page: int
    page_size: int
    has_more: bool
    items: list[AdminMemeOut]


class DroppedAssetOut(BaseModel):
    index: int
    meme_id: int


class ImportItemOut(BaseModel):
    """导入单条结果项（18.2）。"""

    index: int
    kind: Literal["created", "exists", "skipped", "invalid"]
    meme_id: int | None = None
    message: str = ""
    unblocked: bool = False
    dropped: list[DroppedAssetOut] = Field(default_factory=list)


def asset_to_out(asset: MemeAsset) -> AssetOut:
    url = f"/uploads/{asset.filename}"
    thumb_url = f"/thumbs/{asset.thumb_filename}" if asset.thumb_filename else url
    preview_url = f"/thumbs/{asset.preview_filename}" if asset.preview_filename else None
    return AssetOut(
        url=url,
        thumb_url=thumb_url,
        preview_url=preview_url,
        width=asset.width,
        height=asset.height,
        mime_type=asset.mime_type,
        is_animated=bool(asset.is_animated),
    )


def asset_to_admin_out(asset: MemeAsset) -> AdminAssetOut:
    url = f"/uploads/{asset.filename}"
    thumb_url = f"/thumbs/{asset.thumb_filename}" if asset.thumb_filename else url
    preview_url = f"/thumbs/{asset.preview_filename}" if asset.preview_filename else None
    return AdminAssetOut(
        id=asset.id,
        sort_order=asset.sort_order,
        filename=asset.filename,
        file_size=asset.file_size,
        url=url,
        thumb_url=thumb_url,
        preview_url=preview_url,
        width=asset.width,
        height=asset.height,
        mime_type=asset.mime_type,
        is_animated=bool(asset.is_animated),
        sha256=asset.sha256,
        discord_item_id=asset.discord_item_id,
    )


def _meme_base_kwargs(meme: Meme) -> dict[str, object]:
    ordered_assets = sorted(meme.assets, key=lambda a: a.sort_order)
    cover = ordered_assets[0] if ordered_assets else None
    is_long = bool(cover and cover.width > 0 and (cover.height / cover.width) > 2.4)
    is_animated = any(bool(a.is_animated) for a in ordered_assets)
    src = meme.source
    source_out = (
        SourceBriefOut(id=src.id, name=src.note or src.name or src.channel_id) if src is not None else None
    )
    return {
        "id": meme.id,
        "title": meme.title or "",
        "description": meme.description or "",
        "text_content": meme.text_content or "",
        "tags": list(meme.tags or []),
        "image_count": len(ordered_assets),
        "is_animated": is_animated,
        "is_long": is_long,
        "is_spoiler": bool(meme.is_spoiler),
        "is_nsfw": bool(meme.is_nsfw),
        "posted_at": meme.posted_at,
        "discord_url": meme.discord_url,
        "original_url": meme.original_url,
        "source": source_out,
        "share_url": f"/m/{meme.id}",
    }


def meme_to_out(meme: Meme) -> MemeOut:
    ordered_assets = sorted(meme.assets, key=lambda a: a.sort_order)
    base = _meme_base_kwargs(meme)
    return MemeOut(**base, assets=[asset_to_out(a) for a in ordered_assets])


def meme_to_similar_out(
    meme: Meme,
    *,
    distance: int | None = None,
    match_type: Literal["visual", "tag"] = "visual",
    shared_tags: list[str] | None = None,
) -> MemeSimilarOut:
    ordered_assets = sorted(meme.assets, key=lambda a: a.sort_order)
    base = _meme_base_kwargs(meme)
    return MemeSimilarOut(
        **base,
        assets=[asset_to_out(a) for a in ordered_assets],
        distance=distance,
        match_type=match_type,
        shared_tags=list(shared_tags or []),
    )


def meme_to_admin_out(meme: Meme) -> AdminMemeOut:
    ordered_assets = sorted(meme.assets, key=lambda a: a.sort_order)
    base = _meme_base_kwargs(meme)
    return AdminMemeOut(
        **base,
        analysis_status=meme.analysis_status,
        error_message=meme.error_message or "",
        retry_count=meme.retry_count or 0,
        next_attempt_at=meme.next_attempt_at,
        prompt_version=meme.prompt_version or "",
        is_manual_edited=bool(meme.is_manual_edited),
        created_at=meme.created_at,
        message_text=meme.message_text or "",
        source_type=meme.source_type or "",
        assets=[asset_to_admin_out(a) for a in ordered_assets],
    )
