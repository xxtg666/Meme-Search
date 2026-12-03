from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.services.http import ai_client, close_all_clients, discord_client
from app.settings import (
    get_effective_prompt,
    get_internal,
    get_setting,
    load_dotenv,
    mask_secret,
    on_change,
    save_settings,
    set_internal,
)


def test_load_dotenv_parser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """E-01：自写 .env 解析器支持注释、引号、转义，且不覆盖已有环境变量。"""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# 顶部注释\n"
        "HOST=127.0.0.1 # 行内注释\n"
        "PORT='5123'\n"
        'CUSTOM_QUOTED="hello\\nworld #保留井号"\n'
        "export EXPORTED_KEY=exported_val\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOST", "0.0.0.0")
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.delenv("CUSTOM_QUOTED", raising=False)
    monkeypatch.delenv("EXPORTED_KEY", raising=False)

    parsed = load_dotenv(env_file)
    assert parsed["HOST"] == "127.0.0.1"
    # 已有环境变量不被覆盖
    assert __import__("os").environ["HOST"] == "0.0.0.0"
    assert __import__("os").environ["PORT"] == "5123"
    assert __import__("os").environ["CUSTOM_QUOTED"] == "hello\nworld #保留井号"
    assert __import__("os").environ["EXPORTED_KEY"] == "exported_val"


def test_secret_masking_and_empty_preserves_existing(admin_client: TestClient) -> None:
    """T-10 / C-02：secret 字段打码（长值前3****后4，短值全打码），保存留空不修改原密钥。"""
    assert mask_secret("") == ""
    assert mask_secret("short12") == "********"
    assert mask_secret("12345678") == "********"
    assert mask_secret("sk-1234567890abcdef") == "sk-****cdef"

    # 初始为空时 has_value=False，value=""
    init_data = admin_client.get("/api/admin/settings").json()
    openai_item = next(x for x in init_data["items"] if x["key"] == "OPENAI_API_KEY")
    assert openai_item["value"] == ""
    assert openai_item["has_value"] is False

    # 写入长密钥与短密钥
    put_resp = admin_client.put(
        "/api/admin/settings",
        json={
            "OPENAI_API_KEY": "sk-1234567890abcdef",
            "DISCORD_BOT_TOKEN": "shortkey",
        },
    )
    assert put_resp.status_code == 200
    body = put_resp.json()
    assert body["values"]["OPENAI_API_KEY"] == "sk-****cdef"
    assert body["values"]["DISCORD_BOT_TOKEN"] == "********"
    assert get_setting("OPENAI_API_KEY") == "sk-1234567890abcdef"
    assert get_setting("DISCORD_BOT_TOKEN") == "shortkey"

    # 保存留空或原样回传打码值均不覆盖真实密钥
    put_blank = admin_client.put(
        "/api/admin/settings",
        json={
            "values": {
                "OPENAI_API_KEY": "",
                "DISCORD_BOT_TOKEN": "********",
                "OPENAI_MODEL": "gpt-4o-mini",
            }
        },
    )
    assert put_blank.status_code == 200
    assert get_setting("OPENAI_API_KEY") == "sk-1234567890abcdef"
    assert get_setting("DISCORD_BOT_TOKEN") == "shortkey"
    assert get_setting("OPENAI_MODEL") == "gpt-4o-mini"


def test_env_lock_priority_and_readonly(
    admin_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-10 / C-01：同名非空环境变量锁定配置项，接口标注只读且 PUT 不会修改底层数据库值。"""
    admin_client.put("/api/admin/settings", json={"OPENAI_MODEL": "db-stored-model"})
    assert get_setting("OPENAI_MODEL") == "db-stored-model"

    monkeypatch.setenv("OPENAI_MODEL", "env-locked-model")
    monkeypatch.setenv("AI_CONCURRENCY", "6")

    get_resp = admin_client.get("/api/admin/settings")
    assert get_resp.status_code == 200
    data = get_resp.json()
    model_item = next(x for x in data["items"] if x["key"] == "OPENAI_MODEL")
    conc_item = next(x for x in data["items"] if x["key"] == "AI_CONCURRENCY")
    assert model_item["locked"] is True
    assert model_item["lock_reason"] == "由环境变量锁定"
    assert model_item["value"] == "env-locked-model"
    assert conc_item["locked"] is True
    assert conc_item["value"] == 6

    # 提交整张表单时，锁定项被忽略，未锁定项正常更新
    put_resp = admin_client.put(
        "/api/admin/settings",
        json={
            "OPENAI_MODEL": "attempted-override",
            "FETCH_INTERVAL_MINUTES": 60,
        },
    )
    assert put_resp.status_code == 200
    assert get_setting("OPENAI_MODEL") == "env-locked-model"
    assert get_setting("FETCH_INTERVAL_MINUTES") == 60

    # 移除环境变量后恢复为之前数据库中的值（证明锁定期间数据库未被改写）
    monkeypatch.delenv("OPENAI_MODEL")
    assert get_setting("OPENAI_MODEL") == "db-stored-model"


def test_validation_internal_keys_and_prompt_reset(admin_client: TestClient) -> None:
    """7.2 / 18.2：范围校验拦截非法值；内部键不出现在设置表单；提示词重置恢复默认。"""
    set_internal("_last_ai_summary", {"success": 5, "failed": 1})
    assert get_internal("_last_ai_summary") == {"success": 5, "failed": 1}

    settings_data = admin_client.get("/api/admin/settings").json()
    assert all(not item["key"].startswith("_") for item in settings_data["items"])
    assert "_last_ai_summary" not in settings_data["values"]

    # 越界整数与未知配置项被拒绝
    assert admin_client.put("/api/admin/settings", json={"FETCH_INTERVAL_MINUTES": 2}).status_code == 400
    assert admin_client.put("/api/admin/settings", json={"AI_CONCURRENCY": 99}).status_code == 400
    assert admin_client.put("/api/admin/settings", json={"UNKNOWN_KEY": "x"}).status_code == 400

    # 自定义提示词与恢复默认
    custom_prompt = "请仅输出测试 JSON"
    assert admin_client.put("/api/admin/settings", json={"PROMPT_SINGLE": custom_prompt}).status_code == 200
    eff_content, eff_ver = get_effective_prompt("single")
    assert eff_content == custom_prompt
    assert len(eff_ver) == 8

    reset_resp = admin_client.post("/api/admin/settings/prompts/single/reset")
    assert reset_resp.status_code == 200
    assert get_setting("PROMPT_SINGLE") == ""
    assert reset_resp.json()["version"] == get_effective_prompt("single")[1]

    set_internal("_last_ai_summary", None)
    assert get_internal("_last_ai_summary") is None


def test_hot_reload_hooks_for_interval_and_concurrency(admin_client: TestClient) -> None:
    """T-10 / C-03：修改抓取间隔、AI 并发后立即触发热生效钩子。"""
    events: list[tuple[str, object]] = []
    unsub_interval = on_change("FETCH_INTERVAL_MINUTES", lambda val: events.append(("interval", val)))
    unsub_conc = on_change("AI_CONCURRENCY", lambda val: events.append(("ai_conc", val)))
    unsub_zero_arg = on_change("DOWNLOAD_CONCURRENCY", lambda: events.append(("dl_wake", True)))

    try:
        resp = admin_client.put(
            "/api/admin/settings",
            json={
                "FETCH_INTERVAL_MINUTES": 15,
                "AI_CONCURRENCY": 5,
                "DOWNLOAD_CONCURRENCY": 12,
            },
        )
        assert resp.status_code == 200
        assert ("interval", 15) in events
        assert ("ai_conc", 5) in events
        assert ("dl_wake", True) in events

        # 写入相同值时不重复触发钩子
        events.clear()
        admin_client.put("/api/admin/settings", json={"FETCH_INTERVAL_MINUTES": 15})
        assert events == []
    finally:
        unsub_interval()
        unsub_conc()
        unsub_zero_arg()


def test_http_client_hot_swap_with_inflight_refcount(isolated_data_dir: Path) -> None:
    """T-10 / E-06：修改代理或 API Base 时立即切换新客户端，旧客户端等在途请求归零后再关闭。"""

    async def _scenario() -> None:
        save_settings(
            {
                "PROXY_URL": "",
                "OPENAI_API_BASE": "https://api.example-one.com/v1",
            }
        )

        async with discord_client() as dc1, ai_client() as ac1:
            assert not dc1.is_closed
            assert not ac1.is_closed
            assert str(ac1.base_url) == "https://api.example-one.com/v1/"

            # 在 dc1 / ac1 仍在途（ref_count == 1）时修改代理和 API Base
            save_settings(
                {
                    "PROXY_URL": "http://127.0.0.1:7899",
                    "OPENAI_API_BASE": "https://api.example-two.com/v1",
                }
            )

            # 旧客户端不能在在途请求完成前被关闭
            assert not dc1.is_closed
            assert not ac1.is_closed

            # 并发的新请求立即拿到采用新配置的客户端实例
            async with discord_client() as dc2, ai_client() as ac2:
                assert dc2 is not dc1
                assert ac2 is not ac1
                assert not dc2.is_closed
                assert not ac2.is_closed
                assert str(ac2.base_url) == "https://api.example-two.com/v1/"

            # 新请求退出后依然保持活跃，旧请求仍未退出
            assert not dc2.is_closed
            assert not ac2.is_closed
            assert not dc1.is_closed
            assert not ac1.is_closed

        # 旧请求退出上下文后，引用计数归零，旧客户端立即关闭，新客户端仍存活
        assert dc1.is_closed
        assert ac1.is_closed
        assert not dc2.is_closed
        assert not ac2.is_closed

        await close_all_clients()
        assert dc2.is_closed
        assert ac2.is_closed

    asyncio.run(_scenario())


def test_admin_settings_connection_test_endpoints(admin_client: TestClient) -> None:
    """18.2：验证 /api/admin/settings/test-discord 与 /test-ai 路由端到端打通。"""
    save_settings(
        {
            "DISCORD_BOT_TOKEN": "test-bot-token-123456",
            "OPENAI_API_BASE": "https://api.openai.com/v1",
            "OPENAI_API_KEY": "sk-test-1234567890",
            "OPENAI_MODEL": "gemini-2.5-pro",
        }
    )

    with respx.mock(assert_all_called=False) as router:
        router.get("https://discord.com/api/v10/users/@me").mock(
            return_value=httpx.Response(200, json={"id": "1001", "username": "MemeBot"})
        )
        router.get("https://discord.com/api/v10/applications/@me").mock(
            return_value=httpx.Response(200, json={"id": "2002", "flags": 1 << 19})
        )
        router.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": '{"title":"测试图","description":"连通性测试","text_content":"","tags":["测试"]}'
                            },
                        }
                    ]
                },
            )
        )

        discord_resp = admin_client.post("/api/admin/settings/test-discord")
        assert discord_resp.status_code == 200
        assert discord_resp.json()["ok"] is True

        ai_resp = admin_client.post("/api/admin/settings/test-ai")
        assert ai_resp.status_code == 200
        assert ai_resp.json()["ok"] is True


def test_database_pragmas_fts_triggers_and_template_rendering(
    db: object,
    isolated_data_dir: Path,
) -> None:
    """验证 E-05 PRAGMA、15.1/15.2 FTS5 触发器、8.7 user_version=1、22 缓存头与模板渲染。"""
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from app.main import create_app, render_template
    from app.models import Meme, TagAlias
    from app.schemas import utcnow
    from app.services.memes import clean_tags
    from app.settings import paths

    assert isinstance(db, Session)
    assert db.execute(text("PRAGMA user_version")).scalar() == 1
    assert str(db.execute(text("PRAGMA journal_mode")).scalar()).lower() == "wal"
    assert db.execute(text("PRAGMA foreign_keys")).scalar() == 1

    # 标签清洗 + 别名替换与丢弃
    db.add_all(
        [
            TagAlias(source_tag="猫猫", target_tag="猫咪"),
            TagAlias(source_tag="垃圾词", target_tag=None),
        ]
    )
    db.commit()
    cleaned = clean_tags(db, [" #猫猫 ", "CAT", "cat", "垃圾词", "a" * 25, "好  玩"])
    assert cleaned == ["猫咪", "cat", "好 玩"]

    # FTS 触发器仅收录 success，并在更新后自动同步
    m = Meme(
        source_type="upload",
        title="测试猫咪标题",
        description="描述内容",
        text_content="图中文字",
        tags=cleaned,
        group_hash="abc12345",
        posted_at=utcnow(),
        created_at=utcnow(),
        analysis_status="pending",
    )
    db.add(m)
    db.commit()
    assert db.execute(text("SELECT count(*) FROM memes_fts")).scalar() == 0

    m.analysis_status = "success"
    db.commit()
    assert db.execute(text("SELECT count(*) FROM memes_fts WHERE rowid = :id"), {"id": m.id}).scalar() == 1

    # 静态文件缓存策略：/uploads 与 /thumbs 一年 immutable；/static 为 no-cache 且保留 ETag/304 协商缓存
    upload_sample = paths().uploads_dir / "sample_test.png"
    upload_sample.write_bytes(b"\x89PNG\r\n\x1a\n")
    thumb_sample = paths().thumbs_dir / "sample_test.webp"
    thumb_sample.write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
    app = create_app(enable_background_workers=False)
    with TestClient(app) as c:
        up_resp = c.get("/uploads/sample_test.png")
        assert up_resp.status_code == 200
        assert "immutable" in up_resp.headers.get("cache-control", "")
        assert "31536000" in up_resp.headers.get("cache-control", "")

        th_resp = c.get("/thumbs/sample_test.webp")
        assert th_resp.status_code == 200
        assert "immutable" in th_resp.headers.get("cache-control", "")
        assert "31536000" in th_resp.headers.get("cache-control", "")

        if (paths().static_dir / "js" / "shared" / "lightbox.js").is_file():
            st_resp = c.get("/static/js/shared/lightbox.js")
            assert st_resp.status_code == 200
            assert st_resp.headers.get("cache-control") == "no-cache"
            etag = st_resp.headers.get("etag")
            assert etag
            st_304 = c.get("/static/js/shared/lightbox.js", headers={"If-None-Match": etag})
            assert st_304.status_code == 304
            assert st_304.headers.get("cache-control") == "no-cache"

    # 模板渲染：若是 share.html 存在，验证转义与防注入（或临时验证 render_template 逻辑）
    if (paths().templates_dir / "share.html").is_file():
        html_out = render_template(
            "share.html",
            page_title="<script>alert(1)</script>",
            og_meta='<meta property="og:title" content="ok">',
            meme_json='{"evil":"</script>"}',
        )
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out
        assert "\\u003c/script>" in html_out

