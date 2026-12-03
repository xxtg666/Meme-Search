from __future__ import annotations

import asyncio
import hashlib
import io
import random

from PIL import Image, ImageDraw
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import init_db, session_scope
from app.models import Meme, MemeAsset, SimilarPair
from app.services import hash_index as hi
from app.services import image_proc as ip
from app.services.ingest import IngestImage, IngestMeta, ingest_meme


def _make_png(
    w: int = 200,
    h: int = 150,
    color: tuple[int, ...] = (120, 80, 200),
    mode: str = "RGB",
) -> bytes:
    img = Image.new(mode, (w, h), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg(w: int = 200, h: int = 150, quality: int = 85) -> bytes:
    img = Image.new("RGB", (w, h), (30, 140, 220))
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 20, w - 20, h - 20], fill=(240, 200, 50))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _make_animated_fmt(fmt: str, n_frames: int = 4, size: tuple[int, int] = (120, 90)) -> bytes:
    frames: list[Image.Image] = []
    for i in range(n_frames):
        frame = Image.new("RGBA", size, ((i * 60) % 255, (i * 90 + 40) % 255, 180, 255))
        draw = ImageDraw.Draw(frame)
        draw.rectangle([10 + i * 5, 10, 50 + i * 5, 50], fill=(255, 255, 255, 255))
        frames.append(frame)
    buf = io.BytesIO()
    frames[0].save(
        buf,
        format=fmt,
        save_all=True,
        append_images=frames[1:],
        duration=80,
        loop=0,
    )
    return buf.getvalue()


def _make_meme_template_with_caption(caption_variant: int) -> bytes:
    """Create a rich base meme image and draw different captions at the bottom."""
    w, h = 400, 400
    img = Image.new("RGB", (w, h), (235, 240, 245))
    draw = ImageDraw.Draw(img)
    draw.ellipse([30, 20, 260, 250], fill=(40, 90, 200))
    draw.polygon([(220, 40), (380, 180), (190, 290)], fill=(230, 110, 50))
    draw.rectangle([40, 200, 180, 320], fill=(50, 180, 90))
    draw.ellipse([240, 190, 370, 320], fill=(90, 40, 150))

    if caption_variant == 1:
        for i in range(6):
            draw.rectangle([60 + i * 45, 355, 92 + i * 45, 378], fill=(20, 20, 20))
    elif caption_variant == 2:
        for i in range(9):
            draw.rectangle([35 + i * 36, 352, 58 + i * 36, 372], fill=(20, 20, 20))
            draw.rectangle([40 + i * 36, 376, 62 + i * 36, 388], fill=(20, 20, 20))
    elif caption_variant == 3:
        draw.text((80, 355), "HELLO WORLD MEME 12345", fill=(10, 10, 10))
        draw.line([(70, 380), (330, 380)], fill=(10, 10, 10), width=4)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


class TestDecodeAndValidate:
    def test_animated_formats_detected(self) -> None:
        gif_data = _make_animated_fmt("GIF", n_frames=3)
        webp_data = _make_animated_fmt("WEBP", n_frames=4)
        apng_data = _make_animated_fmt("PNG", n_frames=5)

        gif_dec = ip.decode_and_validate(gif_data)
        assert gif_dec.format == "GIF"
        assert gif_dec.mime_type == "image/gif"
        assert gif_dec.ext == "gif"
        assert gif_dec.is_animated is True
        assert gif_dec.n_frames == 3
        assert gif_dec.data == gif_data

        webp_dec = ip.decode_and_validate(webp_data)
        assert webp_dec.format == "WEBP"
        assert webp_dec.mime_type == "image/webp"
        assert webp_dec.ext == "webp"
        assert webp_dec.is_animated is True
        assert webp_dec.n_frames == 4

        apng_dec = ip.decode_and_validate(apng_data)
        assert apng_dec.format == "PNG"
        assert apng_dec.mime_type == "image/png"
        assert apng_dec.ext == "png"
        assert apng_dec.is_animated is True
        assert apng_dec.n_frames == 5

    def test_bmp_and_tiff_converted_to_png(self) -> None:
        for fmt in ("BMP", "TIFF"):
            img = Image.new("RGB", (80, 60), (10, 200, 100))
            buf = io.BytesIO()
            img.save(buf, format=fmt)
            dec = ip.decode_and_validate(buf.getvalue())
            assert dec.format == "PNG"
            assert dec.mime_type == "image/png"
            assert dec.ext == "png"
            assert dec.width == 80
            assert dec.height == 60
            assert dec.is_animated is False
            reopened = Image.open(io.BytesIO(dec.data))
            assert reopened.format == "PNG"

    def test_exif_orientation_corrected_dimensions(self) -> None:
        img = Image.new("RGB", (300, 120), (200, 50, 50))
        exif = img.getexif()
        exif[0x0112] = 6  # Rotate 270 CW -> width and height swap
        buf = io.BytesIO()
        img.save(buf, format="JPEG", exif=exif.tobytes())
        dec = ip.decode_and_validate(buf.getvalue())
        assert (dec.width, dec.height) == (120, 300)

    def test_rejects_svg_html_empty_ico_and_pixel_bomb(self, monkeypatch: pytest.MonkeyPatch) -> None:
        svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100"></svg>'
        html = b"<!doctype html><html><body>not an image</body></html>"
        ico_buf = io.BytesIO()
        Image.new("RGBA", (32, 32), (255, 0, 0, 255)).save(ico_buf, format="ICO")

        for bad in (b"", svg, html, b"not-an-image-at-all", ico_buf.getvalue()):
            with pytest.raises(ip.InvalidImageError):
                ip.decode_and_validate(bad)

        monkeypatch.setattr(ip, "MAX_IMAGE_PIXELS", 10_000)
        too_many_px = _make_png(200, 100)  # 20,000 > 10,000
        with pytest.raises(ip.InvalidImageError):
            ip.decode_and_validate(too_many_px)


class TestThumbnails:
    def test_long_image_cropped_to_2_4_ratio_and_scaled_to_480(self) -> None:
        img = Image.new("RGB", (600, 3000), (255, 255, 255))
        draw = ImageDraw.Draw(img)
        draw.rectangle([0, 0, 600, 1440], fill=(20, 180, 60))
        draw.rectangle([0, 1440, 600, 3000], fill=(220, 20, 20))
        buf = io.BytesIO()
        img.save(buf, format="PNG")

        thumb_bytes = ip.make_thumbnail(buf.getvalue())
        with Image.open(io.BytesIO(thumb_bytes)) as th:
            assert th.format == "WEBP"
            assert th.size == (480, round(1440 * 480 / 600))
            r, g, _ = th.convert("RGB").getpixel((240, th.height - 10))
            assert g > r

    def test_narrow_transparent_image_not_upscaled_and_keeps_alpha(self) -> None:
        raw = _make_png(240, 180, (255, 0, 0, 0), mode="RGBA")
        thumb_bytes = ip.make_thumbnail(raw)
        with Image.open(io.BytesIO(thumb_bytes)) as th:
            assert th.format == "WEBP"
            assert th.size == (240, 180)
            assert "A" in th.getbands()


class TestPerceptualHashesAndDbStorage:
    def test_msb_high_bit_hash_generated_and_stored_in_sqlite(self, db: Session) -> None:
        # Strictly decreasing horizontal gradient (255 -> 0) -> every left > right -> dhash == "ffffffffffffffff" (MSB=1).
        img = Image.new("L", (90, 80))
        for x in range(90):
            val = round(255 * (89 - x) / 89)
            for y in range(80):
                img.putpixel((x, y), val)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        raw = buf.getvalue()

        phash, dhash = ip.compute_hashes(raw)
        assert len(phash) == 16 and phash == phash.lower()
        assert dhash == "ffffffffffffffff"
        assert int(dhash, 16) >= (1 << 63)

        # Also verify storing MSB=1 (unsigned 64-bit >= 2^63) in both phash and dhash in SQLite & HashIndex!
        msb_phash = "fedcba9876543210"
        assert int(msb_phash, 16) >= (1 << 63)

        sha = hashlib.sha256(raw).hexdigest()
        meme = Meme(
            source_type="upload",
            group_hash=sha,
            analysis_status="success",
            title="高比特测试",
            description="测试无符号 64 位最高位为 1 的哈希存储",
            tags=["测试"],
        )
        db.add(meme)
        db.flush()
        asset = MemeAsset(
            meme_id=meme.id,
            sort_order=0,
            filename=f"{sha[:16]}.png",
            thumb_filename=f"{sha[:16]}.webp",
            mime_type="image/png",
            is_animated=False,
            width=90,
            height=80,
            file_size=len(raw),
            sha256=sha,
            phash=msb_phash,
            dhash=dhash,
        )
        db.add(asset)
        db.commit()

        loaded = hi.load_from_db()
        assert loaded == 1
        matches = hi.search_by_hash("fedcba9876543211", dhash)
        assert len(matches) == 1
        assert matches[0].meme_id == meme.id
        assert matches[0].distance == 1

    def test_same_template_different_text_all_ingested_and_in_similar_pairs(self) -> None:
        init_db()
        hi.clear()

        variants = [
            _make_meme_template_with_caption(0),
            _make_meme_template_with_caption(1),
            _make_meme_template_with_caption(2),
            _make_meme_template_with_caption(3),
        ]

        async def _ingest_all() -> list[int]:
            created_ids: list[int] = []
            for idx, data in enumerate(variants):
                # Use manual=False (auto sync mode) to prove perceptual hash NEVER auto-discards!
                res = await ingest_meme(
                    [IngestImage(data=data, discord_item_id=f"att_{idx}")],
                    IngestMeta(source_type="discord", manual=False),
                )
                assert res.kind == "created", f"Variant {idx} should be ingested, got {res}"
                assert res.meme_id is not None
                created_ids.append(res.meme_id)
            return created_ids

        meme_ids = asyncio.run(_ingest_all())
        assert len(set(meme_ids)) == 4

        with session_scope() as session:
            assets = list(
                session.scalars(
                    select(MemeAsset).where(MemeAsset.meme_id.in_(meme_ids)).order_by(MemeAsset.id.asc())
                ).all()
            )
            assert len(assets) == 4
            asset_ids = [a.id for a in assets]

            pairs = list(session.scalars(select(SimilarPair)).all())
            pair_keys = {(p.asset_a, p.asset_b) for p in pairs}
            # Every pair of the 4 variants (4 * 3 / 2 = 6 pairs) must appear in similar_pairs with asset_a < asset_b and dist <= 12
            expected_keys = {
                (asset_ids[i], asset_ids[j])
                for i in range(4)
                for j in range(i + 1, 4)
            }
            assert expected_keys.issubset(pair_keys)
            for p in pairs:
                assert p.asset_a < p.asset_b
                assert p.phash_dist <= 12
                assert p.status == "open"

        # Verify search_by_image & find_similar_for_meme work on the ingested variants
        sim = hi.find_similar_for_meme(meme_ids[0])
        assert {m.meme_id for m in sim} == set(meme_ids[1:])
        img_matches = hi.search_by_image(variants[0])
        assert img_matches[0].meme_id == meme_ids[0]
        assert img_matches[0].distance == 0


class TestHashIndexOperations:
    def test_top_50_min_distance_per_meme_and_add_remove_move_recompute(self, db: Session) -> None:
        hi.clear()
        base_hash = 0x8000_0000_0000_0000  # MSB = 1

        # Create 60 memes: first 55 have distance <= 12, last 5 have distance 20 (> 12).
        asset_ids_by_meme: dict[int, list[int]] = {}
        for i in range(60):
            sha = f"{i + 1:064x}"
            meme = Meme(
                source_type="upload",
                group_hash=sha,
                analysis_status="success",
                title=f"m{i}",
                description="d",
                tags=["t"],
            )
            db.add(meme)
            db.flush()

            if i < 55:
                dist_bits = i % 13  # 0..12
            else:
                dist_bits = 20
            mask = (1 << dist_bits) - 1
            p_hex = f"{base_hash ^ mask:016x}"

            a0 = MemeAsset(
                meme_id=meme.id,
                sort_order=0,
                filename=f"f_{i}_0.png",
                mime_type="image/png",
                is_animated=False,
                width=100,
                height=100,
                file_size=100,
                sha256=sha,
                phash=p_hex,
                dhash=p_hex,
            )
            db.add(a0)
            db.flush()
            asset_ids_by_meme[meme.id] = [a0.id]

            # Add a second asset on meme 0 with worse distance (10) to verify min-distance per meme (= 0).
            if i == 0:
                p_worse = f"{base_hash ^ ((1 << 10) - 1):016x}"
                a1 = MemeAsset(
                    meme_id=meme.id,
                    sort_order=1,
                    filename="f_0_1.png",
                    mime_type="image/png",
                    is_animated=False,
                    width=100,
                    height=100,
                    file_size=100,
                    sha256=f"{9999:064x}",
                    phash=p_worse,
                    dhash=p_worse,
                )
                db.add(a1)
                db.flush()
                asset_ids_by_meme[meme.id].append(a1.id)

        db.commit()

        count = hi.load_from_db()
        assert count == 61

        query_hex = f"{base_hash:016x}"
        results = hi.search_by_hash(query_hex)
        assert len(results) == 50  # Capped at top 50
        assert all(r.distance <= 12 for r in results)
        # Sorted by ascending distance
        assert [r.distance for r in results] == sorted(r.distance for r in results)
        # Meme 0's min distance across its 2 assets (0 and 10) is 0
        first_meme_id = next(iter(asset_ids_by_meme.keys()))
        assert any(r.meme_id == first_meme_id and r.distance == 0 for r in results)

        # Full recompute writes pairs only across DIFFERENT memes with phash_dist <= 12, and preserves dismissed
        m0_id, m1_id = list(asset_ids_by_meme.keys())[:2]
        a_m0 = asset_ids_by_meme[m0_id][0]
        a_m1 = asset_ids_by_meme[m1_id][0]

        total_pairs = hi.recompute_all_similar_pairs()
        assert total_pairs > 0

        # Ensure intra-meme assets of m0 did NOT pair with each other
        m0_a0, m0_a1 = asset_ids_by_meme[m0_id]
        intra = db.get(SimilarPair, (min(m0_a0, m0_a1), max(m0_a0, m0_a1)))
        assert intra is None

        # Mark (a_m0, a_m1) as dismissed and verify recompute preserves 'dismissed'
        pair_key = (min(a_m0, a_m1), max(a_m0, a_m1))
        pair_row = db.get(SimilarPair, pair_key)
        assert pair_row is not None
        pair_row.status = "dismissed"
        db.commit()

        hi.recompute_all_similar_pairs()
        db.expire_all()
        pair_after = db.get(SimilarPair, pair_key)
        assert pair_after is not None and pair_after.status == "dismissed"

        # Test move_asset into same meme removes intra-meme SimilarPair
        hi.move_asset(a_m1, m0_id, session=db)
        db.commit()
        db.expire_all()
        assert db.get(SimilarPair, pair_key) is None

        # Test remove_asset & remove_meme
        hi.remove_asset(a_m1)
        hi.remove_meme(m0_id)
        after_remove = hi.search_by_hash(query_hex, limit=100)
        assert all(r.meme_id != m0_id for r in after_remove)

    def test_joint_phash_dhash_search_and_ranking(self) -> None:
        idx = hi.HashIndex(bind_current_db=False)
        q_p = 0x0000_0000_0000_0000
        q_d = 0x0000_0000_0000_0000
        q_p_hex = f"{q_p:016x}"
        q_d_hex = f"{q_d:016x}"

        def _bits(k: int) -> str:
            return f"{(1 << k) - 1:016x}"

        # meme 1: p_dist=14 (<=16), d_dist=11 (<=13) -> eff=11, key=(11, 14, 11, -1)
        idx.add_asset(1, 1, _bits(14), _bits(11))
        # meme 2: p_dist=18 (>16), d_dist=11 (<=13) -> dHash-only hit! eff=11, key=(11, 18, 11, -2)
        idx.add_asset(2, 2, _bits(18), _bits(11))
        # meme 3: p_dist=15 (<=16), d_dist=14 (>13) -> pHash-only hit! eff=p_dist=15 (NOT 14), key=(15, 15, 14, -3)
        idx.add_asset(3, 3, _bits(15), _bits(14))
        # meme 4: p_dist=18 (>16), d_dist=15 (>13) -> should NOT match
        idx.add_asset(4, 4, _bits(18), _bits(15))
        # meme 5: identical distances to meme 1 (14, 11), higher meme_id -> sorts before meme 1 via -meme_id
        idx.add_asset(5, 5, _bits(14), _bits(11))

        # 1) Legacy mode (max_dhash_distance=None): only p_dist <= 16 matches (memes 5, 1, 3)
        legacy = idx.search_by_hash(q_p_hex, q_d_hex, max_distance=16)
        assert [(m.meme_id, m.distance) for m in legacy] == [(5, 14), (1, 14), (3, 15)]

        # 2) Joint mode (max_distance=16, max_dhash_distance=13): meme 2 included via dHash, ranked by (eff, p, d, -id)
        joint = idx.search_by_hash(q_p_hex, q_d_hex, max_distance=16, max_dhash_distance=13)
        assert [(m.meme_id, m.distance) for m in joint] == [
            (5, 11),
            (1, 11),
            (2, 11),
            (3, 15),
        ]

        # 3) Joint mode without q_dhash (dhash=None): cannot match via dHash; only p_dist <= 16 matches
        no_dhash = idx.search_by_hash(q_p_hex, None, max_distance=16, max_dhash_distance=13)
        assert [(m.meme_id, m.distance) for m in no_dhash] == [(5, 14), (1, 14), (3, 15)]

    def test_fallback_reload_when_db_has_unloaded_assets(self, db: Session) -> None:
        hi.clear()

        def _insert_meme(idx_num: int, p_hex: str, d_hex: str) -> tuple[int, int]:
            sha = f"{idx_num:064x}"
            meme = Meme(
                source_type="upload",
                group_hash=sha,
                analysis_status="success",
                title=f"fallback-{idx_num}",
                description="desc",
                tags=["tag"],
            )
            db.add(meme)
            db.flush()
            asset = MemeAsset(
                meme_id=meme.id,
                sort_order=0,
                filename=f"fb_{idx_num}.png",
                mime_type="image/png",
                is_animated=False,
                width=100,
                height=100,
                file_size=100,
                sha256=sha,
                phash=p_hex,
                dhash=d_hex,
            )
            db.add(asset)
            db.commit()
            return meme.id, asset.id

        # Insert meme A and explicitly load index (memory count = 1)
        m_a, _ = _insert_meme(1, "0000000000000000", "0000000000000000")
        assert hi.load_from_db(session=db) == 1

        # Insert meme B (p_dist=14, d_dist=11) directly into DB WITHOUT calling hi.add_asset
        p_14 = f"{(1 << 14) - 1:016x}"
        d_11 = f"{(1 << 11) - 1:016x}"
        m_b, a_b = _insert_meme(2, p_14, d_11)

        # search_by_hash should detect DB grew and auto-reload meme B
        hits = hi.search_by_hash(
            "0000000000000000",
            "0000000000000000",
            max_distance=16,
            max_dhash_distance=13,
            exclude_meme_id=m_a,
            session=db,
        )
        assert [(h.meme_id, h.distance) for h in hits] == [(m_b, 11)]
        assert hi.ensure_asset_loaded(a_b, session=db) is True

        # find_similar_for_meme with max_dhash_distance should also find m_a from m_b
        sim_b = hi.find_similar_for_meme(m_b, max_distance=16, max_dhash_distance=13, session=db)
        assert [(h.meme_id, h.distance) for h in sim_b] == [(m_a, 11)]


class TestAnimatedPreview:
    def test_large_gif_generates_preview_and_discard_conditions(self) -> None:
        small_gif = _make_animated_fmt("GIF", n_frames=3, size=(200, 150))
        assert len(small_gif) < ip.PREVIEW_MIN_BYTES
        assert ip.make_animated_preview(small_gif) is None

        rng = random.Random(42)
        frames: list[Image.Image] = []
        for i in range(18):
            noise = bytes(rng.getrandbits(8) for _ in range(700 * 500 * 3))
            fr = Image.frombytes("RGB", (700, 500), noise)
            draw = ImageDraw.Draw(fr)
            draw.rectangle([20 * i, 20, 20 * i + 150, 200], fill=(255, 255, 0))
            frames.append(fr)
        gif_buf = io.BytesIO()
        frames[0].save(
            gif_buf,
            format="GIF",
            save_all=True,
            append_images=frames[1:],
            duration=90,
            loop=0,
        )
        big_gif = gif_buf.getvalue()
        assert len(big_gif) > ip.PREVIEW_MIN_BYTES

        preview = ip.make_animated_preview(big_gif)
        assert preview is not None
        assert len(preview) < len(big_gif) * 0.8
        with Image.open(io.BytesIO(preview)) as pimg:
            assert pimg.format == "WEBP"
            assert getattr(pimg, "is_animated", False) is True
            assert pimg.n_frames == 18
            assert pimg.width == 480

        padded_webp = _make_animated_fmt("WEBP", n_frames=3, size=(200, 150)) + (b"\x00" * (ip.PREVIEW_MIN_BYTES + 100))
        assert ip.make_animated_preview(padded_webp) is None

    def test_discard_when_preview_not_smaller_than_80_percent_or_too_many_frames(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ip, "PREVIEW_MIN_BYTES", 10)
        apng = _make_animated_fmt("PNG", n_frames=2, size=(16, 16))
        monkeypatch.setattr(ip, "PREVIEW_KEEP_RATIO", 0.01)
        assert ip.make_animated_preview(apng) is None

        monkeypatch.setattr(ip, "PREVIEW_KEEP_RATIO", 0.8)
        monkeypatch.setattr(ip, "PREVIEW_MAX_FRAMES", 3)
        gif4 = _make_animated_fmt("GIF", n_frames=4, size=(64, 64))
        assert ip.make_animated_preview(gif4) is None


class TestPrepareAiFrames:
    def test_passthrough_real_mime_and_animated_and_super_long_slices(self) -> None:
        png_bytes = _make_png(300, 200, (50, 100, 150))
        webp_buf = io.BytesIO()
        Image.new("RGB", (300, 200), (80, 90, 100)).save(webp_buf, format="WEBP", quality=80)
        webp_bytes = webp_buf.getvalue()

        long_bytes = _make_png(400, 4000, (180, 180, 220))
        anim_bytes = _make_animated_fmt("GIF", n_frames=5, size=(120, 100))

        frames, note = ip.prepare_ai_frames([png_bytes, webp_bytes, long_bytes, anim_bytes])
        assert note is None
        labels = [f[0] for f in frames]
        assert labels == [
            "[图1]",
            "[图2]",
            "[图3-片段1/3]",
            "[图3-片段2/3]",
            "[图3-片段3/3]",
            "[图4-帧1/3]",
            "[图4-帧2/3]",
            "[图4-帧3/3]",
        ]
        assert frames[0][1] == png_bytes and frames[0][2] == "image/png"
        assert frames[1][1] == webp_bytes and frames[1][2] == "image/webp"
        for _, fbytes, fmime in frames[2:]:
            assert fmime == "image/jpeg"
            with Image.open(io.BytesIO(fbytes)) as im:
                assert max(im.size) <= 2048

    def test_super_long_two_slices_when_ratio_between_3_5_and_6(self) -> None:
        long2 = _make_png(800, 3200, (100, 150, 200))
        frames, note = ip.prepare_ai_frames([long2])
        assert note is None
        assert [f[0] for f in frames] == ["[图1-片段1/2]", "[图1-片段2/2]"]

    def test_degradation_over_12_frames_and_over_12_images(self) -> None:
        big_anim = _make_animated_fmt("GIF", n_frames=4, size=(1800, 1200))
        frames_a, note_a = ip.prepare_ai_frames([big_anim] * 5)
        assert note_a is None
        assert [f[0] for f in frames_a] == ["[图1]", "[图2]", "[图3]", "[图4]", "[图5]"]
        with Image.open(io.BytesIO(frames_a[0][1])) as im:
            assert max(im.size) == 1536

        large_static = _make_jpeg(2000, 1500)
        frames_b, note_b = ip.prepare_ai_frames([large_static] * 15)
        assert len(frames_b) == 12
        assert [f[0] for f in frames_b] == [f"[图{i}]" for i in range(1, 13)]
        assert note_b == "共 15 张，只提供了前 12 张"
        with Image.open(io.BytesIO(frames_b[0][1])) as im:
            assert max(im.size) == 1536

    def test_total_over_15mb_reencodes_to_1024(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ip, "AI_TOTAL_MAX_BYTES", 5000)
        raw = _make_png(1600, 1200, (40, 80, 160))
        rng = random.Random(7)
        noisy = Image.frombytes("RGB", (1600, 1200), bytes(rng.getrandbits(8) for _ in range(1600 * 1200 * 3)))
        buf = io.BytesIO()
        noisy.save(buf, format="PNG")
        frames, _ = ip.prepare_ai_frames([buf.getvalue(), raw])
        for _, fbytes, fmime in frames:
            assert fmime == "image/jpeg"
            with Image.open(io.BytesIO(fbytes)) as im:
                assert max(im.size) <= 1024
