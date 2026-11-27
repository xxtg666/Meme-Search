from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def compute_group_hash(sha256_list: Sequence[str]) -> str:
    """计算梗图组哈希（8.6）：单图取其 sha256，多图按 sort_order 以 '|' 拼接后取 sha256。"""
    if not sha256_list:
        raise ValueError("sha256_list 不能为空")
    if len(sha256_list) == 1:
        return sha256_list[0]
    joined = "|".join(sha256_list).encode("utf-8")
    return hashlib.sha256(joined).hexdigest()


class Base(DeclarativeBase):
    pass


class MemeSource(Base):
    __tablename__ = "meme_sources"
    __table_args__ = (Index("ix_meme_sources_parent_id", "parent_source_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    parent_source_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("meme_sources.id", ondelete="CASCADE"), nullable=True
    )
    channel_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    guild_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    note: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    merge_message_images: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    is_nsfw: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_message_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)

    parent: Mapped[MemeSource | None] = relationship(
        "MemeSource", remote_side="MemeSource.id", back_populates="children"
    )
    children: Mapped[list[MemeSource]] = relationship(
        "MemeSource", back_populates="parent", cascade="all, delete-orphan", passive_deletes=True
    )
    memes: Mapped[list[Meme]] = relationship("Meme", back_populates="source")


class Meme(Base):
    __tablename__ = "memes"
    __table_args__ = (
        Index("ix_memes_status_posted_at", "analysis_status", "posted_at"),
        Index("ix_memes_next_attempt_at", "next_attempt_at"),
        Index("ix_memes_source_id", "source_id"),
        Index("ix_memes_discord_message_id", "discord_message_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_type: Mapped[str] = mapped_column(Text, nullable=False)
    source_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("meme_sources.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    description: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    text_content: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list, server_default=text("'[]'"))
    group_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    discord_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    discord_message_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    message_text: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    is_spoiler: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    is_nsfw: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    posted_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
    analysis_status: Mapped[str] = mapped_column(
        Text, nullable=False, default="pending", server_default=text("'pending'")
    )
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    error_message: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    is_manual_edited: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    prompt_version: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))

    source: Mapped[MemeSource | None] = relationship("MemeSource", back_populates="memes")
    assets: Mapped[list[MemeAsset]] = relationship(
        "MemeAsset",
        back_populates="meme",
        order_by="MemeAsset.sort_order",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class MemeAsset(Base):
    __tablename__ = "meme_assets"
    __table_args__ = (
        UniqueConstraint("meme_id", "sort_order", name="uq_meme_assets_meme_sort"),
        Index("ix_meme_assets_sha256", "sha256"),
        Index("ix_meme_assets_discord_item_id", "discord_item_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meme_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("memes.id", ondelete="CASCADE"), nullable=False
    )
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    filename: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    thumb_filename: Mapped[str | None] = mapped_column(Text, nullable=True)
    preview_filename: Mapped[str | None] = mapped_column(Text, nullable=True)
    mime_type: Mapped[str] = mapped_column(Text, nullable=False)
    is_animated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    phash: Mapped[str | None] = mapped_column(Text, nullable=True)
    dhash: Mapped[str | None] = mapped_column(Text, nullable=True)
    discord_item_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    discord_message_id: Mapped[str | None] = mapped_column(Text, nullable=True)

    meme: Mapped[Meme] = relationship("Meme", back_populates="assets")


class Tombstone(Base):
    __tablename__ = "tombstones"
    __table_args__ = (
        Index("ix_tombstones_discord_item_id", "discord_item_id"),
        Index("ix_tombstones_sha256", "sha256"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    discord_item_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    sha256: Mapped[str | None] = mapped_column(Text, nullable=True)
    meme_title: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)


class TagAlias(Base):
    __tablename__ = "tag_aliases"

    source_tag: Mapped[str] = mapped_column(Text, primary_key=True)
    target_tag: Mapped[str | None] = mapped_column(Text, nullable=True)


class SimilarPair(Base):
    __tablename__ = "similar_pairs"
    __table_args__ = (CheckConstraint("asset_a < asset_b", name="ck_similar_pairs_order"),)

    asset_a: Mapped[int] = mapped_column(
        Integer, ForeignKey("meme_assets.id", ondelete="CASCADE"), primary_key=True
    )
    asset_b: Mapped[int] = mapped_column(
        Integer, ForeignKey("meme_assets.id", ondelete="CASCADE"), primary_key=True
    )
    phash_dist: Mapped[int] = mapped_column(Integer, nullable=False)
    dhash_dist: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="open", server_default=text("'open'"))


class SystemSetting(Base):
    __tablename__ = "system_settings"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
