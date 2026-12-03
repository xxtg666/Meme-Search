"""T-07 搜索完整测试：语法解析器 + FTS5 全文检索、排序、分页、筛选、别名、触发器与兜底。"""

from __future__ import annotations

from datetime import datetime, timedelta
import sqlite3

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models import Meme, MemeAsset, MemeSource, TagAlias, compute_group_hash
from app.services.search_engine import (
    ALL_BI_COLS,
    ALL_UNI_COLS,
    AndNode,
    FtsLeaf,
    LikeLeaf,
    NotNode,
    OrNode,
    TagLeaf,
    build_search_plan,
    get_popular_tags,
    parse_search_query,
    search_memes,
    suggest_tags,
)
from app.services.memes import edit_meme, rename_tag


def _seed_meme(
    db: Session,
    *,
    idx: int,
    title: str = "",
    description: str = "",
    text_content: str = "",
    tags: list[str] | None = None,
    message_text: str = "",
    status: str = "success",
    posted_at: datetime | None = None,
    source_id: int | None = None,
    asset_count: int = 1,
    is_animated: bool = False,
    is_spoiler: bool = False,
    is_nsfw: bool = False,
    is_manual_edited: bool = False,
    prompt_version: str = "legacy",
) -> Meme:
    base_time = datetime(2026, 1, 1, 12, 0, 0)
    shas = [f"{idx:08d}_{k:04d}_" + ("a" * 51) for k in range(asset_count)]
    meme = Meme(
        source_type="upload",
        source_id=source_id,
        title=title,
        description=description,
        text_content=text_content,
        tags=tags or [],
        group_hash=compute_group_hash(shas),
        message_text=message_text,
        is_spoiler=is_spoiler,
        is_nsfw=is_nsfw,
        posted_at=posted_at or (base_time + timedelta(minutes=idx)),
        created_at=base_time + timedelta(minutes=idx),
        analysis_status=status,
        is_manual_edited=is_manual_edited,
        prompt_version=prompt_version,
    )
    db.add(meme)
    db.flush()
    for k, sha in enumerate(shas):
        db.add(
            MemeAsset(
                meme_id=meme.id,
                sort_order=k,
                filename=f"{idx}_{k}.png",
                thumb_filename=f"{idx}_{k}.webp",
                mime_type="image/gif" if is_animated else "image/png",
                is_animated=is_animated,
                width=400,
                height=300,
                file_size=1024,
                sha256=sha,
                phash=f"{idx:016x}",
                dhash=f"{idx:016x}",
            )
        )
    db.commit()
    return meme


class TestQueryParserPure:
    def test_single_cjk_char_and_stopword(self):
        ast_cat = parse_search_query("猫")
        assert ast_cat == FtsLeaf(
            cols=ALL_UNI_COLS, phrase="猫", prefix=False, field="all", raw="猫"
        )
        plan_cat = build_search_plan(ast_cat)
        assert plan_cat.fts_match == '{title_uni tags_uni text_uni desc_uni msg_uni} : "猫"'

        ast_stop = parse_search_query("的")
        assert ast_stop == LikeLeaf(field="all", substring="的")
        plan_stop = build_search_plan(ast_stop)
        assert plan_stop.fts_match is None
        assert len(plan_stop.where_clauses) == 1
        assert "LIKE" in plan_stop.where_clauses[0]

    def test_bi_cjk_and_english_prefix(self):
        ast = parse_search_query("精神状态良好 python ab")
        assert isinstance(ast, AndNode)
        assert ast.children[0] == FtsLeaf(
            cols=ALL_BI_COLS,
            phrase="精神 神状 状态 态良 良好",
            prefix=False,
            field="all",
            raw="精神状态良好",
        )
        assert ast.children[1] == FtsLeaf(
            cols=ALL_BI_COLS, phrase="python", prefix=True, field="all", raw="python"
        )
        assert ast.children[2] == FtsLeaf(
            cols=ALL_BI_COLS, phrase="ab", prefix=False, field="all", raw="ab"
        )

    def test_or_precedence_over_implicit_and(self):
        # 15.3: a b | c = a AND (b OR c)
        ast = parse_search_query("好耶 猫 | 狗")
        assert isinstance(ast, AndNode)
        assert len(ast.children) == 2
        assert isinstance(ast.children[0], FtsLeaf)
        assert isinstance(ast.children[1], OrNode)

    def test_negation_and_only_negation(self):
        plan_only_neg = build_search_plan(parse_search_query("-广告 -水贴"))
        assert plan_only_neg.fts_match is None
        assert len(plan_only_neg.where_clauses) == 1
        assert "memes.id NOT IN" in plan_only_neg.where_clauses[0]

    def test_field_prefixes_and_tags(self):
        ast = parse_search_query('#猫咪 tag:可爱 text:哈哈 title:"震惊 世界"')
        assert isinstance(ast, AndNode)
        assert ast.children[0] == TagLeaf(tag="猫咪")
        assert ast.children[1] == TagLeaf(tag="可爱")
        assert ast.children[2].cols == ("text_bi",)
        assert ast.children[3].cols == ("title_bi",)


class TestSearchExecution:
    def test_1char_2char_long_english_prefix_and_phrase(self, db: Session):
        m1 = _seed_meme(
            db,
            idx=1,
            title="小橘猫晒太阳",
            description="一只懒洋洋的橘猫",
            text_content="精神状态良好",
            tags=["猫猫", "日常"],
        )
        m2 = _seed_meme(
            db,
            idx=2,
            title="Python 程序员加班",
            description="深夜调试代码",
            text_content="hello beautiful world",
            tags=["编程", "pythonic"],
        )
        m3 = _seed_meme(
            db,
            idx=3,
            title="精神小伙跳舞",
            description="状态一般但很精神",
            text_content="world hello",
            tags=["搞笑"],
        )

        # 1 字（单字列 *_uni）
        res_1 = search_memes(db, q="橘")
        assert [m.id for m in res_1.items] == [m1.id]

        # 停用字单字（走 LIKE）
        res_stop = search_memes(db, q="的")
        assert m1.id in [m.id for m in res_stop.items]

        # 2 字
        res_2 = search_memes(db, q="晒太")
        assert [m.id for m in res_2.items] == [m1.id]

        # 长词（二元组短语匹配，不会把拆散的 m3 误匹配进来）
        res_long = search_memes(db, q="精神状态良好")
        assert [m.id for m in res_long.items] == [m1.id]

        # 英文 ≥ 3 字母自动前缀匹配：pyt 命中 Python / pythonic
        res_en = search_memes(db, q="pyt")
        assert [m.id for m in res_en.items] == [m2.id]

        # 引号短语严格保序："hello beautiful world" 命中 m2，不命中 "world hello"
        res_phrase = search_memes(db, q='"hello beautiful world"')
        assert [m.id for m in res_phrase.items] == [m2.id]

    def test_or_precedence_exclusion_and_only_exclusion(self, db: Session):
        m1 = _seed_meme(db, idx=1, title="快乐小猫", description="可爱动物", tags=["猫"])
        m2 = _seed_meme(db, idx=2, title="快乐小狗", description="忠诚动物", tags=["狗"])
        m3 = _seed_meme(db, idx=3, title="伤心小狗", description="淋雨", tags=["狗"])

        # OR 与 |：a b | c == 快乐 AND (猫 OR 狗) -> 命中 m1, m2，排除伤心的 m3
        res_or = search_memes(db, q="快乐 猫 | 狗")
        assert {m.id for m in res_or.items} == {m1.id, m2.id}

        res_kw_or = search_memes(db, q="猫 OR 淋雨")
        assert {m.id for m in res_kw_or.items} == {m1.id, m3.id}

        # 正向 + 排除词
        res_excl = search_memes(db, q="小狗 -伤心")
        assert [m.id for m in res_excl.items] == [m2.id]

        # 只有排除词：返回全部可见梗图中不含“小狗”的 m1
        res_only_neg = search_memes(db, q="-小狗")
        assert [m.id for m in res_only_neg.items] == [m1.id]

    def test_tag_alias_expansion_and_field_scoping(self, db: Session):
        m1 = _seed_meme(
            db,
            idx=1,
            title="普通标题",
            description="描述里有绝世好梗",
            text_content="图中写着下班万岁",
            tags=["猫猫"],
        )
        m2 = _seed_meme(
            db,
            idx=2,
            title="下班万岁标题",
            description="普通描述",
            text_content="图中没有那个词",
            tags=["狗狗"],
        )
        # 建立别名：猫咪 -> 猫猫，喵星人 -> 猫猫
        rename_tag(db, "猫咪", "猫猫")
        db.add(TagAlias(source_tag="喵星人", target_tag="猫猫"))
        db.commit()

        # tag:猫咪 应通过别名集合搜到打着“猫猫”标签的 m1
        res_tag = search_memes(db, q="tag:猫咪")
        assert [m.id for m in res_tag.items] == [m1.id]

        # #喵星人 同样命中 m1
        res_hash = search_memes(db, q="#喵星人")
        assert [m.id for m in res_hash.items] == [m1.id]

        # text: 只查图中文字，不命中标题里的 m2
        res_text = search_memes(db, q="text:下班万岁")
        assert [m.id for m in res_text.items] == [m1.id]

        # title: 只查标题，不命中图中文字里的 m1
        res_title = search_memes(db, q="title:下班万岁")
        assert [m.id for m in res_title.items] == [m2.id]

    @pytest.mark.parametrize(
        "special_q",
        [
            "",
            "   ",
            '"',
            '""',
            "*",
            ":",
            "(",
            ")",
            "NEAR",
            "AND",
            "OR",
            "|",
            "-",
            "--",
            "-   ",
            "tag:",
            "#",
            "text:",
            "title:",
            '("NEAR" * : ) - AND OR | "未闭合引号',
            "100%_真实\\路径",
        ],
    )
    def test_adversarial_inputs_never_error(self, db: Session, special_q: str):
        _seed_meme(db, idx=1, title="测试兜底安全", description="正常描述", tags=["安全"])
        res = search_memes(db, q=special_q)
        assert isinstance(res.total, int)
        assert isinstance(res.items, list)

    def test_sql_error_falls_back_to_like_without_raising(
        self, db: Session, monkeypatch: pytest.MonkeyPatch
    ):
        m1 = _seed_meme(db, idx=1, title="回退兜底目标词", description="描述", tags=["测试"])
        import app.services.search_engine as se

        # 构造非法的 FTS 计划迫使 SQLite MATCH 抛 OperationalError，验证自动退回 LIKE
        monkeypatch.setattr(
            se,
            "build_search_plan",
            lambda *a, **kw: se.SearchPlan(fts_match='(((SYNTAX_ERROR "" *'),
        )
        res = search_memes(db, q="回退兜底")
        assert [m.id for m in res.items] == [m1.id]

    def test_bm25_weight_ranking_and_random_seed_pagination(self, db: Session):
        # 相同 posted_at 下，命中 title(权重10) 应排在仅命中 message_text(权重1) / description(权重2) 前面
        same_dt = datetime(2026, 2, 1, 0, 0, 0)
        m_msg = _seed_meme(
            db,
            idx=1,
            title="无关甲",
            description="无关描述甲",
            message_text="超级关键词在这里",
            tags=["甲"],
            posted_at=same_dt,
        )
        m_desc = _seed_meme(
            db,
            idx=2,
            title="无关乙",
            description="超级关键词在这里",
            tags=["乙"],
            posted_at=same_dt,
        )
        m_title = _seed_meme(
            db,
            idx=3,
            title="超级关键词",
            description="普通描述丙",
            tags=["丙"],
            posted_at=same_dt,
        )

        ranked = search_memes(db, q="超级关键词", sort="relevance")
        ranked_ids = [m.id for m in ranked.items]
        assert ranked_ids[0] == m_title.id
        assert ranked_ids.index(m_desc.id) < ranked_ids.index(m_msg.id)

        # 随机种子分页：翻完所有页无重复、无遗漏，且更换 seed 顺序变化（修复 B-33）
        for i in range(4, 16):
            _seed_meme(db, idx=i, title=f"随机样本{i}", description="描述", tags=["随机"])

        seen_seed_a: list[int] = []
        for page in (1, 2, 3):
            r = search_memes(db, sort="random", seed="seed-alpha", page=page, page_size=5)
            seen_seed_a.extend(m.id for m in r.items)

        assert len(seen_seed_a) == 15
        assert len(set(seen_seed_a)) == 15

        seen_seed_b = [
            m.id
            for m in search_memes(
                db, sort="random", seed="seed-beta", page=1, page_size=15
            ).items
        ]
        assert seen_seed_a != seen_seed_b

    def test_fts_trigger_auto_updates_on_edit_and_status_change(self, db: Session):
        # 初始 pending 状态不进入公开搜索 / memes_fts
        m = _seed_meme(
            db,
            idx=1,
            title="",
            description="",
            tags=[],
            status="pending",
        )
        assert search_memes(db, q="新造神词").total == 0

        # 人工编辑后提升为 success，触发器自动写入 memes_fts
        edit_meme(
            db,
            m.id,
            title="新造神词诞生",
            description="编辑后的完整描述",
            text_content="图中台词",
            tags=["独家标签"],
        )
        assert [x.id for x in search_memes(db, q="新造神词").items] == [m.id]

        # 再次编辑修改标题后，旧词消失、新词可搜
        edit_meme(
            db,
            m.id,
            title="完全替换后的标题",
            description="编辑后的完整描述",
            text_content="图中台词",
            tags=["独家标签"],
        )
        assert search_memes(db, q="新造神词").total == 0
        assert [x.id for x in search_memes(db, q="完全替换").items] == [m.id]

        # 状态变为 rejected/failed 后，触发器自动从 memes_fts 移除
        m.analysis_status = "rejected"
        db.commit()
        assert search_memes(db, q="完全替换").total == 0
        fts_count = db.scalar(
            text("SELECT COUNT(*) FROM memes_fts WHERE rowid = :id"), {"id": m.id}
        )
        assert fts_count == 0

    def test_filters_and_popular_suggest_tags(self, db: Session):
        parent_forum = MemeSource(
            channel_id="100", kind="forum", name="父论坛", enabled=True
        )
        db.add(parent_forum)
        db.flush()
        child_thread = MemeSource(
            parent_source_id=parent_forum.id,
            channel_id="101",
            kind="thread",
            name="子帖",
        )
        db.add(child_thread)
        db.commit()

        m_single = _seed_meme(
            db,
            idx=1,
            title="单图样本",
            description="描述",
            tags=["猫猫", "猫片"],
            source_id=child_thread.id,
            asset_count=1,
            posted_at=datetime(2026, 3, 10, 8, 0, 0),
        )
        m_multi_nsfw = _seed_meme(
            db,
            idx=2,
            title="多图动图敏感样本",
            description="描述",
            tags=["猫猫", "多图"],
            asset_count=2,
            is_animated=True,
            is_nsfw=True,
            posted_at=datetime(2026, 3, 20, 8, 0, 0),
        )

        assert [m.id for m in search_memes(db, type="multi").items] == [m_multi_nsfw.id]
        assert [m.id for m in search_memes(db, type="single").items] == [m_single.id]
        assert [m.id for m in search_memes(db, type="animated").items] == [m_multi_nsfw.id]
        assert [m.id for m in search_memes(db, hide_sensitive=True).items] == [m_single.id]
        # 按父 Forum source_id 筛选也能命中子帖中的梗图
        assert [m.id for m in search_memes(db, source_id=parent_forum.id).items] == [m_single.id]
        assert [
            m.id
            for m in search_memes(db, date_from="2026-03-15", date_to="2026-03-25").items
        ] == [m_multi_nsfw.id]
        assert [m.id for m in search_memes(db, ids=f"{m_single.id}").items] == [m_single.id]

        pop = get_popular_tags(db, limit=10)
        assert pop[0] == {"tag": "猫猫", "count": 2}
        sug = suggest_tags(db, prefix="猫", limit=10)
        assert {x["tag"] for x in sug} == {"猫猫", "猫片"}

    def test_search_by_image_and_find_similar_memes(self, db: Session):
        import io
        from PIL import Image, ImageDraw
        from app.services import hash_index
        from app.services.image_proc import compute_hashes
        from app.services.search_engine import find_similar_memes, search_by_image

        def make_patterned_png(extra_dot: bool = False, invert: bool = False) -> bytes:
            img = Image.new("RGB", (128, 128), color=(240, 240, 240))
            draw = ImageDraw.Draw(img)
            draw.rectangle((16, 16, 80, 110), fill=(20, 40, 180))
            draw.ellipse((60, 30, 115, 95), fill=(220, 60, 40))
            if extra_dot:
                draw.rectangle((100, 100, 108, 108), fill=(10, 10, 10))
            if invert:
                img = Image.new("RGB", (128, 128), color=(10, 200, 30))
                d2 = ImageDraw.Draw(img)
                d2.polygon([(0, 0), (127, 0), (64, 127)], fill=(250, 250, 0))
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue()

        base_bytes = make_patterned_png(extra_dot=False)
        near_bytes = make_patterned_png(extra_dot=True)
        far_bytes = make_patterned_png(invert=True)

        p1, d1 = compute_hashes(base_bytes)
        p2, d2 = compute_hashes(near_bytes)
        p3, d3 = compute_hashes(far_bytes)

        m1 = _seed_meme(db, idx=1, title="原图梗", description="描述", tags=["原图"])
        m2 = _seed_meme(db, idx=2, title="近似梗", description="描述", tags=["近似"])
        m3 = _seed_meme(db, idx=3, title="无关梗", description="描述", tags=["无关"])
        m_pending = _seed_meme(db, idx=4, title="", description="", status="pending")

        m1.assets[0].phash, m1.assets[0].dhash = p1, d1
        m2.assets[0].phash, m2.assets[0].dhash = p2, d2
        m3.assets[0].phash, m3.assets[0].dhash = p3, d3
        m_pending.assets[0].phash, m_pending.assets[0].dhash = p1, d1
        db.commit()
        hash_index.load_from_db(db)

        img_hits = search_by_image(db, base_bytes)
        hit_ids = [m.id for m, _dist in img_hits]
        assert m1.id in hit_ids
        assert m2.id in hit_ids
        assert m_pending.id not in hit_ids  # 公开接口不返回非 success
        assert img_hits[0][0].id == m1.id and img_hits[0][1] == 0

        sim_hits = find_similar_memes(db, m1.id)
        assert sim_hits is not None
        sim_ids = [m.id for m, _dist in sim_hits]
        assert m1.id not in sim_ids  # 找相似排除自身
        assert m2.id in sim_ids
        assert find_similar_memes(db, m_pending.id, visible_only=True) is None

    def test_find_similar_detailed_visual_dhash_multi_asset_and_lazy_reload(
        self, db: Session
    ):
        from app.services import hash_index
        from app.services.search_engine import (
            SimilarHit,
            find_similar_memes_detailed,
        )

        # 构造目标多图梗图：封面图哈希偏远，第 2 张图与候选图满足联合距离（phash=14/dhash=11 与 phash=22/dhash=11）
        def flip_bits(hex_str: str, n_bits: int) -> str:
            val = int(hex_str, 16)
            mask = (1 << n_bits) - 1
            return f"{(val ^ mask):016x}"

        base_p = "0f0f0f0f0f0f0f0f"
        base_d = "f0f0f0f0f0f0f0f0"
        far_h = "aaaaaaaaaaaaaaaa"

        m_target = _seed_meme(
            db,
            idx=1,
            title="多图目标",
            description="描述",
            tags=["物理", "冷门梗", "日常"],
            asset_count=2,
        )
        m_cover_far = _seed_meme(
            db,
            idx=2,
            title="模板同款聊天截图",
            description="描述",
            tags=["物理", "搞笑"],
        )
        m_dhash_only = _seed_meme(
            db,
            idx=3,
            title="dHash 救回相似图",
            description="描述",
            tags=["其他"],
        )
        m_unrelated = _seed_meme(
            db,
            idx=4,
            title="完全无关图",
            description="描述",
            tags=["无关标签"],
        )

        # 目标第 1 张（封面）无关，第 2 张为 base_p/base_d
        m_target.assets[0].phash, m_target.assets[0].dhash = far_h, far_h
        m_target.assets[1].phash, m_target.assets[1].dhash = base_p, base_d
        # m_cover_far: p_dist=14, d_dist=11 -> 有效距离 11
        m_cover_far.assets[0].phash = flip_bits(base_p, 14)
        m_cover_far.assets[0].dhash = flip_bits(base_d, 11)
        # m_dhash_only: p_dist=22 (>16), d_dist=12 (<=13) -> dHash 命中，有效距离 12
        m_dhash_only.assets[0].phash = flip_bits(base_p, 22)
        m_dhash_only.assets[0].dhash = flip_bits(base_d, 12)
        # m_unrelated: p_dist=32, d_dist=32 -> 不命中
        m_unrelated.assets[0].phash = flip_bits(base_p, 32)
        m_unrelated.assets[0].dhash = flip_bits(base_d, 32)
        db.commit()

        # 刻意清空内存索引，验证 ensure_meme_loaded 会自动兜底重载 DB
        hash_index.clear()
        hits = find_similar_memes_detailed(db, m_target.id)
        assert hits is not None
        assert len(hits) == 2
        assert all(isinstance(h, SimilarHit) and h.match_type == "visual" for h in hits)
        assert [h.meme.id for h in hits] == [m_cover_far.id, m_dhash_only.id]
        assert hits[0].distance == 11
        assert hits[0].shared_tags == ["物理"]
        assert hits[1].distance == 12
        assert hits[1].shared_tags == []

    def test_find_similar_detailed_idf_tag_layer_and_no_false_recalls(
        self, db: Session
    ):
        from app.services import hash_index
        from app.services.search_engine import (
            find_similar_memes,
            find_similar_memes_detailed,
        )

        # 所有图片赋予彼此完全不相似的哈希，隔离纯标签相似层与视觉优先顺序
        distinct_hashes = [
            "0000000000000000",
            "ffffffffffffffff",
            "0f0f0f0f0f0f0f0f",
            "f0f0f0f0f0f0f0f0",
            "00ff00ff00ff00ff",
            "ff00ff00ff00ff00",
            "3333333333333333",
            "cccccccccccccccc",
            "0000ffff0000ffff",
            "ffff0000ffff0000",
        ]

        m_target = _seed_meme(
            db,
            idx=1,
            title="物理学圣手",
            description="描述",
            tags=["物理学圣手", "量子力学", "科普", "高校", "搞笑", "聊天截图", "表情包", "自嘲"],
        )
        m_rare_2 = _seed_meme(
            db,
            idx=2,
            title="同系列冷门梗",
            description="描述",
            tags=["物理学圣手", "量子力学", "其他"],
        )
        m_common_non_generic_2 = _seed_meme(
            db,
            idx=3,
            title="高频主题双命中",
            description="描述",
            tags=["科普", "高校", "随便"],
        )
        m_generic_only_2 = _seed_meme(
            db,
            idx=4,
            title="仅共享纯泛标签",
            description="描述",
            tags=["聊天截图", "搞笑", "猫猫"],
        )
        m_generic_plus_one = _seed_meme(
            db,
            idx=5,
            title="一泛一普无关梗",
            description="描述",
            tags=["表情包", "自嘲", "服务器"],
        )
        m_zero = _seed_meme(
            db,
            idx=6,
            title="零共同标签",
            description="描述",
            tags=["二次元", "游戏"],
        )
        # 再放 2 个带高频主题标签的背景样本拉高“科普/高校”的文档频率，验证冷门双标签 IDF 排名高于高频双标签
        m_bg1 = _seed_meme(
            db, idx=7, title="背景1", description="描述", tags=["科普", "高校", "甲"]
        )
        m_bg2 = _seed_meme(
            db, idx=8, title="背景2", description="描述", tags=["科普", "高校", "乙"]
        )
        # 视觉命中项：也共享 2 个标签，应排在最前且不在标签层重复出现
        m_visual = _seed_meme(
            db,
            idx=9,
            title="同底图视觉命中",
            description="描述",
            tags=["物理学圣手", "量子力学"],
        )

        all_memes = [
            m_target,
            m_rare_2,
            m_common_non_generic_2,
            m_generic_only_2,
            m_generic_plus_one,
            m_zero,
            m_bg1,
            m_bg2,
            m_visual,
        ]
        for m, h in zip(all_memes, distinct_hashes):
            m.assets[0].phash = h
            m.assets[0].dhash = h
        # 让 m_visual 与 m_target 视觉距离 = 0
        m_visual.assets[0].phash = distinct_hashes[0]
        m_visual.assets[0].dhash = distinct_hashes[0]
        db.commit()
        hash_index.load_from_db(db)

        hits = find_similar_memes_detailed(db, m_target.id)
        assert hits is not None
        hit_ids = [h.meme.id for h in hits]
        # 1) 视觉命中排第一，且不重复
        assert hits[0].meme.id == m_visual.id
        assert hits[0].match_type == "visual"
        assert hits[0].distance == 0
        assert hit_ids.count(m_visual.id) == 1
        # 2) 标签层中冷门双标签（m_rare_2）IDF 分高于高频主题双命中（m_common_non_generic_2）
        tag_hits = [h for h in hits if h.match_type == "tag"]
        assert tag_hits[0].meme.id == m_rare_2.id
        assert tag_hits[0].distance is None
        assert tag_hits[0].shared_tags == ["物理学圣手", "量子力学"]
        assert m_common_non_generic_2.id in [h.meme.id for h in tag_hits[1:]]
        # 3) 纯泛标签双命中（聊天截图+搞笑）、1泛+1普（表情包+自嘲）与零共同标签均绝不误召回
        assert m_generic_only_2.id not in hit_ids
        assert m_generic_plus_one.id not in hit_ids
        assert m_zero.id not in hit_ids

        # 兼容旧接口：标签命中 distance 兜底为 99
        compat = find_similar_memes(db, m_target.id)
        assert compat is not None
        assert compat[0] == (m_visual, 0)
        assert compat[1][0].id == m_rare_2.id and compat[1][1] == 99

        # 测试目标标签数 <= 2 的准入规则：单冷门标签命中允许，单泛滥标签（搞笑）拒绝
        m_short_target = _seed_meme(
            db, idx=10, title="少标签目标", description="描述", tags=["牛顿苹果", "搞笑"]
        )
        m_short_rare = _seed_meme(
            db, idx=11, title="单冷门命中", description="描述", tags=["牛顿苹果", "物理"]
        )
        m_short_target.assets[0].phash = "5555555555555555"
        m_short_target.assets[0].dhash = "5555555555555555"
        m_short_rare.assets[0].phash = "aaaaaaaaaaaaaaaa"
        m_short_rare.assets[0].dhash = "aaaaaaaaaaaaaaaa"
        db.commit()
        hash_index.load_from_db(db)

        short_hits = find_similar_memes_detailed(db, m_short_target.id)
        assert short_hits is not None
        short_ids = [h.meme.id for h in short_hits]
        assert short_ids == [m_short_rare.id]
        assert short_hits[0].match_type == "tag"
        assert short_hits[0].shared_tags == ["牛顿苹果"]

    def test_small_corpus_core_series_not_penalized_and_unrelated_filtered(
        self, db: Session
    ):
        """复现 7 条小样本真实库场景：核心系列词（4/7）不被误判为泛标签，无关梗与纯泛标签不误召回。"""
        from app.services import hash_index
        from app.services.search_engine import find_similar_memes_detailed

        hashes = [
            "0000000000000000",
            "ffffffffffffffff",
            "0f0f0f0f0f0f0f0f",
            "f0f0f0f0f0f0f0f0",
            "00ff00ff00ff00ff",
            "ff00ff00ff00ff00",
            "3333333333333333",
        ]
        m_srv = _seed_meme(
            db,
            idx=1,
            title="确诊为：服务器",
            description="描述",
            tags=["表情包", "自嘲", "服务器", "程序员"],
        )
        m_phys_1 = _seed_meme(
            db,
            idx=2,
            title="物理学圣手",
            description="描述",
            tags=["在线问诊", "物理", "聊天截图", "搞笑"],
        )
        m_phys_2 = _seed_meme(
            db,
            idx=3,
            title="来院拔磁感线",
            description="描述",
            tags=["物理", "磁感线", "聊天截图", "搞笑"],
        )
        m_med_1 = _seed_meme(
            db,
            idx=4,
            title="在线问诊甲",
            description="描述",
            tags=["在线问诊", "医疗", "聊天截图", "搞笑"],
        )
        m_med_2 = _seed_meme(
            db,
            idx=5,
            title="磁感线扎人事件",
            description="描述",
            tags=["在线问诊", "物理", "医疗", "聊天截图", "搞笑"],
        )
        m_med_3 = _seed_meme(
            db,
            idx=6,
            title="夸张问诊A",
            description="描述",
            tags=["在线问诊", "夸张", "聊天截图", "搞笑"],
        )
        m_med_4 = _seed_meme(
            db,
            idx=7,
            title="当代夸张式问诊",
            description="描述",
            tags=["在线问诊", "医疗", "夸张", "聊天截图", "搞笑", "表情包", "自嘲"],
        )

        for m, h in zip(
            [m_srv, m_phys_1, m_phys_2, m_med_1, m_med_2, m_med_3, m_med_4], hashes
        ):
            m.assets[0].phash = h
            m.assets[0].dhash = h
        db.commit()
        hash_index.load_from_db(db)

        # 1) 无关的「确诊为：服务器」不因 ['表情包', '自嘲'] 召回「当代夸张式问诊」
        srv_hits = find_similar_memes_detailed(db, m_srv.id)
        assert srv_hits == []

        # 2) 「当代夸张式问诊」不误召回「确诊为：服务器」，且同系列问诊梗精准召回
        med4_hits = find_similar_memes_detailed(db, m_med_4.id)
        assert med4_hits is not None
        med4_ids = [h.meme.id for h in med4_hits]
        assert m_srv.id not in med4_ids
        assert m_phys_2.id not in med4_ids  # 仅共享 ['聊天截图', '搞笑'] 不误召回
        assert m_med_1.id in med4_ids
        assert m_med_2.id in med4_ids
        assert m_med_3.id in med4_ids

        # 3) 「来院拔磁感线」不因纯泛标签 ['聊天截图', '搞笑'] 召回「当代夸张式问诊」，但能召回同物理系列的「物理学圣手」/「磁感线扎人事件」
        phys2_hits = find_similar_memes_detailed(db, m_phys_2.id)
        assert phys2_hits is not None
        phys2_ids = [h.meme.id for h in phys2_hits]
        assert m_med_4.id not in phys2_ids
        assert m_phys_1.id in phys2_ids
        assert m_med_2.id in phys2_ids

    def test_search_by_image_relaxed_phash_and_dhash_thresholds(self, db: Session):
        import io
        from PIL import Image, ImageDraw
        from app.services import hash_index
        from app.services.image_proc import compute_hashes
        from app.services.search_engine import search_by_image

        img = Image.new("RGB", (128, 128), color=(230, 230, 230))
        d = ImageDraw.Draw(img)
        d.rectangle((10, 10, 90, 90), fill=(30, 80, 200))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        query_bytes = buf.getvalue()
        q_phash, q_dhash = compute_hashes(query_bytes)

        def flip_bits(hex_str: str, n_bits: int) -> str:
            return f"{(int(hex_str, 16) ^ ((1 << n_bits) - 1)):016x}"

        m_phash15 = _seed_meme(db, idx=1, title="压缩图p15", description="描述", tags=["a"])
        m_dhash11 = _seed_meme(db, idx=2, title="截图d11", description="描述", tags=["b"])
        m_far = _seed_meme(db, idx=3, title="无关图", description="描述", tags=["c"])

        m_phash15.assets[0].phash = flip_bits(q_phash, 15)
        m_phash15.assets[0].dhash = flip_bits(q_dhash, 25)
        m_dhash11.assets[0].phash = flip_bits(q_phash, 24)
        m_dhash11.assets[0].dhash = flip_bits(q_dhash, 11)
        m_far.assets[0].phash = flip_bits(q_phash, 30)
        m_far.assets[0].dhash = flip_bits(q_dhash, 30)
        db.commit()
        hash_index.load_from_db(db)

        res = search_by_image(db, query_bytes)
        assert [(m.id, dist) for m, dist in res] == [
            (m_dhash11.id, 11),
            (m_phash15.id, 15),
        ]
