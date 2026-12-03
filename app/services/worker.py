"""Background loops, DB-backed AI lease queue, maintenance runner, and status/ETA tracker."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import timedelta
import hashlib
import json
import logging
import math
from pathlib import Path
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

LEASE_SECONDS = 600  # 10 minutes (spec 14.1 / 27)
INITIAL_FETCH_DELAY_SECONDS = 10.0  # spec 14.4
AI_POLL_INTERVAL_SECONDS = 2.0  # spec 14.1
ETA_WINDOW_SECONDS = 600.0  # 10 minutes (CONVENTIONS §2)
ETA_MAX_SAMPLES = 50  # max 50 completions (CONVENTIONS §2)
ETA_MIN_SAMPLES = 3  # < 3 -> eta_s = null (CONVENTIONS §2)
STATUS_LOG_LIMIT = 200  # spec 14.5 / 27

LAST_FETCH_SUMMARY_KEY = "_last_fetch_summary"
LAST_AI_SUMMARY_KEY = "_last_ai_summary"

MAINTENANCE_NAMES: dict[str, str] = {
    "backfill": "补全缩略图与哈希",
    "similar": "重算疑似重复",
    "reindex": "重建索引",
    "orphans": "清理孤立文件",
}


@dataclass
class FetchProgress:
    """Progress state mutated by sync_all / sync_source (spec 14.5)."""

    running: bool = False
    source_index: int = 0
    source_total: int = 0
    source_name: str = ""
    batch_done: int = 0
    batch_total: int = 0
    messages_scanned: int = 0
    created: int = 0
    skipped: int = 0
    errors: int = 0
    configured: bool = False

    def reset(self, *, running: bool = False, configured: bool = False) -> None:
        self.running = running
        self.source_index = 0
        self.source_total = 0
        self.source_name = ""
        self.batch_done = 0
        self.batch_total = 0
        self.messages_scanned = 0
        self.created = 0
        self.skipped = 0
        self.errors = 0
        self.configured = configured

    def to_dict(self, *, configured: bool | None = None) -> dict[str, Any]:
        return {
            "running": self.running,
            "source_index": self.source_index,
            "source_total": self.source_total,
            "source_name": self.source_name,
            "batch_done": self.batch_done,
            "batch_total": self.batch_total,
            "messages_scanned": self.messages_scanned,
            "created": self.created,
            "skipped": self.skipped,
            "errors": self.errors,
            "configured": self.configured if configured is None else configured,
        }


@dataclass
class AIProgress:
    """Snapshot of the AI analysis queue track including rate_per_min and eta_s."""

    configured: bool = False
    paused: bool = False
    pause_reason: str = ""
    queue_pending: int = 0
    round_done: int = 0
    round_total: int = 0
    success: int = 0
    failed: int = 0
    current: list[dict[str, Any]] = field(default_factory=list)
    rate_per_min: float | None = None
    eta_s: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "paused": self.paused,
            "pause_reason": self.pause_reason,
            "queue_pending": self.queue_pending,
            "round_done": self.round_done,
            "round_total": self.round_total,
            "success": self.success,
            "failed": self.failed,
            "current": list(self.current),
            "rate_per_min": self.rate_per_min,
            "eta_s": self.eta_s,
        }


@dataclass
class MaintenanceProgress:
    """Progress state for single-channel maintenance tasks (spec 14.4 / 14.5 + ETA)."""

    running: bool = False
    name: str = ""
    done: int = 0
    total: int = 0
    eta_s: int | None = None
    started_at_mono: float | None = field(default=None, repr=False)

    def start_task(self, name: str, total: int = 0, *, now_mono: float | None = None) -> None:
        self.running = True
        self.name = name
        self.done = 0
        self.total = total
        self.eta_s = None
        self.started_at_mono = time.monotonic() if now_mono is None else now_mono

    def finish_task(self) -> None:
        self.running = False
        self.eta_s = None
        self.started_at_mono = None

    def to_dict(self, *, now_mono: float | None = None) -> dict[str, Any]:
        eta: int | None = None
        if self.running and self.started_at_mono is not None:
            now_val = time.monotonic() if now_mono is None else now_mono
            eta = compute_maintenance_eta(
                done=self.done,
                total=self.total,
                elapsed_s=max(0.0, now_val - self.started_at_mono),
                running=self.running,
            )
        return {
            "running": self.running,
            "name": self.name,
            "done": self.done,
            "total": self.total,
            "eta_s": eta,
        }


def compute_backoff_delay(retry_count: int) -> timedelta:
    """Return retry delay after the N-th failure (1-indexed): 5m, 15m, 1h, then 4h (spec 14.3)."""
    if retry_count <= 1:
        return timedelta(minutes=5)
    if retry_count == 2:
        return timedelta(minutes=15)
    if retry_count == 3:
        return timedelta(hours=1)
    return timedelta(hours=4)


def compute_ai_eta(
    completion_times: deque[float] | list[float],
    *,
    now: float,
    remaining: int,
    configured: bool,
    paused: bool,
) -> tuple[float | None, int | None]:
    """Compute (rate_per_min, eta_s) per CONVENTIONS §2.

    - Window: completions within [now - 600s, now], at most latest 50 items.
    - rate_per_min = count / max(1.0, (now - oldest) / 60), rounded to 1 decimal; None if count == 0.
    - eta_s = ceil(remaining / raw_rate * 60); None if count < 3, paused, not configured, or remaining <= 0.
    """
    cutoff = now - ETA_WINDOW_SECONDS
    recent = [t for t in completion_times if t >= cutoff]
    if len(recent) > ETA_MAX_SAMPLES:
        recent = recent[-ETA_MAX_SAMPLES:]

    count = len(recent)
    if count == 0:
        return None, None

    oldest = recent[0]
    span_min = max(1.0, max(0.0, now - oldest) / 60.0)
    raw_rate = count / span_min
    rate_per_min = round(raw_rate, 1)

    if count < ETA_MIN_SAMPLES or paused or not configured or remaining <= 0 or raw_rate <= 0:
        return rate_per_min, None

    eta_s = math.ceil(remaining / raw_rate * 60.0)
    return rate_per_min, eta_s


def compute_maintenance_eta(
    *,
    done: int,
    total: int,
    elapsed_s: float,
    running: bool = True,
) -> int | None:
    """Compute maintenance track eta_s per CONVENTIONS §2."""
    if not running or total <= 0 or done < ETA_MIN_SAMPLES or done >= total or elapsed_s <= 0:
        return None
    rate_per_s = done / elapsed_s
    if rate_per_s <= 0:
        return None
    return math.ceil((total - done) / rate_per_s)


# ---------------------------------------------------------------------------
# Worker runtime state (module-level singleton, no import-time side effects)
# ---------------------------------------------------------------------------
_state_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None
_loop_thread_id: int | None = None
_tasks: set[asyncio.Task[Any]] = set()
_hooks_registered = False
_running = False

_ai_wake_event: asyncio.Event | None = None
_fetch_wake_event: asyncio.Event | None = None
_fetch_lock: asyncio.Lock | None = None
_maintenance_lock: asyncio.Lock | None = None

_fetch_busy = False
_maintenance_busy = False

_fetch_progress = FetchProgress()
_maintenance_progress = MaintenanceProgress()

_ai_paused = False
_ai_pause_reason = ""
_ai_paused_by_auth = False
_ai_round_active = False
_ai_round_done = 0
_ai_round_success = 0
_ai_round_failed = 0
_inflight: dict[int, dict[str, Any]] = {}
_completion_times: deque[float] = deque(maxlen=ETA_MAX_SAMPLES)


def reset_worker_state_for_test() -> None:
    """Reset in-memory queue/progress/ETA state for isolated unit tests."""
    global _fetch_busy, _maintenance_busy
    global _ai_paused, _ai_pause_reason, _ai_paused_by_auth
    global _ai_round_active, _ai_round_done, _ai_round_success, _ai_round_failed
    with _state_lock:
        _fetch_busy = False
        _maintenance_busy = False
        _ai_paused = False
        _ai_pause_reason = ""
        _ai_paused_by_auth = False
        _ai_round_active = False
        _ai_round_done = 0
        _ai_round_success = 0
        _ai_round_failed = 0
        _inflight.clear()
        _completion_times.clear()
    _fetch_progress.reset()
    _maintenance_progress.finish_task()
    _maintenance_progress.name = ""
    _maintenance_progress.done = 0
    _maintenance_progress.total = 0


def _track_task(coro: Any, *, name: str | None = None) -> asyncio.Task[Any]:
    """Create a background task and store its reference in _tasks (E-04)."""
    task = asyncio.create_task(coro, name=name)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


def _signal_event(ev: asyncio.Event | None) -> None:
    """Thread-safely set an asyncio.Event from either event loop or worker thread."""
    if ev is None:
        return
    loop = _loop
    if loop is None or loop.is_closed():
        return
    if threading.get_ident() == _loop_thread_id:
        ev.set()
    else:
        try:
            loop.call_soon_threadsafe(ev.set)
        except RuntimeError:
            pass


def wake_ai() -> None:
    """Wake the AI consumer loop immediately (safe to call from sync or async code)."""
    _signal_event(_ai_wake_event)


def wake_fetch() -> None:
    """Wake the periodic Discord fetch sleep timer (safe to call from sync or async code)."""
    _signal_event(_fetch_wake_event)


def pause_ai(reason: str, *, by_auth: bool = False) -> None:
    """Pause the AI worker pool and set pause reason."""
    global _ai_paused, _ai_pause_reason, _ai_paused_by_auth
    with _state_lock:
        _ai_paused = True
        _ai_pause_reason = reason
        _ai_paused_by_auth = by_auth


def resume_ai() -> dict[str, Any]:
    """Resume a paused AI worker pool and wake the AI loop."""
    global _ai_paused, _ai_pause_reason, _ai_paused_by_auth
    with _state_lock:
        _ai_paused = False
        _ai_pause_reason = ""
        _ai_paused_by_auth = False
    wake_ai()
    return {"status": "ok", "paused": False}


def reset_failed_ai() -> dict[str, Any]:
    """Reset all 'failed' memes back to 'pending' with retry_count=0 and next_attempt_at=now (14.3)."""
    from sqlalchemy import update

    from app.database import session_scope
    from app.models import Meme
    from app.schemas import utcnow
    from app.settings import paths

    if not paths().db_path.is_file():
        return {"status": "ok", "reset": 0}

    now = utcnow()
    with session_scope() as session:
        result = session.execute(
            update(Meme)
            .where(Meme.analysis_status == "failed")
            .values(
                analysis_status="pending",
                retry_count=0,
                next_attempt_at=now,
                error_message="",
            )
        )
        reset_count = int(result.rowcount or 0)
    if reset_count > 0:
        wake_ai()
    return {"status": "ok", "reset": reset_count}


def record_ai_completion(now_mono: float | None = None) -> None:
    """Record a completed AI attempt timestamp in the sliding window."""
    ts = time.monotonic() if now_mono is None else now_mono
    with _state_lock:
        cutoff = ts - ETA_WINDOW_SECONDS
        while _completion_times and _completion_times[0] < cutoff:
            _completion_times.popleft()
        _completion_times.append(ts)


def _is_discord_configured() -> bool:
    from app.settings import get_setting

    return bool(str(get_setting("DISCORD_BOT_TOKEN") or "").strip())


def _get_ai_concurrency() -> int:
    from app.settings import get_setting

    try:
        val = int(get_setting("AI_CONCURRENCY") or 3)
    except (TypeError, ValueError):
        val = 3
    return max(1, min(16, val))


def _get_fetch_interval_seconds() -> float:
    from app.settings import get_setting

    try:
        minutes = int(get_setting("FETCH_INTERVAL_MINUTES") or 30)
    except (TypeError, ValueError):
        minutes = 30
    minutes = max(5, min(1440, minutes))
    return float(minutes * 60)


def _get_max_retry_attempts() -> int:
    from app.settings import get_setting

    try:
        val = int(get_setting("MAX_RETRY_ATTEMPTS") or 10)
    except (TypeError, ValueError):
        val = 10
    return max(1, min(50, val))


def _read_json_internal(key: str) -> dict[str, Any] | None:
    from app.settings import get_internal

    raw = get_internal(key)
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except ValueError:
            return None
    return None


def _write_json_internal(key: str, data: dict[str, Any]) -> None:
    from app.settings import set_internal

    set_internal(key, data)


def _register_settings_hooks() -> None:
    """Register hot-reload hooks on app.settings (spec 7.3 C-03)."""
    global _hooks_registered
    if _hooks_registered:
        return
    try:
        from app.settings import on_change
    except ImportError:
        return

    def _on_interval_change(_new_val: Any = None) -> None:
        wake_fetch()

    def _on_ai_concurrency_change(_new_val: Any = None) -> None:
        wake_ai()

    def _on_ai_key_change(new_val: Any = None) -> None:
        if str(new_val or "").strip() and _ai_paused and _ai_paused_by_auth:
            logger.info("检测到 OPENAI_API_KEY 更新，自动恢复因鉴权暂停的 AI 队列")
            resume_ai()
        else:
            wake_ai()

    def _on_ai_endpoint_change(_new_val: Any = None) -> None:
        wake_ai()

    on_change("FETCH_INTERVAL_MINUTES", _on_interval_change)
    on_change("AI_CONCURRENCY", _on_ai_concurrency_change)
    on_change("OPENAI_API_KEY", _on_ai_key_change)
    on_change("OPENAI_API_BASE", _on_ai_endpoint_change)
    on_change("OPENAI_MODEL", _on_ai_endpoint_change)
    _hooks_registered = True


# ---------------------------------------------------------------------------
# AI Queue & Lease Consumer (14.1, 14.2, 14.3)
# ---------------------------------------------------------------------------
def claim_due_memes(limit: int) -> list[dict[str, Any]]:
    """Claim up to `limit` due memes by extending next_attempt_at lease by 10 minutes (14.1)."""
    if limit <= 0:
        return []

    from sqlalchemy import select, update
    from sqlalchemy.orm import selectinload

    from app.database import session_scope
    from app.models import Meme
    from app.schemas import utcnow
    from app.settings import paths

    if not paths().db_path.is_file():
        return []

    now = utcnow()
    lease_until = now + timedelta(seconds=LEASE_SECONDS)

    with _state_lock:
        inflight_ids = set(_inflight.keys())

    with session_scope() as session:
        stmt = (
            select(Meme)
            .options(selectinload(Meme.assets))
            .where(
                Meme.next_attempt_at.is_not(None),
                Meme.next_attempt_at <= now,
            )
        )
        if inflight_ids:
            stmt = stmt.where(Meme.id.not_in(inflight_ids))
        stmt = stmt.order_by(Meme.next_attempt_at.asc(), Meme.id.asc()).limit(limit)
        memes = list(session.scalars(stmt).all())
        if not memes:
            return []

        claimed_ids = [m.id for m in memes]
        session.execute(
            update(Meme)
            .where(Meme.id.in_(claimed_ids))
            .values(next_attempt_at=lease_until)
        )

        claimed_info: list[dict[str, Any]] = []
        for m in memes:
            assets_sorted = sorted(list(m.assets or []), key=lambda a: a.sort_order)
            claimed_info.append(
                {
                    "id": m.id,
                    "title": m.title or "",
                    "images": len(assets_sorted),
                    "filenames": [a.filename for a in assets_sorted],
                    "message_text": m.message_text or "",
                    "analysis_status": m.analysis_status,
                    "initial_tags": list(m.tags or []) if m.analysis_status != "success" else [],
                }
            )
        return claimed_info


def count_queue_pending() -> int:
    """Count due memes waiting in queue (excluding currently inflight items)."""
    from sqlalchemy import func, select

    from app.database import session_scope
    from app.models import Meme
    from app.schemas import utcnow
    from app.settings import paths

    if not paths().db_path.is_file():
        return 0

    now = utcnow()
    with _state_lock:
        inflight_ids = set(_inflight.keys())

    with session_scope() as session:
        stmt = select(func.count(Meme.id)).where(
            Meme.next_attempt_at.is_not(None),
            Meme.next_attempt_at <= now,
        )
        if inflight_ids:
            stmt = stmt.where(Meme.id.not_in(inflight_ids))
        return int(session.scalar(stmt) or 0)


async def process_single_ai_item(item: dict[str, Any]) -> None:
    """Analyze one leased meme and apply 14.2/14.3 state transitions."""
    global _ai_round_done, _ai_round_success, _ai_round_failed

    from app.database import session_scope
    from app.models import Meme
    from app.schemas import utcnow
    from app.services.ai_analyzer import (
        AIAuthError,
        AIRejectedError,
        AIRetryableError,
        analyze_meme_images,
    )
    from app.settings import paths

    meme_id: int = item["id"]
    uploads_dir = paths().uploads_dir
    image_paths = [uploads_dir / fname for fname in item["filenames"]]

    try:
        missing = [p.name for p in image_paths if not p.is_file()]
        if missing:
            raise AIRetryableError(f"图片文件缺失: {', '.join(missing)}")

        output = await analyze_meme_images(
            image_paths,
            message_text=item["message_text"],
            initial_tags=item["initial_tags"],
        )

        with session_scope() as session:
            meme = session.get(Meme, meme_id)
            if meme is not None:
                meme.title = output.title
                meme.description = output.description
                meme.text_content = output.text_content
                meme.tags = output.tags
                meme.prompt_version = output.prompt_version
                meme.analysis_status = "success"
                meme.next_attempt_at = None
                meme.retry_count = 0
                meme.error_message = ""
                meme.is_manual_edited = False

        with _state_lock:
            _ai_round_done += 1
            _ai_round_success += 1
        record_ai_completion()
        logger.info("AI 分析完成 #%d: %s", meme_id, output.title)

    except asyncio.CancelledError:
        try:
            with session_scope() as session:
                meme = session.get(Meme, meme_id)
                if meme is not None and meme.next_attempt_at is not None:
                    meme.next_attempt_at = utcnow()
        except Exception:
            pass
        raise

    except AIAuthError as exc:
        err_msg = str(exc)
        logger.error("AI 鉴权失败，暂停 AI 队列 (#%d): %s", meme_id, err_msg)
        pause_ai(err_msg, by_auth=True)
        with session_scope() as session:
            meme = session.get(Meme, meme_id)
            if meme is not None:
                # 13.4: do NOT increment retry_count; put back at now
                meme.next_attempt_at = utcnow()
                meme.error_message = err_msg

    except AIRejectedError as exc:
        err_msg = str(exc)
        logger.warning("AI 内容安全拒绝 (#%d): %s", meme_id, err_msg)
        with session_scope() as session:
            meme = session.get(Meme, meme_id)
            if meme is not None:
                meme.analysis_status = "rejected"
                meme.next_attempt_at = None
                meme.error_message = err_msg
        with _state_lock:
            _ai_round_done += 1
            _ai_round_failed += 1
        record_ai_completion()

    except Exception as exc:
        err_msg = str(exc)
        logger.warning("AI 分析临时失败 (#%d): %s", meme_id, err_msg)
        max_retries = _get_max_retry_attempts()
        now = utcnow()
        with session_scope() as session:
            meme = session.get(Meme, meme_id)
            if meme is not None:
                if meme.analysis_status == "success":
                    # 14.2: reanalyze of an already-successful meme preserves original content, no auto-retry
                    meme.error_message = err_msg
                    meme.next_attempt_at = None
                else:
                    new_retry = int(meme.retry_count or 0) + 1
                    meme.retry_count = new_retry
                    meme.error_message = err_msg
                    if new_retry >= max_retries:
                        meme.analysis_status = "failed"
                        meme.next_attempt_at = None
                    else:
                        meme.analysis_status = "pending"
                        meme.next_attempt_at = now + compute_backoff_delay(new_retry)
        with _state_lock:
            _ai_round_done += 1
            _ai_round_failed += 1
        record_ai_completion()

    finally:
        with _state_lock:
            _inflight.pop(meme_id, None)
        wake_ai()


def _maybe_finish_ai_round(queue_pending: int) -> None:
    """If an active AI round has drained to idle (and isn't paused), persist _last_ai_summary."""
    global _ai_round_active, _ai_round_done, _ai_round_success, _ai_round_failed
    from app.schemas import iso_z, utcnow

    summary: dict[str, Any] | None = None
    with _state_lock:
        if (
            _ai_round_active
            and not _ai_paused
            and len(_inflight) == 0
            and queue_pending == 0
        ):
            if _ai_round_done > 0:
                summary = {
                    "finished_at": iso_z(utcnow()),
                    "success": _ai_round_success,
                    "failed": _ai_round_failed,
                }
            _ai_round_active = False
            _ai_round_done = 0
            _ai_round_success = 0
            _ai_round_failed = 0

    if summary is not None:
        _write_json_internal(LAST_AI_SUMMARY_KEY, summary)


async def _ai_loop() -> None:
    """Main AI consumer loop (spec 14.1)."""
    global _ai_round_active, _ai_round_done, _ai_round_success, _ai_round_failed
    from app.services.ai_analyzer import is_ai_configured

    inflight_tasks: set[asyncio.Task[Any]] = set()
    try:
        while True:
            if _ai_wake_event is not None:
                _ai_wake_event.clear()

            configured = is_ai_configured()
            if configured and not _ai_paused:
                concurrency = _get_ai_concurrency()
                with _state_lock:
                    free_slots = max(0, concurrency - len(_inflight))

                if free_slots > 0:
                    claimed = await asyncio.to_thread(claim_due_memes, free_slots)
                    if claimed:
                        with _state_lock:
                            if not _ai_round_active:
                                _ai_round_active = True
                                _ai_round_done = 0
                                _ai_round_success = 0
                                _ai_round_failed = 0
                            for item in claimed:
                                _inflight[item["id"]] = {
                                    "id": item["id"],
                                    "title": item["title"],
                                    "images": item["images"],
                                }
                        for item in claimed:
                            t = _track_task(
                                process_single_ai_item(item),
                                name=f"ai-item-{item['id']}",
                            )
                            inflight_tasks.add(t)
                            t.add_done_callback(inflight_tasks.discard)

            with _state_lock:
                has_inflight = bool(_inflight)
                round_active = _ai_round_active
                paused = _ai_paused
            if round_active and not has_inflight and not paused:
                pending = await asyncio.to_thread(count_queue_pending)
                _maybe_finish_ai_round(pending)

            waitables: list[asyncio.Future[Any]] = list(inflight_tasks)
            wake_task: asyncio.Task[Any] | None = None
            if _ai_wake_event is not None:
                wake_task = asyncio.create_task(_ai_wake_event.wait())
                waitables.append(wake_task)

            try:
                if waitables:
                    await asyncio.wait(
                        waitables,
                        timeout=AI_POLL_INTERVAL_SECONDS,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                else:
                    await asyncio.sleep(AI_POLL_INTERVAL_SECONDS)
            finally:
                if wake_task is not None and not wake_task.done():
                    wake_task.cancel()
                    try:
                        await wake_task
                    except asyncio.CancelledError:
                        pass
    except asyncio.CancelledError:
        raise


# ---------------------------------------------------------------------------
# Discord Fetch Loop & Mutex (14.4)
# ---------------------------------------------------------------------------
def _try_acquire_fetch() -> bool:
    global _fetch_busy
    with _state_lock:
        if _fetch_busy:
            return False
        _fetch_busy = True
        return True


def _release_fetch() -> None:
    global _fetch_busy
    with _state_lock:
        _fetch_busy = False


async def _execute_fetch(
    *,
    source_id: int | None = None,
    rescan: bool = False,
    _already_claimed: bool = False,
) -> dict[str, Any]:
    """Run sync_all / sync_source / rescan under the fetch mutex and record _last_fetch_summary."""
    from app.schemas import iso_z, utcnow
    from app.services import sync as sync_service

    if not _already_claimed and not _try_acquire_fetch():
        return {"status": "busy"}

    lock = _fetch_lock
    started = time.perf_counter()
    try:
        if lock is not None:
            await lock.acquire()
        try:
            configured = _is_discord_configured()
            _fetch_progress.reset(running=True, configured=configured)
            if not configured:
                logger.info("Discord Bot Token 未配置，跳过本次抓取")
                return {"status": "unconfigured"}

            if source_id is None:
                await sync_service.sync_all(_fetch_progress)
            elif rescan:
                await sync_service.rescan(source_id, _fetch_progress)
            else:
                await sync_service.sync_source(source_id, _fetch_progress)

            duration_s = round(time.perf_counter() - started, 1)
            summary = {
                "finished_at": iso_z(utcnow()),
                "duration_s": duration_s,
                "messages_scanned": _fetch_progress.messages_scanned,
                "created": _fetch_progress.created,
                "skipped": _fetch_progress.skipped,
                "errors": _fetch_progress.errors,
            }
            await asyncio.to_thread(_write_json_internal, LAST_FETCH_SUMMARY_KEY, summary)
            return {"status": "ok", **summary}
        finally:
            _fetch_progress.running = False
            if lock is not None and lock.locked():
                lock.release()
    finally:
        _release_fetch()


async def run_fetch_all() -> dict[str, Any]:
    """Await a full Discord sync_all run; returns {'status': 'busy'} if already running."""
    return await _execute_fetch(source_id=None)


async def run_fetch_source(source_id: int) -> dict[str, Any]:
    """Await a single-source sync run; returns {'status': 'busy'} if already running."""
    return await _execute_fetch(source_id=source_id)


async def run_rescan_source(source_id: int) -> dict[str, Any]:
    """Await a single-source rescan run; returns {'status': 'busy'} if already running."""
    return await _execute_fetch(source_id=source_id, rescan=True)


def trigger_fetch_all() -> dict[str, Any]:
    """Trigger sync_all in background (callable from sync def routes); returns {'status': 'busy'|'started'}."""
    if not _try_acquire_fetch():
        return {"status": "busy"}
    if not _schedule_background(
        _execute_fetch(source_id=None, _already_claimed=True),
        name="manual-fetch-all",
    ):
        _release_fetch()
        return {"status": "stopped"}
    return {"status": "started"}


def trigger_fetch_source(source_id: int) -> dict[str, Any]:
    """Trigger sync_source(source_id) in background; returns {'status': 'busy'|'started'}."""
    if not _try_acquire_fetch():
        return {"status": "busy"}
    if not _schedule_background(
        _execute_fetch(source_id=source_id, _already_claimed=True),
        name=f"manual-fetch-{source_id}",
    ):
        _release_fetch()
        return {"status": "stopped"}
    return {"status": "started"}


def trigger_rescan_source(source_id: int) -> dict[str, Any]:
    """Trigger rescan(source_id) in background; returns {'status': 'busy'|'started'}."""
    if not _try_acquire_fetch():
        return {"status": "busy"}
    if not _schedule_background(
        _execute_fetch(source_id=source_id, rescan=True, _already_claimed=True),
        name=f"manual-rescan-{source_id}",
    ):
        _release_fetch()
        return {"status": "stopped"}
    return {"status": "started"}


async def _wait_or_wake(ev: asyncio.Event | None, timeout_s: float) -> None:
    if ev is None:
        await asyncio.sleep(timeout_s)
        return
    ev.clear()
    try:
        await asyncio.wait_for(ev.wait(), timeout=timeout_s)
    except TimeoutError:
        pass


async def _fetch_loop() -> None:
    """Periodic fetch loop: wait 10s on startup, then sync_all + sleep FETCH_INTERVAL_MINUTES (14.4)."""
    try:
        await _wait_or_wake(_fetch_wake_event, INITIAL_FETCH_DELAY_SECONDS)
        while True:
            if _is_discord_configured():
                try:
                    await run_fetch_all()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("定时 Discord 抓取异常")
            else:
                _fetch_progress.configured = False

            interval_s = _get_fetch_interval_seconds()
            await _wait_or_wake(_fetch_wake_event, interval_s)
    except asyncio.CancelledError:
        raise


# ---------------------------------------------------------------------------
# Maintenance Single-Channel Runner (14.4, 9.2(9), 15.2, 16.6, 18.2, 21.5)
# ---------------------------------------------------------------------------
def _try_acquire_maintenance() -> bool:
    global _maintenance_busy
    with _state_lock:
        if _maintenance_busy:
            return False
        _maintenance_busy = True
        return True


def _release_maintenance() -> None:
    global _maintenance_busy
    with _state_lock:
        _maintenance_busy = False


def scan_orphan_files() -> dict[str, Any]:
    """Scan uploads/ and thumbs/ for files not referenced by any MemeAsset (21.5)."""
    from sqlalchemy import select

    from app.database import session_scope
    from app.models import MemeAsset
    from app.settings import paths

    p_cfg = paths()
    uploads_dir = p_cfg.uploads_dir
    thumbs_dir = p_cfg.thumbs_dir

    known_uploads: set[str] = set()
    known_thumbs: set[str] = set()
    if p_cfg.db_path.is_file():
        with session_scope() as session:
            rows = session.execute(
                select(
                    MemeAsset.filename,
                    MemeAsset.thumb_filename,
                    MemeAsset.preview_filename,
                )
            ).all()
        known_uploads = {r[0] for r in rows if r[0]}
        known_thumbs = {r[1] for r in rows if r[1]} | {r[2] for r in rows if r[2]}

    orphan_paths: list[Path] = []
    total_bytes = 0

    if uploads_dir.is_dir():
        for p in uploads_dir.iterdir():
            if p.is_file() and not p.name.startswith(".") and p.name not in known_uploads:
                orphan_paths.append(p)
                total_bytes += p.stat().st_size

    if thumbs_dir.is_dir():
        for p in thumbs_dir.iterdir():
            if p.is_file() and not p.name.startswith(".") and p.name not in known_thumbs:
                orphan_paths.append(p)
                total_bytes += p.stat().st_size

    return {
        "count": len(orphan_paths),
        "total_bytes": total_bytes,
        "paths": orphan_paths,
        "files": [str(p.name) for p in orphan_paths],
    }


def _needs_startup_backfill() -> bool:
    """Return True if any asset is missing thumb_filename, phash, or dhash (spec 9.2 step 9)."""
    from app.settings import paths

    if not paths().db_path.is_file():
        return False

    try:
        from app.migrate import needs_backfill

        return bool(needs_backfill())
    except ImportError:
        pass

    from sqlalchemy import or_, select

    from app.database import session_scope
    from app.models import MemeAsset

    with session_scope() as session:
        row = session.scalar(
            select(MemeAsset.id)
            .where(
                or_(
                    MemeAsset.thumb_filename.is_(None),
                    MemeAsset.phash.is_(None),
                    MemeAsset.dhash.is_(None),
                )
            )
            .limit(1)
        )
        return row is not None


def _backfill_single_asset(asset_id: int) -> tuple[int, str | None, str | None] | None:
    """Generate missing thumbnail/preview/hashes for one asset in a worker thread."""
    from app.database import session_scope
    from app.models import MemeAsset
    from app.services import image_proc
    from app.settings import paths

    p_cfg = paths()
    uploads_dir = p_cfg.uploads_dir
    thumbs_dir = p_cfg.thumbs_dir
    thumbs_dir.mkdir(parents=True, exist_ok=True)

    with session_scope() as session:
        asset = session.get(MemeAsset, asset_id)
        if asset is None:
            return None
        src_path = uploads_dir / asset.filename
        if not src_path.is_file():
            return None
        data = src_path.read_bytes()
        sha256 = asset.sha256 or hashlib.sha256(data).hexdigest()

        thumb_name = asset.thumb_filename
        if not thumb_name:
            thumb_name = image_proc.write_thumbnail(data, thumbs_dir, sha256)

        preview_name = asset.preview_filename
        if not preview_name and asset.is_animated:
            preview_name = image_proc.write_animated_preview(data, thumbs_dir, sha256)

        phash = asset.phash
        dhash = asset.dhash
        if not phash or not dhash:
            phash, dhash = image_proc.compute_hashes(data)

        asset.sha256 = sha256
        asset.thumb_filename = thumb_name
        asset.preview_filename = preview_name
        asset.phash = phash
        asset.dhash = dhash
        return (asset.meme_id, phash, dhash)


async def _run_backfill() -> dict[str, Any]:
    from sqlalchemy import or_, select

    from app.database import session_scope
    from app.models import MemeAsset

    with session_scope() as session:
        asset_ids = list(
            session.scalars(
                select(MemeAsset.id).where(
                    or_(
                        MemeAsset.thumb_filename.is_(None),
                        MemeAsset.phash.is_(None),
                        MemeAsset.dhash.is_(None),
                    )
                )
            ).all()
        )

    try:
        from app.services import hash_index
    except ImportError:
        hash_index = None  # type: ignore[assignment]

    _maintenance_progress.total = len(asset_ids)
    updated = 0
    for aid in asset_ids:
        res = await asyncio.to_thread(_backfill_single_asset, aid)
        if res is not None:
            meme_id, phash, dhash = res
            updated += 1
            if hash_index is not None and phash and dhash:
                add_fn = getattr(hash_index, "add_asset", None) or getattr(
                    hash_index, "add", None
                )
                if add_fn is not None:
                    add_fn(aid, meme_id, phash, dhash)
        _maintenance_progress.done += 1

    if updated > 0 and hash_index is not None:
        recompute_fn = (
            getattr(hash_index, "recompute_all_similar_pairs", None)
            or getattr(hash_index, "recompute_all", None)
            or getattr(hash_index, "rebuild_similar_pairs", None)
        )
        if recompute_fn is not None:
            await asyncio.to_thread(recompute_fn)

    return {"updated": updated, "total": len(asset_ids)}


async def _run_similar() -> dict[str, Any]:
    from app.services import hash_index

    recompute_fn = (
        getattr(hash_index, "recompute_all_similar_pairs", None)
        or getattr(hash_index, "recompute_all", None)
        or getattr(hash_index, "rebuild_similar_pairs", None)
    )
    if recompute_fn is None:
        raise RuntimeError("hash_index 尚未提供全量重算函数")

    _maintenance_progress.total = 1
    res = await asyncio.to_thread(recompute_fn)
    _maintenance_progress.done = 1
    return {"pairs": res if isinstance(res, int) else 0}


def _rebuild_fts_batch(meme_ids: list[int]) -> None:
    from sqlalchemy import text

    from app.database import session_scope

    if not meme_ids:
        return
    placeholders = ", ".join(f":id_{i}" for i in range(len(meme_ids)))
    params = {f"id_{i}": mid for i, mid in enumerate(meme_ids)}
    with session_scope() as session:
        session.execute(
            text(
                f"""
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
                WHERE id IN ({placeholders}) AND analysis_status = 'success'
                """
            ),
            params,
        )


async def _run_reindex() -> dict[str, Any]:
    from sqlalchemy import select, text

    from app.database import session_scope
    from app.models import Meme

    def _prepare_reindex() -> list[int]:
        with session_scope() as session:
            session.execute(text("DELETE FROM memes_fts"))
            return list(
                session.scalars(
                    select(Meme.id)
                    .where(Meme.analysis_status == "success")
                    .order_by(Meme.id.asc())
                ).all()
            )

    ids = await asyncio.to_thread(_prepare_reindex)
    _maintenance_progress.total = len(ids)
    batch_size = 100
    for idx in range(0, len(ids), batch_size):
        chunk = ids[idx : idx + batch_size]
        await asyncio.to_thread(_rebuild_fts_batch, chunk)
        _maintenance_progress.done += len(chunk)
    return {"indexed": len(ids)}


async def _run_orphans() -> dict[str, Any]:
    scan = await asyncio.to_thread(scan_orphan_files)
    orphan_paths: list[Path] = scan["paths"]
    _maintenance_progress.total = len(orphan_paths)
    deleted = 0
    freed_bytes = 0
    for p in orphan_paths:
        try:
            size = await asyncio.to_thread(lambda path=p: path.stat().st_size)
            await asyncio.to_thread(p.unlink, True)
            deleted += 1
            freed_bytes += size
        except OSError as exc:
            logger.warning("删除孤立文件失败 %s: %s", p, exc)
        _maintenance_progress.done += 1
    return {"deleted": deleted, "freed_bytes": freed_bytes}


async def _execute_maintenance(kind: str, *, _already_claimed: bool = False) -> dict[str, Any]:
    if kind not in MAINTENANCE_NAMES:
        raise ValueError(f"未知的维护任务类型: {kind}")

    if not _already_claimed and not _try_acquire_maintenance():
        return {"status": "busy"}

    lock = _maintenance_lock
    try:
        if lock is not None:
            await lock.acquire()
        name = MAINTENANCE_NAMES[kind]
        _maintenance_progress.start_task(name, total=0)
        logger.info("开始维护任务：%s", name)
        try:
            if kind == "backfill":
                detail = await _run_backfill()
            elif kind == "similar":
                detail = await _run_similar()
            elif kind == "reindex":
                detail = await _run_reindex()
            else:
                detail = await _run_orphans()
            logger.info("维护任务完成：%s (%s)", name, detail)
            return {"status": "ok", "name": name, **detail}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("维护任务异常：%s", name)
            return {"status": "error", "name": name, "error": str(exc)}
        finally:
            _maintenance_progress.finish_task()
            if lock is not None and lock.locked():
                lock.release()
    finally:
        _release_maintenance()


async def run_maintenance(kind: str) -> dict[str, Any]:
    """Await a maintenance task ('backfill'|'similar'|'reindex'|'orphans'); returns busy if active."""
    return await _execute_maintenance(kind)


def trigger_maintenance(kind: str) -> dict[str, Any]:
    """Schedule a maintenance task in background (callable from sync def routes)."""
    if kind not in MAINTENANCE_NAMES:
        raise ValueError(f"未知的维护任务类型: {kind}")
    if not _try_acquire_maintenance():
        return {"status": "busy"}
    if not _schedule_background(
        _execute_maintenance(kind, _already_claimed=True),
        name=f"maintenance-{kind}",
    ):
        _release_maintenance()
        return {"status": "stopped"}
    return {"status": "started", "name": MAINTENANCE_NAMES[kind]}


def _schedule_background(coro: Any, *, name: str) -> bool:
    """Schedule a coroutine into _tasks on the worker event loop from any thread."""
    loop = _loop
    if loop is None or loop.is_closed() or not _running:
        coro.close()
        return False

    if threading.get_ident() == _loop_thread_id:
        _track_task(coro, name=name)
        return True

    def _spawn() -> None:
        if _running and not loop.is_closed():
            _track_task(coro, name=name)
        else:
            coro.close()

    try:
        loop.call_soon_threadsafe(_spawn)
        return True
    except RuntimeError:
        coro.close()
        return False


# ---------------------------------------------------------------------------
# Status Snapshot & ETA (spec 14.5 + CONVENTIONS §2 + Round 2 public status)
# ---------------------------------------------------------------------------
def _read_logs_since(since: int) -> tuple[list[dict[str, Any]], int]:
    from app.logbuf import get_logs_since

    return get_logs_since(since=since, limit=STATUS_LOG_LIMIT)


def _count_meme_summary() -> dict[str, int]:
    """Count memes grouped by analysis_status for public progress overview."""
    from sqlalchemy import func, select
    from sqlalchemy.exc import OperationalError

    from app.database import session_scope
    from app.models import Meme
    from app.settings import paths

    if not paths().db_path.is_file():
        return {"total": 0, "success": 0, "pending": 0, "failed": 0}

    try:
        with session_scope() as session:
            rows = session.execute(
                select(Meme.analysis_status, func.count(Meme.id)).group_by(
                    Meme.analysis_status
                )
            ).all()
    except OperationalError:
        return {"total": 0, "success": 0, "pending": 0, "failed": 0}

    by_status = {str(status): int(cnt or 0) for status, cnt in rows}
    total = sum(by_status.values())
    return {
        "total": total,
        "success": by_status.get("success", 0),
        "pending": by_status.get("pending", 0),
        "failed": by_status.get("failed", 0),
    }


def _sanitize_last_fetch(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    return {
        "finished_at": raw.get("finished_at"),
        "duration_s": float(raw.get("duration_s", 0.0) or 0.0),
        "messages_scanned": int(raw.get("messages_scanned", 0) or 0),
        "created": int(raw.get("created", 0) or 0),
        "skipped": int(raw.get("skipped", 0) or 0),
        "errors": int(raw.get("errors", 0) or 0),
    }


def _sanitize_last_ai(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    return {
        "finished_at": raw.get("finished_at"),
        "success": int(raw.get("success", 0) or 0),
        "failed": int(raw.get("failed", 0) or 0),
    }


def get_status(since: int = 0) -> dict[str, Any]:
    """Build GET /api/admin/status?since=<seq> response (spec 14.5 + CONVENTIONS §2 ETA)."""
    from app.services.ai_analyzer import is_ai_configured

    discord_configured = _is_discord_configured()
    ai_configured = is_ai_configured()
    queue_pending = count_queue_pending()
    _maybe_finish_ai_round(queue_pending)

    now_mono = time.monotonic()
    with _state_lock:
        paused = _ai_paused
        pause_reason = _ai_pause_reason
        current_items = list(_inflight.values())
        inflight_count = len(current_items)
        round_done = _ai_round_done
        round_success = _ai_round_success
        round_failed = _ai_round_failed
        times_snapshot = list(_completion_times)

    remaining = inflight_count + queue_pending
    round_total = round_done + remaining
    rate_per_min, ai_eta_s = compute_ai_eta(
        times_snapshot,
        now=now_mono,
        remaining=remaining,
        configured=ai_configured,
        paused=paused,
    )

    ai_status = AIProgress(
        configured=ai_configured,
        paused=paused,
        pause_reason=pause_reason,
        queue_pending=queue_pending,
        round_done=round_done,
        round_total=round_total,
        success=round_success,
        failed=round_failed,
        current=current_items,
        rate_per_min=rate_per_min,
        eta_s=ai_eta_s,
    )

    logs, latest_seq = _read_logs_since(since)

    return {
        "fetch": _fetch_progress.to_dict(configured=discord_configured),
        "ai": ai_status.to_dict(),
        "maintenance": _maintenance_progress.to_dict(now_mono=now_mono),
        "last_fetch": _read_json_internal(LAST_FETCH_SUMMARY_KEY),
        "last_ai": _read_json_internal(LAST_AI_SUMMARY_KEY),
        "logs": logs,
        "latest_seq": latest_seq,
    }


def get_public_status() -> dict[str, Any]:
    """Build sanitized public GET /api/status response (Round 2 §2 / SEC-06).

    Excludes logs, latest_seq, pause_reason, unpublished current items, and raw errors.
    """
    from app.services.ai_analyzer import is_ai_configured

    discord_configured = _is_discord_configured()
    ai_configured = is_ai_configured()
    queue_pending = count_queue_pending()
    _maybe_finish_ai_round(queue_pending)

    now_mono = time.monotonic()
    with _state_lock:
        paused = _ai_paused
        inflight_count = len(_inflight)
        round_done = _ai_round_done
        round_success = _ai_round_success
        round_failed = _ai_round_failed
        times_snapshot = list(_completion_times)

    remaining = inflight_count + queue_pending
    round_total = round_done + remaining
    rate_per_min, ai_eta_s = compute_ai_eta(
        times_snapshot,
        now=now_mono,
        remaining=remaining,
        configured=ai_configured,
        paused=paused,
    )

    public_fetch = _fetch_progress.to_dict(configured=discord_configured)
    public_fetch["source_name"] = ""

    return {
        "fetch": public_fetch,
        "ai": {
            "configured": ai_configured,
            "paused": paused,
            "queue_pending": queue_pending,
            "round_done": round_done,
            "round_total": round_total,
            "success": round_success,
            "failed": round_failed,
            "active_count": inflight_count,
            "rate_per_min": rate_per_min,
            "eta_s": ai_eta_s,
        },
        "maintenance": _maintenance_progress.to_dict(now_mono=now_mono),
        "last_fetch": _sanitize_last_fetch(_read_json_internal(LAST_FETCH_SUMMARY_KEY)),
        "last_ai": _sanitize_last_ai(_read_json_internal(LAST_AI_SUMMARY_KEY)),
        "summary": _count_meme_summary(),
    }


# ---------------------------------------------------------------------------
# Lifecycle start() / stop() (E-03, E-04, 9.2 step 9)
# ---------------------------------------------------------------------------
async def start() -> None:
    """Initialize synchronization primitives, register hooks, and spawn background loops."""
    global _loop, _loop_thread_id, _running
    global _ai_wake_event, _fetch_wake_event, _fetch_lock, _maintenance_lock

    if _running:
        return

    _loop = asyncio.get_running_loop()
    _loop_thread_id = threading.get_ident()
    _ai_wake_event = asyncio.Event()
    _fetch_wake_event = asyncio.Event()
    _fetch_lock = asyncio.Lock()
    _maintenance_lock = asyncio.Lock()
    _running = True

    _register_settings_hooks()

    _track_task(_ai_loop(), name="worker-ai-loop")
    _track_task(_fetch_loop(), name="worker-fetch-loop")

    # Spec 9.2 step 9: auto-trigger backfill on startup if any asset lacks thumb or hashes
    try:
        if await asyncio.to_thread(_needs_startup_backfill):
            logger.info("检测到缺失缩略图或感知哈希的资产，自动启动回填任务")
            trigger_maintenance("backfill")
    except Exception:
        logger.exception("检查启动回填需求时出错")


async def stop() -> None:
    """Cancel all tracked background tasks and wait for clean termination (E-04)."""
    global _running, _loop, _loop_thread_id, _fetch_busy, _maintenance_busy
    _running = False

    pending_tasks = list(_tasks)
    for task in pending_tasks:
        task.cancel()
    if pending_tasks:
        await asyncio.gather(*pending_tasks, return_exceptions=True)
    _tasks.clear()

    with _state_lock:
        _inflight.clear()
        _fetch_busy = False
        _maintenance_busy = False
    _fetch_progress.running = False
    _maintenance_progress.finish_task()
    _loop = None
    _loop_thread_id = None
