from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
import io
from pathlib import Path

import httpx
from PIL import Image
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import settings
from app.database import session_scope
from app.models import Meme, MemeAsset, SimilarPair, TagAlias, Tombstone
from app.schemas import ImportItemOut, utcnow
from app.services import ingest, worker
from app.services.ingest import (
    DroppedImage,
    IngestImage,
    IngestMeta,
    MAX_FILE_SIZE,
    RemoteDownloadError,
    compute_group_hash,
    download_remote,
    import_remote_urls,
    import_upload_files,
    ingest_meme,
)


@pytest.fixture(autouse=True)
def _clear_processing_hashes() -> Iterator[None]:
    ingest.processing_hashes.clear()
    yield
    ingest.processing_hashes.clear()


def _make_image_bytes(
    color: tuple[int, int, int] = (40, 120, 200),
    size: tuple[int, int] = (96, 72),
    fmt: str = "PNG",
) -> bytes:
    img = Image.new("RGB", size, color=color)
    # 添加简单色块纹理，保证有效感知哈希特征
    for x in range(0, size[0], 16):
        for y in range(0, size[1], 16):
            if ((x // 16) + (y // 16)) % 2 == 0:
                img.putpixel((x, y), (255 - color[0], 255 - color[1], 255 - color[2]))
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def test_l0_and_l1_skip_and_manual_exists(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """T-02：L0(discord_item_id) / L1(sha256) 自动跳过；手动上传遇到已存在时返回 exists 及 #ID。"""
    wake_calls: list[int] = []
    monkeypatch.setattr(worker, "wake_ai", lambda: wake_calls.append(1))

    # 预置标签别名，顺带验证入库时调用 clean_tags
    db.add(TagAlias(source_tag="猫咪", target_tag="猫猫"))
    db.commit()

    png_a = _make_image_bytes((20, 80, 160), (120, 90), "PNG")
    png_b = _make_image_bytes((200, 50, 70), (100, 100), "PNG")
    png_c = _make_image_bytes((30, 190, 90), (80, 80), "PNG")

    async def _scenario() -> None:
        # 1. 首次自动入库（成功创建）
        r1 = await ingest_meme(
            [IngestImage(data=png_a, discord_item_id="att_1001", discord_message_id="msg_500", is_spoiler=True)],
            IngestMeta(
                source_type="discord",
                manual=False,
                discord_message_id="msg_500",
                discord_url="https://discord.com/channels/1/2/500",
                message_text="测试配文",
                initial_tags=["#猫咪 ", "  FUNNY  "],
            ),
        )
        assert r1.kind == "created"
        assert r1.meme_id is not None
        first_id = r1.meme_id
        assert len(wake_calls) == 1

        with session_scope() as s:
            meme = s.get(Meme, first_id)
            assert meme is not None
            assert meme.analysis_status == "pending"
            assert meme.next_attempt_at is not None
            assert meme.is_spoiler is True
            assert meme.tags == ["猫猫", "funny"]
            assert len(meme.assets) == 1
            asset = meme.assets[0]
            assert asset.discord_item_id == "att_1001"
            assert asset.discord_message_id == "msg_500"
            assert asset.phash is not None and len(asset.phash) == 16
            assert asset.dhash is not None and len(asset.dhash) == 16
            p = settings.paths()
            assert (p.uploads_dir / asset.filename).is_file()
            assert asset.thumb_filename is not None
            assert (p.thumbs_dir / asset.thumb_filename).is_file()

        # 2. L1 自动查重：相同字节但无 discord_item_id -> skipped
        r_l1 = await ingest_meme(
            [IngestImage(data=png_a)],
            IngestMeta(source_type="discord", manual=False),
        )
        assert r_l1.kind == "skipped"

        # 3. L0 自动查重：不同图片字节但相同 discord_item_id -> skipped
        r_l0 = await ingest_meme(
            [IngestImage(data=png_b, discord_item_id="att_1001")],
            IngestMeta(source_type="discord", manual=False),
        )
        assert r_l0.kind == "skipped"

        # 4. 手动上传遇到已存在图片 -> exists，携带原 meme_id 与 dropped
        r_manual_dup = await ingest_meme(
            [IngestImage(data=png_a)],
            IngestMeta(source_type="upload", manual=True),
        )
        assert r_manual_dup.kind == "exists"
        assert r_manual_dup.meme_id == first_id
        assert f"#{first_id}" in r_manual_dup.message
        assert r_manual_dup.dropped == [DroppedImage(index=0, meme_id=first_id)]

        # 5. 手动多图上传：第 1 张已存在，第 2 张为新图 -> 剔除第 1 张并报告，第 2 张正常入库
        r_partial = await ingest_meme(
            [IngestImage(data=png_a), IngestImage(data=png_b)],
            IngestMeta(source_type="upload", manual=True),
        )
        assert r_partial.kind == "created"
        assert r_partial.meme_id is not None and r_partial.meme_id != first_id
        assert r_partial.dropped == [DroppedImage(index=0, meme_id=first_id)]
        assert f"第 1 张已存在于 #{first_id}" in r_partial.message

        # 6. 同一组内重复贴同一张新图 -> 自动组内去重，不抛唯一约束异常
        r_intra = await ingest_meme(
            [IngestImage(data=png_c), IngestImage(data=png_c)],
            IngestMeta(source_type="upload", manual=True),
        )
        assert r_intra.kind == "created"
        with session_scope() as s:
            m_intra = s.get(Meme, r_intra.meme_id)
            assert m_intra is not None
            assert len(m_intra.assets) == 1

    asyncio.run(_scenario())


def test_tombstone_auto_skip_and_manual_unblock(db: Session) -> None:
    """T-02：墓碑拦截自动同步（skipped），手动上传自动解除墓碑并继续入库（unblocked=True）。"""
    import hashlib

    img_tomb = _make_image_bytes((140, 40, 180), (90, 90), "PNG")
    img_other = _make_image_bytes((90, 180, 40), (90, 90), "PNG")
    sha_tomb = hashlib.sha256(img_tomb).hexdigest()

    db.add(
        Tombstone(
            discord_item_id="att_deleted_99",
            sha256=sha_tomb,
            meme_title="已删除旧图",
            created_at=utcnow(),
        )
    )
    db.commit()

    async def _scenario() -> None:
        # 自动同步命中墓碑 sha256 -> skipped，墓碑保留
        r_auto_sha = await ingest_meme(
            [IngestImage(data=img_tomb)],
            IngestMeta(source_type="discord", manual=False),
        )
        assert r_auto_sha.kind == "skipped"
        assert r_auto_sha.unblocked is False

        # 自动同步命中墓碑 discord_item_id -> skipped，墓碑保留
        r_auto_item = await ingest_meme(
            [IngestImage(data=img_other, discord_item_id="att_deleted_99")],
            IngestMeta(source_type="discord", manual=False),
        )
        assert r_auto_item.kind == "skipped"

        with session_scope() as s:
            assert s.scalar(select(func.count(Tombstone.id))) == 1
            assert s.scalar(select(func.count(Meme.id))) == 0

        # 手动上传命中墓碑 -> 删除墓碑，unblocked=True，成功入库
        r_manual = await ingest_meme(
            [IngestImage(data=img_tomb)],
            IngestMeta(source_type="upload", manual=True),
        )
        assert r_manual.kind == "created"
        assert r_manual.unblocked is True
        assert r_manual.meme_id is not None

        with session_scope() as s:
            assert s.scalar(select(func.count(Tombstone.id))) == 0
            assert s.scalar(select(func.count(Meme.id))) == 1

    asyncio.run(_scenario())


def test_concurrent_ingest_same_image_only_one_succeeds(
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-02：两个协程同时入库同一张图只成功一个；写库异常时正确回滚并清理新文件。"""
    img_race = _make_image_bytes((12, 210, 145), (128, 128), "PNG")

    async def _race_two() -> None:
        r1, r2 = await asyncio.gather(
            ingest_meme([IngestImage(data=img_race)], IngestMeta(source_type="upload", manual=True)),
            ingest_meme([IngestImage(data=img_race)], IngestMeta(source_type="upload", manual=True)),
        )
        kinds = sorted([r1.kind, r2.kind])
        assert kinds == ["created", "exists"]

        with session_scope() as s:
            assert s.scalar(select(func.count(Meme.id))) == 1
            assert s.scalar(select(func.count(MemeAsset.id))) == 1
            asset = s.scalar(select(MemeAsset))
            assert asset is not None
            p = settings.paths()
            assert (p.uploads_dir / asset.filename).is_file()
            assert asset.thumb_filename is not None
            assert (p.thumbs_dir / asset.thumb_filename).is_file()

    asyncio.run(_race_two())

    # 验证单事务写库失败时删除本次新写入的文件
    img_fail = _make_image_bytes((222, 111, 33), (80, 80), "PNG")

    def _boom_clean_tags(*_args: object, **_kwargs: object) -> list[str]:
        raise RuntimeError("模拟写库事务中途异常")

    monkeypatch.setattr("app.services.memes.clean_tags", _boom_clean_tags)

    async def _tx_fail() -> None:
        p = settings.paths()
        before_uploads = set(p.uploads_dir.glob("*")) if p.uploads_dir.exists() else set()
        before_thumbs = set(p.thumbs_dir.glob("*")) if p.thumbs_dir.exists() else set()

        with pytest.raises(RuntimeError, match="模拟写库事务中途异常"):
            await ingest_meme(
                [IngestImage(data=img_fail)],
                IngestMeta(source_type="upload", manual=True, initial_tags=["test"]),
            )

        after_uploads = set(p.uploads_dir.glob("*")) if p.uploads_dir.exists() else set()
        after_thumbs = set(p.thumbs_dir.glob("*")) if p.thumbs_dir.exists() else set()
        assert after_uploads == before_uploads
        assert after_thumbs == before_thumbs
        assert len(ingest.processing_hashes) == 0

    asyncio.run(_tx_fail())


def test_integrity_error_fallback_returns_exists(
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证即使绕过 processing_hashes 触发数据库 IntegrityError，仍优雅返回 exists 且不误删已提交文件。"""
    img_data = _make_image_bytes((77, 88, 99), (64, 64), "PNG")

    async def _run() -> None:
        first = await ingest_meme(
            [IngestImage(data=img_data)],
            IngestMeta(source_type="upload", manual=True),
        )
        assert first.kind == "created"

        def _raise_integrity(*_args: object, **_kwargs: object) -> list[str]:
            raise IntegrityError("INSERT INTO memes ...", {}, Exception("UNIQUE constraint failed"))

        img_other = _make_image_bytes((55, 66, 77), (64, 64), "PNG")
        monkeypatch.setattr("app.services.memes.clean_tags", _raise_integrity)
        res = await ingest_meme(
            [IngestImage(data=img_other)],
            IngestMeta(source_type="upload", manual=True),
        )
        assert res.kind == "exists"

    asyncio.run(_run())


def test_invalid_non_image_bmp_conversion_and_size_limit(db: Session) -> None:
    """T-02 & B-07/B-18：非图片拒绝、手动逐张报告错误、超 30MB 拒绝、BMP 自动转存 PNG。"""
    bmp_bytes = _make_image_bytes((10, 150, 220), (60, 50), "BMP")
    valid_jpg = _make_image_bytes((180, 90, 30), (60, 50), "JPEG")

    async def _scenario() -> None:
        for bad_payload in [
            b"",
            b"<html><body>not an image</body></html>",
            b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>',
            b"not-a-valid-binary-image-header",
        ]:
            r_bad = await ingest_meme(
                [IngestImage(data=bad_payload)],
                IngestMeta(source_type="upload", manual=True),
            )
            assert r_bad.kind == "invalid"
            assert r_bad.message

        # 手动多图：逐张报告所有无效项
        r_multi_bad = await ingest_meme(
            [
                IngestImage(data=b"bad-one"),
                IngestImage(data=valid_jpg),
                IngestImage(data=b"<html>bad-three</html>"),
            ],
            IngestMeta(source_type="upload", manual=True),
        )
        assert r_multi_bad.kind == "invalid"
        assert "第 1 张" in r_multi_bad.message
        assert "第 3 张" in r_multi_bad.message

        # 超过 30MB 单文件上限
        oversized = b"\x00" * (MAX_FILE_SIZE + 1)
        r_big = await ingest_meme(
            [IngestImage(data=oversized)],
            IngestMeta(source_type="upload", manual=True),
        )
        assert r_big.kind == "invalid"
        assert "30MB" in r_big.message

        # BMP 转存为 PNG，扩展名与 MIME 由实际解码格式决定（修复 B-18）
        r_bmp = await ingest_meme(
            [IngestImage(data=bmp_bytes)],
            IngestMeta(source_type="upload", manual=True),
        )
        assert r_bmp.kind == "created"
        with session_scope() as s:
            m = s.get(Meme, r_bmp.meme_id)
            assert m is not None
            asset = m.assets[0]
            assert asset.mime_type == "image/png"
            assert asset.filename.endswith(".png")
            assert compute_group_hash([asset.sha256]) == m.group_hash

    asyncio.run(_scenario())


def test_ssrf_blocks_private_ips_bad_schemes_and_mixed_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-02 (10.3)：拒绝非 http/https、内网/回环/链路本地/保留 IP 及含任一私网 IP 的多记录域名。"""

    async def _fake_resolve(hostname: str, port: int) -> list[str]:
        if hostname == "mixed.example.org":
            return ["93.184.216.34", "10.0.0.8"]
        if hostname == "localhost":
            return ["127.0.0.1", "::1"]
        raise OSError("nxdomain")

    monkeypatch.setattr(ingest, "resolve_host_ips", _fake_resolve)

    blocked_urls = [
        "",
        "ftp://93.184.216.34/meme.png",
        "file:///etc/passwd",
        "gopher://127.0.0.1:6379/_INFO",
        "data:image/png;base64,iVBORw0KGgo=",
        "http://127.0.0.1/secret.png",
        "http://10.0.0.1/secret.png",
        "http://172.16.12.1/secret.png",
        "http://192.168.1.100/secret.png",
        "http://169.254.169.254/latest/meta-data/",
        "http://0.0.0.0/a.png",
        "http://100.64.0.1/cgnat.png",
        "http://[::1]/loopback.png",
        "http://[::ffff:127.0.0.1]/mapped.png",
        "http://[::ffff:192.168.0.1]/mapped2.png",
        "http://localhost/local.png",
        "https://mixed.example.org/rebind.png",
    ]

    async def _check_all() -> None:
        for bad_url in blocked_urls:
            with pytest.raises(RemoteDownloadError):
                await download_remote(bad_url)

    asyncio.run(_check_all())


def test_remote_redirects_ssrf_each_hop_and_hop_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-02 (10.3)：respx 模拟远程下载与重定向；重定向到内网被拦截且不发请求；最多允许 5 跳。"""

    async def _fake_resolve(hostname: str, port: int) -> list[str]:
        mapping = {
            "cdn.public.test": ["93.184.216.34"],
            "intranet.corp": ["172.20.0.5"],
        }
        if hostname in mapping:
            return mapping[hostname]
        raise OSError(f"unexpected host {hostname}")

    monkeypatch.setattr(ingest, "resolve_host_ips", _fake_resolve)
    png_bytes = _make_image_bytes((60, 120, 240), (48, 48), "PNG")

    async def _scenario() -> None:
        # 1. 公网 -> 重定向到 127.0.0.1：第二跳在发请求前即被 SSRF 拦截
        with respx.mock(assert_all_called=False) as router:
            router.get("https://cdn.public.test/jump-local").mock(
                return_value=httpx.Response(302, headers={"Location": "http://127.0.0.1:8080/secret"})
            )
            secret_route = router.get("http://127.0.0.1:8080/secret").mock(
                return_value=httpx.Response(200, content=b"secret")
            )
            with pytest.raises(RemoteDownloadError, match="内网|保留"):
                await download_remote("https://cdn.public.test/jump-local")
            assert secret_route.call_count == 0

        # 2. 公网 -> 重定向到解析为内网 IP 的域名：同样拦截
        with respx.mock(assert_all_called=False) as router:
            router.get("https://cdn.public.test/jump-corp").mock(
                return_value=httpx.Response(301, headers={"Location": "https://intranet.corp/flag.png"})
            )
            corp_route = router.get("https://intranet.corp/flag.png").mock(
                return_value=httpx.Response(200, content=png_bytes)
            )
            with pytest.raises(RemoteDownloadError, match="内网|保留"):
                await download_remote("https://cdn.public.test/jump-corp")
            assert corp_route.call_count == 0

        # 3. 恰好 5 次合法重定向 -> 成功拿到最终字节
        with respx.mock(assert_all_called=True) as router:
            for hop in range(5):
                router.get(f"https://cdn.public.test/hop{hop}").mock(
                    return_value=httpx.Response(302, headers={"Location": f"/hop{hop + 1}"})
                )
            router.get("https://cdn.public.test/hop5").mock(
                return_value=httpx.Response(200, content=png_bytes)
            )
            got = await download_remote("https://cdn.public.test/hop0")
            assert got == png_bytes

        # 4. 第 6 次重定向 -> 超过 5 跳上限被拒绝
        with respx.mock(assert_all_called=False) as router:
            for hop in range(6):
                router.get(f"https://cdn.public.test/over{hop}").mock(
                    return_value=httpx.Response(302, headers={"Location": f"/over{hop + 1}"})
                )
            router.get("https://cdn.public.test/over6").mock(
                return_value=httpx.Response(200, content=png_bytes)
            )
            with pytest.raises(RemoteDownloadError, match="重定向次数超过上限"):
                await download_remote("https://cdn.public.test/over0")

    asyncio.run(_scenario())


def test_remote_stream_over_30mb_aborted_early_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-02 (10.3)：流式下载超过 30MB 立即中止（不读完全部流）；超时正确中止。"""
    chunks_yielded = 0

    class _LargeAsyncStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal chunks_yielded
            block = b"x" * (4 * 1024 * 1024)  # 每块 4MB，共 10 块 = 40MB
            for _ in range(10):
                chunks_yielded += 1
                yield block

    class _SlowAsyncStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            await asyncio.sleep(0.5)
            yield b"late"

    async def _scenario() -> None:
        # 1. 无 Content-Length 的分块大响应：读到第 8 块（32MB > 30MB）时立即中止，不会继续拉第 9、10 块
        with respx.mock(assert_all_called=True) as router:
            router.get("https://93.184.216.34/huge-stream.bin").mock(
                return_value=httpx.Response(200, stream=_LargeAsyncStream())
            )
            with pytest.raises(RemoteDownloadError, match="30MB"):
                await download_remote("https://93.184.216.34/huge-stream.bin")
            assert chunks_yielded == 8

        # 2. Content-Length 声明 > 30MB 时直接拒绝（即使实际流很小也立即拦截）
        with respx.mock(assert_all_called=True) as router:
            router.get("https://93.184.216.34/huge-header.bin").mock(
                side_effect=lambda _req: httpx.Response(
                    200,
                    headers={"Content-Length": str(MAX_FILE_SIZE + 1024)},
                    stream=httpx.ByteStream(b"tiny"),
                )
            )
            with pytest.raises(RemoteDownloadError, match="30MB"):
                await download_remote("https://93.184.216.34/huge-header.bin")

        # 3. 超时控制
        monkeypatch.setattr(ingest, "REMOTE_TIMEOUT_SECONDS", 0.08)
        with respx.mock(assert_all_called=True) as router:
            router.get("https://93.184.216.34/slow.png").mock(
                return_value=httpx.Response(200, stream=_SlowAsyncStream())
            )
            with pytest.raises(RemoteDownloadError, match="超时"):
                await download_remote("https://93.184.216.34/slow.png")

    asyncio.run(_scenario())


def test_import_remote_urls_and_upload_helpers(db: Session) -> None:
    """验证供 api 路由使用的批量远程导入与本地上传辅助函数返回结构符合 ImportItemOut。"""
    png_1 = _make_image_bytes((11, 122, 233), (64, 64), "PNG")
    png_2 = _make_image_bytes((233, 122, 11), (64, 64), "PNG")

    async def _scenario() -> None:
        # 超过 10 条链接抛 ValueError
        with pytest.raises(ValueError, match="10"):
            await import_remote_urls([f"https://93.184.216.34/{i}.png" for i in range(11)])

        with respx.mock(assert_all_called=False) as router:
            router.get("https://93.184.216.34/one.png").mock(
                return_value=httpx.Response(200, content=png_1)
            )
            router.get("https://93.184.216.34/not-img.html").mock(
                return_value=httpx.Response(200, content=b"<html>not img</html>")
            )

            items = await import_remote_urls(
                [
                    "https://93.184.216.34/one.png",
                    "https://93.184.216.34/one.png",
                    "http://127.0.0.1/blocked.png",
                    "https://93.184.216.34/not-img.html",
                ],
                merge=False,
                tags=["远程导入"],
                is_nsfw=True,
            )

        validated = [ImportItemOut.model_validate(it) for it in items]
        assert [v.index for v in validated] == [0, 1, 2, 3]
        assert [v.kind for v in validated] == ["created", "exists", "invalid", "invalid"]
        assert validated[1].meme_id == validated[0].meme_id

        # 本地上传合并多图模式
        merged = await import_upload_files(
            [png_1, png_2],
            merge=True,
            tags=["多图测试"],
            is_spoiler=True,
        )
        assert len(merged) == 1
        m_item = ImportItemOut.model_validate(merged[0])
        assert m_item.kind == "created"
        assert len(m_item.dropped) == 1  # png_1 已存在，自动剔除并记录 dropped

    asyncio.run(_scenario())


def test_near_duplicate_ingests_both_and_populates_similar_pairs(db: Session) -> None:
    """修复 B-31 & 规格 10.2 第 8 步：近似图片不自动丢弃，入库收尾自动更新 hash_index 并写入 similar_pairs。"""
    base_img = Image.new("RGB", (128, 128), color=(35, 95, 175))
    for x in range(16, 112):
        for y in range(24, 64):
            base_img.putpixel((x, y), (240, 220, 80))
    buf1 = io.BytesIO()
    base_img.save(buf1, format="PNG")
    bytes_1 = buf1.getvalue()

    # 微调局部像素：SHA-256 不同，但感知哈希近似（汉明距离 <= 12）
    near_img = base_img.copy()
    near_img.putpixel((20, 30), (241, 220, 80))
    buf2 = io.BytesIO()
    near_img.save(buf2, format="PNG")
    bytes_2 = buf2.getvalue()

    async def _scenario() -> None:
        r1 = await ingest_meme([IngestImage(data=bytes_1)], IngestMeta(source_type="upload", manual=True))
        r2 = await ingest_meme([IngestImage(data=bytes_2)], IngestMeta(source_type="upload", manual=True))
        assert r1.kind == "created"
        assert r2.kind == "created"
        assert r1.meme_id != r2.meme_id

        with session_scope() as s:
            pairs = s.scalars(select(SimilarPair)).all()
            assert len(pairs) == 1
            assert pairs[0].phash_dist <= 12
            assert pairs[0].status == "open"

    asyncio.run(_scenario())

