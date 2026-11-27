"""唯一梗图变更服务（第 16 节：编辑、删除、合并、拆分、标签治理、疑似重复、重排、移出、重跑、敏感标记）。"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError
from sqlalchemy import and_, delete, func, or_, select, text, update
from sqlalchemy.orm import Session, selectinload

from app.models import (
    Meme,
    MemeAsset,
    SimilarPair,
    TagAlias,
    Tombstone,
    compute_group_hash,
)
from app.schemas import MemeContentValidated, utcnow
from app.settings import get_setting, paths

logger = logging.getLogger(__name__)

_WS_RE = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# 服务层结构化异常（供路由层映射 HTTP 状态码）
# ---------------------------------------------------------------------------


class MemeServiceError(Exception):
    def __init__(
        self,
        detail: str,
        *,
        status_code: int = 400,
        payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
        self.payload = payload


class MemeNotFoundError(MemeServiceError):
    def __init__(self, detail: str = "梗图不存在") -> None:
        super().__init__(detail, status_code=404)


class MemeValidationError(MemeServiceError):
    def __init__(self, detail: str) -> None:
        super().__init__(detail, status_code=422)


class MemeConflictError(MemeServiceError):
    def __init__(self, detail: str, *, payload: dict[str, Any] | None = None) -> None:
        super().__init__(detail, status_code=409, payload=payload)


# ---------------------------------------------------------------------------
# 内部辅助：唤醒 AI、同步 hash_index、删除未引用磁盘文件
# ---------------------------------------------------------------------------


def _wake_ai() -> None:
    try:
        from app.services import worker

        if hasattr(worker, "wake_ai"):
            worker.wake_ai()
    except Exception as exc:
        logger.debug("唤醒 AI worker 失败: %s", exc)


def _get_hash_index_target() -> Any | None:
    try:
        from app.services import hash_index
    except ImportError:
        return None
    return hash_index


def _hash_index_remove_assets(asset_ids: Sequence[int]) -> None:
    if not asset_ids:
        return
    hi = _get_hash_index_target()
    if hi is None:
        return
    try:
        if hasattr(hi, "remove_assets"):
            hi.remove_assets(list(asset_ids))
            return
        for aid in asset_ids:
            if hasattr(hi, "remove_asset"):
                hi.remove_asset(aid)
            elif hasattr(hi, "remove"):
                hi.remove(aid)
            elif hasattr(hi, "index") and hasattr(hi.index, "remove_asset"):
                hi.index.remove_asset(aid)
            elif hasattr(hi, "index") and hasattr(hi.index, "remove"):
                hi.index.remove(aid)
    except Exception as exc:
        logger.warning("同步移除 hash_index 资产失败: %s", exc)


def _hash_index_move_assets(
    moved: Sequence[tuple[int, int, int, str | None, str | None]],
    *,
    session: Session | None = None,
) -> None:
    """moved: [(asset_id, new_meme_id, sort_order, phash, dhash), ...]"""
    if not moved:
        return
    hi = _get_hash_index_target()
    if hi is None:
        return
    try:
        for asset_id, new_meme_id, sort_order, phash, dhash in moved:
            if hasattr(hi, "move_asset"):
                hi.move_asset(
                    asset_id,
                    new_meme_id,
                    sort_order=sort_order,
                    session=session,
                )
            elif phash and hasattr(hi, "add_asset"):
                hi.add_asset(
                    asset_id=asset_id,
                    meme_id=new_meme_id,
                    phash=phash,
                    dhash=dhash,
                    sort_order=sort_order,
                )
        if session is not None:
            session.commit()
    except Exception as exc:
        logger.warning("同步移动 hash_index 资产失败: %s", exc)


def _hash_index_sync_meme_order(meme: Meme) -> None:
    """重排或移出后同步该梗图剩余资产在 hash_index 中的 sort_order。"""
    hi = _get_hash_index_target()
    if hi is None or not hasattr(hi, "add_asset"):
        return
    try:
        for a in sorted(meme.assets, key=lambda x: x.sort_order):
            if a.phash and a.dhash:
                hi.add_asset(
                    a.id,
                    meme.id,
                    a.phash,
                    a.dhash,
                    sort_order=a.sort_order,
                )
    except Exception as exc:
        logger.warning("同步 hash_index 顺序失败: %s", exc)


def _collect_asset_files(assets: Sequence[MemeAsset]) -> list[tuple[str, Path]]:
    """收集资产关联的磁盘文件路径：[(filename_key, full_path), ...]。"""
    p = paths()
    candidates: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    for a in assets:
        if a.filename:
            fp = p.uploads_dir / a.filename
            if fp not in seen:
                seen.add(fp)
                candidates.append((a.filename, fp))
        if a.thumb_filename:
            tp = p.thumbs_dir / a.thumb_filename
            if tp not in seen:
                seen.add(tp)
                candidates.append((a.thumb_filename, tp))
        if a.preview_filename:
            pp = p.thumbs_dir / a.preview_filename
            if pp not in seen:
                seen.add(pp)
                candidates.append((a.preview_filename, pp))
    return candidates


def _unlink_unreferenced_files(
    session: Session, file_candidates: Sequence[tuple[str, Path]]
) -> int:
    """在事务已提交后，删除不再被任何 meme_assets 引用的磁盘文件（失败仅记日志）。"""
    if not file_candidates:
        return 0
    names = list({name for name, _ in file_candidates if name})
    still_used: set[str] = set()
    if names:
        rows = session.execute(
            select(
                MemeAsset.filename,
                MemeAsset.thumb_filename,
                MemeAsset.preview_filename,
            ).where(
                or_(
                    MemeAsset.filename.in_(names),
                    MemeAsset.thumb_filename.in_(names),
                    MemeAsset.preview_filename.in_(names),
                )
            )
        ).all()
        for fn, tf, pf in rows:
            if fn:
                still_used.add(fn)
            if tf:
                still_used.add(tf)
            if pf:
                still_used.add(pf)

    deleted_files = 0
    for name, path in file_candidates:
        if name in still_used:
            continue
        try:
            if path.exists():
                path.unlink()
                deleted_files += 1
        except OSError as exc:
            logger.warning("删除梗图文件失败（将由孤立文件清理处理） %s: %s", path, exc)
    return deleted_files


def _load_meme(session: Session, meme_id: int, *, visible_only: bool = False) -> Meme:
    stmt = (
        select(Meme)
        .where(Meme.id == meme_id)
        .options(selectinload(Meme.assets), selectinload(Meme.source))
    )
    meme = session.scalars(stmt).first()
    if meme is None or (visible_only and meme.analysis_status != "success"):
        raise MemeNotFoundError(f"梗图 #{meme_id} 不存在")
    return meme


def get_meme(session: Session, meme_id: int, *, visible_only: bool = False) -> Meme:
    """读取单条梗图（预加载 assets 与 source），不存在或不可见时抛 MemeNotFoundError。"""
    return _load_meme(session, meme_id, visible_only=visible_only)


# ---------------------------------------------------------------------------
# 16.5 标签清洗（保留 foundation 定义的签名）
# ---------------------------------------------------------------------------


def _normalize_single_tag(raw: str) -> str:
    s = raw.strip()
    while s.startswith("#"):
        s = s[1:].strip()
    if not s:
        return ""
    s = _WS_RE.sub(" ", s).lower()
    if not s or len(s) > 20:
        return ""
    return s


def clean_tags(session: Session | None, tags: Sequence[str]) -> list[str]:
    """统一标签清洗函数（16.5）：
    去首尾空白与开头 # -> 连续空白合并为一个 -> 英文转小写 -> 去掉空值与 >20 字 ->
    按 tag_aliases 替换（target_tag 为 NULL 则丢弃）-> 去重保序 -> 最多保留 15 个。
    """
    if not tags:
        return []

    normalized: list[str] = []
    for raw in tags:
        if not isinstance(raw, str):
            continue
        item = _normalize_single_tag(raw)
        if item:
            normalized.append(item)

    if not normalized:
        return []

    alias_map: dict[str, str | None] = {}
    if session is not None:
        unique_candidates = list(set(normalized))
        rows = session.execute(
            select(TagAlias.source_tag, TagAlias.target_tag).where(
                TagAlias.source_tag.in_(unique_candidates)
            )
        ).all()
        alias_map = {src: dst for src, dst in rows}

    result: list[str] = []
    seen: set[str] = set()
    for tag in normalized:
        if tag in alias_map:
            target = alias_map[tag]
            if target is None:
                continue
            tag = _normalize_single_tag(target)
            if not tag:
                continue
        if tag not in seen:
            seen.add(tag)
            result.append(tag)
            if len(result) >= 15:
                break

    return result


# ---------------------------------------------------------------------------
# 16.1 编辑
# ---------------------------------------------------------------------------


def edit_meme(
    session: Session,
    meme_id: int,
    *,
    title: str,
    description: str,
    text_content: str = "",
    tags: Sequence[str],
    is_spoiler: bool | None = None,
    is_nsfw: bool | None = None,
) -> Meme:
    """16.1 编辑梗图字段、清洗标签、按 13.3 校验，设置人工编辑标记并在非 success 时提升为 success。"""
    meme = _load_meme(session, meme_id)
    cleaned_tags = clean_tags(session, tags)
    try:
        validated = MemeContentValidated(
            title=title,
            description=description,
            text_content=text_content or "",
            tags=cleaned_tags,
        )
    except ValidationError as exc:
        raise MemeValidationError(f"梗图字段校验失败：{exc.errors()[0]['msg']}") from exc

    meme.title = validated.title
    meme.description = validated.description
    meme.text_content = validated.text_content
    meme.tags = list(validated.tags)
    if is_spoiler is not None:
        meme.is_spoiler = bool(is_spoiler)
    if is_nsfw is not None:
        meme.is_nsfw = bool(is_nsfw)

    meme.is_manual_edited = True
    if meme.analysis_status != "success":
        meme.analysis_status = "success"
        meme.next_attempt_at = None
        meme.error_message = ""

    session.commit()
    return _load_meme(session, meme_id)


update_meme = edit_meme


# ---------------------------------------------------------------------------
# 16.2 永久删除（先写墓碑并提交事务，再删磁盘文件，修复 B-14）
# ---------------------------------------------------------------------------


def delete_memes(session: Session, meme_ids: Sequence[int]) -> dict[str, Any]:
    """16.2 批量永久删除：单事务写墓碑 + 级联删记录 -> commit -> 同步 hash_index -> 删文件。"""
    unique_ids = list(dict.fromkeys(int(mid) for mid in meme_ids))
    if not unique_ids:
        return {"deleted": 0, "deleted_ids": []}

    memes = session.scalars(
        select(Meme)
        .where(Meme.id.in_(unique_ids))
        .options(selectinload(Meme.assets))
    ).all()
    if not memes:
        return {"deleted": 0, "deleted_ids": []}

    now = utcnow()
    all_assets: list[MemeAsset] = []
    deleted_ids: list[int] = []

    for meme in memes:
        deleted_ids.append(meme.id)
        meme_title = meme.title or ""
        for asset in meme.assets:
            all_assets.append(asset)
            session.add(
                Tombstone(
                    discord_item_id=asset.discord_item_id,
                    sha256=asset.sha256,
                    meme_title=meme_title,
                    created_at=now,
                )
            )

    deleted_asset_ids = [a.id for a in all_assets]
    file_candidates = _collect_asset_files(all_assets)

    if deleted_asset_ids:
        session.execute(
            delete(SimilarPair).where(
                or_(
                    SimilarPair.asset_a.in_(deleted_asset_ids),
                    SimilarPair.asset_b.in_(deleted_asset_ids),
                )
            )
        )

    session.execute(delete(Meme).where(Meme.id.in_(deleted_ids)))
    session.expire_all()
    # 修复 B-14：严格保证先提交数据库事务，提交成功后再删除文件
    session.commit()

    _hash_index_remove_assets(deleted_asset_ids)
    _unlink_unreferenced_files(session, file_candidates)

    return {"deleted": len(deleted_ids), "deleted_ids": deleted_ids}


def delete_meme(session: Session, meme_id: int) -> dict[str, Any]:
    """16.2 单条永久删除（不存在抛 MemeNotFoundError）。"""
    exists = session.scalar(select(Meme.id).where(Meme.id == meme_id))
    if exists is None:
        raise MemeNotFoundError(f"梗图 #{meme_id} 不存在")
    return delete_memes(session, [meme_id])


# ---------------------------------------------------------------------------
# 16.3 合并
# ---------------------------------------------------------------------------


def merge_memes(
    session: Session,
    ids_in_order: Sequence[int],
    *,
    keep_analysis: bool = False,
) -> Meme:
    """16.3 按顺序合并多个梗图：不写墓碑、不删文件，冲突则整体回滚并报错。"""
    ordered_ids = list(dict.fromkeys(int(mid) for mid in ids_in_order))
    if len(ordered_ids) < 2:
        raise MemeValidationError("合并至少需要选择 2 个不同的梗图")

    rows = session.scalars(
        select(Meme)
        .where(Meme.id.in_(ordered_ids))
        .options(selectinload(Meme.assets))
    ).all()
    by_id = {m.id: m for m in rows}
    missing = [mid for mid in ordered_ids if mid not in by_id]
    if missing:
        raise MemeNotFoundError(f"梗图不存在：{missing}")

    ordered_memes = [by_id[mid] for mid in ordered_ids]
    target = ordered_memes[0]
    other_ids = ordered_ids[1:]

    ordered_assets: list[MemeAsset] = []
    for m in ordered_memes:
        ordered_assets.extend(sorted(m.assets, key=lambda a: a.sort_order))
    if not ordered_assets:
        raise MemeValidationError("待合并梗图没有任何图片资产")

    new_group_hash = compute_group_hash([a.sha256 for a in ordered_assets])
    conflict_id = session.scalar(
        select(Meme.id).where(
            Meme.group_hash == new_group_hash,
            Meme.id.notin_(ordered_ids),
        )
    )
    if conflict_id is not None:
        session.rollback()
        raise MemeConflictError(
            f"合并后的图片组与已有梗图 #{conflict_id} 重复",
            payload={"conflict_meme_id": int(conflict_id)},
        )

    target_asset_count = len(target.assets)
    moved_info: list[tuple[int, int, int, str | None, str | None]] = []
    next_order = target_asset_count
    for m in ordered_memes[1:]:
        for asset in sorted(m.assets, key=lambda a: a.sort_order):
            session.execute(
                update(MemeAsset)
                .where(MemeAsset.id == asset.id)
                .values(meme_id=target.id, sort_order=next_order)
            )
            moved_info.append((asset.id, target.id, next_order, asset.phash, asset.dhash))
            next_order += 1

    # 同一梗图内的资产不保留 similar_pairs（8.4）
    all_asset_ids = [a.id for a in ordered_assets]
    if len(all_asset_ids) >= 2:
        session.execute(
            delete(SimilarPair).where(
                and_(
                    SimilarPair.asset_a.in_(all_asset_ids),
                    SimilarPair.asset_b.in_(all_asset_ids),
                )
            )
        )

    # 直接删除已清空资产的其他梗图行（不写墓碑）
    session.execute(delete(Meme).where(Meme.id.in_(other_ids)))

    earliest_posted = min(m.posted_at for m in ordered_memes)
    merged_spoiler = any(bool(m.is_spoiler) for m in ordered_memes)
    merged_nsfw = any(bool(m.is_nsfw) for m in ordered_memes)

    update_vals: dict[str, Any] = {
        "posted_at": earliest_posted,
        "is_spoiler": merged_spoiler,
        "is_nsfw": merged_nsfw,
        "group_hash": new_group_hash,
    }
    if keep_analysis:
        raw_union: list[str] = []
        for m in ordered_memes:
            raw_union.extend(m.tags or [])
        update_vals["tags"] = clean_tags(session, raw_union)
    else:
        update_vals["next_attempt_at"] = utcnow()

    session.execute(update(Meme).where(Meme.id == target.id).values(**update_vals))
    session.expire_all()
    session.commit()

    _hash_index_move_assets(moved_info, session=None)
    if not keep_analysis:
        _wake_ai()

    return _load_meme(session, target.id)


# ---------------------------------------------------------------------------
# 16.4 拆分
# ---------------------------------------------------------------------------


def _find_single_hash_conflicts(
    session: Session,
    meme_id: int,
    tail_assets: Sequence[MemeAsset],
) -> list[dict[str, Any]]:
    shas = list({a.sha256 for a in tail_assets})
    if not shas:
        return []
    existing_rows = session.execute(
        select(Meme.group_hash, Meme.id).where(
            Meme.group_hash.in_(shas),
            Meme.id != meme_id,
        )
    ).all()
    existing_map = {gh: int(mid) for gh, mid in existing_rows}

    conflicts: list[dict[str, Any]] = []
    for a in tail_assets:
        if a.sha256 in existing_map:
            conflicts.append(
                {
                    "asset_id": a.id,
                    "sort_order": a.sort_order,
                    "sha256": a.sha256,
                    "existing_meme_id": existing_map[a.sha256],
                }
            )
    return conflicts


def split_meme(
    session: Session,
    meme_id: int,
    *,
    on_conflict: Literal["merge_into_existing", "abort"] | str | None = None,
) -> dict[str, Any]:
    """16.4 拆分多图梗图：不写墓碑，支持冲突检测与 merge_into_existing / abort。"""
    if on_conflict not in (None, "merge_into_existing", "abort"):
        raise MemeValidationError(f"不支持的 on_conflict 策略：{on_conflict}")

    meme = _load_meme(session, meme_id)
    assets = sorted(meme.assets, key=lambda a: a.sort_order)
    if len(assets) < 2:
        raise MemeValidationError("单张图片的梗图无法拆分")

    first_asset = assets[0]
    tail_assets = assets[1:]

    # 检查第 1 张变成单图后是否与其他梗图冲突
    first_conflict_id = session.scalar(
        select(Meme.id).where(
            Meme.group_hash == first_asset.sha256,
            Meme.id != meme_id,
        )
    )
    conflicts = _find_single_hash_conflicts(session, meme_id, tail_assets)
    if first_conflict_id is not None and on_conflict is None:
        conflicts.insert(
            0,
            {
                "asset_id": first_asset.id,
                "sort_order": first_asset.sort_order,
                "sha256": first_asset.sha256,
                "existing_meme_id": int(first_conflict_id),
            },
        )

    if conflicts:
        if on_conflict is None:
            return {
                "status": "conflict",
                "meme_id": meme_id,
                "created_ids": [],
                "conflicts": conflicts,
            }
        if on_conflict == "abort":
            return {
                "status": "aborted",
                "meme_id": meme_id,
                "created_ids": [],
                "conflicts": conflicts,
            }

    if first_conflict_id is not None:
        raise MemeConflictError(
            f"封面图已存在于单图梗图 #{first_conflict_id}，无法保留原梗图",
            payload={"conflict_meme_id": int(first_conflict_id)},
        )

    conflict_asset_ids = {c["asset_id"] for c in conflicts}
    merged_existing_ids = sorted({int(c["existing_meme_id"]) for c in conflicts})
    now = utcnow()

    removed_assets: list[MemeAsset] = []
    created_ids: list[int] = []
    moved_info: list[tuple[int, int, int, str | None, str | None]] = []
    seen_new_shas: set[str] = {first_asset.sha256}

    for asset in tail_assets:
        if asset.id in conflict_asset_ids or asset.sha256 in seen_new_shas:
            # merge_into_existing：删除冲突资产行（不写墓碑），提交后清理无引用文件
            removed_assets.append(asset)
            continue

        seen_new_shas.add(asset.sha256)
        new_meme = Meme(
            source_type=meme.source_type,
            source_id=meme.source_id,
            title="",
            description="",
            text_content="",
            tags=[],
            group_hash=asset.sha256,
            discord_url=meme.discord_url,
            original_url=meme.original_url,
            discord_message_id=asset.discord_message_id or meme.discord_message_id,
            message_text=meme.message_text or "",
            is_spoiler=bool(meme.is_spoiler),
            is_nsfw=bool(meme.is_nsfw),
            posted_at=meme.posted_at,
            created_at=now,
            analysis_status="pending",
            next_attempt_at=now,
            retry_count=0,
            error_message="",
            is_manual_edited=False,
            prompt_version="",
        )
        session.add(new_meme)
        session.flush()
        created_ids.append(new_meme.id)

        session.execute(
            update(MemeAsset)
            .where(MemeAsset.id == asset.id)
            .values(meme_id=new_meme.id, sort_order=0)
        )
        moved_info.append((asset.id, new_meme.id, 0, asset.phash, asset.dhash))

    removed_asset_ids = [a.id for a in removed_assets]
    file_candidates = _collect_asset_files(removed_assets)
    if removed_asset_ids:
        session.execute(
            delete(SimilarPair).where(
                or_(
                    SimilarPair.asset_a.in_(removed_asset_ids),
                    SimilarPair.asset_b.in_(removed_asset_ids),
                )
            )
        )
        session.execute(delete(MemeAsset).where(MemeAsset.id.in_(removed_asset_ids)))

    session.execute(
        update(MemeAsset)
        .where(MemeAsset.id == first_asset.id)
        .values(sort_order=0)
    )
    session.execute(
        update(Meme)
        .where(Meme.id == meme_id)
        .values(group_hash=first_asset.sha256, next_attempt_at=now)
    )

    session.expire_all()
    session.commit()

    _hash_index_remove_assets(removed_asset_ids)
    _hash_index_move_assets(moved_info, session=session)
    _unlink_unreferenced_files(session, file_candidates)
    _wake_ai()

    return {
        "status": "ok",
        "meme_id": meme_id,
        "created_ids": created_ids,
        "merged_into_existing_ids": merged_existing_ids,
        "conflicts": conflicts,
    }


# ---------------------------------------------------------------------------
# 16.7 重排
# ---------------------------------------------------------------------------


def reorder_assets(
    session: Session, meme_id: int, asset_ids: Sequence[int]
) -> Meme:
    """16.7 调整组内资产顺序并重算 group_hash。"""
    meme = _load_meme(session, meme_id)
    current_assets = {a.id: a for a in meme.assets}
    ordered_ids = [int(aid) for aid in asset_ids]

    if len(ordered_ids) != len(current_assets) or set(ordered_ids) != set(current_assets.keys()):
        raise MemeValidationError("asset_ids 必须包含该梗图的全部图片且不能重复")

    new_group_hash = compute_group_hash([current_assets[aid].sha256 for aid in ordered_ids])
    conflict_id = session.scalar(
        select(Meme.id).where(Meme.group_hash == new_group_hash, Meme.id != meme_id)
    )
    if conflict_id is not None:
        session.rollback()
        raise MemeConflictError(
            f"重排后的图片顺序与已有梗图 #{conflict_id} 重复",
            payload={"conflict_meme_id": int(conflict_id)},
        )

    # 先写负数临时序号，避开 UNIQUE(meme_id, sort_order) 约束冲突
    for idx, aid in enumerate(ordered_ids):
        session.execute(
            update(MemeAsset)
            .where(MemeAsset.id == aid)
            .values(sort_order=-(idx + 1))
        )
    session.flush()

    for idx, aid in enumerate(ordered_ids):
        session.execute(
            update(MemeAsset)
            .where(MemeAsset.id == aid)
            .values(sort_order=idx)
        )

    session.execute(
        update(Meme).where(Meme.id == meme_id).values(group_hash=new_group_hash)
    )
    session.expire_all()
    session.commit()
    reloaded = _load_meme(session, meme_id)
    _hash_index_sync_meme_order(reloaded)
    return reloaded


# ---------------------------------------------------------------------------
# 16.8 移出单张
# ---------------------------------------------------------------------------


def detach_asset(
    session: Session,
    meme_id: int,
    asset_id: int,
    *,
    on_conflict: Literal["merge_into_existing", "abort"] | str | None = None,
) -> dict[str, Any]:
    """16.8 从多图梗图中单独拆出一张资产（同样执行冲突检查）。"""
    if on_conflict not in (None, "merge_into_existing", "abort"):
        raise MemeValidationError(f"不支持的 on_conflict 策略：{on_conflict}")

    meme = _load_meme(session, meme_id)
    assets = sorted(meme.assets, key=lambda a: a.sort_order)
    if len(assets) < 2:
        raise MemeValidationError("单张图片的梗图无法移出图片")

    target_asset = next((a for a in assets if a.id == asset_id), None)
    if target_asset is None:
        raise MemeNotFoundError(f"图片资产 #{asset_id} 不属于梗图 #{meme_id}")

    remaining = [a for a in assets if a.id != asset_id]
    remaining_hash = compute_group_hash([a.sha256 for a in remaining])
    rem_conflict_id = session.scalar(
        select(Meme.id).where(Meme.group_hash == remaining_hash, Meme.id != meme_id)
    )
    if rem_conflict_id is not None:
        raise MemeConflictError(
            f"移出后剩余图片组与已有梗图 #{rem_conflict_id} 重复",
            payload={"conflict_meme_id": int(rem_conflict_id)},
        )

    conflicts = _find_single_hash_conflicts(session, meme_id, [target_asset])
    if conflicts:
        if on_conflict is None:
            return {
                "status": "conflict",
                "meme_id": meme_id,
                "created_id": None,
                "conflicts": conflicts,
            }
        if on_conflict == "abort":
            return {
                "status": "aborted",
                "meme_id": meme_id,
                "created_id": None,
                "conflicts": conflicts,
            }

    now = utcnow()
    created_id: int | None = None
    removed_ids: list[int] = []
    file_candidates: list[tuple[str, Path]] = []
    moved_info: list[tuple[int, int, int, str | None, str | None]] = []

    if conflicts:
        # merge_into_existing
        removed_ids.append(target_asset.id)
        file_candidates = _collect_asset_files([target_asset])
        session.execute(
            delete(SimilarPair).where(
                or_(
                    SimilarPair.asset_a == target_asset.id,
                    SimilarPair.asset_b == target_asset.id,
                )
            )
        )
        session.execute(delete(MemeAsset).where(MemeAsset.id == target_asset.id))
    else:
        new_meme = Meme(
            source_type=meme.source_type,
            source_id=meme.source_id,
            title="",
            description="",
            text_content="",
            tags=[],
            group_hash=target_asset.sha256,
            discord_url=meme.discord_url,
            original_url=meme.original_url,
            discord_message_id=target_asset.discord_message_id or meme.discord_message_id,
            message_text=meme.message_text or "",
            is_spoiler=bool(meme.is_spoiler),
            is_nsfw=bool(meme.is_nsfw),
            posted_at=meme.posted_at,
            created_at=now,
            analysis_status="pending",
            next_attempt_at=now,
            retry_count=0,
            error_message="",
            is_manual_edited=False,
            prompt_version="",
        )
        session.add(new_meme)
        session.flush()
        created_id = new_meme.id

        session.execute(
            update(MemeAsset)
            .where(MemeAsset.id == target_asset.id)
            .values(meme_id=new_meme.id, sort_order=0)
        )
        moved_info.append(
            (target_asset.id, new_meme.id, 0, target_asset.phash, target_asset.dhash)
        )

    for idx, rem_asset in enumerate(remaining):
        session.execute(
            update(MemeAsset)
            .where(MemeAsset.id == rem_asset.id)
            .values(sort_order=-(idx + 1))
        )
    session.flush()
    for idx, rem_asset in enumerate(remaining):
        session.execute(
            update(MemeAsset)
            .where(MemeAsset.id == rem_asset.id)
            .values(sort_order=idx)
        )

    session.execute(
        update(Meme)
        .where(Meme.id == meme_id)
        .values(group_hash=remaining_hash, next_attempt_at=now)
    )
    session.expire_all()
    session.commit()

    _hash_index_remove_assets(removed_ids)
    _hash_index_move_assets(moved_info, session=session)
    _hash_index_sync_meme_order(_load_meme(session, meme_id))
    _unlink_unreferenced_files(session, file_candidates)
    _wake_ai()

    return {
        "status": "ok",
        "meme_id": meme_id,
        "created_id": created_id,
        "conflicts": conflicts,
    }


# ---------------------------------------------------------------------------
# 16.9 重新分析
# ---------------------------------------------------------------------------


def reanalyze_meme(session: Session, meme_id: int, *, force: bool = False) -> Meme:
    """16.9 单张重新分析：只设 next_attempt_at=now，保留当前状态与内容；人工编辑需 force=True。"""
    meme = _load_meme(session, meme_id)
    if meme.is_manual_edited and not force:
        raise MemeConflictError(
            "该梗图经过人工编辑，重新分析将覆盖人工编辑内容",
            payload={"require_force": True, "meme_id": meme_id},
        )
    meme.next_attempt_at = utcnow()
    session.commit()
    _wake_ai()
    return _load_meme(session, meme_id)


def reanalyze_memes(
    session: Session,
    meme_ids: Sequence[int],
    *,
    include_manual: bool = False,
) -> dict[str, Any]:
    """16.9 批量重新分析：默认跳过 is_manual_edited，只设 next_attempt_at=now 并唤醒 worker。"""
    unique_ids = list(dict.fromkeys(int(mid) for mid in meme_ids))
    if not unique_ids:
        return {"queued": 0, "skipped_manual": 0, "queued_ids": []}

    rows = session.execute(
        select(Meme.id, Meme.is_manual_edited).where(Meme.id.in_(unique_ids))
    ).all()
    queued_ids: list[int] = []
    skipped_manual = 0
    for mid, is_manual in rows:
        if is_manual and not include_manual:
            skipped_manual += 1
            continue
        queued_ids.append(int(mid))

    if queued_ids:
        now = utcnow()
        session.execute(
            update(Meme)
            .where(Meme.id.in_(queued_ids))
            .values(next_attempt_at=now)
        )
        session.commit()
        _wake_ai()

    return {
        "queued": len(queued_ids),
        "skipped_manual": skipped_manual,
        "queued_ids": queued_ids,
    }


# ---------------------------------------------------------------------------
# 16.10 敏感标记与批量标签操作
# ---------------------------------------------------------------------------


def set_sensitive(
    session: Session,
    meme_ids: Sequence[int],
    *,
    is_spoiler: bool | None = None,
    is_nsfw: bool | None = None,
) -> dict[str, Any]:
    """16.10 批量设置剧透 / NSFW 标记。"""
    unique_ids = list(dict.fromkeys(int(mid) for mid in meme_ids))
    updates: dict[str, Any] = {}
    if is_spoiler is not None:
        updates["is_spoiler"] = bool(is_spoiler)
    if is_nsfw is not None:
        updates["is_nsfw"] = bool(is_nsfw)
    if not unique_ids or not updates:
        return {"updated": 0}

    res = session.execute(
        update(Meme).where(Meme.id.in_(unique_ids)).values(**updates)
    )
    session.commit()
    return {"updated": int(res.rowcount or 0)}


def batch_add_tags(
    session: Session, meme_ids: Sequence[int], tags: Sequence[str]
) -> dict[str, Any]:
    """16.5 批量添加标签（经 clean_tags 清洗后保序去重，上限 15 个）。"""
    unique_ids = list(dict.fromkeys(int(mid) for mid in meme_ids))
    to_add = clean_tags(session, tags)
    if not unique_ids or not to_add:
        return {"updated": 0}

    memes = session.scalars(select(Meme).where(Meme.id.in_(unique_ids))).all()
    updated = 0
    for meme in memes:
        current = list(meme.tags or [])
        merged = clean_tags(session, [*current, *to_add])
        if merged != current:
            meme.tags = merged
            updated += 1
    session.commit()
    return {"updated": updated}


def batch_remove_tags(
    session: Session, meme_ids: Sequence[int], tags: Sequence[str]
) -> dict[str, Any]:
    """16.5 批量移除标签。"""
    unique_ids = list(dict.fromkeys(int(mid) for mid in meme_ids))
    remove_set = {_normalize_single_tag(t) for t in tags if isinstance(t, str)}
    remove_set.discard("")
    if not unique_ids or not remove_set:
        return {"updated": 0}

    memes = session.scalars(select(Meme).where(Meme.id.in_(unique_ids))).all()
    updated = 0
    for meme in memes:
        current = list(meme.tags or [])
        filtered = [t for t in current if t not in remove_set]
        if filtered != current:
            meme.tags = filtered
            updated += 1
    session.commit()
    return {"updated": updated}


def batch_memes(
    session: Session,
    meme_ids: Sequence[int],
    action: str,
    *,
    tags: Sequence[str] | None = None,
    include_manual: bool = False,
    is_spoiler: bool | None = None,
    is_nsfw: bool | None = None,
) -> dict[str, Any]:
    """18.2 统一批量操作分发器（delete / reanalyze / add_tags / remove_tags / set_sensitive）。"""
    act = (action or "").strip().lower()
    if act == "delete":
        return delete_memes(session, meme_ids)
    if act == "reanalyze":
        return reanalyze_memes(session, meme_ids, include_manual=include_manual)
    if act == "add_tags":
        return batch_add_tags(session, meme_ids, tags or [])
    if act == "remove_tags":
        return batch_remove_tags(session, meme_ids, tags or [])
    if act == "set_sensitive":
        return set_sensitive(
            session, meme_ids, is_spoiler=is_spoiler, is_nsfw=is_nsfw
        )
    raise MemeValidationError(f"不支持的批量操作类型：{action}")


# ---------------------------------------------------------------------------
# 16.5 标签治理：列表、重命名/合并、删除、别名管理
# ---------------------------------------------------------------------------


def list_tags(session: Session, *, sort: str = "count") -> list[dict[str, Any]]:
    """返回全部标签统计及指向该标签的别名列表（21.5）。"""
    rows = session.execute(
        text(
            "SELECT j.value AS tag, COUNT(*) AS cnt "
            "FROM memes AS m, json_each(m.tags) AS j "
            "GROUP BY j.value"
        )
    ).all()

    alias_rows = session.execute(
        select(TagAlias.source_tag, TagAlias.target_tag).where(
            TagAlias.target_tag.is_not(None)
        )
    ).all()
    aliases_by_target: dict[str, list[str]] = {}
    for src, dst in alias_rows:
        if dst:
            aliases_by_target.setdefault(dst, []).append(src)
    for dst in aliases_by_target:
        aliases_by_target[dst].sort()

    items = [
        {
            "tag": str(tag),
            "count": int(cnt),
            "aliases": aliases_by_target.get(str(tag), []),
        }
        for tag, cnt in rows
    ]
    if sort == "name":
        items.sort(key=lambda x: x["tag"])
    else:
        items.sort(key=lambda x: (-x["count"], x["tag"]))
    return items


def rename_tag(session: Session, from_tag: str, to_tag: str) -> dict[str, Any]:
    """16.5 标签重命名 / 合并：更新梗图、写入 from->to、迁移旧别名指向、拒绝形成环。"""
    src = _normalize_single_tag(from_tag)
    dst = _normalize_single_tag(to_tag)
    if not src or not dst:
        raise MemeValidationError("原标签与目标标签均不能为空且长度不超过 20 字")
    if src == dst:
        raise MemeConflictError("不能将标签重命名为其自身（形成环）")

    # 检查别名链是否从 dst 最终回到 src（拒绝形成环）
    alias_map = {
        s: t
        for s, t in session.execute(
            select(TagAlias.source_tag, TagAlias.target_tag)
        ).all()
    }
    visited: set[str] = set()
    curr: str | None = dst
    while curr is not None and curr in alias_map:
        if curr in visited:
            break
        visited.add(curr)
        nxt = alias_map[curr]
        if nxt == src:
            raise MemeConflictError(f"标签别名不能形成环：{dst} 已指向 {src}")
        curr = nxt

    # 若 dst 自身曾被设为自动丢弃（target_tag=NULL），移除该丢弃规则以启用 dst
    existing_dst_alias = session.get(TagAlias, dst)
    if existing_dst_alias is not None and existing_dst_alias.target_tag is None:
        session.delete(existing_dst_alias)
        session.flush()

    # 若 dst 本身已有指向其他有效标签 final_target，则统一归并到但不允许成环；按规格直接指向 dst，
    # 若 dst 自身也是某个旧别名源且指向别人，拒绝以避免多跳歧义
    if existing_dst_alias is not None and existing_dst_alias.target_tag is not None:
        raise MemeConflictError(
            f"目标标签 '{dst}' 本身已是别名（指向 '{existing_dst_alias.target_tag}'），请直接重命名到最终标签"
        )

    # 1. 更新所有包含 src 的梗图标签
    meme_ids = [
        int(r[0])
        for r in session.execute(
            text(
                "SELECT DISTINCT m.id FROM memes AS m, json_each(m.tags) AS j "
                "WHERE j.value = :src"
            ),
            {"src": src},
        ).fetchall()
    ]
    updated_memes = 0
    if meme_ids:
        memes = session.scalars(select(Meme).where(Meme.id.in_(meme_ids))).all()
        for meme in memes:
            new_tags: list[str] = []
            seen: set[str] = set()
            for t in meme.tags or []:
                mapped = dst if t == src else t
                if mapped not in seen:
                    seen.add(mapped)
                    new_tags.append(mapped)
            new_tags = new_tags[:15]
            if new_tags != (meme.tags or []):
                meme.tags = new_tags
                updated_memes += 1

    # 2. 把原来指向 src 的别名改为指向 dst
    session.execute(
        update(TagAlias)
        .where(TagAlias.target_tag == src)
        .values(target_tag=dst)
    )

    # 3. 写入 / 更新别名 src -> dst
    src_alias = session.get(TagAlias, src)
    if src_alias is None:
        session.add(TagAlias(source_tag=src, target_tag=dst))
    else:
        src_alias.target_tag = dst

    session.commit()
    return {"from_tag": src, "to_tag": dst, "updated_memes": updated_memes}


def delete_tag(
    session: Session, tag: str, *, drop_future: bool = False
) -> dict[str, Any]:
    """16.5 删除标签：从所有梗图中移除；drop_future=True 时写入 tag -> NULL。"""
    norm = _normalize_single_tag(tag)
    if not norm:
        raise MemeValidationError("标签不能为空")

    meme_ids = [
        int(r[0])
        for r in session.execute(
            text(
                "SELECT DISTINCT m.id FROM memes AS m, json_each(m.tags) AS j "
                "WHERE j.value = :t"
            ),
            {"t": norm},
        ).fetchall()
    ]
    updated_memes = 0
    if meme_ids:
        memes = session.scalars(select(Meme).where(Meme.id.in_(meme_ids))).all()
        for meme in memes:
            filtered = [t for t in (meme.tags or []) if t != norm]
            if filtered != (meme.tags or []):
                meme.tags = filtered
                updated_memes += 1

    if drop_future:
        session.execute(
            update(TagAlias)
            .where(TagAlias.target_tag == norm)
            .values(target_tag=None)
        )
        alias = session.get(TagAlias, norm)
        if alias is None:
            session.add(TagAlias(source_tag=norm, target_tag=None))
        else:
            alias.target_tag = None

    session.commit()
    return {
        "tag": norm,
        "updated_memes": updated_memes,
        "drop_future": bool(drop_future),
    }


def list_tag_aliases(session: Session) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(TagAlias).order_by(TagAlias.source_tag.asc())
    ).all()
    return [
        {"source_tag": r.source_tag, "target_tag": r.target_tag} for r in rows
    ]


def delete_tag_alias(session: Session, source_tag: str) -> bool:
    norm = _normalize_single_tag(source_tag) or source_tag.strip()
    row = session.get(TagAlias, norm)
    if row is None:
        return False
    session.delete(row)
    session.commit()
    return True


# ---------------------------------------------------------------------------
# 16.6 疑似重复与墓碑管理
# ---------------------------------------------------------------------------


def list_duplicates(
    session: Session, *, threshold: int | None = None
) -> list[dict[str, Any]]:
    """按 SIMILAR_THRESHOLD 过滤返回 status='open' 的疑似重复对及两侧梗图与资产。"""
    if threshold is None:
        try:
            threshold = int(get_setting("SIMILAR_THRESHOLD"))
        except (TypeError, ValueError):
            threshold = 8
    threshold = max(0, min(12, int(threshold)))

    pairs = session.scalars(
        select(SimilarPair)
        .where(
            SimilarPair.status == "open",
            SimilarPair.phash_dist <= threshold,
        )
        .order_by(
            SimilarPair.phash_dist.asc(),
            SimilarPair.dhash_dist.asc(),
            SimilarPair.asset_a.asc(),
            SimilarPair.asset_b.asc(),
        )
    ).all()
    if not pairs:
        return []

    asset_ids = list({p.asset_a for p in pairs} | {p.asset_b for p in pairs})
    assets = session.scalars(
        select(MemeAsset).where(MemeAsset.id.in_(asset_ids))
    ).all()
    asset_map = {a.id: a for a in assets}

    meme_ids = list({a.meme_id for a in assets})
    memes = session.scalars(
        select(Meme)
        .where(Meme.id.in_(meme_ids))
        .options(selectinload(Meme.assets), selectinload(Meme.source))
    ).all()
    meme_map = {m.id: m for m in memes}

    results: list[dict[str, Any]] = []
    for p in pairs:
        aa = asset_map.get(p.asset_a)
        ab = asset_map.get(p.asset_b)
        if aa is None or ab is None or aa.meme_id == ab.meme_id:
            continue
        ma = meme_map.get(aa.meme_id)
        mb = meme_map.get(ab.meme_id)
        if ma is None or mb is None:
            continue
        results.append(
            {
                "asset_a": p.asset_a,
                "asset_b": p.asset_b,
                "phash_dist": p.phash_dist,
                "dhash_dist": p.dhash_dist,
                "status": p.status,
                "left_asset": aa,
                "right_asset": ab,
                "left_meme": ma,
                "right_meme": mb,
            }
        )
    return results


def resolve_duplicate(
    session: Session,
    *,
    asset_a: int,
    asset_b: int,
    keep: Literal["left", "right"] | int | str,
    merge_tags: bool = False,
) -> dict[str, Any]:
    """16.6 处理疑似重复：保留一侧，另一侧按 16.2 永久删除并写墓碑；可选合并标签。"""
    a_id, b_id = min(int(asset_a), int(asset_b)), max(int(asset_a), int(asset_b))
    aa = session.get(MemeAsset, a_id)
    ab = session.get(MemeAsset, b_id)
    if aa is None or ab is None:
        raise MemeNotFoundError("疑似重复对中的图片资产不存在")
    if aa.meme_id == ab.meme_id:
        session.execute(
            delete(SimilarPair).where(
                SimilarPair.asset_a == a_id, SimilarPair.asset_b == b_id
            )
        )
        session.commit()
        return {"kept_meme_id": aa.meme_id, "deleted_meme_id": None}

    if keep == "left":
        keep_meme_id, drop_meme_id = aa.meme_id, ab.meme_id
    elif keep == "right":
        keep_meme_id, drop_meme_id = ab.meme_id, aa.meme_id
    else:
        try:
            chosen = int(keep)
        except (TypeError, ValueError) as exc:
            raise MemeValidationError(f"无效的 keep 参数：{keep}") from exc
        if chosen == aa.meme_id:
            keep_meme_id, drop_meme_id = aa.meme_id, ab.meme_id
        elif chosen == ab.meme_id:
            keep_meme_id, drop_meme_id = ab.meme_id, aa.meme_id
        else:
            raise MemeValidationError("keep 必须为 'left'、'right' 或两侧之一的 meme_id")

    if merge_tags:
        keep_meme = session.get(Meme, keep_meme_id)
        drop_meme = session.get(Meme, drop_meme_id)
        if keep_meme is not None and drop_meme is not None:
            keep_meme.tags = clean_tags(
                session, [*(keep_meme.tags or []), *(drop_meme.tags or [])]
            )
            session.flush()

    delete_memes(session, [drop_meme_id])
    return {"kept_meme_id": keep_meme_id, "deleted_meme_id": drop_meme_id}


def dismiss_duplicate(session: Session, *, asset_a: int, asset_b: int) -> bool:
    """16.6 标记疑似重复对为“不是重复”（status='dismissed'）。"""
    a_id, b_id = min(int(asset_a), int(asset_b)), max(int(asset_a), int(asset_b))
    pair = session.get(SimilarPair, (a_id, b_id))
    if pair is None:
        return False
    pair.status = "dismissed"
    session.commit()
    return True


def list_tombstones(
    session: Session, *, page: int = 1, page_size: int = 100
) -> dict[str, Any]:
    p = max(1, int(page or 1))
    ps = min(500, max(1, int(page_size or 100)))
    offset = (p - 1) * ps

    total = int(
        session.scalar(select(func.count()).select_from(Tombstone)) or 0
    )
    rows = session.scalars(
        select(Tombstone)
        .order_by(Tombstone.created_at.desc(), Tombstone.id.desc())
        .limit(ps)
        .offset(offset)
    ).all()
    return {
        "total": total,
        "page": p,
        "page_size": ps,
        "has_more": (offset + len(rows)) < total,
        "items": rows,
    }


def delete_tombstone(session: Session, tombstone_id: int) -> bool:
    row = session.get(Tombstone, int(tombstone_id))
    if row is None:
        return False
    session.delete(row)
    session.commit()
    return True
