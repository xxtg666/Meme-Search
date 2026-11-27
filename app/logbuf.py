from __future__ import annotations

import logging
import threading
from collections import deque
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from app.settings import paths

MAX_RING_SIZE = 1000
MAX_POLL_ITEMS = 200
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 3

_lock = threading.Lock()
_seq: int = 0
_buffer: deque[dict[str, Any]] = deque(maxlen=MAX_RING_SIZE)
_ring_handler: RingBufferHandler | None = None
_file_handler: RotatingFileHandler | None = None
_file_handler_path: Path | None = None


def _iso_utc_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None).isoformat() + "Z"


class RingBufferHandler(logging.Handler):
    """将日志写入带自增 seq 的 1000 条内存环形缓冲区（E-07）。"""

    def emit(self, record: logging.LogRecord) -> None:
        global _seq
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)
        if record.exc_info:
            if not record.exc_text:
                record.exc_text = self.formatException(record.exc_info)
            if record.exc_text:
                msg = f"{msg}\n{record.exc_text}"

        time_str = _iso_utc_from_ts(record.created)
        with _lock:
            _seq += 1
            _buffer.append(
                {
                    "seq": _seq,
                    "time": time_str,
                    "level": record.levelname,
                    "message": msg,
                }
            )


def append_log(level: str, message: str) -> dict[str, Any]:
    """直接向内存环形缓冲追加一条日志并返回该条目。"""
    global _seq
    now_str = datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z"
    with _lock:
        _seq += 1
        entry = {
            "seq": _seq,
            "time": now_str,
            "level": level.upper(),
            "message": message,
        }
        _buffer.append(entry)
        return dict(entry)


def get_logs_since(since: int = 0, limit: int = MAX_POLL_ITEMS) -> tuple[list[dict[str, Any]], int]:
    """获取 seq > since 的日志（最多 limit 条，超出时取最新的 limit 条）与当前 latest_seq（14.5）。"""
    effective_limit = max(1, min(limit, MAX_POLL_ITEMS))
    with _lock:
        latest = _seq
        matched = [dict(item) for item in _buffer if item["seq"] > since]
    if len(matched) > effective_limit:
        matched = matched[-effective_limit:]
    return matched, latest


def get_latest_seq() -> int:
    with _lock:
        return _seq


def clear_log_buffer() -> None:
    """清空内存日志缓冲并重置 seq（供测试隔离使用）。"""
    global _seq
    with _lock:
        _buffer.clear()
        _seq = 0


def setup_logging(level: int = logging.INFO) -> None:
    """配置根日志器：挂载内存环形缓冲与 data/logs/meme_search.log 轮转文件（10MB × 3）。"""
    global _ring_handler, _file_handler, _file_handler_path
    p = paths()
    p.logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = p.logs_dir / "meme_search.log"

    root = logging.getLogger()
    root.setLevel(level)

    formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

    if _ring_handler is None:
        _ring_handler = RingBufferHandler(level=level)
    if _ring_handler not in root.handlers:
        root.addHandler(_ring_handler)

    if _file_handler is not None and _file_handler_path != log_file:
        root.removeHandler(_file_handler)
        _file_handler.close()
        _file_handler = None
        _file_handler_path = None

    if _file_handler is None:
        fh = RotatingFileHandler(
            log_file,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        fh.setLevel(level)
        fh.setFormatter(formatter)
        root.addHandler(fh)
        _file_handler = fh
        _file_handler_path = log_file

    has_stream = any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler)
        for h in root.handlers
    )
    if not has_stream:
        sh = logging.StreamHandler()
        sh.setLevel(level)
        sh.setFormatter(formatter)
        root.addHandler(sh)


def shutdown_logging() -> None:
    """卸载并关闭轮转日志文件句柄（供应用关闭或 Windows 测试清理使用）。"""
    global _file_handler, _file_handler_path
    root = logging.getLogger()
    if _file_handler is not None:
        if _file_handler in root.handlers:
            root.removeHandler(_file_handler)
        _file_handler.close()
        _file_handler = None
        _file_handler_path = None
