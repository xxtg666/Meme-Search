from __future__ import annotations

import ast
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
from typing import Any, Callable

from PIL import Image, UnidentifiedImageError

from app.services.image_proc import inspect_image_header

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent

# Normalized SHA-256 of the baseline v1 prompt.md (9.2 step 5).
BASELINE_PROMPT_SHA256 = (
    "74b5dff05b3d69f6bbabbbe84e19ebcd2fc56d2295c4de293fb3af347d10a199"
)

DISCORD_EPOCH_MS = 1420070400000
DISCORD_FILENAME_RE = re.compile(r"^discord_\d{8}_\d{6}_(\d+)\.")

LEGACY_PLACEHOLDERS: dict[str, str] = {
    "DISCORD_BOT_TOKEN": "your_discord_bot_token",
    "OPENAI_API_KEY": "your_openai_api_key",
    "ADMIN_SECRET_KEY": "your_admin_secret_key_change_this",
}

LEGACY_DEFAULTS: dict[str, Any] = {
    "OPENAI_API_BASE": "https://api.openai.com/v1",
    "OPENAI_MODEL": "gemini-2.5-pro",
    "PROXY_URL": "http://127.0.0.1:7890",
    "DB_URL": "sqlite:///./memes.db",
    "UPLOAD_DIR": "uploads",
    "MEMES_FILE": "memes.txt",
    "FETCH_INTERVAL_MINUTES": 1440,
    "RETRY_INTERVAL_MINUTES": 60,
    "MAX_RETRY_ATTEMPTS": 24,
    "API_HOST": "0.0.0.0",
    "API_PORT": 5000,
}

LEGACY_KNOWN_KEYS: frozenset[str] = frozenset(
    set(LEGACY_PLACEHOLDERS) | set(LEGACY_DEFAULTS)
)


@dataclass(slots=True)
class SkippedRecord:
    meme_id: int
    filename: str
    reason: str


@dataclass(slots=True)
class MigrationReport:
    executed: bool = False
    db_moved: bool = False
    db_backed_up: bool = False
    uploads_moved: bool = False
    imported_settings: list[str] = field(default_factory=list)
    admin_key_imported: bool = False
    env_warnings: list[str] = field(default_factory=list)
    imported_source_ids: list[int] = field(default_factory=list)
    auto_created_source_ids: list[int] = field(default_factory=list)
    skipped_source_lines: list[str] = field(default_factory=list)
    prompt_imported: bool = False
    prompt_skipped_unchanged: bool = False
    legacy_total: int = 0
    migrated_success: int = 0
    migrated_pending: int = 0
    skipped_records: list[SkippedRecord] = field(default_factory=list)
    archived_files: list[str] = field(default_factory=list)
    needs_backfill: bool = False


_last_migration_report: MigrationReport | None = None


def get_last_migration_report() -> MigrationReport | None:
    """Return the MigrationReport from the latest run_migration() call, if any."""
    return _last_migration_report


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _format_sqlite_dt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S.%f")


def _parse_legacy_dt(value: Any, fallback: datetime) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc).replace(
            tzinfo=None
        )
    if isinstance(value, str):
        raw = value.strip()
        if raw:
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"
            try:
                parsed = datetime.fromisoformat(raw)
                if parsed.tzinfo is not None:
                    return parsed.astimezone(timezone.utc).replace(tzinfo=None)
                return parsed
            except ValueError:
                for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
                    try:
                        return datetime.strptime(raw, fmt)
                    except ValueError:
                        continue
    return fallback


def normalize_prompt(text: str) -> str:
    """Normalize line endings, strip trailing whitespace per line and outer blank lines."""
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = [
        line.rstrip()
        for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    ]
    while lines and lines[0] == "":
        lines.pop(0)
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def prompt_sha256(text: str) -> str:
    """Compute SHA-256 hex digest of normalized prompt text."""
    return hashlib.sha256(normalize_prompt(text).encode("utf-8")).hexdigest()


def decode_snowflake_utc(snowflake: str | int) -> datetime:
    """Decode a Discord snowflake ID into naive UTC datetime."""
    ms = (int(snowflake) >> 22) + DISCORD_EPOCH_MS
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).replace(tzinfo=None)


def compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def parse_legacy_config(path: Path) -> dict[str, Any]:
    """Parse top-level literal assignments from a legacy config.py without exec()."""
    source = path.read_text(encoding="utf-8-sig")
    tree = ast.parse(source, filename=str(path))
    values: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and node.value is not None:
            try:
                val = ast.literal_eval(node.value)
            except (ValueError, SyntaxError):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name):
                    values[target.id] = val
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            try:
                values[node.target.id] = ast.literal_eval(node.value)
            except (ValueError, SyntaxError):
                continue
    return values


def is_legacy_config_dict(parsed: dict[str, Any]) -> bool:
    return bool(parsed.keys() & LEGACY_KNOWN_KEYS)


def extract_importable_config(
    parsed: dict[str, Any],
) -> tuple[dict[str, Any], str | None, list[str]]:
    """Filter parsed legacy config into (runtime_settings, admin_key, env_warnings)."""
    settings_out: dict[str, Any] = {}
    admin_key: str | None = None
    warnings_out: list[str] = []

    token = parsed.get("DISCORD_BOT_TOKEN")
    if isinstance(token, str):
        token_clean = token.strip()
        if token_clean and token_clean != LEGACY_PLACEHOLDERS["DISCORD_BOT_TOKEN"]:
            settings_out["DISCORD_BOT_TOKEN"] = token_clean

    ai_key = parsed.get("OPENAI_API_KEY")
    if isinstance(ai_key, str):
        ai_key_clean = ai_key.strip()
        if ai_key_clean and ai_key_clean != LEGACY_PLACEHOLDERS["OPENAI_API_KEY"]:
            settings_out["OPENAI_API_KEY"] = ai_key_clean

    ai_base = parsed.get("OPENAI_API_BASE")
    if isinstance(ai_base, str):
        ai_base_clean = ai_base.strip()
        if ai_base_clean and ai_base_clean != LEGACY_DEFAULTS["OPENAI_API_BASE"]:
            settings_out["OPENAI_API_BASE"] = ai_base_clean

    ai_model = parsed.get("OPENAI_MODEL")
    if isinstance(ai_model, str):
        ai_model_clean = ai_model.strip()
        if ai_model_clean and ai_model_clean != LEGACY_DEFAULTS["OPENAI_MODEL"]:
            settings_out["OPENAI_MODEL"] = ai_model_clean

    proxy = parsed.get("PROXY_URL")
    if isinstance(proxy, str):
        proxy_clean = proxy.strip()
        if proxy_clean and proxy_clean.rstrip("/") != LEGACY_DEFAULTS["PROXY_URL"]:
            settings_out["PROXY_URL"] = proxy_clean

    fetch_interval = parsed.get("FETCH_INTERVAL_MINUTES")
    if isinstance(fetch_interval, int) and not isinstance(fetch_interval, bool):
        if fetch_interval != LEGACY_DEFAULTS["FETCH_INTERVAL_MINUTES"]:
            settings_out["FETCH_INTERVAL_MINUTES"] = max(5, min(1440, fetch_interval))

    max_retry = parsed.get("MAX_RETRY_ATTEMPTS")
    if isinstance(max_retry, int) and not isinstance(max_retry, bool):
        if max_retry != LEGACY_DEFAULTS["MAX_RETRY_ATTEMPTS"]:
            settings_out["MAX_RETRY_ATTEMPTS"] = max(1, min(50, max_retry))

    raw_admin_key = parsed.get("ADMIN_SECRET_KEY")
    if isinstance(raw_admin_key, str):
        admin_clean = raw_admin_key.strip()
        if admin_clean and admin_clean != LEGACY_PLACEHOLDERS["ADMIN_SECRET_KEY"]:
            admin_key = admin_clean

    api_host = parsed.get("API_HOST")
    if isinstance(api_host, str) and api_host.strip() not in (
        "",
        LEGACY_DEFAULTS["API_HOST"],
    ):
        warnings_out.append(
            f"检测到旧配置 API_HOST={api_host!r}，请改在 .env 中设置 HOST"
        )

    api_port = parsed.get("API_PORT")
    if (
        isinstance(api_port, int)
        and not isinstance(api_port, bool)
        and api_port != LEGACY_DEFAULTS["API_PORT"]
    ):
        warnings_out.append(
            f"检测到旧配置 API_PORT={api_port}，请改在 .env 中设置 PORT"
        )

    upload_dir = parsed.get("UPLOAD_DIR")
    if isinstance(upload_dir, str):
        norm_up = upload_dir.strip().replace("\\", "/").strip("/")
        if norm_up and norm_up not in ("uploads", "./uploads"):
            warnings_out.append(
                f"检测到旧配置自定义 UPLOAD_DIR={upload_dir!r}，新版本统一使用 DATA_DIR/uploads（请在 .env 中配置 DATA_DIR）"
            )

    return settings_out, admin_key, warnings_out


def resolve_sqlite_path(db_url: str | None, root_dir: Path) -> Path:
    """Resolve a SQLAlchemy sqlite:/// URL (or default ./memes.db) to a filesystem Path."""
    if not db_url or not isinstance(db_url, str):
        return root_dir / "memes.db"
    raw = db_url.strip()
    if not raw.startswith("sqlite:///"):
        return root_dir / "memes.db"
    tail = raw[len("sqlite:///") :]
    if "?" in tail:
        tail = tail.split("?", 1)[0]
    if not tail or tail == ":memory:":
        return root_dir / "memes.db"
    # Windows drive letter e.g. sqlite:///D:/foo.db or Unix absolute sqlite:////foo.db
    if (len(tail) >= 2 and tail[1] == ":") or tail.startswith("/"):
        return Path(tail)
    return (root_dir / tail).resolve()


def _sqlite_has_legacy_unmigrated(db_path: Path) -> bool:
    if not db_path.is_file():
        return False
    conn = sqlite3.connect(str(db_path))
    try:
        uv = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if uv != 0:
            return False
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meme_images'"
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def _backup_sqlite_file(src_db: Path, bak_db: Path) -> None:
    bak_db.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(str(src_db))
    try:
        bak_conn = sqlite3.connect(str(bak_db))
        try:
            src_conn.backup(bak_conn)
        finally:
            bak_conn.close()
    finally:
        src_conn.close()


def locate_and_backup_db(legacy_db: Path, data_dir: Path) -> tuple[bool, bool]:
    """Step 1: Backup old DB to data/memes.db.pre_v2.bak and move old DB to data/memes.db."""
    target_db = data_dir / "memes.db"
    backup_db = data_dir / "memes.db.pre_v2.bak"
    moved = False
    backed_up = False

    if (
        legacy_db.is_file()
        and legacy_db.resolve() != target_db.resolve()
        and not target_db.exists()
    ):
        data_dir.mkdir(parents=True, exist_ok=True)
        _backup_sqlite_file(legacy_db, backup_db)
        backed_up = True
        shutil.move(str(legacy_db), str(target_db))
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{legacy_db}{suffix}")
            if sidecar.exists():
                try:
                    sidecar.unlink()
                except OSError:
                    pass
        moved = True
    elif (
        target_db.is_file()
        and not backup_db.exists()
        and _sqlite_has_legacy_unmigrated(target_db)
    ):
        _backup_sqlite_file(target_db, backup_db)
        backed_up = True

    return moved, backed_up


def move_uploads_dir(root_dir: Path, data_dir: Path) -> bool:
    """Step 2: Move ./uploads -> data/uploads in a single rename, keeping filenames intact."""
    src = root_dir / "uploads"
    dst = data_dir / "uploads"
    if not src.is_dir() or src.resolve() == dst.resolve():
        return False
    if dst.exists():
        if dst.is_dir() and not any(dst.iterdir()):
            dst.rmdir()
        else:
            return False
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(src, dst)
    except OSError:
        shutil.move(str(src), str(dst))
    return True


def _fallback_parse_link(raw: str) -> tuple[str | None, str | None, str | None]:
    """Fallback link parser matching 12.1 + legacy /threads/ format if discord_client unavailable."""
    s = raw.strip()
    if not s:
        return None, None, None
    if s.isdigit():
        return None, s, None
    m_legacy_thread = re.match(
        r"^https?://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/channels/(\d+|@me)/\d+/threads/(\d+)/?$",
        s,
    )
    if m_legacy_thread:
        gid = None if m_legacy_thread.group(1) == "@me" else m_legacy_thread.group(1)
        return gid, m_legacy_thread.group(2), None
    m = re.match(
        r"^https?://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/channels/(\d+|@me)/(\d+)(?:/(\d+))?/?$",
        s,
    )
    if m:
        gid = None if m.group(1) == "@me" else m.group(1)
        return gid, m.group(2), m.group(3)
    return None, None, None


def _get_parse_link() -> Callable[[str], tuple[str | None, str | None, str | None]]:
    try:
        from app.services.discord_client import parse_link  # type: ignore[import-not-found]

        def _wrapped(raw: str) -> tuple[str | None, str | None, str | None]:
            gid, cid, mid = parse_link(raw)
            if cid is None:
                return _fallback_parse_link(raw)
            if gid == "@me":
                gid = None
            return gid, cid, mid

        return _wrapped
    except Exception:
        return _fallback_parse_link


def _resolve_paths(root_dir: Path | None) -> tuple[Path, Path, Path]:
    """Return (resolved_root_dir, data_dir, logs_dir)."""
    data_dir: Path | None = None
    logs_dir: Path | None = None
    try:
        from app import settings as app_settings  # type: ignore[import-not-found]

        if hasattr(app_settings, "paths") and callable(app_settings.paths):
            p = app_settings.paths()
            if isinstance(p, dict):
                data_dir = Path(p["DATA_DIR"]) if "DATA_DIR" in p else None
                logs_dir = Path(p["LOGS_DIR"]) if "LOGS_DIR" in p else None
            elif hasattr(p, "data_dir"):
                data_dir = Path(p.data_dir)
                logs_dir = Path(getattr(p, "logs_dir", data_dir / "logs"))
            elif hasattr(p, "DATA_DIR"):
                data_dir = Path(p.DATA_DIR)
                logs_dir = Path(getattr(p, "LOGS_DIR", data_dir / "logs"))
        if data_dir is None and hasattr(app_settings, "DATA_DIR"):
            val = app_settings.DATA_DIR
            data_dir = Path(val() if callable(val) else val)
        if logs_dir is None and hasattr(app_settings, "LOGS_DIR"):
            val = app_settings.LOGS_DIR
            logs_dir = Path(val() if callable(val) else val)
    except Exception:
        pass

    env_data = os.environ.get("DATA_DIR", "").strip()
    if env_data:
        p_env = Path(env_data)
        if not p_env.is_absolute():
            p_env = (REPO_ROOT / p_env).resolve()
        data_dir = p_env

    if data_dir is None:
        data_dir = (REPO_ROOT / "data").resolve()
    if logs_dir is None:
        logs_dir = data_dir / "logs"

    default_data_dir = (REPO_ROOT / "data").resolve()
    if root_dir is not None:
        resolved_root = Path(root_dir).resolve()
    elif os.environ.get("MEME_ROOT_DIR", "").strip():
        resolved_root = Path(os.environ["MEME_ROOT_DIR"].strip()).resolve()
    elif data_dir.resolve() != default_data_dir or "PYTEST_CURRENT_TEST" in os.environ:
        resolved_root = data_dir.parent if data_dir.name == "data" else data_dir
    else:
        resolved_root = REPO_ROOT

    return resolved_root, data_dir, logs_dir


def _register_sql_functions(conn: sqlite3.Connection) -> None:
    """Register v2 SQLite custom functions on a raw sqlite3 connection."""
    try:
        from app.services.tokenizer import tokenize_bi, tokenize_uni  # type: ignore[import-not-found]
    except Exception:
        # Minimal fallback only if tokenizer not yet importable during standalone tests
        def tokenize_bi(text: str | None) -> str:
            return (text or "").lower()

        def tokenize_uni(text: str | None) -> str:
            return text or ""

    def _tags_text(raw_json: str | None) -> str:
        if not raw_json:
            return ""
        try:
            arr = json.loads(raw_json)
            if isinstance(arr, list):
                return "\n".join(str(x) for x in arr)
        except Exception:
            pass
        return ""

    def _rand_key(meme_id: int, seed: str | None) -> int:
        digest = hashlib.blake2b(
            f"{seed or ''}:{meme_id}".encode("utf-8"), digest_size=8
        ).digest()
        return int.from_bytes(digest, "big", signed=True)

    conn.create_function("cjk_bi", 1, lambda s: tokenize_bi(s or ""), deterministic=True)
    conn.create_function("cjk_uni", 1, lambda s: tokenize_uni(s or ""), deterministic=True)
    conn.create_function("tags_text", 1, _tags_text, deterministic=True)
    conn.create_function("rand_key", 2, _rand_key, deterministic=True)


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meme_sources (
    id INTEGER PRIMARY KEY,
    parent_source_id INTEGER NULL REFERENCES meme_sources(id) ON DELETE CASCADE,
    channel_id TEXT NOT NULL UNIQUE,
    guild_id TEXT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    enabled BOOLEAN NULL,
    merge_message_images BOOLEAN NULL,
    is_nsfw BOOLEAN NULL,
    last_message_id TEXT NULL,
    last_synced_at DATETIME NULL,
    last_error TEXT NOT NULL DEFAULT '',
    created_at DATETIME NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_meme_sources_parent_id ON meme_sources(parent_source_id);

CREATE TABLE IF NOT EXISTS memes (
    id INTEGER PRIMARY KEY,
    source_type TEXT NOT NULL,
    source_id INTEGER NULL REFERENCES meme_sources(id) ON DELETE SET NULL,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    text_content TEXT NOT NULL DEFAULT '',
    tags JSON NOT NULL DEFAULT '[]',
    group_hash TEXT NOT NULL UNIQUE,
    discord_url TEXT NULL,
    original_url TEXT NULL,
    discord_message_id TEXT NULL,
    message_text TEXT NOT NULL DEFAULT '',
    is_spoiler BOOLEAN NOT NULL DEFAULT 0,
    is_nsfw BOOLEAN NOT NULL DEFAULT 0,
    posted_at DATETIME NOT NULL,
    created_at DATETIME NOT NULL,
    analysis_status TEXT NOT NULL DEFAULT 'pending',
    next_attempt_at DATETIME NULL,
    retry_count INTEGER NOT NULL DEFAULT 0,
    error_message TEXT NOT NULL DEFAULT '',
    is_manual_edited BOOLEAN NOT NULL DEFAULT 0,
    prompt_version TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS ix_memes_status_posted_at ON memes(analysis_status, posted_at);
CREATE INDEX IF NOT EXISTS ix_memes_next_attempt_at ON memes(next_attempt_at);
CREATE INDEX IF NOT EXISTS ix_memes_source_id ON memes(source_id);
CREATE INDEX IF NOT EXISTS ix_memes_discord_message_id ON memes(discord_message_id);

CREATE TABLE IF NOT EXISTS meme_assets (
    id INTEGER PRIMARY KEY,
    meme_id INTEGER NOT NULL REFERENCES memes(id) ON DELETE CASCADE,
    sort_order INTEGER NOT NULL,
    filename TEXT NOT NULL UNIQUE,
    thumb_filename TEXT NULL,
    preview_filename TEXT NULL,
    mime_type TEXT NOT NULL,
    is_animated BOOLEAN NOT NULL DEFAULT 0,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    file_size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    phash TEXT NULL,
    dhash TEXT NULL,
    discord_item_id TEXT NULL,
    discord_message_id TEXT NULL,
    CONSTRAINT uq_meme_assets_meme_sort UNIQUE(meme_id, sort_order)
);

CREATE INDEX IF NOT EXISTS ix_meme_assets_sha256 ON meme_assets(sha256);
CREATE INDEX IF NOT EXISTS ix_meme_assets_discord_item_id ON meme_assets(discord_item_id);

CREATE TABLE IF NOT EXISTS tombstones (
    id INTEGER PRIMARY KEY,
    discord_item_id TEXT NULL,
    sha256 TEXT NULL,
    meme_title TEXT NOT NULL DEFAULT '',
    created_at DATETIME NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_tombstones_discord_item_id ON tombstones(discord_item_id);
CREATE INDEX IF NOT EXISTS ix_tombstones_sha256 ON tombstones(sha256);

CREATE TABLE IF NOT EXISTS tag_aliases (
    source_tag TEXT PRIMARY KEY,
    target_tag TEXT NULL
);

CREATE TABLE IF NOT EXISTS similar_pairs (
    asset_a INTEGER NOT NULL REFERENCES meme_assets(id) ON DELETE CASCADE,
    asset_b INTEGER NOT NULL REFERENCES meme_assets(id) ON DELETE CASCADE,
    phash_dist INTEGER NOT NULL,
    dhash_dist INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    PRIMARY KEY (asset_a, asset_b),
    CONSTRAINT ck_similar_pairs_order CHECK (asset_a < asset_b)
);

CREATE TABLE IF NOT EXISTS system_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT '',
    updated_at DATETIME NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS memes_fts USING fts5(
    title_bi, title_uni, tags_bi, tags_uni, text_bi, text_uni,
    desc_bi, desc_uni, msg_bi, msg_uni, tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS memes_fts_ai AFTER INSERT ON memes BEGIN
    DELETE FROM memes_fts WHERE rowid = NEW.id;
    INSERT INTO memes_fts(
        rowid, title_bi, title_uni, tags_bi, tags_uni,
        text_bi, text_uni, desc_bi, desc_uni, msg_bi, msg_uni
    )
    SELECT
        NEW.id,
        cjk_bi(NEW.title), cjk_uni(NEW.title),
        cjk_bi(tags_text(NEW.tags)), cjk_uni(tags_text(NEW.tags)),
        cjk_bi(NEW.text_content), cjk_uni(NEW.text_content),
        cjk_bi(NEW.description), cjk_uni(NEW.description),
        cjk_bi(NEW.message_text), cjk_uni(NEW.message_text)
    WHERE NEW.analysis_status = 'success';
END;

CREATE TRIGGER IF NOT EXISTS memes_fts_ad AFTER DELETE ON memes BEGIN
    DELETE FROM memes_fts WHERE rowid = OLD.id;
END;

CREATE TRIGGER IF NOT EXISTS memes_fts_au
AFTER UPDATE OF title, description, text_content, tags, message_text, analysis_status ON memes BEGIN
    DELETE FROM memes_fts WHERE rowid = NEW.id;
    INSERT INTO memes_fts(
        rowid, title_bi, title_uni, tags_bi, tags_uni,
        text_bi, text_uni, desc_bi, desc_uni, msg_bi, msg_uni
    )
    SELECT
        NEW.id,
        cjk_bi(NEW.title), cjk_uni(NEW.title),
        cjk_bi(tags_text(NEW.tags)), cjk_uni(tags_text(NEW.tags)),
        cjk_bi(NEW.text_content), cjk_uni(NEW.text_content),
        cjk_bi(NEW.description), cjk_uni(NEW.description),
        cjk_bi(NEW.message_text), cjk_uni(NEW.message_text)
    WHERE NEW.analysis_status = 'success';
END;
"""


def _execute_schema_if_not_exists(conn: sqlite3.Connection) -> None:
    """Create all v2 tables, indexes, FTS5 table, and triggers without changing user_version."""
    for stmt in _split_sql_statements(_SCHEMA_SQL):
        conn.execute(stmt)


def _split_sql_statements(sql_script: str) -> list[str]:
    """Split SQL script keeping BEGIN ... END; trigger blocks intact."""
    statements: list[str] = []
    buf: list[str] = []
    in_trigger = False
    for line in sql_script.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        upper = stripped.upper()
        if upper.startswith("CREATE TRIGGER"):
            in_trigger = True
        buf.append(line)
        if in_trigger:
            if upper == "END;":
                statements.append("\n".join(buf))
                buf = []
                in_trigger = False
        elif stripped.endswith(";"):
            statements.append("\n".join(buf))
            buf = []
    if buf:
        statements.append("\n".join(buf))
    return statements


def _ensure_db_ready_keep_version(db_path: Path) -> None:
    """Ensure DB schema exists while preserving user_version=0 if meme_images awaits migration."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    has_unmigrated = _sqlite_has_legacy_unmigrated(db_path)

    # Prefer foundation's database schema helper if it supports keeping user_version=0.
    if not has_unmigrated:
        try:
            from app import database as app_db  # type: ignore[import-not-found]

            if hasattr(app_db, "init_db") and callable(app_db.init_db):
                app_db.init_db()
                return
        except Exception:
            pass
    else:
        try:
            from app import database as app_db  # type: ignore[import-not-found]

            if hasattr(app_db, "create_schema") and callable(app_db.create_schema):
                app_db.create_schema()
                return
        except Exception:
            pass

    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        _register_sql_functions(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            _execute_schema_if_not_exists(conn)
            if not has_unmigrated:
                uv = int(conn.execute("PRAGMA user_version").fetchone()[0])
                if uv == 0:
                    conn.execute("PRAGMA user_version = 1")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _upsert_system_setting(db_path: Path, key: str, value: str) -> None:
    now_str = _format_sqlite_dt(_utcnow())
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        with conn:
            conn.execute(
                """
                INSERT INTO system_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, now_str),
            )
    finally:
        conn.close()


def _save_runtime_settings(db_path: Path, values: dict[str, Any]) -> None:
    if not values:
        return
    try:
        from app import settings as app_settings  # type: ignore[import-not-found]

        if hasattr(app_settings, "save_settings") and callable(
            app_settings.save_settings
        ):
            app_settings.save_settings(values)
            return
    except Exception:
        pass

    for k, v in values.items():
        _upsert_system_setting(db_path, k, str(v))


def _save_internal_setting(db_path: Path, key: str, value: Any) -> None:
    try:
        from app import settings as app_settings  # type: ignore[import-not-found]

        if hasattr(app_settings, "set_internal") and callable(
            app_settings.set_internal
        ):
            app_settings.set_internal(key, value)
            return
    except Exception:
        pass

    serialized = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    _upsert_system_setting(db_path, key, serialized)


def _import_sources_from_memes_file(
    memes_file: Path,
    db_path: Path,
    parse_link: Callable[[str], tuple[str | None, str | None, str | None]],
) -> tuple[list[int], list[str]]:
    """Step 4: Import channels from memes.txt with kind='unknown', enabled=1, merge=0."""
    lines = memes_file.read_text(encoding="utf-8-sig").splitlines()
    imported_ids: list[int] = []
    seen_ids: set[int] = set()
    skipped_lines: list[str] = []
    now_str = _format_sqlite_dt(_utcnow())

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        with conn:
            for raw in lines:
                stripped = raw.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                guild_id, channel_id, _ = parse_link(stripped)
                if not channel_id:
                    skipped_lines.append(stripped)
                    continue
                conn.execute(
                    """
                    INSERT OR IGNORE INTO meme_sources (
                        parent_source_id, channel_id, guild_id, kind, name, note,
                        enabled, merge_message_images, is_nsfw,
                        last_message_id, last_synced_at, last_error, created_at
                    ) VALUES (NULL, ?, ?, 'unknown', '', '', 1, 0, NULL, NULL, NULL, '', ?)
                    """,
                    (channel_id, guild_id, now_str),
                )
                row = conn.execute(
                    "SELECT id FROM meme_sources WHERE channel_id = ?",
                    (channel_id,),
                ).fetchone()
                if row is not None:
                    sid = int(row[0])
                    if sid not in seen_ids:
                        seen_ids.add(sid)
                        imported_ids.append(sid)
    finally:
        conn.close()

    if imported_ids:
        _save_internal_setting(db_path, "_migration_notice", imported_ids)
    return imported_ids, skipped_lines


def _clean_legacy_tags(raw_tags: Any, aliases: dict[str, str | None]) -> list[str]:
    if raw_tags is None:
        return []
    if isinstance(raw_tags, str):
        try:
            parsed = json.loads(raw_tags)
        except Exception:
            return []
    else:
        parsed = raw_tags
    if not isinstance(parsed, list):
        return []

    def _norm_one(val: str) -> str:
        t = val.strip().lstrip("#").strip()
        if not t:
            return ""
        t = re.sub(r"\s+", " ", t).lower()
        if not t or len(t) > 20:
            return ""
        return t

    out: list[str] = []
    seen: set[str] = set()
    for item in parsed:
        if not isinstance(item, str):
            continue
        t = _norm_one(item)
        if not t:
            continue
        if t in aliases:
            mapped = aliases[t]
            if mapped is None:
                continue
            t = _norm_one(mapped)
            if not t:
                continue
        if t not in seen:
            seen.add(t)
            out.append(t)
            if len(out) >= 15:
                break
    return out


def _inspect_legacy_asset(file_path: Path) -> tuple[str, int, int, int, str, bool]:
    """Compute (sha256, file_size, width, height, mime_type, is_animated) for a legacy file."""
    sha256 = compute_file_sha256(file_path)
    file_size = file_path.stat().st_size
    width, height, mime_type, is_animated = inspect_image_header(file_path)
    return sha256, file_size, width, height, mime_type, is_animated


def _migrate_meme_images_transaction(
    db_path: Path,
    uploads_dir: Path,
    parse_link: Callable[[str], tuple[str | None, str | None, str | None]],
    report: MigrationReport,
) -> None:
    """Step 6: Migrate meme_images -> memes & meme_assets inside a single transaction."""
    if not db_path.is_file():
        return

    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        _register_sql_functions(conn)

        conn.execute("BEGIN IMMEDIATE")
        try:
            uv = int(conn.execute("PRAGMA user_version").fetchone()[0])
            has_old = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meme_images'"
                ).fetchone()
                is not None
            )
            if not has_old or uv != 0:
                conn.execute("ROLLBACK")
                return

            _execute_schema_if_not_exists(conn)

            aliases: dict[str, str | None] = {
                str(r["source_tag"]): (
                    str(r["target_tag"]) if r["target_tag"] is not None else None
                )
                for r in conn.execute(
                    "SELECT source_tag, target_tag FROM tag_aliases"
                ).fetchall()
            }

            rows = conn.execute(
                """
                SELECT id, filename, filepath, text_content, description, tags,
                       title, upload_time, file_hash, discord_url,
                       analysis_status, retry_count, last_retry
                FROM meme_images
                ORDER BY id ASC
                """
            ).fetchall()

            now_dt = _utcnow()
            now_str = _format_sqlite_dt(now_dt)

            legacy_total = len(rows)
            migrated_success = 0
            migrated_pending = 0
            skipped: list[SkippedRecord] = []
            auto_created_sources: list[int] = []

            for row in rows:
                meme_id = int(row["id"])
                raw_filename = (row["filename"] or "").strip()
                filename = Path(raw_filename).name if raw_filename else ""
                if not filename:
                    skipped.append(SkippedRecord(meme_id, raw_filename, "文件名为空"))
                    continue

                file_path = uploads_dir / filename
                if not file_path.is_file():
                    skipped.append(SkippedRecord(meme_id, filename, "文件不存在"))
                    continue

                try:
                    sha256, file_size, width, height, mime_type, is_animated = (
                        _inspect_legacy_asset(file_path)
                    )
                except (
                    UnidentifiedImageError,
                    Image.DecompressionBombError,
                    OSError,
                    ValueError,
                    SyntaxError,
                ) as exc:
                    skipped.append(
                        SkippedRecord(meme_id, filename, f"图片无法读取头信息: {exc}")
                    )
                    continue

                existing_id = conn.execute(
                    "SELECT id FROM memes WHERE id = ?", (meme_id,)
                ).fetchone()
                if existing_id is not None:
                    continue

                existing_asset = conn.execute(
                    "SELECT id FROM meme_assets WHERE filename = ?", (filename,)
                ).fetchone()
                if existing_asset is not None:
                    skipped.append(
                        SkippedRecord(meme_id, filename, "filename 重复")
                    )
                    continue

                conflict_group = conn.execute(
                    "SELECT id FROM memes WHERE group_hash = ?", (sha256,)
                ).fetchone()
                if conflict_group is not None:
                    skipped.append(
                        SkippedRecord(
                            meme_id,
                            filename,
                            f"group_hash 冲突 (已存在于 #{conflict_group['id']})",
                        )
                    )
                    continue

                upload_dt = _parse_legacy_dt(row["upload_time"], now_dt)
                m_disc = DISCORD_FILENAME_RE.match(filename)
                if m_disc:
                    discord_item_id: str | None = m_disc.group(1)
                    posted_dt = decode_snowflake_utc(discord_item_id)
                else:
                    discord_item_id = None
                    posted_dt = upload_dt

                old_url = (row["discord_url"] or "").strip() or None
                source_id: int | None = None
                if filename.startswith("remote_"):
                    source_type = "remote"
                    original_url = old_url
                    discord_url = None
                else:
                    guild_id, channel_id, _ = (
                        parse_link(old_url) if old_url else (None, None, None)
                    )
                    if filename.startswith("discord_") or channel_id is not None:
                        source_type = "discord"
                        original_url = None
                        discord_url = old_url
                        if channel_id is not None:
                            src_row = conn.execute(
                                "SELECT id FROM meme_sources WHERE channel_id = ?",
                                (channel_id,),
                            ).fetchone()
                            if src_row is not None:
                                source_id = int(src_row["id"])
                            else:
                                cur = conn.execute(
                                    """
                                    INSERT INTO meme_sources (
                                        parent_source_id, channel_id, guild_id, kind,
                                        name, note, enabled, merge_message_images,
                                        is_nsfw, last_message_id, last_synced_at,
                                        last_error, created_at
                                    ) VALUES (
                                        NULL, ?, ?, 'unknown', '', '', 0, 0,
                                        NULL, NULL, NULL, '', ?
                                    )
                                    """,
                                    (channel_id, guild_id, now_str),
                                )
                                source_id = int(cur.lastrowid)
                                auto_created_sources.append(source_id)
                    else:
                        source_type = "upload"
                        original_url = None
                        discord_url = None

                old_status = (row["analysis_status"] or "").strip().lower()
                if old_status == "success":
                    new_status = "success"
                    next_attempt_str: str | None = None
                    title = (row["title"] or "").strip()
                    description = (row["description"] or "").strip()
                    text_content = row["text_content"] or ""
                    tags_list = _clean_legacy_tags(row["tags"], aliases)
                    migrated_success += 1
                else:
                    new_status = "pending"
                    next_attempt_str = now_str
                    title = ""
                    description = ""
                    text_content = ""
                    tags_list = []
                    migrated_pending += 1

                conn.execute(
                    """
                    INSERT OR IGNORE INTO memes (
                        id, source_type, source_id, title, description, text_content,
                        tags, group_hash, discord_url, original_url,
                        discord_message_id, message_text, is_spoiler, is_nsfw,
                        posted_at, created_at, analysis_status, next_attempt_at,
                        retry_count, error_message, is_manual_edited, prompt_version
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        NULL, '', 0, 0,
                        ?, ?, ?, ?,
                        0, '', 0, 'legacy'
                    )
                    """,
                    (
                        meme_id,
                        source_type,
                        source_id,
                        title,
                        description,
                        text_content,
                        json.dumps(tags_list, ensure_ascii=False),
                        sha256,
                        discord_url,
                        original_url,
                        _format_sqlite_dt(posted_dt),
                        _format_sqlite_dt(upload_dt),
                        new_status,
                        next_attempt_str,
                    ),
                )

                conn.execute(
                    """
                    INSERT OR IGNORE INTO meme_assets (
                        meme_id, sort_order, filename, thumb_filename, preview_filename,
                        mime_type, is_animated, width, height, file_size,
                        sha256, phash, dhash, discord_item_id, discord_message_id
                    ) VALUES (
                        ?, 0, ?, NULL, NULL,
                        ?, ?, ?, ?, ?,
                        ?, NULL, NULL, ?, NULL
                    )
                    """,
                    (
                        meme_id,
                        filename,
                        mime_type,
                        1 if is_animated else 0,
                        width,
                        height,
                        file_size,
                        sha256,
                        discord_item_id,
                    ),
                )

            existing_backup_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='_legacy_meme_images'"
            ).fetchone()
            if existing_backup_tbl is not None:
                conn.execute("DROP TABLE _legacy_meme_images")
            conn.execute("ALTER TABLE meme_images RENAME TO _legacy_meme_images")
            conn.execute("PRAGMA user_version = 1")
            conn.execute("COMMIT")

            report.legacy_total = legacy_total
            report.migrated_success = migrated_success
            report.migrated_pending = migrated_pending
            report.skipped_records = skipped
            report.auto_created_source_ids = auto_created_sources
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def archive_legacy_files(candidates: list[Path]) -> list[str]:
    """Step 7: Rename legacy files to <name>.migrated."""
    archived: list[str] = []
    seen: set[Path] = set()
    for path in candidates:
        resolved = path.resolve()
        if resolved in seen or not path.is_file():
            continue
        seen.add(resolved)
        dst = Path(f"{path}.migrated")
        os.replace(path, dst)
        archived.append(dst.name)
    return archived


def needs_backfill(db_path: Path | None = None) -> bool:
    """Step 9 check: True if any asset in meme_assets lacks thumbnail or perceptual hashes."""
    if db_path is None:
        _, data_dir, _ = _resolve_paths(None)
        db_path = data_dir / "memes.db"
    if not db_path.is_file():
        return False
    conn = sqlite3.connect(str(db_path))
    try:
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meme_assets'"
        ).fetchone()
        if not has_tbl:
            return False
        row = conn.execute(
            """
            SELECT 1 FROM meme_assets
            WHERE thumb_filename IS NULL OR phash IS NULL OR dhash IS NULL
            LIMIT 1
            """
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def format_migration_report(report: MigrationReport) -> str:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = [
        f"Meme-Search 旧数据迁移报告 ({now_iso})",
        "=" * 56,
        f"旧数据库移动至 data/memes.db: {'是' if report.db_moved else '否'}",
        f"旧数据库备份 data/memes.db.pre_v2.bak: {'是' if report.db_backed_up else '否'}",
        f"上传目录移动至 data/uploads: {'是' if report.uploads_moved else '否'}",
        "",
        "[配置与提示词]",
        f"导入运行配置项: {', '.join(report.imported_settings) if report.imported_settings else '无'}",
        f"导入管理密钥至 data/.admin_key: {'是' if report.admin_key_imported else '否'}",
        (
            "导入提示词至 PROMPT_SINGLE: 是"
            if report.prompt_imported
            else (
                "导入提示词至 PROMPT_SINGLE: 否（与基线 prompt.md 一致，已跳过）"
                if report.prompt_skipped_unchanged
                else "导入提示词至 PROMPT_SINGLE: 否"
            )
        ),
    ]
    if report.env_warnings:
        lines.append("启动项迁移提示:")
        for w in report.env_warnings:
            lines.append(f"  - {w}")

    lines.extend(
        [
            "",
            "[来源导入]",
            f"从 memes.txt 导入并启用的来源数: {len(report.imported_source_ids)}",
            f"从旧 Discord 记录补建但默认停用的来源数: {len(report.auto_created_source_ids)}",
            f"无法识别的来源行数: {len(report.skipped_source_lines)}",
        ]
    )
    for bad in report.skipped_source_lines:
        lines.append(f"  - 跳过无效链接: {bad}")

    migrated_total = report.migrated_success + report.migrated_pending
    lines.extend(
        [
            "",
            "[梗图记录迁移]",
            f"旧表总条数: {report.legacy_total}",
            f"成功迁移条数: {migrated_total} (保留成功={report.migrated_success}, 转为待分析={report.migrated_pending})",
            f"跳过条数: {len(report.skipped_records)}",
        ]
    )
    for sk in report.skipped_records:
        lines.append(f"  - #{sk.meme_id} ({sk.filename}): {sk.reason}")

    lines.extend(
        [
            "",
            "[归档与后续维护]",
            f"已归档文件: {', '.join(report.archived_files) if report.archived_files else '无'}",
            f"需要后台回填缩略图与感知哈希 (needs_backfill): {'是' if report.needs_backfill else '否'}",
            "",
        ]
    )
    return "\n".join(lines)


def run_migration(root_dir: Path | str | None = None) -> None:
    """Execute idempotent one-time v1 -> v2 data migration (Section 9)."""
    global _last_migration_report

    resolved_root, data_dir, logs_dir = _resolve_paths(
        Path(root_dir) if root_dir is not None else None
    )

    config_old_path = resolved_root / "config.old.py"
    config_py_path = resolved_root / "config.py"
    parsed_cfg: dict[str, Any] = {}
    config_files_to_archive: list[Path] = []

    if config_py_path.is_file():
        try:
            cand = parse_legacy_config(config_py_path)
            if is_legacy_config_dict(cand):
                parsed_cfg.update(cand)
                config_files_to_archive.append(config_py_path)
        except SyntaxError as exc:
            logger.warning("解析旧 config.py 失败，已跳过: %s", exc)

    if config_old_path.is_file():
        try:
            cand_old = parse_legacy_config(config_old_path)
            parsed_cfg.update(cand_old)
            config_files_to_archive.append(config_old_path)
        except SyntaxError as exc:
            logger.warning("解析 config.old.py 失败，已跳过: %s", exc)

    legacy_db_path = resolve_sqlite_path(parsed_cfg.get("DB_URL"), resolved_root)
    target_db = data_dir / "memes.db"

    memes_file_cfg = parsed_cfg.get("MEMES_FILE")
    memes_files: list[Path] = []
    if isinstance(memes_file_cfg, str) and memes_file_cfg.strip():
        custom_mf = Path(memes_file_cfg.strip())
        if not custom_mf.is_absolute():
            custom_mf = resolved_root / custom_mf
        if custom_mf.is_file():
            memes_files.append(custom_mf)
    default_mf = resolved_root / "memes.txt"
    if default_mf.is_file() and all(
        p.resolve() != default_mf.resolve() for p in memes_files
    ):
        memes_files.append(default_mf)

    prompt_old_path = resolved_root / "prompt.old.md"
    prompt_root_path = resolved_root / "prompt.md"
    prompt_source_path: Path | None = None
    prompt_files_to_archive: list[Path] = []
    if prompt_old_path.is_file():
        prompt_source_path = prompt_old_path
        prompt_files_to_archive.append(prompt_old_path)
    if prompt_root_path.is_file():
        if prompt_source_path is None:
            prompt_source_path = prompt_root_path
        prompt_files_to_archive.append(prompt_root_path)

    src_uploads = resolved_root / "uploads"
    dst_uploads = data_dir / "uploads"
    can_move_uploads = (
        src_uploads.is_dir()
        and src_uploads.resolve() != dst_uploads.resolve()
        and (not dst_uploads.exists() or (dst_uploads.is_dir() and not any(dst_uploads.iterdir())))
    )
    can_move_db = (
        legacy_db_path.is_file()
        and legacy_db_path.resolve() != target_db.resolve()
        and not target_db.exists()
    )
    has_unmigrated_table = _sqlite_has_legacy_unmigrated(target_db) or (
        can_move_db and _sqlite_has_legacy_unmigrated(legacy_db_path)
    )

    has_any_work = bool(
        config_files_to_archive
        or memes_files
        or prompt_files_to_archive
        or can_move_uploads
        or can_move_db
        or has_unmigrated_table
    )
    if not has_any_work:
        _last_migration_report = None
        return

    report = MigrationReport(executed=True)
    data_dir.mkdir(parents=True, exist_ok=True)

    # Step 1: Locate & backup old SQLite database
    report.db_moved, report.db_backed_up = locate_and_backup_db(
        legacy_db_path, data_dir
    )

    # Step 2: Move ./uploads -> data/uploads keeping original filenames
    report.uploads_moved = move_uploads_dir(resolved_root, data_dir)

    # Ensure schema tables exist for Steps 3-5 while keeping user_version=0 if meme_images exists
    _ensure_db_ready_keep_version(target_db)

    # Step 3: Import legacy config values
    if parsed_cfg:
        settings_to_save, admin_key, env_warnings = extract_importable_config(
            parsed_cfg
        )
        if settings_to_save:
            _save_runtime_settings(target_db, settings_to_save)
            report.imported_settings = sorted(settings_to_save.keys())
        if admin_key:
            admin_key_file = data_dir / ".admin_key"
            admin_key_file.write_text(admin_key + "\n", encoding="utf-8")
            try:
                os.chmod(admin_key_file, 0o600)
            except OSError:
                pass
            report.admin_key_imported = True
        for warning in env_warnings:
            logger.warning("[迁移提示] %s", warning)
            print(f"[迁移提示] {warning}")
        report.env_warnings = env_warnings

    # Step 4: Import sources from memes.txt (or MEMES_FILE)
    parse_link = _get_parse_link()
    for mf in memes_files:
        ids, bad_lines = _import_sources_from_memes_file(mf, target_db, parse_link)
        for sid in ids:
            if sid not in report.imported_source_ids:
                report.imported_source_ids.append(sid)
        report.skipped_source_lines.extend(bad_lines)
    if len(memes_files) > 1 and report.imported_source_ids:
        _save_internal_setting(
            target_db, "_migration_notice", report.imported_source_ids
        )

    # Step 5: Import customized prompt.old.md (only if normalized SHA-256 differs from baseline)
    if prompt_source_path is not None:
        raw_prompt = prompt_source_path.read_bytes().decode("utf-8-sig")
        if prompt_sha256(raw_prompt) != BASELINE_PROMPT_SHA256:
            cleaned_prompt = raw_prompt.replace("\r\n", "\n").replace("\r", "\n").strip()
            _save_runtime_settings(target_db, {"PROMPT_SINGLE": cleaned_prompt})
            report.prompt_imported = True
        else:
            report.prompt_skipped_unchanged = True

    # Step 6: Migrate meme_images inside a single atomic transaction
    _migrate_meme_images_transaction(
        target_db, data_dir / "uploads", parse_link, report
    )

    # Step 7: Archive legacy files with .migrated suffix
    archive_candidates = [
        *config_files_to_archive,
        *memes_files,
        *prompt_files_to_archive,
    ]
    report.archived_files = archive_legacy_files(archive_candidates)

    # Step 9 marker: check whether assets need thumbnail / perceptual hash backfill
    report.needs_backfill = needs_backfill(target_db)

    # Step 8: Write data/logs/migration_report.txt
    logs_dir.mkdir(parents=True, exist_ok=True)
    report_path = logs_dir / "migration_report.txt"
    report_path.write_text(format_migration_report(report), encoding="utf-8")

    _last_migration_report = report
    logger.info(
        "旧数据迁移完成：成功迁移 %d 条，跳过 %d 条，需回填=%s",
        report.migrated_success + report.migrated_pending,
        len(report.skipped_records),
        report.needs_backfill,
    )
