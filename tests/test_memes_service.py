"""T-08 梗图变更服务测试：合并、拆分、冲突处理、删除顺序与墓碑防复活、标签治理、重排、移出、重分析、疑似重复。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import hashlib
import io
from pathlib import Path

from PIL import Image
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_session_factory
from app.models import (
    Meme,
    MemeAsset,
    SimilarPair,
    TagAlias,
    Tombstone,
    compute_group_hash,
)
from app.services.ingest import IngestImage, IngestMeta, ingest_meme
from app.services.memes import (
    MemeConflictError,
    MemeValidationError,
    batch_memes,
    clean_tags,
    delete_meme,
    delete_tag,
    detach_asset,
    dismiss_duplicate,
    edit_meme,
    list_duplicates,
    list_tags,
    merge_memes,
    reanalyze_meme,
    reanalyze_memes,
    rename_tag,
    reorder_assets,
    resolve_duplicate,
    split_meme,
)
from app.settings import paths


def _make_png_bytes(color: tuple[int, int, int], size: tuple[int, int] = (64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


def _create_meme_with_files(
    db: Session,
    colors: list[tuple[int, int, int]],
    *,
    title: str = "初始标题",
    tags: list[str] | None = None,
    status: str = "success",
    posted_at: datetime | None = None,
    discord_item_prefix: str = "att",
    is_spoiler: bool = False,
    is_nsfw: bool = False,
) -> Meme:
    p = paths()
    p.ensure_dirs()
    raw_list = [_make_png_bytes(c) for c in colors]
    shas = [hashlib.sha256(b).hexdigest() for b in raw_list]

    meme = Meme(
        source_type="discord",
        title=title,
        description="初始描述",
        text_content="初始文字",
        tags=tags if tags is not None else ["初始"],
        group_hash=compute_group_hash(shas),
        is_spoiler=is_spoiler,
        is_nsfw=is_nsfw,
        posted_at=posted_at or datetime(2026, 1, 10, 10, 0, 0),
        created_at=datetime(2026, 1, 10, 10, 0, 0),
        analysis_status=status,
    )
    db.add(meme)
    db.flush()

    for idx, (raw, sha) in enumerate(zip(raw_list, shas)):
        fname = f"{sha[:16]}_{meme.id}_{idx}.png"
        tname = f"{sha[:16]}_{meme.id}_{idx}.webp"
        (p.uploads_dir / fname).write_bytes(raw)
        (p.thumbs_dir / tname).write_bytes(b"thumb")
        db.add(
            MemeAsset(
                meme_id=meme.id,
                sort_order=idx,
                filename=fname,
                thumb_filename=tname,
                mime_type="image/png",
                is_animated=False,
                width=64,
                height=64,
                file_size=len(raw),
                sha256=sha,
                phash=f"{idx + 1:016x}",
                dhash=f"{idx + 1:016x}",
                discord_item_id=f"{discord_item_prefix}_{meme.id}_{idx}",
            )
        )
    db.commit()
    db.refresh(meme)
    return meme


class TestDeleteAndTombstone:
    def test_delete_commits_db_before_unlinking_files_and_writes_tombstone(
        self, db: Session, monkeypatch: pytest.MonkeyPatch
    ):
        m = _create_meme_with_files(db, [(10, 20, 30), (40, 50, 60)], title="待删梗图")
        meme_id = m.id
        expected_shas = {a.sha256 for a in m.assets}
        expected_items = {a.discord_item_id for a in m.assets}
        upload_file = paths().uploads_dir / m.assets[0].filename
        assert upload_file.exists()

        observed_committed_during_unlink: list[bool] = []
        orig_unlink = Path.unlink

        def spy_unlink(self_path: Path, *args, **kwargs):
            # 在文件真正删除前，用全新的数据库连接验证 memes 已删除、tombstones 已提交（修复 B-14）
            other_session = get_session_factory()()
            try:
                still_in_db = other_session.get(Meme, meme_id) is not None
                tomb_cnt = len(
                    other_session.scalars(
                        select(Tombstone).where(Tombstone.sha256.in_(list(expected_shas)))
                    ).all()
                )
                observed_committed_during_unlink.append(
                    (not still_in_db) and (tomb_cnt == 2)
                )
            finally:
                other_session.close()
            return orig_unlink(self_path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", spy_unlink)
        res = delete_meme(db, meme_id)
        assert res["deleted"] == 1
        assert observed_committed_during_unlink and all(observed_committed_during_unlink)
        assert not upload_file.exists()

        tombs = db.scalars(select(Tombstone)).all()
        assert {t.sha256 for t in tombs} == expected_shas
        assert {t.discord_item_id for t in tombs} == expected_items

    def test_deleted_meme_never_resurrects_on_auto_sync_but_manual_upload_unblocks(
        self, db: Session
    ):
        raw = _make_png_bytes((123, 45, 67))
        res_create = asyncio.run(
            ingest_meme(
                [IngestImage(data=raw, discord_item_id="disc_999")],
                IngestMeta(source_type="discord", manual=False),
            )
        )
        assert res_create.kind == "created"
        assert res_create.meme_id is not None

        # 永久删除写入墓碑
        delete_meme(db, res_create.meme_id)

        # 再次自动同步同一张图：命中墓碑被跳过，绝不复活（修复 B-08）
        res_auto = asyncio.run(
            ingest_meme(
                [IngestImage(data=raw, discord_item_id="disc_999")],
                IngestMeta(source_type="discord", manual=False),
            )
        )
        assert res_auto.kind == "skipped"
        assert db.scalars(select(Meme)).all() == []

        # 管理员手动上传同一张图：自动解除墓碑并重新入库（10.2）
        res_manual = asyncio.run(
            ingest_meme(
                [IngestImage(data=raw)],
                IngestMeta(source_type="upload", manual=True),
            )
        )
        assert res_manual.kind == "created"
        assert res_manual.unblocked is True


class TestMergeSplitReorderDetach:
    def test_merge_keeps_order_earliest_time_and_writes_no_tombstones(self, db: Session):
        t_late = datetime(2026, 2, 10, 12, 0, 0)
        t_early = datetime(2026, 2, 1, 8, 0, 0)
        m1 = _create_meme_with_files(
            db, [(1, 1, 1)], title="目标梗图", tags=["猫", "搞笑"], posted_at=t_late
        )
        m2 = _create_meme_with_files(
            db,
            [(2, 2, 2), (3, 3, 3)],
            title="被并梗图",
            tags=["搞笑", "连续"],
            posted_at=t_early,
            is_spoiler=True,
        )

        merged = merge_memes(db, [m1.id, m2.id], keep_analysis=True)
        assert merged.id == m1.id
        assert len(merged.assets) == 3
        assert [a.sort_order for a in merged.assets] == [0, 1, 2]
        assert merged.posted_at == t_early
        assert merged.is_spoiler is True
        assert merged.tags == ["猫", "搞笑", "连续"]
        assert db.get(Meme, m2.id) is None
        # 16.3：合并绝不写墓碑
        assert db.scalars(select(Tombstone)).all() == []

    def test_split_no_tombstones_and_both_conflict_modes(self, db: Session):
        # 构造 3 张图的多图梗图，并预先让第 2 张图的单图梗图已存在于库中制造冲突
        c1, c2, c3 = (11, 22, 33), (44, 55, 66), (77, 88, 99)
        existing_single = _create_meme_with_files(db, [c2], title="已存在的单图")
        multi = _create_meme_with_files(db, [c1, c2, c3], title="待拆分多图")

        # 1. 未传 on_conflict：返回冲突列表，不做任何修改
        res_prompt = split_meme(db, multi.id, on_conflict=None)
        assert res_prompt["status"] == "conflict"
        assert res_prompt["conflicts"][0]["existing_meme_id"] == existing_single.id
        db.expire_all()
        assert len(db.get(Meme, multi.id).assets) == 3

        # 2. on_conflict='abort'：放弃修改，保持原状
        res_abort = split_meme(db, multi.id, on_conflict="abort")
        assert res_abort["status"] == "aborted"
        db.expire_all()
        assert len(db.get(Meme, multi.id).assets) == 3

        # 3. on_conflict='merge_into_existing'：冲突的第 2 张删除资产及文件（不写墓碑），第 3 张新建单图
        c2_asset_file = paths().uploads_dir / sorted(multi.assets, key=lambda a: a.sort_order)[1].filename
        assert c2_asset_file.exists()

        res_ok = split_meme(db, multi.id, on_conflict="merge_into_existing")
        assert res_ok["status"] == "ok"
        assert len(res_ok["created_ids"]) == 1
        new_single = db.get(Meme, res_ok["created_ids"][0])
        assert new_single is not None
        assert new_single.analysis_status == "pending"
        assert new_single.next_attempt_at is not None

        orig_after = db.get(Meme, multi.id)
        assert len(orig_after.assets) == 1
        assert orig_after.group_hash == orig_after.assets[0].sha256
        assert orig_after.next_attempt_at is not None
        assert not c2_asset_file.exists()
        # 16.4：拆分绝不写墓碑
        assert db.scalars(select(Tombstone)).all() == []

    def test_reorder_and_detach_asset(self, db: Session):
        m = _create_meme_with_files(db, [(10, 0, 0), (20, 0, 0), (30, 0, 0)])
        a0, a1, a2 = sorted(m.assets, key=lambda a: a.sort_order)

        reordered = reorder_assets(db, m.id, [a2.id, a0.id, a1.id])
        assert [a.id for a in reordered.assets] == [a2.id, a0.id, a1.id]
        assert reordered.group_hash == compute_group_hash([a2.sha256, a0.sha256, a1.sha256])

        det = detach_asset(db, m.id, a0.id)
        assert det["status"] == "ok"
        assert det["created_id"] is not None
        after = db.get(Meme, m.id)
        assert [a.id for a in sorted(after.assets, key=lambda a: a.sort_order)] == [a2.id, a1.id]
        assert [a.sort_order for a in sorted(after.assets, key=lambda a: a.sort_order)] == [0, 1]


class TestTagsEditReanalyzeDuplicates:
    def test_tag_rename_creates_alias_prevents_cycle_and_affects_clean_tags(
        self, db: Session
    ):
        m = _create_meme_with_files(db, [(5, 6, 7)], tags=["喵星人", "日常"])
        db.add(TagAlias(source_tag="小猫咪", target_tag="喵星人"))
        db.commit()

        # 重命名：喵星人 -> 猫猫；已有梗图同步更新，且原来指向“喵星人”的“小猫咪”级联指向“猫猫”
        res = rename_tag(db, "喵星人", "猫猫")
        assert res["updated_memes"] == 1
        db.refresh(m)
        assert m.tags == ["猫猫", "日常"]

        # 后续 AI 分析结果调用 clean_tags 时，“喵星人”与“小猫咪”都会自动映射为“猫猫”并去重
        cleaned = clean_tags(db, ["#喵星人", "小猫咪", "猫猫", "搞笑"])
        assert cleaned == ["猫猫", "搞笑"]

        # 拒绝形成环：猫猫 -> 喵星人 应报错
        with pytest.raises(MemeConflictError):
            rename_tag(db, "猫猫", "喵星人")

        # 删除标签并设为自动丢弃
        delete_tag(db, "日常", drop_future=True)
        db.refresh(m)
        assert m.tags == ["猫猫"]
        assert clean_tags(db, ["日常", "可爱"]) == ["可爱"]
        assert list_tags(db)[0]["tag"] == "猫猫"

    def test_edit_validation_and_reanalyze_manual_protection(self, db: Session):
        m = _create_meme_with_files(db, [(9, 9, 9)], status="failed")
        with pytest.raises(MemeValidationError):
            edit_meme(db, m.id, title="   ", description="有效描述", tags=["标签"])

        edited = edit_meme(
            db,
            m.id,
            title="人工修订标题",
            description="人工修订描述",
            text_content="",
            tags=["修订"],
        )
        assert edited.analysis_status == "success"
        assert edited.is_manual_edited is True
        assert edited.next_attempt_at is None

        # 单张重跑未带 force 时拒绝覆盖人工编辑
        with pytest.raises(MemeConflictError):
            reanalyze_meme(db, m.id, force=False)

        # 批量重跑默认跳过人工编辑
        batch_skip = reanalyze_memes(db, [m.id], include_manual=False)
        assert batch_skip["queued"] == 0
        assert batch_skip["skipped_manual"] == 1

        # 强制重跑入队但保持 analysis_status='success'（修复 B-09）
        forced = reanalyze_meme(db, m.id, force=True)
        assert forced.analysis_status == "success"
        assert forced.next_attempt_at is not None

        # 统一批量入口设置敏感标记
        batch_memes(db, [m.id], "set_sensitive", is_nsfw=True)
        db.refresh(m)
        assert m.is_nsfw is True

    def test_duplicates_resolve_and_dismiss(self, db: Session):
        m_left = _create_meme_with_files(db, [(50, 50, 50)], tags=["左标签"])
        m_right = _create_meme_with_files(db, [(51, 51, 51)], tags=["右标签"])
        m_other = _create_meme_with_files(db, [(52, 52, 52)], tags=["其他"])

        a_id, b_id = sorted([m_left.assets[0].id, m_right.assets[0].id])
        db.add(SimilarPair(asset_a=a_id, asset_b=b_id, phash_dist=2, dhash_dist=3, status="open"))
        c_id, d_id = sorted([m_left.assets[0].id, m_other.assets[0].id])
        db.add(SimilarPair(asset_a=c_id, asset_b=d_id, phash_dist=4, dhash_dist=4, status="open"))
        db.commit()

        dups = list_duplicates(db, threshold=8)
        assert len(dups) == 2

        assert dismiss_duplicate(db, asset_a=c_id, asset_b=d_id) is True
        assert len(list_duplicates(db, threshold=8)) == 1

        res = resolve_duplicate(
            db, asset_a=a_id, asset_b=b_id, keep=m_left.id, merge_tags=True
        )
        assert res == {"kept_meme_id": m_left.id, "deleted_meme_id": m_right.id}
        db.refresh(m_left)
        assert set(m_left.tags) == {"左标签", "右标签"}
        assert db.get(Meme, m_right.id) is None

    def test_hash_index_synced_across_merge_split_and_delete(self, db: Session):
        from app.services import hash_index

        m1 = _create_meme_with_files(db, [(100, 10, 20)], title="图一")
        m2 = _create_meme_with_files(db, [(100, 10, 25)], title="图二")
        m1.assets[0].phash = "f0f0f0f0f0f0f0f0"
        m1.assets[0].dhash = "0f0f0f0f0f0f0f0f"
        m2.assets[0].phash = "f0f0f0f0f0f0f0f1"  # 距离 1
        m2.assets[0].dhash = "0f0f0f0f0f0f0f0f"
        db.commit()
        hash_index.load_from_db(db)
        hash_index.recompute_all_similar_pairs(session=db)
        db.commit()
        assert len(list_duplicates(db, threshold=8)) == 1

        # 合并为同一梗图后，组内资产自动移除 similar_pairs，且内存索引归到 m1
        merged = merge_memes(db, [m1.id, m2.id], keep_analysis=True)
        assert len(list_duplicates(db, threshold=8)) == 0
        assert [x.meme_id for x in hash_index.search_by_hash("f0f0f0f0f0f0f0f1")] == [merged.id]

        # 拆分开后，两张近似资产重新归属不同梗图，自动重新生成 similar_pairs
        split_res = split_meme(db, merged.id)
        assert split_res["status"] == "ok"
        new_id = split_res["created_ids"][0]
        assert len(list_duplicates(db, threshold=8)) == 1
        assert {x.meme_id for x in hash_index.search_by_hash("f0f0f0f0f0f0f0f0")} == {
            merged.id,
            new_id,
        }

        # 删除新拆出的梗图后，内存索引同步移除该梗图
        delete_meme(db, new_id)
        assert [x.meme_id for x in hash_index.search_by_hash("f0f0f0f0f0f0f0f0")] == [merged.id]
