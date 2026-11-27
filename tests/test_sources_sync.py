from __future__ import annotations

import io
import pytest
import httpx
import respx
from PIL import Image
from sqlalchemy import select

from app.database import session_scope
from app.models import Meme, MemeAsset, MemeSource, Tombstone
from app.services import discord_client, sync
from app.services.discord_client import (
    map_channel_type,
    parse_link,
    preview_sources,
    reset_rate_limit_state,
)
from app.services.sync import (
    extract_message_media,
    import_message,
    rescan,
    resolve_effective_settings,
    sync_all,
    sync_source,
)
from app.settings import save_settings


def _make_png(color: tuple[int, int, int], size: tuple[int, int] = (64, 64)) -> bytes:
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


def test_parse_link_formats() -> None:
    # 标准频道、帖子、消息链接与子域名、末尾斜杠
    assert parse_link("https://discord.com/channels/111/222") == ("111", "222", None)
    assert parse_link("https://discord.com/channels/111/222/") == ("111", "222", None)
    assert parse_link("https://discordapp.com/channels/111/222") == ("111", "222", None)
    assert parse_link("https://ptb.discord.com/channels/111/222/333") == ("111", "222", "333")
    assert parse_link("https://canary.discordapp.com/channels/111/222/333/") == (
        "111",
        "222",
        "333",
    )
    # 旧版 /threads/{id} 兼容格式
    assert parse_link("https://discord.com/channels/111/222/threads/444/") == (
        "111",
        "444",
        None,
    )
    # 无协议头与纯数字 ID
    assert parse_link("discord.com/channels/10/20") == ("10", "20", None)
    assert parse_link("  987654321012345678  ") == (None, "987654321012345678", None)

    # 非法输入
    assert parse_link("") == (None, None, None)
    assert parse_link("   ") == (None, None, None)
    assert parse_link("https://example.com/channels/111/222") == (None, None, None)
    assert parse_link("https://discord.com/invite/abcdef") == (None, None, None)
    assert parse_link("not-a-id") == (None, None, None)

    # 频道类型映射 (12.2)
    assert map_channel_type(0) == "channel"
    assert map_channel_type(5) == "channel"
    assert map_channel_type(10) == "thread"
    assert map_channel_type(11) == "thread"
    assert map_channel_type(12) == "thread"
    assert map_channel_type(15) == "forum"
    assert map_channel_type(16) == "forum"
    assert map_channel_type(2) is None
    assert map_channel_type(4) is None


def test_extract_media_attachments_embeds_and_snapshots() -> None:
    msg = {
        "id": "10001",
        "timestamp": "2025-05-01T10:00:00.000000+00:00",
        "content": "外层正文",
        "attachments": [
            {
                "id": "2001",
                "filename": "SPOILER_cat.png",
                "content_type": "image/png",
                "size": 1024,
                "url": "https://cdn.discordapp.com/attachments/1/2001/SPOILER_cat.png",
            },
            {
                # 无 content_type，靠扩展名识别；flags (1<<3) 标记剧透
                "id": "2002",
                "filename": "dog.webp",
                "size": 2048,
                "flags": 1 << 3,
                "url": "https://cdn.discordapp.com/attachments/1/2002/dog.webp?ex=1",
            },
            {
                # 超过 30MB 跳过
                "id": "2003",
                "filename": "huge.png",
                "content_type": "image/png",
                "size": 31 * 1024 * 1024,
                "url": "https://cdn.discordapp.com/attachments/1/2003/huge.png",
            },
            {
                # 视频跳过
                "id": "2004",
                "filename": "clip.mp4",
                "content_type": "video/mp4",
                "size": 1024,
                "url": "https://cdn.discordapp.com/attachments/1/2004/clip.mp4",
            },
        ],
        "embeds": [
            {"type": "gifv", "url": "https://tenor.com/view/123"},
            {"type": "image", "thumbnail": {"url": "https://images.example.com/e1.jpg"}},
            {"type": "rich", "image": {"url": "https://images.example.com/e2.png"}},
        ],
        "message_snapshots": [
            {
                "message": {
                    "content": "转发正文",
                    "attachments": [
                        {
                            "id": "2005",
                            "filename": "fwd.jpg",
                            "content_type": "image/jpeg",
                            "size": 512,
                            "url": "https://cdn.discordapp.com/attachments/1/2005/fwd.jpg",
                        }
                    ],
                    "embeds": [
                        {"type": "image", "url": "https://images.example.com/e3.gif"}
                    ],
                }
            }
        ],
    }

    extracted = extract_message_media(msg)
    assert extracted.message_id == "10001"
    assert extracted.message_text == "外层正文\n转发正文"
    assert extracted.skipped_oversize == 1
    ids = [it.discord_item_id for it in extracted.items]
    assert ids == [
        "2001",
        "2002",
        "embed:10001:1",
        "embed:10001:2",
        "2005",
        "embed:10001:3",
    ]
    assert extracted.items[0].is_spoiler is True
    assert extracted.items[1].is_spoiler is True
    assert extracted.items[4].is_spoiler is False


@pytest.mark.anyio
async def test_multi_image_grouping_switch_on_and_off(db) -> None:
    save_settings({"DISCORD_BOT_TOKEN": "test-bot-token"})
    img1 = _make_png((200, 10, 10))
    img2 = _make_png((10, 200, 10))
    img3 = _make_png((10, 10, 200))
    img4 = _make_png((200, 200, 10))
    img5 = _make_png((10, 200, 200))

    with session_scope() as s:
        src_merge = MemeSource(
            channel_id="5001",
            guild_id="100",
            kind="channel",
            name="merged-chan",
            enabled=True,
            merge_message_images=True,
            is_nsfw=False,
        )
        src_split = MemeSource(
            channel_id="5002",
            guild_id="100",
            kind="channel",
            name="split-chan",
            enabled=True,
            merge_message_images=False,
            is_nsfw=True,
        )
        s.add_all([src_merge, src_split])
        s.flush()
        merge_id, split_id = src_merge.id, src_split.id

    with respx.mock(assert_all_called=True) as router:
        router.get("https://discord.com/api/v10/channels/5001/messages").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "id": "9001",
                        "timestamp": "2025-06-01T08:00:00Z",
                        "content": "三连图",
                        "attachments": [
                            {
                                "id": "a1",
                                "filename": "1.png",
                                "content_type": "image/png",
                                "size": len(img1),
                                "url": "https://cdn.discordapp.com/att/a1.png",
                            },
                            {
                                "id": "a2",
                                "filename": "2.png",
                                "content_type": "image/png",
                                "size": len(img2),
                                "url": "https://cdn.discordapp.com/att/a2.png",
                            },
                            {
                                "id": "a3",
                                "filename": "3.png",
                                "content_type": "image/png",
                                "size": len(img3),
                                "url": "https://cdn.discordapp.com/att/a3.png",
                            },
                        ],
                    }
                ],
            )
        )
        router.get("https://discord.com/api/v10/channels/5002/messages").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "id": "9002",
                        "timestamp": "2025-06-01T09:00:00Z",
                        "content": "两张独立图",
                        "attachments": [
                            {
                                "id": "b1",
                                "filename": "4.png",
                                "content_type": "image/png",
                                "size": len(img4),
                                "url": "https://cdn.discordapp.com/att/b1.png",
                            },
                            {
                                "id": "b2",
                                "filename": "SPOILER_5.png",
                                "content_type": "image/png",
                                "size": len(img5),
                                "url": "https://cdn.discordapp.com/att/b2.png",
                            },
                        ],
                    }
                ],
            )
        )
        router.get("https://cdn.discordapp.com/att/a1.png").mock(
            return_value=httpx.Response(200, content=img1)
        )
        router.get("https://cdn.discordapp.com/att/a2.png").mock(
            return_value=httpx.Response(200, content=img2)
        )
        router.get("https://cdn.discordapp.com/att/a3.png").mock(
            return_value=httpx.Response(200, content=img3)
        )
        router.get("https://cdn.discordapp.com/att/b1.png").mock(
            return_value=httpx.Response(200, content=img4)
        )
        router.get("https://cdn.discordapp.com/att/b2.png").mock(
            return_value=httpx.Response(200, content=img5)
        )

        summary = await sync_all()
        assert summary["created"] == 3
        assert summary["errors"] == 0

    with session_scope() as s:
        merged_memes = s.scalars(
            select(Meme).where(Meme.source_id == merge_id)
        ).all()
        assert len(merged_memes) == 1
        assert len(merged_memes[0].assets) == 3
        assert [a.discord_item_id for a in merged_memes[0].assets] == ["a1", "a2", "a3"]
        assert [a.sort_order for a in merged_memes[0].assets] == [0, 1, 2]
        assert merged_memes[0].is_nsfw is False
        assert merged_memes[0].discord_url == "https://discord.com/channels/100/5001/9001"

        split_memes = s.scalars(
            select(Meme).where(Meme.source_id == split_id).order_by(Meme.id.asc())
        ).all()
        assert len(split_memes) == 2
        assert len(split_memes[0].assets) == 1
        assert len(split_memes[1].assets) == 1
        assert split_memes[0].is_nsfw is True
        assert split_memes[0].is_spoiler is False
        assert split_memes[1].is_spoiler is True


@pytest.mark.anyio
async def test_partial_existing_images_filtered_before_ingest(db) -> None:
    """部分图片已存在（L0 资产 / 墓碑 / L1 sha256）时剔除后入库剩余图片（T-04）。"""
    save_settings({"DISCORD_BOT_TOKEN": "test-bot-token"})
    img_existing_l0 = _make_png((11, 22, 33))
    img_tombstone = _make_png((44, 55, 66))
    img_existing_l1 = _make_png((77, 88, 99))
    img_new_a = _make_png((123, 45, 67))
    img_new_b = _make_png((89, 101, 112))

    # 先通过 ingest 入库一张 L0 已知图与一张 L1 已知图（无 discord_item_id）
    from app.services.ingest import IngestImage, IngestMeta, ingest_meme

    res_l0 = await ingest_meme(
        [
            IngestImage(
                data=img_existing_l0,
                discord_item_id="att_exist_l0",
                discord_message_id="1000",
            )
        ],
        IngestMeta(
            source_type="discord",
            manual=False,
            discord_message_id="1000",
        ),
    )
    assert res_l0.kind == "created"

    res_l1 = await ingest_meme(
        [IngestImage(data=img_existing_l1)],
        IngestMeta(source_type="upload", manual=True),
    )
    assert res_l1.kind == "created"

    with session_scope() as s:
        s.add(Tombstone(discord_item_id="att_tomb", sha256="deadbeef", meme_title="已删"))
        src = MemeSource(
            channel_id="6001",
            guild_id="100",
            kind="channel",
            name="filter-chan",
            enabled=True,
            merge_message_images=True,
            is_nsfw=False,
        )
        s.add(src)
        s.flush()
        src_id = src.id

    with respx.mock(assert_all_called=False) as router:
        router.get("https://discord.com/api/v10/channels/6001/messages").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "id": "2000",
                        "timestamp": "2025-06-02T10:00:00Z",
                        "content": "五张混合消息",
                        "attachments": [
                            {
                                "id": "att_exist_l0",
                                "filename": "l0.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/l0.png",
                            },
                            {
                                "id": "att_tomb",
                                "filename": "tomb.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/tomb.png",
                            },
                            {
                                "id": "att_exist_l1_new_id",
                                "filename": "l1.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/l1.png",
                            },
                            {
                                "id": "att_new_a",
                                "filename": "new_a.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/new_a.png",
                            },
                            {
                                "id": "att_new_b",
                                "filename": "new_b.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/new_b.png",
                            },
                        ],
                    }
                ],
            )
        )
        route_l0 = router.get("https://cdn.discordapp.com/att/l0.png").mock(
            return_value=httpx.Response(200, content=img_existing_l0)
        )
        route_tomb = router.get("https://cdn.discordapp.com/att/tomb.png").mock(
            return_value=httpx.Response(200, content=img_tombstone)
        )
        router.get("https://cdn.discordapp.com/att/l1.png").mock(
            return_value=httpx.Response(200, content=img_existing_l1)
        )
        router.get("https://cdn.discordapp.com/att/new_a.png").mock(
            return_value=httpx.Response(200, content=img_new_a)
        )
        router.get("https://cdn.discordapp.com/att/new_b.png").mock(
            return_value=httpx.Response(200, content=img_new_b)
        )

        summary = await sync_source(src_id)
        assert summary["created"] == 1
        # L0 与墓碑在下载前就被剔除，绝不发起下载请求
        assert route_l0.call_count == 0
        assert route_tomb.call_count == 0

    with session_scope() as s:
        memes = s.scalars(select(Meme).where(Meme.source_id == src_id)).all()
        assert len(memes) == 1
        # L0、墓碑、L1 三张被剔除后，剩余 new_a 与 new_b 合并为 2 张的多图梗图
        assert [a.discord_item_id for a in memes[0].assets] == ["att_new_a", "att_new_b"]


@pytest.mark.anyio
async def test_forum_child_inheritance_and_override(db) -> None:
    """Forum 父子来源自动枚举、设置继承与子来源显式覆盖（12.3 / T-04）。"""
    save_settings({"DISCORD_BOT_TOKEN": "test-bot-token"})
    img_t1_a = _make_png((10, 20, 30))
    img_t1_b = _make_png((20, 30, 40))
    img_t2_a = _make_png((30, 40, 50))
    img_t2_b = _make_png((40, 50, 60))

    with session_scope() as s:
        forum = MemeSource(
            channel_id="7000",
            guild_id="200",
            kind="forum",
            name="梗图论坛",
            enabled=True,
            merge_message_images=True,
            is_nsfw=True,
        )
        s.add(forum)
        s.flush()
        # 预先创建一个覆盖了设置（不合并、非 NSFW）的子帖 7002，以及一个禁用的子帖 7003
        child_override = MemeSource(
            parent_source_id=forum.id,
            channel_id="7002",
            guild_id="200",
            kind="thread",
            name="独立拆分子帖",
            enabled=True,
            merge_message_images=False,
            is_nsfw=False,
        )
        child_disabled = MemeSource(
            parent_source_id=forum.id,
            channel_id="7003",
            guild_id="200",
            kind="thread",
            name="禁用子帖",
            enabled=False,
            merge_message_images=None,
            is_nsfw=None,
        )
        s.add_all([child_override, child_disabled])
        s.flush()
        forum_id = forum.id

    with respx.mock(assert_all_called=False) as router:
        # active threads 返回属于该 forum 的 7001 和属于其他频道的 9999
        router.get("https://discord.com/api/v10/guilds/200/threads/active").mock(
            return_value=httpx.Response(
                200,
                json={
                    "threads": [
                        {"id": "7001", "parent_id": "7000", "guild_id": "200", "name": "继承子帖"},
                        {"id": "9999", "parent_id": "8888", "guild_id": "200", "name": "其他论坛帖"},
                    ]
                },
            )
        )
        # archived threads 分两页返回 7002 与 7003
        def _archived_handler(request: httpx.Request) -> httpx.Response:
            if "before" not in request.url.params:
                return httpx.Response(
                    200,
                    json={
                        "threads": [
                            {
                                "id": "7002",
                                "parent_id": "7000",
                                "name": "独立拆分子帖",
                                "thread_metadata": {"archive_timestamp": "2025-05-02T00:00:00Z"},
                            }
                        ],
                        "has_more": True,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "threads": [
                        {
                            "id": "7003",
                            "parent_id": "7000",
                            "name": "禁用子帖",
                            "thread_metadata": {"archive_timestamp": "2025-05-01T00:00:00Z"},
                        }
                    ],
                    "has_more": False,
                },
            )

        router.get("https://discord.com/api/v10/channels/7000/threads/archived/public").mock(
            side_effect=_archived_handler
        )

        # 7001 继承父 Forum (merge=True, is_nsfw=True) -> 2 张图合并为 1 条 NSFW 梗图
        router.get("https://discord.com/api/v10/channels/7001/messages").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "id": "8101",
                        "timestamp": "2025-06-03T01:00:00Z",
                        "content": "",
                        "attachments": [
                            {
                                "id": "f1",
                                "filename": "1.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/f1.png",
                            },
                            {
                                "id": "f2",
                                "filename": "2.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/f2.png",
                            },
                        ],
                    }
                ],
            )
        )
        # 7002 覆盖父 Forum (merge=False, is_nsfw=False) -> 2 张图拆成 2 条非 NSFW 梗图
        router.get("https://discord.com/api/v10/channels/7002/messages").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "id": "8201",
                        "timestamp": "2025-06-03T02:00:00Z",
                        "content": "",
                        "attachments": [
                            {
                                "id": "f3",
                                "filename": "3.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/f3.png",
                            },
                            {
                                "id": "f4",
                                "filename": "4.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/f4.png",
                            },
                        ],
                    }
                ],
            )
        )
        route_disabled = router.get("https://discord.com/api/v10/channels/7003/messages").mock(
            return_value=httpx.Response(200, json=[])
        )
        router.get("https://cdn.discordapp.com/att/f1.png").mock(
            return_value=httpx.Response(200, content=img_t1_a)
        )
        router.get("https://cdn.discordapp.com/att/f2.png").mock(
            return_value=httpx.Response(200, content=img_t1_b)
        )
        router.get("https://cdn.discordapp.com/att/f3.png").mock(
            return_value=httpx.Response(200, content=img_t2_a)
        )
        router.get("https://cdn.discordapp.com/att/f4.png").mock(
            return_value=httpx.Response(200, content=img_t2_b)
        )

        summary = await sync_all()
        assert summary["created"] == 3
        assert route_disabled.call_count == 0

    with session_scope() as s:
        forum_obj = s.get(MemeSource, forum_id)
        assert forum_obj is not None
        assert forum_obj.last_message_id is None  # 父 Forum 不用游标

        c7001 = s.scalar(select(MemeSource).where(MemeSource.channel_id == "7001"))
        assert c7001 is not None
        assert c7001.parent_source_id == forum_id
        assert c7001.enabled is None
        assert c7001.merge_message_images is None
        assert c7001.is_nsfw is None
        assert resolve_effective_settings(c7001, forum_obj) == {
            "enabled": True,
            "merge_message_images": True,
            "is_nsfw": True,
        }
        assert c7001.last_message_id == "8101"

        memes_7001 = s.scalars(select(Meme).where(Meme.source_id == c7001.id)).all()
        assert len(memes_7001) == 1
        assert len(memes_7001[0].assets) == 2
        assert memes_7001[0].is_nsfw is True

        c7002 = s.scalar(select(MemeSource).where(MemeSource.channel_id == "7002"))
        assert c7002 is not None
        memes_7002 = s.scalars(select(Meme).where(Meme.source_id == c7002.id)).all()
        assert len(memes_7002) == 2
        assert all(m.is_nsfw is False for m in memes_7002)


@pytest.mark.anyio
async def test_preview_sources_connection_and_single_message_import(db) -> None:
    """测试 12.2 预检、12.8 连接测试与 12.7 单条消息导入。"""
    save_settings({"DISCORD_BOT_TOKEN": "test-bot-token"})
    img_a = _make_png((90, 80, 70))
    img_b = _make_png((60, 50, 40))

    with session_scope() as s:
        existing_src = MemeSource(
            channel_id="3001",
            guild_id="100",
            kind="channel",
            name="已存在频道",
            enabled=True,
            merge_message_images=False,
            is_nsfw=False,
        )
        s.add(existing_src)
        s.flush()
        existing_src_id = existing_src.id

    with respx.mock(assert_all_called=False) as router:
        # 12.8 连接测试（未开启 Message Content Intent）
        router.get("https://discord.com/api/v10/users/@me").mock(
            return_value=httpx.Response(
                200,
                json={"id": "999", "username": "MemeBot", "discriminator": "0"},
            )
        )
        router.get("https://discord.com/api/v10/applications/@me").mock(
            return_value=httpx.Response(200, json={"id": "999", "flags": 0})
        )
        conn = await discord_client.test_connection()
        assert conn["ok"] is True
        assert conn["bot_name"] == "MemeBot"
        assert conn["message_content_intent"] is False
        assert "MESSAGE CONTENT INTENT" in conn["warning"]

        # 12.2 预检各状态：ok(子帖继承父频道 NSFW)、exists、invalid、forbidden、message
        router.get("https://discord.com/api/v10/channels/3002").mock(
            return_value=httpx.Response(
                200,
                json={"id": "3002", "guild_id": "100", "type": 11, "parent_id": "3000", "name": "NSFW子帖"},
            )
        )
        router.get("https://discord.com/api/v10/channels/3000").mock(
            return_value=httpx.Response(
                200,
                json={"id": "3000", "guild_id": "100", "type": 0, "nsfw": True, "name": "父频道"},
            )
        )
        router.get("https://discord.com/api/v10/channels/3003").mock(
            return_value=httpx.Response(403, json={"message": "Missing Access"})
        )
        router.get("https://discord.com/api/v10/channels/3001").mock(
            return_value=httpx.Response(
                200,
                json={"id": "3001", "guild_id": "100", "type": 0, "nsfw": False, "name": "已存在频道"},
            )
        )

        preview = await preview_sources(
            "\n".join(
                [
                    "https://discord.com/channels/100/3002",
                    "https://discord.com/channels/100/3001",
                    "bad-link",
                    "https://discord.com/channels/100/3003",
                    "https://discord.com/channels/100/3001/77777",
                ]
            )
        )
        assert [p["status"] for p in preview] == [
            "ok",
            "exists",
            "invalid",
            "forbidden",
            "message",
        ]
        assert preview[0]["kind"] == "thread"
        assert preview[0]["is_nsfw"] is True
        assert preview[4]["channel_exists"] is True
        assert preview[4]["message_id"] == "77777"

        # 12.7 单条消息手动导入（自动关联已有来源 source_id）
        router.get("https://discord.com/api/v10/channels/3001/messages/77777").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "77777",
                    "timestamp": "2025-06-04T12:00:00Z",
                    "content": "手动导入消息",
                    "attachments": [
                        {
                            "id": "m1",
                            "filename": "a.png",
                            "content_type": "image/png",
                            "size": 100,
                            "url": "https://cdn.discordapp.com/att/m1.png",
                        },
                        {
                            "id": "m2",
                            "filename": "b.png",
                            "content_type": "image/png",
                            "size": 100,
                            "url": "https://cdn.discordapp.com/att/m2.png",
                        },
                    ],
                },
            )
        )
        router.get("https://cdn.discordapp.com/att/m1.png").mock(
            return_value=httpx.Response(200, content=img_a)
        )
        router.get("https://cdn.discordapp.com/att/m2.png").mock(
            return_value=httpx.Response(200, content=img_b)
        )

        imp_res = await import_message(
            "https://discord.com/channels/100/3001/77777",
            merge=True,
            tags=["#手动标签"],
        )
        assert len(imp_res) == 1
        assert imp_res[0]["kind"] == "created"
        created_id = imp_res[0]["meme_id"]

    with session_scope() as s:
        m = s.get(Meme, created_id)
        assert m is not None
        assert m.source_id == existing_src_id
        assert len(m.assets) == 2
        assert "手动标签" in m.tags


@pytest.mark.anyio
async def test_unknown_source_resolution_rescan_and_manual_tombstone_unblock(db) -> None:
    """测试迁移导入的 unknown 来源首次同步自动补全类型、rescan 重置子游标、手动单消息导入解除墓碑。"""
    import hashlib

    save_settings({"DISCORD_BOT_TOKEN": "test-bot-token"})
    img_forum = _make_png((135, 145, 155))
    img_tomb = _make_png((165, 175, 185))
    sha_tomb = hashlib.sha256(img_tomb).hexdigest()

    with session_scope() as s:
        # 模拟 9.2 第 4 步从 memes.txt 导入的 unknown 来源（实际是 Forum type=15）
        unknown_forum = MemeSource(
            channel_id="4100",
            guild_id=None,
            kind="unknown",
            name="",
            enabled=True,
            merge_message_images=False,
            is_nsfw=None,
        )
        s.add(unknown_forum)
        s.add(
            Tombstone(
                discord_item_id="tomb_msg_att",
                sha256=sha_tomb,
                meme_title="曾删除的图",
            )
        )
        s.flush()
        forum_src_id = unknown_forum.id

    with respx.mock(assert_all_called=False) as router:
        router.get("https://discord.com/api/v10/channels/4100").mock(
            return_value=httpx.Response(
                200,
                json={"id": "4100", "guild_id": "500", "type": 15, "name": "迁移论坛", "nsfw": False},
            )
        )
        router.get("https://discord.com/api/v10/guilds/500/threads/active").mock(
            return_value=httpx.Response(
                200,
                json={"threads": [{"id": "4101", "parent_id": "4100", "guild_id": "500", "name": "帖子1"}]},
            )
        )
        router.get("https://discord.com/api/v10/channels/4100/threads/archived/public").mock(
            return_value=httpx.Response(200, json={"threads": [], "has_more": False})
        )

        observed_after: list[str] = []

        def _thread_msgs(req: httpx.Request) -> httpx.Response:
            observed_after.append(req.url.params.get("after", ""))
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "6101",
                        "timestamp": "2025-06-05T00:00:00Z",
                        "content": "",
                        "attachments": [
                            {
                                "id": "uf1",
                                "filename": "uf1.png",
                                "content_type": "image/png",
                                "size": 100,
                                "url": "https://cdn.discordapp.com/att/uf1.png",
                            }
                        ],
                    }
                ],
            )

        router.get("https://discord.com/api/v10/channels/4101/messages").mock(
            side_effect=_thread_msgs
        )
        router.get("https://cdn.discordapp.com/att/uf1.png").mock(
            return_value=httpx.Response(200, content=img_forum)
        )

        await sync_all()
        # rescan 父 Forum 应将子来源游标重置为 0 重新扫描
        await rescan(forum_src_id)
        assert observed_after == ["0", "0"]

        # 手动导入含墓碑图片的单条消息（merge=False）-> 自动解除墓碑并入库
        router.get("https://discord.com/api/v10/channels/4101/messages/88888").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "88888",
                    "timestamp": "2025-06-05T01:00:00Z",
                    "content": "恢复墓碑图",
                    "attachments": [
                        {
                            "id": "tomb_msg_att",
                            "filename": "restore.png",
                            "content_type": "image/png",
                            "size": 100,
                            "url": "https://cdn.discordapp.com/att/restore.png",
                        }
                    ],
                },
            )
        )
        router.get("https://cdn.discordapp.com/att/restore.png").mock(
            return_value=httpx.Response(200, content=img_tomb)
        )

        restore_res = await import_message(
            "https://discord.com/channels/500/4101/88888",
            merge=False,
        )
        assert len(restore_res) == 1
        assert restore_res[0]["kind"] == "created"
        assert restore_res[0]["unblocked"] is True

    with session_scope() as s:
        f_obj = s.get(MemeSource, forum_src_id)
        assert f_obj is not None
        assert f_obj.kind == "forum"
        assert f_obj.name == "迁移论坛"
        assert f_obj.guild_id == "500"
        remaining_tombs = s.scalars(select(Tombstone)).all()
        assert remaining_tombs == []
