from __future__ import annotations

from datetime import datetime
import io
import json
from pathlib import Path
import sqlite3
from typing import Any

from PIL import Image
import pytest

import app.migrate as migrate_mod
from app.migrate import (
    BASELINE_PROMPT_SHA256,
    compute_file_sha256,
    decode_snowflake_utc,
    extract_importable_config,
    needs_backfill,
    normalize_prompt,
    parse_legacy_config,
    prompt_sha256,
    run_migration,
)


def _make_png_bytes(color: tuple[int, int, int] = (40, 120, 200), size: tuple[int, int] = (64, 48)) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg_bytes(color: tuple[int, int, int] = (200, 80, 60), size: tuple[int, int] = (80, 60)) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _make_animated_gif_bytes(size: tuple[int, int] = (32, 32)) -> bytes:
    f1 = Image.new("RGB", size, (255, 0, 0))
    f2 = Image.new("RGB", size, (0, 255, 0))
    buf = io.BytesIO()
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)
    return buf.getvalue()


def _create_legacy_db(db_path: Path, rows: list[dict[str, Any]]) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE meme_images (
                id INTEGER PRIMARY KEY,
                filename VARCHAR UNIQUE,
                filepath VARCHAR,
                text_content TEXT,
                description TEXT,
                tags JSON,
                title TEXT,
                upload_time DATETIME,
                file_hash VARCHAR UNIQUE,
                discord_url VARCHAR,
                analysis_status VARCHAR,
                retry_count INTEGER,
                last_retry DATETIME
            )
            """
        )
        for r in rows:
            conn.execute(
                """
                INSERT INTO meme_images (
                    id, filename, filepath, text_content, description, tags,
                    title, upload_time, file_hash, discord_url,
                    analysis_status, retry_count, last_retry
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r["id"],
                    r["filename"],
                    r.get("filepath", f"/uploads/{r['filename']}"),
                    r.get("text_content"),
                    r.get("description", ""),
                    json.dumps(r.get("tags", []), ensure_ascii=False)
                    if r.get("tags") is not None
                    else None,
                    r.get("title", ""),
                    r.get("upload_time", "2025-02-01 10:20:30.000000"),
                    r.get("file_hash", f"md5_{r['id']}"),
                    r.get("discord_url"),
                    r.get("analysis_status", "pending"),
                    r.get("retry_count", 0),
                    r.get("last_retry"),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _populate_sample_legacy_workspace(root: Path) -> dict[str, bytes]:
    """Create a full v1 directory layout under `root` for T-01 verification."""
    uploads = root / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)

    fn_disc_ok = "discord_20250101_120000_1324000000000000000.png"
    fn_disc_fail = "discord_20250102_080000_1325000000000000000.gif"
    fn_remote_pend = "remote_20250103_093000_deadbeef.jpg"
    fn_missing = "discord_20250104_100000_1326000000000000000.png"
    fn_dup_hash = "discord_20250105_110000_1327000000000000000.png"

    png_bytes = _make_png_bytes((20, 90, 180), (100, 80))
    gif_bytes = _make_animated_gif_bytes((48, 48))
    jpg_bytes = _make_jpeg_bytes((210, 100, 50), (120, 90))

    (uploads / fn_disc_ok).write_bytes(png_bytes)
    (uploads / fn_disc_fail).write_bytes(gif_bytes)
    (uploads / fn_remote_pend).write_bytes(jpg_bytes)
    # Exact duplicate bytes of fn_disc_ok -> triggers group_hash conflict
    (uploads / fn_dup_hash).write_bytes(png_bytes)

    _create_legacy_db(
        root / "memes.db",
        [
            {
                "id": 10,
                "filename": fn_disc_ok,
                "text_content": None,
                "description": "一只震惊的猫",
                "tags": ["#猫咪", "  Funny  ", "猫咪", "表情包"],
                "title": "震惊猫猫",
                "upload_time": "2025-01-10 12:00:00.000000",
                "file_hash": "legacy_md5_10",
                "discord_url": "https://discord.com/channels/111111/222222",
                "analysis_status": "success",
                "retry_count": 0,
            },
            {
                "id": 25,
                "filename": fn_disc_fail,
                "text_content": "",
                "description": "分析中...",
                "tags": ["待分析", "梗图", "Discord", "未处理", "自动抓取"],
                "title": "待分析",
                "upload_time": "2025-01-11 08:00:00.000000",
                "file_hash": "legacy_md5_25",
                "discord_url": "https://discord.com/channels/111111/333333",
                "analysis_status": "failed",
                "retry_count": 6,
            },
            {
                "id": 42,
                "filename": fn_remote_pend,
                "text_content": "占位文字",
                "description": "分析中...",
                "tags": ["待分析", "梗图", "远程", "未处理", "自动抓取"],
                "title": "待分析",
                "upload_time": "2025-01-12 09:30:00.000000",
                "file_hash": "legacy_md5_42",
                "discord_url": "https://img.example.com/meme42.jpg",
                "analysis_status": "pending",
                "retry_count": 2,
            },
            {
                "id": 77,
                "filename": fn_missing,
                "text_content": "",
                "description": "缺失文件记录",
                "tags": ["缺失"],
                "title": "缺失图",
                "upload_time": "2025-01-13 10:00:00.000000",
                "file_hash": "legacy_md5_77",
                "discord_url": "https://discord.com/channels/111111/222222",
                "analysis_status": "success",
                "retry_count": 0,
            },
            {
                "id": 88,
                "filename": fn_dup_hash,
                "text_content": "",
                "description": "内容哈希重复记录",
                "tags": ["重复"],
                "title": "重复图",
                "upload_time": "2025-01-14 11:00:00.000000",
                "file_hash": "legacy_md5_88",
                "discord_url": "https://discord.com/channels/111111/222222",
                "analysis_status": "success",
                "retry_count": 0,
            },
        ],
    )

    (root / "memes.txt").write_text(
        "\n".join(
            [
                "# 常用频道",
                "https://discord.com/channels/111111/222222",
                "https://discordapp.com/channels/111111/444444/",
                "not-a-valid-discord-link",
                "",
            ]
        ),
        encoding="utf-8",
    )

    (root / "config.py").write_text(
        "\n".join(
            [
                'DISCORD_BOT_TOKEN = "real_discord_token_123456"',
                'OPENAI_API_KEY = "your_openai_api_key"',
                'OPENAI_API_BASE = "https://my-llm.example.com/v1"',
                'OPENAI_MODEL = "gemini-2.5-pro"',
                'PROXY_URL = "http://127.0.0.1:7890"',
                'DB_URL = "sqlite:///./memes.db"',
                'UPLOAD_DIR = "uploads"',
                'MEMES_FILE = "memes.txt"',
                "FETCH_INTERVAL_MINUTES = 1440",
                "MAX_RETRY_ATTEMPTS = 24",
                'API_HOST = "0.0.0.0"',
                "API_PORT = 5000",
                'ADMIN_SECRET_KEY = "custom_strong_admin_key_xyz"',
            ]
        ),
        encoding="utf-8",
    )

    (root / "prompt.md").write_text(
        "# 自定义提示词\n请用更幽默的风格解析梗图。\n",
        encoding="utf-8",
    )

    return {
        fn_disc_ok: png_bytes,
        fn_disc_fail: gif_bytes,
        fn_remote_pend: jpg_bytes,
        fn_dup_hash: png_bytes,
    }


BASELINE_PROMPT_TEXT = """# 角色：专业梗图文化分析师

你是一位精通互联网文化和表情包生态的分析专家，具备深厚的网络梗知识储备和敏锐的视觉解读能力。你的任务是准确解析梗图/表情包的文化内涵和使用语境。

## 核心任务
分析输入的梗图/表情包图片，提取关键信息并以标准化JSON格式输出分析结果。

## 分析维度与要求

### 1. text_content（文字内容提取）
- 完整提取图片中所有可识别文字
- 包括：主体文字、对话框、字幕、水印、标注、弹幕等
- 保持原始文字格式（包括错别字、谐音梗、颜文字）
- 无文字时返回空字符串 ""

### 2. description（智能化详细描述）
**核心要求：根据梗图类型智能调整描述重点，确保信息的相关性和完整性**

**首先识别梗图类型，然后提供相应的详细描述：**

**A. 照片/绘画类梗图**
- 主体特征（人物/动物/角色的详细外观、表情、动作）
- 场景环境（背景、道具、光线、构图）
- 视觉风格（真实照片/手绘/3D/像素风等）
- 情绪氛围和视觉冲击点

**B. 聊天记录截图**
- 对话平台（微信/QQ/微博私信等的界面特征）
- 参与人数和身份标识（头像特征、昵称信息）
- 对话结构（几轮对话、话轮分布、重点内容）
- 关键转折点或笑点位置
- 特殊元素（表情、图片、红包、撤回提示等）

**C. 社交媒体截图**
- 平台识别（微博/抖音/小红书/B站等）
- 内容类型（原创/转发/评论）
- 互动数据（如可见的点赞、评论、转发数）
- 账号信息（如有特征性头像或认证标识）
- 截图完整性（是否包含评论区等）

**D. 文章/新闻截图**
- 来源标识（媒体名称、网站特征）
- 标题和正文关系
- 排版特征（是否正规媒体/自媒体/论坛）
- 高亮或标注部分
- 时间信息（如有）

**E. 游戏/视频截图**
- 来源识别（游戏名/节目名/电影等）
- 画面内容（人物、场景、UI元素）
- 字幕或弹幕信息
- 关键动作或情节点
- 画质和时代特征

**F. 拼贴/组合图**
- 图片数量和排列方式
- 各部分内容概述
- 图片间的逻辑关系（对比/递进/反转等）
- 制作手法（简单拼接/精心排版）

**G. 其他特殊类型**
- 根据实际内容灵活描述
- 重点关注梗点所在

**通用补充要素**：
- 图片质量（清晰度、是否有压缩痕迹）
- 明显的后期处理（水印、马赛克、涂鸦、特效）
- 整体传达的核心信息或情绪
- 任何值得注意的细节或彩蛋

### 3. tags（标签体系）- 输出5-15个标签
必须包含以下维度：
- **梗图类型**：表情包/聊天截图/微博截图/文章截图/游戏截图/视频截图/拼贴图/手绘梗等
- **情绪标签**：震惊/无语/开心/愤怒/尴尬/期待/疑惑/讽刺/心疼等
- **主体标识**：具体人物/角色/账号/平台特征
- **使用场景**：聊天斗图/吐槽/撒娇/装傻/阴阳怪气/自嘲/转发调侃等
- **文化属性**：经典梗/新梗/小众梗/地域梗/饭圈梗/游戏梗/二次元梗等
- **内容特征**：高能反转/神评论/翻车现场/名场面/日常吐槽等

### 4. title（创意标题）
- 字数限制：10字以内
- 风格要求：
  - 优先使用流行网络用语和梗文化词汇
  - 突出图片的核心笑点或槽点
  - 保持幽默感和传播性

## 输出规范

```json
{
  "text_content": "字符串类型，可为空",
  "description": "字符串类型，必填，根据图片类型智能化详细描述",
  "tags": ["数组类型", "至少5个元素", "最多15个元素"],
  "title": "字符串类型，必填，不超过10个字"
}
```

## 特殊处理原则

1. **类型识别优先**：先判断梗图类型，再选择描述策略
2. **重点突出**：不同类型梗图的描述重点不同，避免无效信息
3. **context意识**：理解梗图背后的文化语境和使用场景

## 质量标准

- **准确性**：文字提取100%准确，类型判断准确
- **相关性**：描述内容与梗图类型高度相关
- **完整性**：涵盖所有重要信息，不遗漏关键细节
- **专业性**：使用恰当的网络文化术语
- **灵活性**：能适应各种类型的梗图"""


def test_baseline_prompt_hash_and_unmodified_prompt_old_not_imported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_baseline = BASELINE_PROMPT_TEXT
    assert prompt_sha256(raw_baseline) == BASELINE_PROMPT_SHA256
    # Verify CRLF, trailing spaces per line, and outer blank lines normalize identically
    noisy = "\r\n  \r\n" + "\r\n".join(
        line + "   \t" for line in raw_baseline.splitlines()
    ) + "\r\n\r\n"
    assert normalize_prompt(noisy) == normalize_prompt(raw_baseline)
    assert prompt_sha256(noisy) == BASELINE_PROMPT_SHA256

    data_dir = tmp_path / "data"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("MEME_ROOT_DIR", str(tmp_path))

    (tmp_path / "prompt.old.md").write_bytes(noisy.encode("utf-8"))
    run_migration(tmp_path)

    assert not (tmp_path / "prompt.old.md").exists()
    assert (tmp_path / "prompt.old.md.migrated").is_file()

    conn = sqlite3.connect(str(data_dir / "memes.db"))
    try:
        row = conn.execute(
            "SELECT value FROM system_settings WHERE key = 'PROMPT_SINGLE'"
        ).fetchone()
        assert row is None
    finally:
        conn.close()

    report_txt = (data_dir / "logs" / "migration_report.txt").read_text(
        encoding="utf-8"
    )
    assert "与基线 prompt.md 一致，已跳过" in report_txt


def test_config_ast_parsing_no_exec_and_placeholder_filtering(tmp_path: Path) -> None:
    sentinel = tmp_path / "pwned.txt"
    cfg_file = tmp_path / "config.old.py"
    cfg_file.write_text(
        "\n".join(
            [
                f'DANGER = __import__("pathlib").Path({str(sentinel)!r}).write_text("bad")',
                'DISCORD_BOT_TOKEN = "your_discord_bot_token"',
                'OPENAI_API_KEY = "sk-live-abcdef123456"',
                'PROXY_URL = "http://127.0.0.1:7890"',
                "FETCH_INTERVAL_MINUTES = 45",
                "MAX_RETRY_ATTEMPTS = 24",
                'ADMIN_SECRET_KEY = "your_admin_secret_key_change_this"',
                'API_HOST = "127.0.0.1"',
                "API_PORT = 8080",
                'UPLOAD_DIR = "my_uploads"',
            ]
        ),
        encoding="utf-8",
    )

    parsed = parse_legacy_config(cfg_file)
    assert not sentinel.exists()
    assert "DANGER" not in parsed

    settings_out, admin_key, warnings_out = extract_importable_config(parsed)
    assert settings_out == {
        "OPENAI_API_KEY": "sk-live-abcdef123456",
        "FETCH_INTERVAL_MINUTES": 45,
    }
    assert admin_key is None
    assert len(warnings_out) == 3


def test_full_migration_t01(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("MEME_ROOT_DIR", str(tmp_path))

    sample_files = _populate_sample_legacy_workspace(tmp_path)
    run_migration(tmp_path)

    # Step 1 & 2: DB backed up + moved, uploads moved keeping original filenames
    assert not (tmp_path / "memes.db").exists()
    assert (data_dir / "memes.db").is_file()
    assert (data_dir / "memes.db.pre_v2.bak").is_file()
    assert not (tmp_path / "uploads").exists()
    for fname, raw_bytes in sample_files.items():
        assert (data_dir / "uploads" / fname).read_bytes() == raw_bytes

    # Verify backup still holds original meme_images table
    bak_conn = sqlite3.connect(str(data_dir / "memes.db.pre_v2.bak"))
    try:
        bak_count = bak_conn.execute("SELECT COUNT(*) FROM meme_images").fetchone()[0]
        assert bak_count == 5
    finally:
        bak_conn.close()

    # Step 3: Settings & admin_key
    assert (data_dir / ".admin_key").read_text(encoding="utf-8").strip() == "custom_strong_admin_key_xyz"

    conn = sqlite3.connect(str(data_dir / "memes.db"))
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meme_images'"
            ).fetchone()
            is None
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM _legacy_meme_images"
            ).fetchone()[0]
            == 5
        )

        settings_map = {
            r["key"]: r["value"]
            for r in conn.execute("SELECT key, value FROM system_settings").fetchall()
        }
        assert settings_map["DISCORD_BOT_TOKEN"] == "real_discord_token_123456"
        assert settings_map["OPENAI_API_BASE"] == "https://my-llm.example.com/v1"
        assert "OPENAI_API_KEY" not in settings_map
        assert "PROXY_URL" not in settings_map
        assert "FETCH_INTERVAL_MINUTES" not in settings_map
        assert "PROMPT_SINGLE" in settings_map
        assert "幽默" in settings_map["PROMPT_SINGLE"]

        # Step 4: Sources mapping & enabled state + _migration_notice
        sources = {
            r["channel_id"]: dict(r)
            for r in conn.execute("SELECT * FROM meme_sources").fetchall()
        }
        assert set(sources.keys()) == {"222222", "444444", "333333"}
        assert sources["222222"]["enabled"] == 1
        assert sources["222222"]["merge_message_images"] == 0
        assert sources["222222"]["kind"] == "unknown"
        assert sources["444444"]["enabled"] == 1
        # Channel 333333 was only in meme_images, NOT in memes.txt -> enabled=0
        assert sources["333333"]["enabled"] == 0

        notice_ids = json.loads(settings_map["_migration_notice"])
        assert set(notice_ids) == {sources["222222"]["id"], sources["444444"]["id"]}

        # Step 6: IDs preserved, sha256 & attachment IDs, snowflake posted_at, placeholders cleared
        memes = {
            r["id"]: dict(r)
            for r in conn.execute("SELECT * FROM memes ORDER BY id").fetchall()
        }
        assert list(memes.keys()) == [10, 25, 42]

        m10 = memes[10]
        fn10 = "discord_20250101_120000_1324000000000000000.png"
        expected_sha10 = compute_file_sha256(data_dir / "uploads" / fn10)
        assert m10["source_type"] == "discord"
        assert m10["source_id"] == sources["222222"]["id"]
        assert m10["analysis_status"] == "success"
        assert m10["next_attempt_at"] is None
        assert m10["title"] == "震惊猫猫"
        assert m10["text_content"] == ""
        assert json.loads(m10["tags"]) == ["猫咪", "funny", "表情包"]
        assert m10["group_hash"] == expected_sha10
        assert m10["prompt_version"] == "legacy"
        expected_posted_10 = decode_snowflake_utc("1324000000000000000")
        assert datetime.fromisoformat(m10["posted_at"]) == expected_posted_10

        a10 = dict(
            conn.execute("SELECT * FROM meme_assets WHERE meme_id = 10").fetchone()
        )
        assert a10["filename"] == fn10
        assert a10["sha256"] == expected_sha10
        assert a10["discord_item_id"] == "1324000000000000000"
        assert a10["mime_type"] == "image/png"
        assert a10["is_animated"] == 0
        assert (a10["width"], a10["height"]) == (100, 80)
        assert a10["thumb_filename"] is None
        assert a10["phash"] is None

        # Verify FTS5 trigger indexed #10 (success) and NOT #25/#42 (pending)
        fts_ids = [
            r[0] for r in conn.execute("SELECT rowid FROM memes_fts").fetchall()
        ]
        assert fts_ids == [10]

        m25 = memes[25]
        assert m25["source_type"] == "discord"
        assert m25["source_id"] == sources["333333"]["id"]
        assert m25["analysis_status"] == "pending"
        assert m25["next_attempt_at"] is not None
        assert m25["retry_count"] == 0
        assert m25["title"] == ""
        assert m25["description"] == ""
        assert m25["text_content"] == ""
        assert json.loads(m25["tags"]) == []
        a25 = dict(
            conn.execute("SELECT * FROM meme_assets WHERE meme_id = 25").fetchone()
        )
        assert a25["discord_item_id"] == "1325000000000000000"
        assert a25["mime_type"] == "image/gif"
        assert a25["is_animated"] == 1

        m42 = memes[42]
        assert m42["source_type"] == "remote"
        assert m42["original_url"] == "https://img.example.com/meme42.jpg"
        assert m42["discord_url"] is None
        assert m42["analysis_status"] == "pending"
        assert m42["title"] == ""
        assert m42["description"] == ""
        assert m42["text_content"] == ""
        assert json.loads(m42["tags"]) == []
        assert m42["posted_at"] == m42["created_at"]
    finally:
        conn.close()

    # Step 7: Files archived to .migrated
    assert not (tmp_path / "config.py").exists()
    assert (tmp_path / "config.py.migrated").is_file()
    assert not (tmp_path / "memes.txt").exists()
    assert (tmp_path / "memes.txt.migrated").is_file()
    assert not (tmp_path / "prompt.md").exists()
    assert (tmp_path / "prompt.md.migrated").is_file()

    # Step 8 & 9: Report generated & backfill needed
    report_path = data_dir / "logs" / "migration_report.txt"
    assert report_path.is_file()
    report_text = report_path.read_text(encoding="utf-8")
    assert "#77" in report_text and "文件不存在" in report_text
    assert "#88" in report_text and "group_hash 冲突" in report_text
    assert "DISCORD_BOT_TOKEN" in report_text
    assert needs_backfill(data_dir / "memes.db") is True

    # Idempotent re-run is a clean no-op
    run_migration(tmp_path)
    assert migrate_mod.get_last_migration_report() is None


def _snapshot_migrated_db(db_path: Path) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        memes = []
        for r in conn.execute("SELECT * FROM memes ORDER BY id").fetchall():
            d = dict(r)
            # Normalize runtime timestamp on pending queue entries to boolean presence
            d["has_next_attempt"] = d.pop("next_attempt_at") is not None
            memes.append(d)
        assets = [
            dict(r)
            for r in conn.execute("SELECT * FROM meme_assets ORDER BY id").fetchall()
        ]
        sources = []
        for r in conn.execute("SELECT * FROM meme_sources ORDER BY channel_id").fetchall():
            d = dict(r)
            d.pop("created_at", None)
            sources.append(d)
        settings = {
            r["key"]: r["value"]
            for r in conn.execute("SELECT key, value FROM system_settings").fetchall()
        }
        fts_rows = [
            r[0]
            for r in conn.execute("SELECT rowid FROM memes_fts ORDER BY rowid").fetchall()
        ]
        uv = conn.execute("PRAGMA user_version").fetchone()[0]
        return {
            "user_version": uv,
            "memes": memes,
            "assets": assets,
            "sources": sources,
            "settings": settings,
            "fts_rows": fts_rows,
        }
    finally:
        conn.close()


def test_step6_exception_midway_rollback_and_rerun_consistency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean_root = tmp_path / "clean"
    crash_root = tmp_path / "crash"
    clean_root.mkdir()
    crash_root.mkdir()

    _populate_sample_legacy_workspace(clean_root)
    _populate_sample_legacy_workspace(crash_root)

    # 1. Run once cleanly on clean_root
    monkeypatch.setenv("DATA_DIR", str(clean_root / "data"))
    monkeypatch.setenv("MEME_ROOT_DIR", str(clean_root))
    run_migration(clean_root)

    # 2. On crash_root, throw an exception mid-way through Step 6 (after row #10 is inserted!)
    monkeypatch.setenv("DATA_DIR", str(crash_root / "data"))
    monkeypatch.setenv("MEME_ROOT_DIR", str(crash_root))

    real_inspect = migrate_mod._inspect_legacy_asset
    call_counter = {"n": 0}

    def _flaky_inspect(file_path: Path) -> tuple[str, int, int, int, str, bool]:
        call_counter["n"] += 1
        if call_counter["n"] == 2:
            raise RuntimeError("模拟第 6 步中途异常崩溃")
        return real_inspect(file_path)

    monkeypatch.setattr(migrate_mod, "_inspect_legacy_asset", _flaky_inspect)
    with pytest.raises(RuntimeError, match="模拟第 6 步中途异常崩溃"):
        run_migration(crash_root)

    # Verify transaction rolled back cleanly: user_version still 0, meme_images still intact,
    # partial meme #10 insert rolled back, and legacy files not yet archived!
    crash_db = crash_root / "data" / "memes.db"
    conn = sqlite3.connect(str(crash_db))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meme_images'"
            ).fetchone()
            is not None
        )
        assert conn.execute("SELECT COUNT(*) FROM memes").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM meme_assets").fetchone()[0] == 0
    finally:
        conn.close()

    assert (crash_root / "config.py").is_file()
    assert (crash_root / "memes.txt").is_file()
    assert (crash_root / "prompt.md").is_file()

    # 3. Restore normal function and re-run migration -> must match clean_root identically!
    monkeypatch.setattr(migrate_mod, "_inspect_legacy_asset", real_inspect)
    run_migration(crash_root)

    snap_clean = _snapshot_migrated_db(clean_root / "data" / "memes.db")
    snap_crash = _snapshot_migrated_db(crash_db)
    assert snap_crash == snap_clean

    for archived_name in ("config.py.migrated", "memes.txt.migrated", "prompt.md.migrated"):
        assert (crash_root / archived_name).is_file()


def test_orm_compatibility_custom_db_url_and_post_step6_crash_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify custom DB_URL/MEMES_FILE, ORM + schema readout, and crash between Step 6 and Step 7."""
    from app.database import init_db, reset_engine, session_scope
    from app.models import Meme, MemeSource
    from app.schemas import meme_to_admin_out, meme_to_out
    from app.settings import get_admin_key, get_internal, get_setting, refresh_paths

    data_dir = tmp_path / "data"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("MEME_ROOT_DIR", str(tmp_path))
    refresh_paths()
    reset_engine()

    custom_db_dir = tmp_path / "custom_db_loc"
    custom_db_dir.mkdir()
    custom_db = custom_db_dir / "legacy_store.sqlite"

    uploads = tmp_path / "uploads"
    uploads.mkdir()
    fn = "discord_20250202_101010_1330000000000000000.png"
    (uploads / fn).write_bytes(_make_png_bytes((90, 180, 90), (64, 64)))

    _create_legacy_db(
        custom_db,
        [
            {
                "id": 301,
                "filename": fn,
                "text_content": "好耶",
                "description": "开心的表情",
                "tags": ["开心", "好耶"],
                "title": "好耶梗图",
                "upload_time": "2025-02-02 10:10:10.000000",
                "file_hash": "md5_301",
                "discord_url": "https://canary.discord.com/channels/999/888888",
                "analysis_status": "success",
                "retry_count": 0,
            }
        ],
    )

    (tmp_path / "custom_sources.txt").write_text(
        "https://ptb.discord.com/channels/999/888888/\n777777777777777777\n",
        encoding="utf-8",
    )
    (tmp_path / "config.old.py").write_text(
        "\n".join(
            [
                'DB_URL = "sqlite:///./custom_db_loc/legacy_store.sqlite"',
                'MEMES_FILE = "custom_sources.txt"',
                'PROXY_URL = "http://127.0.0.1:10809"',
                'OPENAI_MODEL = "gpt-4o-mini"',
                "MAX_RETRY_ATTEMPTS = 7",
                'ADMIN_SECRET_KEY = "your_admin_secret_key_change_this"',
            ]
        ),
        encoding="utf-8",
    )

    # Simulate crash right after Step 6 commits, before Step 7 archives files (9.2 step 7 note)
    real_archive = migrate_mod.archive_legacy_files

    def _boom_archive(candidates: list[Path]) -> list[str]:
        raise RuntimeError("模拟第 7 步归档前崩溃")

    monkeypatch.setattr(migrate_mod, "archive_legacy_files", _boom_archive)
    with pytest.raises(RuntimeError, match="模拟第 7 步归档前崩溃"):
        run_migration()

    # Re-run after restoring archive_legacy_files -> Steps 3-5 repeat idempotently, Step 7 finishes
    monkeypatch.setattr(migrate_mod, "archive_legacy_files", real_archive)
    run_migration()
    init_db()

    assert not custom_db.exists()
    assert (data_dir / "memes.db.pre_v2.bak").is_file()
    assert (tmp_path / "config.old.py.migrated").is_file()
    assert (tmp_path / "custom_sources.txt.migrated").is_file()

    # Placeholder ADMIN_SECRET_KEY was rejected -> get_admin_key() generated a secure random key
    generated_key = get_admin_key()
    assert generated_key and generated_key != "your_admin_secret_key_change_this"
    assert len(generated_key) >= 32

    assert get_setting("PROXY_URL") == "http://127.0.0.1:10809"
    assert get_setting("OPENAI_MODEL") == "gpt-4o-mini"
    assert get_setting("MAX_RETRY_ATTEMPTS") == 7

    with session_scope() as session:
        meme = session.get(Meme, 301)
        assert meme is not None
        assert meme.title == "好耶梗图"
        assert meme.tags == ["开心", "好耶"]
        assert meme.prompt_version == "legacy"
        assert len(meme.assets) == 1
        assert meme.assets[0].discord_item_id == "1330000000000000000"

        out = meme_to_out(meme)
        admin_out = meme_to_admin_out(meme)
        assert out.id == 301
        assert out.assets[0].thumb_url == out.assets[0].url  # thumb_filename NULL falls back to url
        assert admin_out.prompt_version == "legacy"

        sources = {
            s.channel_id: s for s in session.query(MemeSource).all()
        }
        assert set(sources.keys()) == {"888888", "777777777777777777"}
        assert sources["888888"].enabled is True
        assert sources["777777777777777777"].enabled is True
        assert set(get_internal("_migration_notice")) == {
            sources["888888"].id,
            sources["777777777777777777"].id,
        }


def test_lifespan_auto_migration_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify FastAPI lifespan triggers run_migration() -> init_db(), serves /uploads, and honors migrated key."""
    from fastapi.testclient import TestClient

    from app.database import reset_engine
    from app.main import create_app
    from app.settings import refresh_paths

    data_dir = tmp_path / "data"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("MEME_ROOT_DIR", str(tmp_path))
    refresh_paths()
    reset_engine()

    sample_files = _populate_sample_legacy_workspace(tmp_path)
    app = create_app(enable_background_workers=False)

    with TestClient(app) as client:
        # Login with ADMIN_SECRET_KEY migrated from legacy config.py
        login_resp = client.post(
            "/api/admin/login", json={"key": "custom_strong_admin_key_xyz"}
        )
        assert login_resp.status_code == 200, login_resp.text

        # Settings endpoint reflects migrated DISCORD_BOT_TOKEN (masked) & OPENAI_API_BASE
        settings_resp = client.get("/api/admin/settings")
        assert settings_resp.status_code == 200, settings_resp.text
        body = settings_resp.json()
        assert body["values"]["OPENAI_API_BASE"] == "https://my-llm.example.com/v1"
        assert body["values"]["DISCORD_BOT_TOKEN"] == "rea****3456"

        # Original filename under /uploads is served with 1-year immutable cache header
        fn10 = "discord_20250101_120000_1324000000000000000.png"
        img_resp = client.get(f"/uploads/{fn10}")
        assert img_resp.status_code == 200
        assert img_resp.content == sample_files[fn10]
        assert "immutable" in img_resp.headers.get("cache-control", "")


def test_custom_data_dir_without_pytest_env_never_touches_repo_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ensure setting DATA_DIR alone in non-pytest scripts isolates root_dir away from REPO_ROOT."""
    custom_data = tmp_path / "isolated_run"
    monkeypatch.setenv("DATA_DIR", str(custom_data))
    monkeypatch.delenv("MEME_ROOT_DIR", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    resolved_root, data_dir, _ = migrate_mod._resolve_paths(None)
    assert data_dir == custom_data.resolve()
    assert resolved_root == custom_data.resolve()
    assert resolved_root != migrate_mod.REPO_ROOT



