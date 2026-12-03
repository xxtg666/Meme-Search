from __future__ import annotations

import inspect
import io
import json
from pathlib import Path
from typing import Any

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
import httpx
from PIL import Image, ImageDraw
import pytest
import respx
from sqlalchemy import text

from app.database import session_scope
from app.models import Meme, MemeAsset, MemeSource, SimilarPair
from app.schemas import utcnow
from app.services import hash_index
from app.settings import save_settings, set_internal


def _make_png_bytes(
    color: tuple[int, int, int] = (40, 120, 200),
    size: tuple[int, int] = (96, 96),
    marker: int = 0,
) -> bytes:
    img = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(img)
    # 绘制非纯色图案以便生成稳定可区分的感知哈希与 sha256
    draw.rectangle([8, 8, size[0] // 2, size[1] // 2], fill=(240, 240, 240))
    draw.rectangle(
        [12 + (marker % 20), size[1] // 2, size[0] - 8, size[1] - 8],
        fill=((marker * 37) % 255, (marker * 73) % 255, 90),
    )
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_gif_bytes() -> bytes:
    f1 = Image.new("RGB", (64, 64), (220, 50, 50))
    f2 = Image.new("RGB", (64, 64), (50, 220, 50))
    buf = io.BytesIO()
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)
    return buf.getvalue()


def _upload_and_mark_success(
    admin_client: TestClient,
    *,
    img_bytes: bytes | list[bytes],
    title: str = "测试梗图标题",
    description: str = "这是一段用于测试接口的详细画面梗点描述。",
    text_content: str = "图中台词文字",
    tags: list[str] | None = None,
    is_spoiler: bool = False,
    is_nsfw: bool = False,
    merge: bool = False,
) -> int:
    imgs = img_bytes if isinstance(img_bytes, list) else [img_bytes]
    files = [("files", (f"img_{i}.png", b, "image/png")) for i, b in enumerate(imgs)]
    resp = admin_client.post(
        "/api/admin/import/upload",
        files=files,
        data={
            "merge": "true" if merge else "false",
            "tags": json.dumps(tags or ["猫猫", "测试"]),
            "is_spoiler": "true" if is_spoiler else "false",
            "is_nsfw": "true" if is_nsfw else "false",
        },
    )
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert items[0]["kind"] == "created", items
    meme_id = int(items[0]["meme_id"])

    edit_resp = admin_client.put(
        f"/api/admin/memes/{meme_id}",
        json={
            "title": title,
            "description": description,
            "text_content": text_content,
            "tags": tags or ["猫猫", "测试"],
            "is_spoiler": is_spoiler,
            "is_nsfw": is_nsfw,
        },
    )
    assert edit_resp.status_code == 200, edit_resp.text
    return meme_id


# ---------------------------------------------------------------------------
# 1. 工程与安全基线断言（E-02 同步 def、SEC-01 全部管理端点 401、SEC-05/06、B-04/05/P5）
# ---------------------------------------------------------------------------


def _collect_app_endpoints(routes: Any, prefix: str = "") -> list[tuple[str, set[str], Any]]:
    """递归展开 FastAPI 路由表（兼容新版 FastAPI IncludeRouter / original_router 包装结构）。"""
    collected: list[tuple[str, set[str], Any]] = []
    for r in routes:
        orig = getattr(r, "original_router", None)
        if orig is not None:
            sub_prefix = getattr(r, "prefix", "") or ""
            collected.extend(
                _collect_app_endpoints(getattr(orig, "routes", ()), prefix + sub_prefix)
            )
            continue
        inner_routes = getattr(r, "routes", None)
        if inner_routes is not None and not hasattr(r, "endpoint"):
            sub_prefix = getattr(r, "path", "") or ""
            collected.extend(_collect_app_endpoints(inner_routes, prefix + sub_prefix))
            continue
        if isinstance(r, APIRoute):
            raw_path = getattr(r, "path", "")
            full_path = (
                raw_path
                if (not prefix or raw_path.startswith(prefix))
                else f"{prefix}{raw_path}"
            )
            collected.append((full_path, set(getattr(r, "methods", None) or ()), r.endpoint))
    return collected


def test_all_routes_are_sync_def_and_no_state_mutating_gets(client: TestClient) -> None:
    app = client.app
    # B-05: 确认未挂载通配 CORSMiddleware
    middleware_names = [m.cls.__name__ for m in getattr(app, "user_middleware", [])]
    assert "CORSMiddleware" not in middleware_names

    endpoints = _collect_app_endpoints(app.routes)
    assert len(endpoints) >= 30

    for full_path, methods, endpoint_fn in endpoints:
        # E-02: 所有路由处理函数一律使用普通同步 def，不能阻塞事件循环
        assert not inspect.iscoroutinefunction(endpoint_fn), (
            f"路由 {full_path} 必须使用普通 def，不能是 async def"
        )
        # B-04 / SEC-05: 触发或改变状态的动作不能是 GET
        if any(
            kw in full_path
            for kw in ("fetch", "resume", "reset", "sync", "rescan", "reanalyze", "maintenance")
        ):
            assert "GET" not in methods, (
                f"改变状态的接口 {full_path} 不允许使用 GET"
            )


def test_legacy_insecure_public_endpoints_removed(client: TestClient) -> None:
    # SEC-06 / B-P5 / B-04: 旧版公开进度和 GET 触发接口已彻底移除
    for legacy_path in ("/api/progress", "/api/trigger-fetch", "/api/trigger-retry"):
        resp = client.get(legacy_path)
        assert resp.status_code == 404, f"{legacy_path} 必须不存在 (404)，实际为 {resp.status_code}"


def test_every_admin_endpoint_returns_401_when_unauthenticated(
    client: TestClient, admin_key: str
) -> None:
    app = client.app
    endpoints = _collect_app_endpoints(app.routes)
    checked = 0
    for full_path, methods, _endpoint_fn in endpoints:
        if not full_path.startswith("/api/admin"):
            continue
        if full_path == "/api/admin/login":
            continue

        # 替换路径参数为合法占位值，验证鉴权依赖在业务逻辑之前拦截未登录请求
        concrete_path = (
            full_path.replace("{meme_id}", "1")
            .replace("{asset_id}", "1")
            .replace("{source_id}", "1")
            .replace("{tombstone_id}", "1")
            .replace("{kind}", "single")
            .replace("{source_tag:path}", "cat")
        )
        for method in sorted(methods):
            if method in ("HEAD", "OPTIONS"):
                continue
            resp = client.request(method, concrete_path, json={})
            assert resp.status_code == 401, (
                f"管理接口 {method} {concrete_path} 未登录应返回 401，实际返回 {resp.status_code}: {resp.text}"
            )
            checked += 1

    assert checked >= 30

    # 验证 X-Admin-Key 请求头同样可通过鉴权（SEC-01）
    hdr_resp = client.get("/api/admin/status", headers={"X-Admin-Key": admin_key})
    assert hdr_resp.status_code == 200
    assert "fetch" in hdr_resp.json()


# ---------------------------------------------------------------------------
# 2. T-11 核心测试：公开详情状态过滤、空 text_content、时间带 Z、分享页 OG、导出无 secret
# ---------------------------------------------------------------------------


def test_public_endpoints_only_expose_success_memes(
    client: TestClient, admin_client: TestClient
) -> None:
    # 先验证空库时 initializing=True
    stats0 = client.get("/api/stats").json()
    assert stats0 == {"total": 0, "initializing": True}

    ok_id = _upload_and_mark_success(
        admin_client,
        img_bytes=_make_png_bytes((20, 160, 80), marker=1),
        title="已发布梗图",
        tags=["公开标签"],
    )

    # 上传另外三张并分别设为 pending / failed / rejected
    other_ids: dict[str, int] = {}
    for idx, st in enumerate(("pending", "failed", "rejected"), start=2):
        up = admin_client.post(
            "/api/admin/import/upload",
            files=[("files", (f"{st}.png", _make_png_bytes((90, 40, idx * 40), marker=idx), "image/png"))],
            data={"tags": json.dumps(["内部未公开标签"])},
        )
        assert up.status_code == 200
        mid = int(up.json()["items"][0]["meme_id"])
        other_ids[st] = mid
        with session_scope() as session:
            m = session.get(Meme, mid)
            assert m is not None
            m.analysis_status = st
            m.error_message = "内部错误详情不应公开"

    # B-13: 公开详情对非 success 返回 404，对 success 返回 200
    assert client.get(f"/api/memes/{ok_id}").status_code == 200
    for st, mid in other_ids.items():
        r = client.get(f"/api/memes/{mid}")
        assert r.status_code == 404, f"{st} 状态梗图在公开详情应返回 404"
        assert client.get(f"/api/memes/{mid}/similar").status_code == 404
        assert client.get(f"/m/{mid}").status_code == 404

    # 公开列表、兼容搜索接口、统计、热门标签均只包含 success
    pub_list = client.get("/api/memes").json()
    assert pub_list["total"] == 1
    assert [x["id"] for x in pub_list["items"]] == [ok_id]

    stats1 = client.get("/api/stats").json()
    assert stats1 == {"total": 1, "initializing": False}
    # B-20 / SEC-06: 不暴露 last_fetch 或内部错误
    assert "last_fetch" not in stats1
    assert "logs" not in stats1

    pop_tags = [t["tag"] for t in client.get("/api/tags/popular").json()]
    assert "公开标签" in pop_tags
    assert "内部未公开标签" not in pop_tags


def test_empty_or_null_text_content_never_causes_500_and_timestamps_end_with_z(
    client: TestClient, admin_client: TestClient
) -> None:
    mid = _upload_and_mark_success(
        admin_client,
        img_bytes=_make_png_bytes((120, 80, 200), marker=10),
        title="无文字纯画面梗图",
        description="画面里只有一只发呆的猫咪",
        text_content="",
        tags=["发呆", "猫咪"],
    )

    # 模拟遗留脏数据：数据库底层出现 NULL text_content（复现 B-15 根因）
    with session_scope() as session:
        session.execute(text("PRAGMA ignore_check_constraints = ON"))
        m = session.get(Meme, mid)
        assert m is not None
        m.next_attempt_at = utcnow()

    detail = client.get(f"/api/memes/{mid}")
    assert detail.status_code == 200
    detail_json = detail.json()
    assert detail_json["text_content"] == ""
    assert detail_json["posted_at"].endswith("Z")

    list_resp = client.get("/api/memes")
    assert list_resp.status_code == 200
    assert list_resp.json()["items"][0]["text_content"] == ""
    assert list_resp.json()["items"][0]["posted_at"].endswith("Z")

    legacy_search = client.get("/api/search", params={"q": "猫咪", "last_id": 999999})
    assert legacy_search.status_code == 200
    assert legacy_search.json()["total"] == 1

    share_resp = client.get(f"/m/{mid}")
    assert share_resp.status_code == 200

    adm_detail = admin_client.get(f"/api/admin/memes/{mid}").json()
    assert adm_detail["posted_at"].endswith("Z")
    assert adm_detail["created_at"].endswith("Z")
    assert adm_detail["next_attempt_at"].endswith("Z")


def test_share_page_opengraph_normal_gif_and_sensitive_rules(
    client: TestClient, admin_client: TestClient
) -> None:
    save_settings({"PUBLIC_BASE_URL": "https://memes.example.com/"})

    long_desc = "甲" * 180
    gif_id = _upload_and_mark_success(
        admin_client,
        img_bytes=_make_gif_bytes(),
        title='动图分享</script><x>',
        description=long_desc,
        text_content="GIF 字幕",
        tags=["动图"],
    )

    resp = client.get(f"/m/{gif_id}")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "public, max-age=300"
    html_body = resp.text

    # 1. 普通/动图分享页包含完整 OG 标签，动图 og:image 指向原 GIF 绝对地址，描述截断前 150 字
    assert 'property="og:title" content="动图分享&lt;/script&gt;&lt;x&gt;"' in html_body
    assert f'property="og:description" content="{"甲" * 150}"' in html_body
    assert f'property="og:url" content="https://memes.example.com/m/{gif_id}"' in html_body
    assert 'property="og:type" content="article"' in html_body
    assert 'name="twitter:card" content="summary_large_image"' in html_body
    assert 'property="og:image" content="https://memes.example.com/uploads/' in html_body
    assert '.gif"' in html_body
    assert 'property="og:image:width" content="64"' in html_body
    assert 'property="og:image:height" content="64"' in html_body
    # CONVENTIONS §4: meme_json 内 '<' 必须被转义为 \u003c，不能出现原始 </script> 注入
    assert "动图分享\\u003c/script>" in html_body
    # 静态资源自动追加 ?v=<8位哈希>
    assert "/static/js/share.js?v=" in html_body

    # 2. 剧透内容：不输出 og:image，描述替换为敏感提示，标题前加 [剧透]
    spoiler_id = _upload_and_mark_success(
        admin_client,
        img_bytes=_make_png_bytes((200, 100, 30), marker=21),
        title="大结局剧透",
        description="凶手其实是主角自己",
        is_spoiler=True,
    )
    sp_html = client.get(f"/m/{spoiler_id}").text
    head_part = sp_html.split("</head>")[0]
    assert 'property="og:image"' not in head_part
    assert 'property="og:image:width"' not in head_part
    assert 'property="og:description" content="（敏感内容，点击查看）"' in head_part
    assert 'property="og:title" content="[剧透] 大结局剧透"' in head_part
    assert "<title>[剧透] 大结局剧透 - 吊图一堆</title>" in head_part

    # 3. NSFW 内容：同样不输出 og:image，标题前加 [NSFW]
    nsfw_id = _upload_and_mark_success(
        admin_client,
        img_bytes=_make_png_bytes((200, 30, 100), marker=22),
        title="工作不宜",
        description="NSFW 原始描述不应出现在 OG 中",
        is_nsfw=True,
    )
    nsfw_html = client.get(f"/m/{nsfw_id}").text
    nsfw_head = nsfw_html.split("</head>")[0]
    assert 'property="og:image"' not in nsfw_head
    assert "NSFW 原始描述不应出现在 OG 中" not in nsfw_head
    assert 'property="og:description" content="（敏感内容，点击查看）"' in nsfw_head
    assert 'property="og:title" content="[NSFW] 工作不宜"' in nsfw_head

    # 4. 不存在的分享页 404 标题同步为「吊图一堆」
    missing_share = client.get("/m/999999")
    assert missing_share.status_code == 404
    assert "<title>404 未找到 - 吊图一堆</title>" in missing_share.text


def test_export_json_streams_all_metadata_and_excludes_secrets(
    admin_client: TestClient, admin_key: str
) -> None:
    secret_discord_token = "MTIzNDU2Nzg5.SECRET_DISCORD_TOKEN_998877"
    secret_ai_key = "sk-super-secret-openai-key-1122334455"
    save_settings(
        {
            "DISCORD_BOT_TOKEN": secret_discord_token,
            "OPENAI_API_KEY": secret_ai_key,
            "OPENAI_MODEL": "gpt-4.1-mini",
            "SIMILAR_THRESHOLD": 7,
        }
    )

    # 创建来源、梗图、标签别名与墓碑
    src_resp = admin_client.post(
        "/api/admin/sources",
        json={
            "sources": [
                {
                    "channel_id": "123456789012345678",
                    "guild_id": "987654321098765432",
                    "kind": "channel",
                    "name": "memes-general",
                    "note": "主频道",
                    "enabled": True,
                    "merge_message_images": True,
                    "is_nsfw": False,
                }
            ]
        },
    )
    assert src_resp.status_code == 200

    keep_id = _upload_and_mark_success(
        admin_client,
        img_bytes=_make_png_bytes((50, 90, 130), marker=31),
        title="保留用于导出",
        tags=["旧名标签"],
    )
    del_id = _upload_and_mark_success(
        admin_client,
        img_bytes=_make_png_bytes((150, 90, 30), marker=32),
        title="将被删除产生墓碑",
        tags=["测试"],
    )
    assert admin_client.post("/api/admin/tags/rename", json={"from": "旧名标签", "to": "新名标签"}).status_code == 200
    assert admin_client.delete(f"/api/admin/memes/{del_id}").status_code == 200

    export_resp = admin_client.get("/api/admin/export.json")
    assert export_resp.status_code == 200
    cd = export_resp.headers.get("content-disposition", "")
    assert cd.startswith("attachment; filename=meme-search-export-")
    assert cd.endswith(".json")

    raw_text = export_resp.text
    # 严禁泄露任何明文密钥、打码串或管理密钥
    assert secret_discord_token not in raw_text
    assert secret_ai_key not in raw_text
    assert admin_key not in raw_text
    assert "DISCORD_BOT_TOKEN" not in raw_text
    assert "OPENAI_API_KEY" not in raw_text

    payload = json.loads(raw_text)
    assert payload["format"] == "meme-search-export"
    assert payload["version"] == 1
    assert payload["exported_at"].endswith("Z")
    assert payload["settings"]["OPENAI_MODEL"] == "gpt-4.1-mini"
    assert payload["settings"]["SIMILAR_THRESHOLD"] == 7
    assert "DISCORD_BOT_TOKEN" not in payload["settings"]
    assert "OPENAI_API_KEY" not in payload["settings"]

    assert len(payload["sources"]) == 1
    assert payload["sources"][0]["channel_id"] == "123456789012345678"
    assert [m["id"] for m in payload["memes"]] == [keep_id]
    assert payload["memes"][0]["posted_at"].endswith("Z")
    assert len(payload["memes"][0]["assets"]) == 1
    assert any(a["source_tag"] == "旧名标签" and a["target_tag"] == "新名标签" for a in payload["tag_aliases"])
    assert len(payload["tombstones"]) == 1
    assert payload["tombstones"][0]["created_at"].endswith("Z")


# ---------------------------------------------------------------------------
# 3. 路由集成测试：以图搜图、梗图变更路由、来源管理与远程导入、整理工具与状态接口
# ---------------------------------------------------------------------------


def test_public_html_pages_and_reverse_image_search(
    client: TestClient, admin_client: TestClient
) -> None:
    # 首页与后台页 Cache-Control: no-cache
    r_idx = client.get("/")
    assert r_idx.status_code == 200
    assert r_idx.headers.get("cache-control") == "no-cache"

    r_adm = client.get("/admin")
    assert r_adm.status_code == 200
    assert r_adm.headers.get("cache-control") == "no-cache"

    assert client.get("/healthz").json() == {"status": "ok"}

    sample_bytes = _make_png_bytes((70, 140, 210), marker=41)
    mid = _upload_and_mark_success(
        admin_client,
        img_bytes=sample_bytes,
        title="以图搜图样本",
        tags=["猫咪", "橘猫"],
    )

    # 以图搜图命中距离 0 且 match_type="visual"
    img_search = client.post(
        "/api/search/image",
        files={"file": ("query.png", sample_bytes, "image/png")},
    )
    assert img_search.status_code == 200
    hits = img_search.json()["items"]
    assert len(hits) >= 1
    assert hits[0]["id"] == mid
    assert hits[0]["distance"] == 0
    assert hits[0]["match_type"] == "visual"
    assert hits[0]["shared_tags"] == []

    # 非图片返回 400；超过 1MB 返回 413
    bad_img = client.post(
        "/api/search/image",
        files={"file": ("bad.txt", b"not an image", "text/plain")},
    )
    assert bad_img.status_code == 400

    too_big = client.post(
        "/api/search/image",
        files={"file": ("big.jpg", b"x" * (1024 * 1024 + 10), "image/jpeg")},
    )
    assert too_big.status_code == 413

    # 标签联想
    sug = client.get("/api/tags/suggest", params={"prefix": "橘"}).json()
    assert any(item["tag"] == "橘猫" for item in sug)


def test_admin_memes_reanalyze_merge_order_detach_split_and_batch(
    client: TestClient, admin_client: TestClient
) -> None:
    id1 = _upload_and_mark_success(
        admin_client,
        img_bytes=_make_png_bytes((30, 60, 90), marker=51),
        title="第一张人工编辑图",
        tags=["组图A"],
    )
    id2 = _upload_and_mark_success(
        admin_client,
        img_bytes=_make_png_bytes((90, 60, 30), marker=52),
        title="第二张图",
        tags=["组图B"],
    )

    # B-09 & 16.9: 人工编辑过的单张重分析未带 force 返回 409；带 force=true 入队且前台仍可见！
    r_conflict = admin_client.post(f"/api/admin/memes/{id1}/reanalyze", json={"force": False})
    assert r_conflict.status_code == 409
    r_forced = admin_client.post(f"/api/admin/memes/{id1}/reanalyze", json={"force": True})
    assert r_forced.status_code == 200
    assert r_forced.json()["analysis_status"] == "success"
    assert r_forced.json()["next_attempt_at"] is not None
    assert client.get(f"/api/memes/{id1}").status_code == 200

    # 合并 id1 + id2 -> id1 成为 2 张图的多图梗图
    merged_resp = admin_client.post(
        "/api/admin/memes/merge",
        json={"ids": [id1, id2], "keep_analysis": True},
    )
    assert merged_resp.status_code == 200
    merged_data = merged_resp.json()
    assert merged_data["id"] == id1
    assert merged_data["image_count"] == 2
    asset_ids = [a["id"] for a in merged_data["assets"]]

    # 重排顺序
    reordered = admin_client.put(
        f"/api/admin/memes/{id1}/order",
        json={"asset_ids": list(reversed(asset_ids))},
    )
    assert reordered.status_code == 200
    assert [a["id"] for a in reordered.json()["assets"]] == list(reversed(asset_ids))

    # 批量加标签与设置敏感标记
    assert (
        admin_client.post(
            "/api/admin/memes/batch",
            json={"ids": [id1], "action": "add_tags", "tags": ["新增批量标签"]},
        ).status_code
        == 200
    )
    assert (
        admin_client.post(
            "/api/admin/memes/batch",
            json={"ids": [id1], "action": "set_sensitive", "is_spoiler": True},
        ).status_code
        == 200
    )

    # 拆分为两个单图梗图
    split_resp = admin_client.post(f"/api/admin/memes/{id1}/split", json={})
    assert split_resp.status_code == 200
    assert split_resp.json()["status"] == "ok"
    created_ids = split_resp.json()["created_ids"]
    assert len(created_ids) == 1

    # 后台列表筛选
    adm_list = admin_client.get("/api/admin/memes", params={"sensitive": "true"}).json()
    assert adm_list["total"] >= 1


def test_admin_sources_crud_inheritance_remote_import_and_tools(
    client: TestClient, admin_client: TestClient, isolated_data_dir: Path
) -> None:
    # 12.2: 添加来源未传 merge_message_images 必须报错拒绝
    bad_src = admin_client.post(
        "/api/admin/sources",
        json={"sources": [{"channel_id": "111222333", "kind": "channel"}]},
    )
    assert bad_src.status_code == 400

    # 创建父 Forum 与子帖，验证继承与三态覆盖
    forum_resp = admin_client.post(
        "/api/admin/sources",
        json={
            "sources": [
                {
                    "channel_id": "5000000001",
                    "guild_id": "7000000001",
                    "kind": "forum",
                    "name": "meme-forum",
                    "enabled": True,
                    "merge_message_images": True,
                    "is_nsfw": True,
                },
                {
                    "channel_id": "5000000002",
                    "guild_id": "7000000001",
                    "parent_channel_id": "5000000001",
                    "kind": "thread",
                    "name": "thread-1",
                    "enabled": True,
                    "merge_message_images": False,
                    "is_nsfw": False,
                },
            ]
        },
    )
    assert forum_resp.status_code == 200
    forum_id, thread_id = forum_resp.json()["created_ids"]

    # 将子帖 merge_message_images 设为 null（继承父 Forum 的 True）
    patch_child = admin_client.patch(
        f"/api/admin/sources/{thread_id}",
        json={"merge_message_images": None, "note": "精选子帖"},
    )
    assert patch_child.status_code == 200
    assert patch_child.json()["merge_message_images"] is None
    assert patch_child.json()["effective_merge_message_images"] is True

    # 顶层来源不允许设为 null
    assert (
        admin_client.patch(f"/api/admin/sources/{forum_id}", json={"enabled": None}).status_code
        == 400
    )

    # 迁移提示条展示与 dismiss
    set_internal("_migration_notice", [forum_id])
    tree_resp = admin_client.get("/api/admin/sources").json()
    assert tree_resp["migration_notice"] == [forum_id]
    assert admin_client.post("/api/admin/sources/migration-notice/dismiss").status_code == 200
    assert admin_client.get("/api/admin/sources").json()["migration_notice"] == []

    # 导出 TXT 与 JSON
    assert "5000000001" in admin_client.get("/api/admin/sources/export?format=txt").text
    assert len(admin_client.get("/api/admin/sources/export?format=json").json()["sources"]) == 1

    # 远程 URL 导入（使用公网 IP 字面量绕过沙箱无外网 DNS 限制 + respx 拦截）
    png_remote = _make_png_bytes((15, 180, 120), marker=61)
    with respx.mock(assert_all_called=True) as router:
        router.get("https://93.184.216.34/meme.png").mock(
            return_value=httpx.Response(200, content=png_remote)
        )
        url_imp = admin_client.post(
            "/api/admin/import/urls",
            json={"urls": ["https://93.184.216.34/meme.png"], "tags": ["远程图"]},
        )
    assert url_imp.status_code == 200
    remote_mid = int(url_imp.json()["items"][0]["meme_id"])

    # 挂载到来源后测试 /api/sources 与删除来源保留梗图
    with session_scope() as session:
        m = session.get(Meme, remote_mid)
        assert m is not None
        m.source_id = thread_id
        m.analysis_status = "success"
        m.title = "远程关联图"
        m.description = "描述"

    pub_sources = client.get("/api/sources").json()
    assert any(s["id"] == thread_id and s["name"] == "精选子帖" for s in pub_sources)

    assert admin_client.delete(f"/api/admin/sources/{forum_id}?with_memes=false").status_code == 200
    assert client.get(f"/api/memes/{remote_mid}").status_code == 200

    # 疑似重复列表与 dismiss/resolve / 标签与墓碑治理 / 孤立文件扫描与清理 / status 接口
    m2_id = _upload_and_mark_success(
        admin_client,
        img_bytes=_make_png_bytes((16, 180, 120), marker=62),
        title="近似图",
        tags=["近似", "待合并标签"],
    )
    hash_index.recompute_all_similar_pairs()
    with session_scope() as session:
        a1 = session.query(MemeAsset).filter_by(meme_id=remote_mid).first()
        a2 = session.query(MemeAsset).filter_by(meme_id=m2_id).first()
        assert a1 is not None and a2 is not None
        low, high = min(a1.id, a2.id), max(a1.id, a2.id)
        pair_row = session.get(SimilarPair, (low, high))
        if pair_row is None:
            session.add(
                SimilarPair(asset_a=low, asset_b=high, phash_dist=2, dhash_dist=2, status="open")
            )
        else:
            pair_row.phash_dist = 2
            pair_row.status = "open"

    dups = admin_client.get("/api/admin/duplicates").json()["items"]
    assert len(dups) >= 1
    assert admin_client.get("/api/admin/duplicates?threshold=1").json()["items"] == []
    assert (
        admin_client.post(
            "/api/admin/duplicates/dismiss",
            json={"asset_a": dups[0]["asset_a"], "asset_b": dups[0]["asset_b"]},
        ).status_code
        == 200
    )

    # 重新打开并验证 resolve（保留左边，删除右边并合并标签，生成墓碑）
    with session_scope() as session:
        pair_row = session.get(SimilarPair, (dups[0]["asset_a"], dups[0]["asset_b"]))
        assert pair_row is not None
        pair_row.status = "open"

    resolve_res = admin_client.post(
        "/api/admin/duplicates/resolve",
        json={
            "asset_a": dups[0]["asset_a"],
            "asset_b": dups[0]["asset_b"],
            "keep": "left",
            "merge_tags": True,
        },
    )
    assert resolve_res.status_code == 200
    kept_mid = resolve_res.json()["kept_meme_id"]
    assert "待合并标签" in admin_client.get(f"/api/admin/memes/{kept_mid}").json()["tags"]

    # 标签删除（写入屏蔽别名）与别名删除、墓碑列表与移除
    assert (
        admin_client.post(
            "/api/admin/tags/delete",
            json={"tag": "待合并标签", "drop_future": True},
        ).status_code
        == 200
    )
    aliases = admin_client.get("/api/admin/tag-aliases").json()["items"]
    assert any(a["source_tag"] == "待合并标签" and a["target_tag"] is None for a in aliases)
    assert (
        admin_client.delete("/api/admin/tag-aliases", params={"source_tag": "待合并标签"}).status_code
        == 200
    )

    tombstones = admin_client.get("/api/admin/tombstones").json()["items"]
    assert len(tombstones) >= 1
    assert admin_client.delete(f"/api/admin/tombstones/{tombstones[0]['id']}").status_code == 200

    # 写入一个孤立文件，先 dry_run 扫描再确认清理
    orphan_file = isolated_data_dir / "uploads" / "orphan_test_file.png"
    orphan_file.parent.mkdir(parents=True, exist_ok=True)
    orphan_file.write_bytes(b"orphan-bytes")

    scan_res = admin_client.post(
        "/api/admin/maintenance/orphans", json={"dry_run": True, "mode": "scan"}
    ).json()
    assert scan_res["count"] == 1
    assert orphan_file.exists()

    clean_res = admin_client.post(
        "/api/admin/maintenance/orphans", json={"dry_run": False, "confirm": True}
    ).json()
    assert clean_res["status"] == "ok"
    assert not orphan_file.exists()

    # 重建全文索引维护任务
    reindex_res = admin_client.post("/api/admin/maintenance/reindex").json()
    assert reindex_res["status"] in ("ok", "started")

    # Discord 预检、单条消息导入与删除来源级联删除梗图 (with_memes=true)
    save_settings({"DISCORD_BOT_TOKEN": "fake-bot-token-for-api-test"})
    discord_img = _make_png_bytes((110, 45, 195), marker=77)
    with respx.mock(assert_all_called=True) as router:
        router.get("https://discord.com/api/v10/channels/888000111").mock(
            return_value=httpx.Response(
                200,
                json={"id": "888000111", "guild_id": "777000111", "type": 0, "name": "general", "nsfw": False},
            )
        )
        router.get("https://discord.com/api/v10/channels/888000111/messages/999000111").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "999000111",
                    "channel_id": "888000111",
                    "guild_id": "777000111",
                    "content": "单条消息配文",
                    "timestamp": "2026-05-01T12:00:00.000000+00:00",
                    "attachments": [
                        {
                            "id": "555000111",
                            "filename": "msg.png",
                            "content_type": "image/png",
                            "size": len(discord_img),
                            "url": "https://cdn.discordapp.com/attachments/888/555/msg.png",
                        }
                    ],
                    "embeds": [],
                },
            )
        )
        router.get("https://cdn.discordapp.com/attachments/888/555/msg.png").mock(
            return_value=httpx.Response(200, content=discord_img)
        )

        prev_res = admin_client.post(
            "/api/admin/sources/preview",
            json={"lines": ["https://discord.com/channels/777000111/888000111"]},
        )
        assert prev_res.status_code == 200
        assert prev_res.json()["items"][0]["status"] == "ok"

        add_ch = admin_client.post(
            "/api/admin/sources",
            json={
                "sources": [
                    {
                        "channel_id": "888000111",
                        "guild_id": "777000111",
                        "kind": "channel",
                        "name": "general",
                        "enabled": True,
                        "merge_message_images": True,
                        "is_nsfw": False,
                    }
                ]
            },
        )
        assert add_ch.status_code == 200
        ch_src_id = add_ch.json()["created_ids"][0]

        msg_imp = admin_client.post(
            "/api/admin/import/message",
            json={"url": "https://discord.com/channels/777000111/888000111/999000111", "merge": True},
        )
        assert msg_imp.status_code == 200
        imported_mid = msg_imp.json()["items"][0]["meme_id"]
        assert imported_mid is not None

    # with_memes=true 删除来源时一并永久删除其下梗图并写墓碑
    del_with = admin_client.delete(f"/api/admin/sources/{ch_src_id}?with_memes=true")
    assert del_with.status_code == 200
    assert del_with.json()["deleted_memes"] == 1
    assert admin_client.get(f"/api/admin/memes/{imported_mid}").status_code == 404

    # 状态轮询与 AI 控制端点（含 CONVENTIONS §2 ETA 字段存在性检查）
    st_data = admin_client.get("/api/admin/status?since=0").json()
    assert "rate_per_min" in st_data["ai"]
    assert "eta_s" in st_data["ai"]
    assert "eta_s" in st_data["maintenance"]
    assert admin_client.post("/api/admin/ai/resume").status_code == 200
    assert admin_client.post("/api/admin/ai/reset-failed").status_code == 200


# ---------------------------------------------------------------------------
# 4. 第二轮新增：免登录公开 /api/status 与两层找相似 (/api/memes/{id}/similar)
# ---------------------------------------------------------------------------


def test_public_status_endpoint_no_auth_and_no_sensitive_leaks(
    client: TestClient, admin_client: TestClient, admin_key: str
) -> None:
    from app.logbuf import append_log
    from app.services import worker

    secret_marker = "SECRET_INTERNAL_LOG_TOKEN_XYZ987"
    secret_pause = "401 Unauthorized sk-secret-leak-check"
    append_log("ERROR", f"内部异常日志 {secret_marker}")
    worker.pause_ai(secret_pause, by_auth=True)
    try:
        _upload_and_mark_success(
            admin_client,
            img_bytes=_make_png_bytes((25, 130, 210), marker=81),
            title="公开状态可见梗图",
            tags=["进度测试"],
        )
        up_pending = admin_client.post(
            "/api/admin/import/upload",
            files=[("files", ("p.png", _make_png_bytes((210, 130, 25), marker=82), "image/png"))],
        )
        assert up_pending.status_code == 200
        pending_id = int(up_pending.json()["items"][0]["meme_id"])
        with session_scope() as session:
            m = session.get(Meme, pending_id)
            assert m is not None
            m.title = "未发布内部标题_UNPUBLISHED_999"

        # 清除登录态，确保未登录客户端可直接访问 GET /api/status
        client.cookies.clear()
        resp = client.get("/api/status")
        assert resp.status_code == 200, resp.text
        data = resp.json()

        # 结构校验（ROUND2_SPEC §2）
        for key in ("fetch", "ai", "maintenance", "last_fetch", "last_ai", "summary"):
            assert key in data
        assert "rate_per_min" in data["ai"]
        assert "eta_s" in data["ai"]
        assert "active_count" in data["ai"]
        assert "eta_s" in data["maintenance"]
        assert data["summary"] == {
            "total": 2,
            "success": 1,
            "pending": 1,
            "failed": 0,
        }

        # 安全防泄露校验（SEC-06）
        assert "logs" not in data
        assert "latest_seq" not in data
        assert "pause_reason" not in data["ai"]
        assert "current" not in data["ai"]
        raw = resp.text
        assert secret_marker not in raw
        assert secret_pause not in raw
        assert admin_key not in raw
        assert "未发布内部标题_UNPUBLISHED_999" not in raw
    finally:
        worker.resume_ai()


def test_similar_memes_returns_visual_and_tag_tiers_with_new_fields(
    client: TestClient, admin_client: TestClient
) -> None:
    # 构造 1 张目标图、1 张画面相近图（同底图微调）、1 张画面完全不同但共享冷门标签的图、1 张完全无关图
    base_img = _make_png_bytes((35, 110, 190), size=(128, 128), marker=1)

    near_im = Image.open(io.BytesIO(base_img)).convert("RGB")
    ImageDraw.Draw(near_im).rectangle([2, 2, 10, 10], fill=(250, 10, 10))
    near_buf = io.BytesIO()
    near_im.save(near_buf, format="PNG")
    near_img = near_buf.getvalue()

    # 棋盘格高频图，与纯矩形底图感知哈希差距极大
    diff_im = Image.new("RGB", (128, 128), (255, 255, 255))
    diff_draw = ImageDraw.Draw(diff_im)
    for y in range(0, 128, 16):
        for x in range(0, 128, 16):
            if ((x // 16) + (y // 16)) % 2 == 0:
                diff_draw.rectangle([x, y, x + 15, y + 15], fill=(10, 10, 10))
    diff_buf = io.BytesIO()
    diff_im.save(diff_buf, format="PNG")
    diff_img = diff_buf.getvalue()

    # 另一张不同的斜纹无关图
    unrel_im = Image.new("RGB", (128, 128), (240, 220, 40))
    unrel_draw = ImageDraw.Draw(unrel_im)
    for k in range(-128, 256, 12):
        unrel_draw.line([(k, 0), (k + 128, 128)], fill=(180, 20, 140), width=4)
    unrel_buf = io.BytesIO()
    unrel_im.save(unrel_buf, format="PNG")
    unrel_img = unrel_buf.getvalue()

    target_id = _upload_and_mark_success(
        admin_client,
        img_bytes=base_img,
        title="物理学圣手",
        tags=["物理学圣手", "量子力学", "冷门系列"],
    )
    visual_id = _upload_and_mark_success(
        admin_client,
        img_bytes=near_img,
        title="物理学圣手改字版",
        tags=["物理学圣手", "二创"],
    )
    tag_id = _upload_and_mark_success(
        admin_client,
        img_bytes=diff_img,
        title="量子力学同款梗",
        tags=["物理学圣手", "量子力学", "冷门系列"],
    )
    unrelated_id = _upload_and_mark_success(
        admin_client,
        img_bytes=unrel_img,
        title="完全无关的风景图",
        tags=["风景", "海边"],
    )

    resp = client.get(f"/api/memes/{target_id}/similar")
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    ids = [it["id"] for it in items]

    assert target_id not in ids
    assert unrelated_id not in ids
    assert visual_id in ids
    assert tag_id in ids

    by_id = {it["id"]: it for it in items}
    assert by_id[visual_id]["match_type"] == "visual"
    assert isinstance(by_id[visual_id]["distance"], int)
    assert "物理学圣手" in by_id[visual_id]["shared_tags"]

    assert by_id[tag_id]["match_type"] == "tag"
    assert by_id[tag_id]["distance"] is None
    assert set(by_id[tag_id]["shared_tags"]) >= {"物理学圣手", "量子力学"}
    # 视觉命中排在标签命中之前
    assert ids.index(visual_id) < ids.index(tag_id)
