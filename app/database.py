from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker

from app.models import Base
from app.services.tokenizer import rand_key, tags_text, tokenize_bi, tokenize_uni
from app.settings import paths

_db_lock = threading.RLock()
_engine: Engine | None = None
_engine_db_path: Path | None = None
_session_factory: sessionmaker[Session] | None = None

_FTS_DDL: tuple[str, ...] = (
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS memes_fts USING fts5(
      title_bi, title_uni, tags_bi, tags_uni, text_bi, text_uni,
      desc_bi, desc_uni, msg_bi, msg_uni, tokenize='unicode61'
    );
    """,
    """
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
    """,
    """
    CREATE TRIGGER IF NOT EXISTS memes_fts_ad AFTER DELETE ON memes BEGIN
      DELETE FROM memes_fts WHERE rowid = OLD.id;
    END;
    """,
    """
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
    """,
)


def configure_sqlite_connection(dbapi_conn: sqlite3.Connection, _connection_record: Any = None) -> None:
    """为每个 SQLite 连接设置 PRAGMA（E-05）并注册自定义分词与随机排序函数（15.1 / 15.4）。"""
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()

    dbapi_conn.create_function("cjk_bi", 1, tokenize_bi, deterministic=True)
    dbapi_conn.create_function("cjk_uni", 1, tokenize_uni, deterministic=True)
    dbapi_conn.create_function("tags_text", 1, tags_text, deterministic=True)
    dbapi_conn.create_function("rand_key", 2, rand_key, deterministic=True)


def get_engine() -> Engine:
    """获取当前 DATA_DIR 对应的 SQLAlchemy Engine；DATA_DIR 切换时自动重建。"""
    global _engine, _engine_db_path, _session_factory
    target_path = paths().db_path
    with _db_lock:
        if _engine is not None and _engine_db_path == target_path:
            return _engine
        if _engine is not None:
            _engine.dispose()
        target_path.parent.mkdir(parents=True, exist_ok=True)
        url = f"sqlite:///{target_path.as_posix()}"
        eng = create_engine(url, connect_args={"check_same_thread": False})
        event.listen(eng, "connect", configure_sqlite_connection)
        _engine = eng
        _engine_db_path = target_path
        _session_factory = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)
        return eng


def get_session_factory() -> sessionmaker[Session]:
    get_engine()
    assert _session_factory is not None
    return _session_factory


def reset_engine() -> None:
    """关闭并清空当前引擎连接池（供测试 teardown 释放 SQLite WAL 文件句柄）。"""
    global _engine, _engine_db_path, _session_factory
    with _db_lock:
        if _engine is not None:
            _engine.dispose()
        _engine = None
        _engine_db_path = None
        _session_factory = None


def create_schema() -> None:
    """仅执行 IF NOT EXISTS 建表 + memes_fts + 触发器，不修改 PRAGMA user_version（供迁移第 6 步使用）。"""
    init_db(set_user_version=False)


def init_db(*, set_user_version: bool = True) -> None:
    """建表、创建 memes_fts 虚拟表及同步触发器，并在新库上设置 PRAGMA user_version = 1。"""
    p = paths()
    p.ensure_dirs()
    eng = get_engine()
    Base.metadata.create_all(bind=eng)
    with eng.begin() as conn:
        for ddl in _FTS_DDL:
            conn.exec_driver_sql(ddl)
        if set_user_version:
            ver = conn.exec_driver_sql("PRAGMA user_version").scalar() or 0
            if ver == 0:
                has_legacy = conn.execute(
                    text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meme_images'")
                ).first()
                if not has_legacy:
                    conn.exec_driver_sql("PRAGMA user_version = 1")


def rebuild_fts(session: Session) -> int:
    """全量重建 memes_fts 索引（供维护任务 '重建索引' 使用），返回收录条数。"""
    session.execute(text("DELETE FROM memes_fts"))
    res = session.execute(
        text(
            """
            INSERT INTO memes_fts(
              rowid, title_bi, title_uni, tags_bi, tags_uni,
              text_bi, text_uni, desc_bi, desc_uni, msg_bi, msg_uni
            )
            SELECT
              id,
              cjk_bi(title), cjk_uni(title),
              cjk_bi(tags_text(tags)), cjk_uni(tags_text(tags)),
              cjk_bi(text_content), cjk_uni(text_content),
              cjk_bi(description), cjk_uni(description),
              cjk_bi(message_text), cjk_uni(message_text)
            FROM memes
            WHERE analysis_status = 'success'
            """
        )
    )
    return int(res.rowcount or 0)


@contextmanager
def session_scope() -> Iterator[Session]:
    """事务上下文管理器：正常退出自动 commit，异常自动 rollback，结束自动 close。"""
    factory = get_session_factory()
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db() -> Iterator[Session]:
    """FastAPI 路由依赖（Depends(get_db)）。"""
    factory = get_session_factory()
    session = factory()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
