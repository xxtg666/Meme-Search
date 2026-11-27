from __future__ import annotations

import asyncio
from datetime import datetime
import hashlib
import io
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from PIL import Image
from sqlalchemy import select

from app.database import session_scope
from app.models import Meme, MemeAsset, MemeSource, Tombstone
from app.services import discord_client
from app.services.discord_client import (
    DiscordTemporaryError,
    get_channel,
    reset_rate_limit_state,
)
from app.services.sync import sync_all, sync_source
from app.services.worker import FetchProgress
from app.settings import save_settings


def _make_png(color: tuple[int, int, int], size: tuple[int, int] = (48, 48)) -> bytes:
    img = Image.new("RGB", size, color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _clean_discord_rate_limit() -> None:
    reset_rate_limit_state()


@pytest.mark.anyio
async def test_rate_limit_429_global_proactive_and_max_retries(
    db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """12.5 & T-06：429 重试、全局 429 等待、Remaining=0 提前等待、超过 5 次抛临时错误。"""
    save_settings({"DISCORD_BOT_TOKEN": "rate-limit-token"})
    sleep_calls: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_calls.append(round(delay, 3))

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    with respx.mock(assert_all_called=False) as router:
        # 1) 普通路由 429 两次后成功 + Remaining=0 提前等待
        responses_ch1 = [
            httpx.Response(429, json={"retry_after": 0.25, "global": False}),
            httpx.Response(
                429,
                headers={"Retry-After": "0.5"},
                text="Too Many Requests",
            ),
            httpx.Response(
                200,
                headers={
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset-After": "0.15",
                },
                json={"id": "101", "type": 0, "name": "ok"},
            ),
        ]
        router.get("https://discord.com/api/v10/channels/101").mock(
            side_effect=responses_ch1
        )
        ch = await get_channel("101")
        assert ch["id"] == "101"
        assert sleep_calls == [0.25, 0.5, 0.15]

        # 2) 全局 429：设置全局退避后重试成功
        sleep_calls.clear()
        router.get("https://discord.com/api/v10/channels/102").mock(
            side_effect=[
                httpx.Response(
                    429,
                    headers={"X-RateLimit-Global": "true"},
                    json={"retry_after": 1.2, "global": True},
                ),
                httpx.Response(200, json={"id": "102", "type": 0, "name": "global-ok"}),
            ]
        )
        ch2 = await get_channel("102")
        assert ch2["id"] == "102"
        assert 1.2 in sleep_calls

        # 3) 连续 6 次 429（重试达 5 次上限）应抛出 DiscordTemporaryError
        reset_rate_limit_state()
        sleep_calls.clear()
        route_exhaust = router.get("https://discord.com/api/v10/channels/103").mock(
            return_value=httpx.Response(429, json={"retry_after": 0.1})
        )
        with pytest.raises(DiscordTemporaryError) as exc_info:
            await get_channel("103")
        assert exc_info.value.status_code == 429
        assert route_exhaust.call_count == 6
        assert len(sleep_calls) == 5


@pytest.mark.anyio
async def test_global_429_blocks_concurrent_requests(db) -> None:
    """并发请求遇到全局 429 时其他请求一同等待（12.5）。"""
    import time

    save_settings({"DISCORD_BOT_TOKEN": "rate-limit-token"})
    t_429_at: float | None = None
    t_ch_b_arrived_at: float | None = None
    global_cleared = False

    with respx.mock(assert_all_called=True) as router:
        async def _ch_a_handler(_req: httpx.Request) -> httpx.Response:
            nonlocal global_cleared, t_429_at
            if not global_cleared:
                global_cleared = True
                t_429_at = time.monotonic()
                return httpx.Response(
                    429,
                    headers={"X-RateLimit-Global": "true"},
                    json={"retry_after": 0.12, "global": True},
                )
            return httpx.Response(200, json={"id": "201", "type": 0})

        def _ch_b_handler(_req: httpx.Request) -> httpx.Response:
            nonlocal t_ch_b_arrived_at
            t_ch_b_arrived_at = time.monotonic()
            return httpx.Response(200, json={"id": "202", "type": 0})

        router.get("https://discord.com/api/v10/channels/201").mock(side_effect=_ch_a_handler)
        router.get("https://discord.com/api/v10/channels/202").mock(side_effect=_ch_b_handler)

        t1 = asyncio.create_task(get_channel("201"))
        await asyncio.sleep(0.02)
        t2 = asyncio.create_task(get_channel("202"))
        r1, r2 = await asyncio.gather(t1, t2)
        assert r1["id"] == "201"
        assert r2["id"] == "202"
        assert t_429_at is not None and t_ch_b_arrived_at is not None
        assert (t_ch_b_arrived_at - t_429_at) >= 0.08


@pytest.mark.anyio
async def test_multi_page_100_pagination_commits_cursor_per_batch(db) -> None:
    """12.4：满 100 条消息继续翻页，且第一批完成后已提交游标，第二批临时失败不丢第一批游标。"""
    save_settings({"DISCORD_BOT_TOKEN": "sync-token"})
    img_p1 = _make_png((101, 102, 103))
    img_p2 = _make_png((104, 105, 106))

    with session_scope() as s:
        src = MemeSource(
            channel_id="8099",
            guild_id="300",
            kind="channel",
            name="paged-chan",
            enabled=True,
            merge_message_images=False,
            is_nsfw=False,
        )
        s.add(src)
        s.flush()
        src_id = src.id

    page2_fail = True
    seen_after: list[str] = []

    with respx.mock(assert_all_called=True) as router:
        def _paged_messages(request: httpx.Request) -> httpx.Response:
            after = request.url.params.get("after", "")
            seen_after.append(after)
            if after == "0":
                msgs = [
                    {
                        "id": str(i),
                        "timestamp": "2025-05-10T00:00:00Z",
                        "content": "",
                        "attachments": [],
                    }
                    for i in range(1, 100)
                ]
                msgs.append(
                    {
                        "id": "100",
                        "timestamp": "2025-05-10T01:00:00Z",
                        "content": "第100条带图",
                        "attachments": [
                            {
                                "id": "p1_att",
                                "filename": "p1.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/p1.png",
                            }
                        ],
                    }
                )
                return httpx.Response(200, json=msgs)

            if page2_fail:
                return httpx.Response(503, text="Service Unavailable")
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "101",
                        "timestamp": "2025-05-10T02:00:00Z",
                        "content": "第101条带图",
                        "attachments": [
                            {
                                "id": "p2_att",
                                "filename": "p2.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/p2.png",
                            }
                        ],
                    }
                ],
            )

        router.get("https://discord.com/api/v10/channels/8099/messages").mock(
            side_effect=_paged_messages
        )
        router.get("https://cdn.discordapp.com/att/p1.png").mock(
            return_value=httpx.Response(200, content=img_p1)
        )
        router.get("https://cdn.discordapp.com/att/p2.png").mock(
            return_value=httpx.Response(200, content=img_p2)
        )

        # 第一轮：第 1 页成功（游标推进到 100），第 2 页 503 临时失败
        r1 = await sync_source(src_id)
        assert r1["created"] == 1
        assert r1["errors"] == 1

        with session_scope() as s:
            src_row = s.get(MemeSource, src_id)
            assert src_row is not None
            assert src_row.last_message_id == "100"

        # 第二轮恢复后直接从 after=100 续传第 2 页，完成后游标到 101
        page2_fail = False
        r2 = await sync_source(src_id)
        assert r2["created"] == 1
        assert r2["errors"] == 0
        assert seen_after == ["0", "100", "100"]

        with session_scope() as s:
            src_row = s.get(MemeSource, src_id)
            assert src_row is not None
            assert src_row.last_message_id == "101"
            assert src_row.last_error == ""


@pytest.mark.anyio
async def test_snowflake_ascending_order_and_incremental_cursor(db) -> None:
    """T-06 & B-10 & B-19 & B-22：乱序消息按 snowflake 升序入库，posted_at 取原帖时间，增量游标推进。"""
    save_settings({"DISCORD_BOT_TOKEN": "sync-token"})
    img1 = _make_png((10, 0, 0))
    img2 = _make_png((20, 0, 0))
    img3 = _make_png((30, 0, 0))

    with session_scope() as s:
        src = MemeSource(
            channel_id="8001",
            guild_id="300",
            kind="channel",
            name="order-chan",
            enabled=True,
            merge_message_images=False,
            is_nsfw=False,
        )
        s.add(src)
        s.flush()
        src_id = src.id

    observed_after_params: list[str] = []

    with respx.mock(assert_all_called=True) as router:
        def _messages_handler(request: httpx.Request) -> httpx.Response:
            after = request.url.params.get("after", "")
            observed_after_params.append(after)
            if after == "0":
                # 故意按倒序/乱序返回：300 -> 100 -> 200
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": "300",
                            "timestamp": "2025-05-03T12:00:00Z",
                            "content": "第三条",
                            "attachments": [
                                {
                                    "id": "att3",
                                    "filename": "3.png",
                                    "content_type": "image/png",
                                    "size": 100,
                                    "url": "https://cdn.discordapp.com/att/3.png",
                                }
                            ],
                        },
                        {
                            "id": "100",
                            "timestamp": "2025-05-01T12:00:00Z",
                            "content": "第一条",
                            "attachments": [
                                {
                                    "id": "att1",
                                    "filename": "1.png",
                                    "content_type": "image/png",
                                    "size": 100,
                                    "url": "https://cdn.discordapp.com/att/1.png",
                                }
                            ],
                        },
                        {
                            "id": "200",
                            "timestamp": "2025-05-02T12:00:00Z",
                            "content": "第二条",
                            "attachments": [
                                {
                                    "id": "att2",
                                    "filename": "2.png",
                                    "content_type": "image/png",
                                    "size": 100,
                                    "url": "https://cdn.discordapp.com/att/2.png",
                                }
                            ],
                        },
                    ],
                )
            return httpx.Response(200, json=[])

        router.get("https://discord.com/api/v10/channels/8001/messages").mock(
            side_effect=_messages_handler
        )
        router.get("https://cdn.discordapp.com/att/1.png").mock(
            return_value=httpx.Response(200, content=img1)
        )
        router.get("https://cdn.discordapp.com/att/2.png").mock(
            return_value=httpx.Response(200, content=img2)
        )
        router.get("https://cdn.discordapp.com/att/3.png").mock(
            return_value=httpx.Response(200, content=img3)
        )

        prog = FetchProgress(running=True)
        await sync_source(src_id, prog)
        assert prog.created == 3
        assert prog.batch_done == 3
        assert prog.batch_total == 3

        # 第二次同步应从游标 after=300 增量拉取
        await sync_source(src_id)
        assert observed_after_params == ["0", "300"]

    with session_scope() as s:
        memes = s.scalars(
            select(Meme).where(Meme.source_id == src_id).order_by(Meme.id.asc())
        ).all()
        assert [m.discord_message_id for m in memes] == ["100", "200", "300"]
        assert [m.posted_at for m in memes] == [
            datetime(2025, 5, 1, 12, 0, 0),
            datetime(2025, 5, 2, 12, 0, 0),
            datetime(2025, 5, 3, 12, 0, 0),
        ]
        assert memes[0].discord_url == "https://discord.com/channels/300/8001/100"
        src_row = s.get(MemeSource, src_id)
        assert src_row is not None
        assert src_row.last_message_id == "300"


@pytest.mark.anyio
async def test_temporary_vs_permanent_failure_cursor_and_signature_refresh(db) -> None:
    """T-06：临时失败不推进游标；附件签名过期刷新一次恢复；永久失败跳过但推进游标。"""
    save_settings({"DISCORD_BOT_TOKEN": "sync-token"})
    img_good = _make_png((111, 222, 111))

    with session_scope() as s:
        src = MemeSource(
            channel_id="8002",
            guild_id="300",
            kind="channel",
            name="cursor-chan",
            enabled=True,
            merge_message_images=False,
            is_nsfw=False,
            last_message_id="50",
        )
        s.add(src)
        s.flush()
        src_id = src.id

    # 阶段 A：附件下载返回 500（临时失败）-> 停止该来源，游标保持 "50" 不推进
    with respx.mock(assert_all_called=True) as router:
        router.get("https://discord.com/api/v10/channels/8002/messages").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "id": "60",
                        "timestamp": "2025-05-04T00:00:00Z",
                        "content": "",
                        "attachments": [
                            {
                                "id": "att_500",
                                "filename": "a.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/temp500.png",
                            }
                        ],
                    }
                ],
            )
        )
        router.get("https://cdn.discordapp.com/att/temp500.png").mock(
            return_value=httpx.Response(502, text="Bad Gateway")
        )

        res_temp = await sync_source(src_id)
        assert res_temp["errors"] == 1

    with session_scope() as s:
        src_row = s.get(MemeSource, src_id)
        assert src_row is not None
        assert src_row.last_message_id == "50"
        assert "502" in src_row.last_error

    # 阶段 B：
    # - 消息 60：旧附件 URL 403（签名过期）-> GET /channels/8002/messages/60 刷新一次拿新 URL -> 下载成功
    # - 消息 70：旧附件 URL 404 -> 刷新一次后新 URL 仍 404（永久失败）
    # - 消息 80：非图片损坏字节（永久失败）
    # 结果：消息 60 入库，消息 70/80 跳过，游标推进到 "80"，last_error 清空！
    with respx.mock(assert_all_called=True) as router:
        router.get("https://discord.com/api/v10/channels/8002/messages").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "id": "60",
                        "timestamp": "2025-05-04T00:00:00Z",
                        "content": "过期可恢复",
                        "attachments": [
                            {
                                "id": "att_exp_ok",
                                "filename": "ok.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/expired_ok.png",
                            }
                        ],
                    },
                    {
                        "id": "70",
                        "timestamp": "2025-05-04T01:00:00Z",
                        "content": "永久404",
                        "attachments": [
                            {
                                "id": "att_dead",
                                "filename": "dead.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/dead_1.png",
                            }
                        ],
                    },
                    {
                        "id": "80",
                        "timestamp": "2025-05-04T02:00:00Z",
                        "content": "损坏非图片",
                        "attachments": [
                            {
                                "id": "att_corrupt",
                                "filename": "bad.png",
                                "content_type": "image/png",
                                "size": 50,
                                "url": "https://cdn.discordapp.com/att/corrupt.png",
                            }
                        ],
                    },
                ],
            )
        )
        router.get("https://cdn.discordapp.com/att/expired_ok.png").mock(
            return_value=httpx.Response(403, text="Expired signature")
        )
        route_refresh_60 = router.get(
            "https://discord.com/api/v10/channels/8002/messages/60"
        ).mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "60",
                    "timestamp": "2025-05-04T00:00:00Z",
                    "content": "过期可恢复",
                    "attachments": [
                        {
                            "id": "att_exp_ok",
                            "filename": "ok.png",
                            "content_type": "image/png",
                            "size": 100,
                            "url": "https://cdn.discordapp.com/att/fresh_ok.png",
                        }
                    ],
                },
            )
        )
        router.get("https://cdn.discordapp.com/att/fresh_ok.png").mock(
            return_value=httpx.Response(200, content=img_good)
        )

        router.get("https://cdn.discordapp.com/att/dead_1.png").mock(
            return_value=httpx.Response(404, text="Not Found")
        )
        route_refresh_70 = router.get(
            "https://discord.com/api/v10/channels/8002/messages/70"
        ).mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "70",
                    "timestamp": "2025-05-04T01:00:00Z",
                    "content": "永久404",
                    "attachments": [
                        {
                            "id": "att_dead",
                            "filename": "dead.png",
                            "content_type": "image/png",
                            "size": 100,
                            "url": "https://cdn.discordapp.com/att/dead_2.png",
                        }
                    ],
                },
            )
        )
        router.get("https://cdn.discordapp.com/att/dead_2.png").mock(
            return_value=httpx.Response(404, text="Still Not Found")
        )

        router.get("https://cdn.discordapp.com/att/corrupt.png").mock(
            return_value=httpx.Response(200, content=b"not-an-image-at-all")
        )

        res_perm = await sync_source(src_id)
        assert res_perm["created"] == 1
        assert res_perm["errors"] == 2
        assert route_refresh_60.call_count == 1
        assert route_refresh_70.call_count == 1

    with session_scope() as s:
        src_row = s.get(MemeSource, src_id)
        assert src_row is not None
        assert src_row.last_message_id == "80"
        assert src_row.last_error == ""
        assert src_row.last_synced_at is not None


@pytest.mark.anyio
async def test_source_403_continues_next_and_legacy_9_3_backfill_and_tombstone(db) -> None:
    """T-06 & 9.3 & B-08：来源 403 写 last_error 并继续下一来源；旧记录 L0 命中补全不下载不调 AI；墓碑防复活。"""
    save_settings({"DISCORD_BOT_TOKEN": "sync-token"})
    img_legacy = _make_png((5, 15, 25))
    sha_legacy = hashlib.sha256(img_legacy).hexdigest()
    img_fresh = _make_png((25, 35, 45))

    with session_scope() as s:
        src_forbidden = MemeSource(
            channel_id="9001",
            guild_id="400",
            kind="channel",
            name="无权限频道",
            enabled=True,
            merge_message_images=False,
            is_nsfw=False,
        )
        src_good = MemeSource(
            channel_id="9002",
            guild_id="400",
            kind="channel",
            name="正常频道",
            enabled=True,
            merge_message_images=False,
            is_nsfw=False,
        )
        s.add_all([src_forbidden, src_good])
        s.flush()
        forbidden_id, good_id = src_forbidden.id, src_good.id

        # 构造一条 9.2 迁移过来的旧记录（discord_message_id 为空，discord_url 为旧频道链接）
        legacy_meme = Meme(
            source_type="discord",
            source_id=None,
            title="迁移保留标题",
            description="迁移保留描述",
            text_content="旧文字",
            tags=["老标签"],
            group_hash=sha_legacy,
            discord_url="https://discord.com/channels/400/9002",
            discord_message_id=None,
            message_text="",
            posted_at=datetime(2024, 1, 1, 0, 0, 0),
            created_at=datetime(2024, 1, 1, 0, 0, 0),
            analysis_status="success",
            next_attempt_at=None,
            prompt_version="legacy",
        )
        s.add(legacy_meme)
        s.flush()
        legacy_meme_id = legacy_meme.id

        legacy_asset = MemeAsset(
            meme_id=legacy_meme.id,
            sort_order=0,
            filename="discord_20240101_000000_555001.png",
            thumb_filename=None,
            preview_filename=None,
            mime_type="image/png",
            is_animated=False,
            width=48,
            height=48,
            file_size=len(img_legacy),
            sha256=sha_legacy,
            discord_item_id="555001",
            discord_message_id=None,
        )
        s.add(legacy_asset)

        # 构造一条已删除图片的墓碑（B-08）
        s.add(
            Tombstone(
                discord_item_id="555002",
                sha256="1234567890abcdef" * 4,
                meme_title="已删除梗图",
            )
        )

    with respx.mock(assert_all_called=False) as router:
        router.get("https://discord.com/api/v10/channels/9001/messages").mock(
            return_value=httpx.Response(403, json={"message": "Missing Permissions"})
        )
        router.get("https://discord.com/api/v10/channels/9002/messages").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "id": "777001",
                        "timestamp": "2024-02-02T06:30:00Z",
                        "content": "旧图原帖配文",
                        "attachments": [
                            {
                                "id": "555001",
                                "filename": "legacy.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/legacy_should_not_download.png",
                            }
                        ],
                    },
                    {
                        "id": "777002",
                        "timestamp": "2024-02-02T07:00:00Z",
                        "content": "已删墓碑图",
                        "attachments": [
                            {
                                "id": "555002",
                                "filename": "deleted.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/deleted_should_not_download.png",
                            }
                        ],
                    },
                    {
                        "id": "777003",
                        "timestamp": "2024-02-02T08:00:00Z",
                        "content": "全新图片",
                        "attachments": [
                            {
                                "id": "555003",
                                "filename": "fresh.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/fresh.png",
                            }
                        ],
                    },
                ],
            )
        )
        route_legacy_dl = router.get(
            "https://cdn.discordapp.com/att/legacy_should_not_download.png"
        ).mock(return_value=httpx.Response(200, content=img_legacy))
        route_deleted_dl = router.get(
            "https://cdn.discordapp.com/att/deleted_should_not_download.png"
        ).mock(return_value=httpx.Response(200, content=img_fresh))
        router.get("https://cdn.discordapp.com/att/fresh.png").mock(
            return_value=httpx.Response(200, content=img_fresh)
        )

        summary = await sync_all()
        assert summary["errors"] == 1  # 9001 的 403
        assert summary["created"] == 1  # 777003 全新图片
        assert summary["skipped"] == 2  # 777001 旧记录补全 + 777002 墓碑跳过
        assert route_legacy_dl.call_count == 0
        assert route_deleted_dl.call_count == 0

    with session_scope() as s:
        s_forb = s.get(MemeSource, forbidden_id)
        assert s_forb is not None
        assert "403" in s_forb.last_error

        s_good = s.get(MemeSource, good_id)
        assert s_good is not None
        assert s_good.last_error == ""
        assert s_good.last_message_id == "777003"
        assert s_good.last_synced_at is not None

        # 验证 9.3 补全结果：不重跑 AI，只补齐消息元数据
        m_leg = s.get(Meme, legacy_meme_id)
        assert m_leg is not None
        assert m_leg.title == "迁移保留标题"
        assert m_leg.analysis_status == "success"
        assert m_leg.next_attempt_at is None
        assert m_leg.discord_message_id == "777001"
        assert m_leg.discord_url == "https://discord.com/channels/400/9002/777001"
        assert m_leg.message_text == "旧图原帖配文"
        assert m_leg.source_id == good_id
        assert m_leg.posted_at == datetime(2024, 2, 2, 6, 30, 0)
        assert m_leg.assets[0].discord_message_id == "777001"
