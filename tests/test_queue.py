"""T-05 Queue, AI Analyzer, Retry Backoff, Lease, Hot-Reload, and ETA tests."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import hashlib
import io
import json
from pathlib import Path
from typing import Any

import httpx
from PIL import Image
import pytest
import respx
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database import session_scope
from app.logbuf import append_log
from app.models import Meme, MemeAsset, TagAlias
from app.schemas import utcnow
from app.services import ai_analyzer, worker
from app.settings import get_internal, paths, save_settings


@pytest.fixture(autouse=True)
def _clean_worker_state() -> Any:
    worker.reset_worker_state_for_test()
    yield
    worker.reset_worker_state_for_test()


def _make_png_bytes(color: tuple[int, int, int] = (120, 180, 220)) -> bytes:
    img = Image.new("RGB", (64, 64), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _seed_meme(
    *,
    idx: int = 1,
    status: str = "pending",
    due_offset_s: float | None = -1.0,
    retry_count: int = 0,
    title: str = "",
    description: str = "",
    text_content: str = "",
    tags: list[str] | None = None,
    is_manual_edited: bool = False,
    message_text: str = "",
) -> int:
    """Create a real PNG file in isolated uploads/ and insert Meme + MemeAsset."""
    p_cfg = paths()
    p_cfg.ensure_dirs()

    png_bytes = _make_png_bytes(((idx * 37) % 255, (idx * 73) % 255, 150))
    sha = hashlib.sha256(png_bytes + f":{idx}".encode()).hexdigest()
    filename = f"{sha[:16]}.png"
    (p_cfg.uploads_dir / filename).write_bytes(png_bytes)

    now = utcnow()
    next_at = None if due_offset_s is None else (now + timedelta(seconds=due_offset_s))

    with session_scope() as session:
        meme = Meme(
            source_type="upload",
            title=title,
            description=description,
            text_content=text_content,
            tags=list(tags or []),
            group_hash=sha,
            message_text=message_text,
            posted_at=now,
            created_at=now,
            analysis_status=status,
            next_attempt_at=next_at,
            retry_count=retry_count,
            is_manual_edited=is_manual_edited,
        )
        session.add(meme)
        session.flush()
        asset = MemeAsset(
            meme_id=meme.id,
            sort_order=0,
            filename=filename,
            thumb_filename=f"{sha[:16]}.webp",
            mime_type="image/png",
            is_animated=False,
            width=64,
            height=64,
            file_size=len(png_bytes),
            sha256=sha,
            phash="8000000000000001",
            dhash="8000000000000001",
        )
        session.add(asset)
        session.flush()
        return meme.id


def _configure_ai(api_key: str = "sk-test-valid-key-1234") -> None:
    save_settings(
        {
            "OPENAI_API_BASE": "https://api.openai.com/v1",
            "OPENAI_API_KEY": api_key,
            "OPENAI_MODEL": "gpt-4o-mini",
        }
    )


def _chat_ok_json(
    *,
    title: str = "猫猫震惊",
    description: str = "一只瞪大眼睛的猫咪表情包",
    text_content: str = "啊？",
    tags: list[str] | None = None,
    fenced: bool = False,
) -> dict[str, Any]:
    obj = {
        "title": title,
        "description": description,
        "text_content": text_content,
        "tags": tags if tags is not None else ["猫咪", "震惊", "表情包", "搞笑"],
    }
    raw = json.dumps(obj, ensure_ascii=False)
    if fenced:
        raw = f"```json\n{raw}\n```"
    return {
        "id": "chatcmpl-test",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": raw},
            }
        ],
    }


# ---------------------------------------------------------------------------
# 1. Backoff & Lease Queue Mechanics (14.1, 14.3)
# ---------------------------------------------------------------------------
def test_backoff_schedule() -> None:
    assert worker.compute_backoff_delay(1) == timedelta(minutes=5)
    assert worker.compute_backoff_delay(2) == timedelta(minutes=15)
    assert worker.compute_backoff_delay(3) == timedelta(hours=1)
    assert worker.compute_backoff_delay(4) == timedelta(hours=4)
    assert worker.compute_backoff_delay(9) == timedelta(hours=4)


def test_lease_claim_and_expiration_recovery(db: Session) -> None:
    meme_id = _seed_meme(idx=1, status="pending", due_offset_s=-5.0)

    claimed = worker.claim_due_memes(3)
    assert [c["id"] for c in claimed] == [meme_id]

    # Lease set ~10 minutes into the future -> immediate re-claim returns nothing
    with session_scope() as session:
        m = session.get(Meme, meme_id)
        assert m is not None
        assert m.analysis_status == "pending"  # no 'processing' status (14.1)
        assert m.next_attempt_at is not None
        assert m.next_attempt_at > utcnow() + timedelta(minutes=9)

    assert worker.claim_due_memes(3) == []

    # Simulate process crash + lease expiration (next_attempt_at in the past)
    with session_scope() as session:
        m = session.get(Meme, meme_id)
        assert m is not None
        m.next_attempt_at = utcnow() - timedelta(seconds=1)

    reclaimed = worker.claim_due_memes(3)
    assert [c["id"] for c in reclaimed] == [meme_id]


# ---------------------------------------------------------------------------
# 2. All 14.2 State Transitions, 13.4 Error Classification, 14.3 Max Retries
# ---------------------------------------------------------------------------
def test_pending_to_success_with_initial_tags_and_alias(db: Session) -> None:
    _configure_ai()
    with session_scope() as session:
        session.add(TagAlias(source_tag="喵星人", target_tag="猫咪"))

    meme_id = _seed_meme(
        idx=2,
        status="pending",
        tags=["置顶标签"],
        is_manual_edited=True,
        message_text="群友发的图",
    )

    with respx.mock(assert_all_called=True) as router:
        route = router.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json=_chat_ok_json(
                    title="这是一个超过三十个字符的超长创意标题用来测试自动截断逻辑是否正常生效不会报错",
                    tags=["喵星人", "表情包", "日常", "测试"],  # 4 tags (fixes B-17)
                    fenced=True,
                ),
            )
        )
        claimed = worker.claim_due_memes(1)
        asyncio.run(worker.process_single_ai_item(claimed[0]))

        sent_body = json.loads(route.calls[0].request.content.decode("utf-8"))
        user_parts = sent_body["messages"][1]["content"]
        assert "消息配文" in user_parts[0]["text"]
        # Real PNG MIME instead of hardcoded image/jpeg (fixes B-21)
        img_part = next(p for p in user_parts if p["type"] == "image_url")
        assert img_part["image_url"]["url"].startswith("data:image/png;base64,")

    with session_scope() as session:
        m = session.get(Meme, meme_id)
        assert m is not None
        assert m.analysis_status == "success"
        assert m.next_attempt_at is None
        assert m.retry_count == 0
        assert m.error_message == ""
        assert m.is_manual_edited is False
        assert len(m.title) == 30
        # Initial tag preserved first + alias applied ("喵星人" -> "猫咪")
        assert m.tags[0] == "置顶标签"
        assert "猫咪" in m.tags
        assert "喵星人" not in m.tags
        assert len(m.prompt_version) == 8


def test_temporary_failures_backoff_and_reach_failed_at_10(db: Session) -> None:
    _configure_ai()
    meme_id = _seed_meme(idx=3, status="pending", retry_count=0)

    expected_delays = [
        timedelta(minutes=5),
        timedelta(minutes=15),
        timedelta(hours=1),
        timedelta(hours=4),
    ]

    with respx.mock() as router:
        router.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(503, json={"error": {"message": "overloaded"}})
        )

        for attempt in range(1, 11):
            with session_scope() as session:
                m = session.get(Meme, meme_id)
                assert m is not None
                m.next_attempt_at = utcnow() - timedelta(seconds=1)

            before = utcnow()
            claimed = worker.claim_due_memes(1)
            assert len(claimed) == 1
            asyncio.run(worker.process_single_ai_item(claimed[0]))

            with session_scope() as session:
                m = session.get(Meme, meme_id)
                assert m is not None
                assert m.retry_count == attempt
                assert "503" in m.error_message or "overloaded" in m.error_message

                if attempt < 10:
                    assert m.analysis_status == "pending"
                    assert m.next_attempt_at is not None
                    expected = expected_delays[min(attempt - 1, len(expected_delays) - 1)]
                    delta = m.next_attempt_at - before
                    assert expected - timedelta(seconds=5) <= delta <= expected + timedelta(seconds=10)
                else:
                    assert m.analysis_status == "failed"
                    assert m.next_attempt_at is None

    # Reset failed items -> back to pending, retry_count=0, next_attempt_at=now (14.3)
    res = worker.reset_failed_ai()
    assert res["reset"] == 1
    with session_scope() as session:
        m = session.get(Meme, meme_id)
        assert m is not None
        assert m.analysis_status == "pending"
        assert m.retry_count == 0
        assert m.next_attempt_at is not None
        assert m.next_attempt_at <= utcnow() + timedelta(seconds=2)


def test_auth_401_pauses_pool_without_incrementing_retry_and_key_change_resumes(db: Session) -> None:
    _configure_ai("sk-invalid-key-0000")
    worker._register_settings_hooks()
    meme_id = _seed_meme(idx=4, status="pending", retry_count=2)

    with respx.mock(assert_all_called=True) as router:
        router.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(401, json={"error": {"message": "Invalid API key"}})
        )
        claimed = worker.claim_due_memes(1)
        asyncio.run(worker.process_single_ai_item(claimed[0]))

    status = worker.get_status()
    assert status["ai"]["paused"] is True
    assert "401" in status["ai"]["pause_reason"]

    with session_scope() as session:
        m = session.get(Meme, meme_id)
        assert m is not None
        assert m.analysis_status == "pending"
        assert m.retry_count == 2  # NOT incremented!
        assert m.next_attempt_at is not None
        assert m.next_attempt_at <= utcnow() + timedelta(seconds=2)

    # Spec 7.3 C-03: updating OPENAI_API_KEY automatically resumes auth-paused AI pool
    save_settings({"OPENAI_API_KEY": "sk-updated-valid-key-9999"})
    assert worker.get_status()["ai"]["paused"] is False


def test_safety_rejection_marks_rejected_and_stops_retrying(db: Session) -> None:
    _configure_ai()
    meme_id = _seed_meme(idx=5, status="pending")

    with respx.mock(assert_all_called=True) as router:
        router.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "content_filter",
                            "message": {"role": "assistant", "content": None},
                        }
                    ]
                },
            )
        )
        claimed = worker.claim_due_memes(1)
        asyncio.run(worker.process_single_ai_item(claimed[0]))

    with session_scope() as session:
        m = session.get(Meme, meme_id)
        assert m is not None
        assert m.analysis_status == "rejected"
        assert m.next_attempt_at is None
        assert "安全" in m.error_message or "content_filter" in m.error_message

    assert worker.claim_due_memes(5) == []


def test_reanalyze_success_meme_stays_visible_and_preserves_content_on_failure(db: Session) -> None:
    _configure_ai()
    meme_id = _seed_meme(
        idx=6,
        status="success",
        due_offset_s=-1.0,  # queued for reanalyze!
        title="原标题保留",
        description="原描述保留",
        text_content="原文字",
        tags=["原标签"],
    )

    # B-09 & 14.2: While queued and even while leased in-flight, meme remains 'success' and in FTS!
    claimed = worker.claim_due_memes(1)
    assert len(claimed) == 1
    with session_scope() as session:
        m = session.get(Meme, meme_id)
        assert m is not None
        assert m.analysis_status == "success"
        fts_hit = session.execute(
            text("SELECT rowid FROM memes_fts WHERE rowid = :id"),
            {"id": meme_id},
        ).scalar()
        assert fts_hit == meme_id

    # Reanalyze fails -> preserves original content & status='success', next_attempt_at=None (no auto retry)
    with respx.mock(assert_all_called=True) as router:
        router.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(500, text="Internal Server Error")
        )
        asyncio.run(worker.process_single_ai_item(claimed[0]))

    with session_scope() as session:
        m = session.get(Meme, meme_id)
        assert m is not None
        assert m.analysis_status == "success"
        assert m.title == "原标题保留"
        assert m.description == "原描述保留"
        assert m.tags == ["原标签"]
        assert m.next_attempt_at is None
        assert "500" in m.error_message


def test_response_format_fallback_and_sixteen_tags_truncation(db: Session) -> None:
    _configure_ai()
    meme_id = _seed_meme(idx=7, status="pending")
    many_tags = [f"标签{i}" for i in range(1, 18)]  # 17 tags -> truncated to 15 (fixes B-17)

    with respx.mock() as router:
        call_count = 0

        def _handler(request: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            payload = json.loads(request.content.decode("utf-8"))
            if "response_format" in payload:
                return httpx.Response(
                    400,
                    json={"error": {"message": "response_format json_object is not supported"}},
                )
            return httpx.Response(200, json=_chat_ok_json(tags=many_tags))

        router.post("https://api.openai.com/v1/chat/completions").mock(side_effect=_handler)

        claimed = worker.claim_due_memes(1)
        asyncio.run(worker.process_single_ai_item(claimed[0]))
        assert call_count == 2  # 1st with response_format -> 400 -> retry without response_format -> 200

        # Persisted in _ai_no_json_mode -> next request skips response_format directly (1 call)
        no_json_list = get_internal("_ai_no_json_mode")
        assert "https://api.openai.com/v1|gpt-4o-mini" in no_json_list

        meme_id_2 = _seed_meme(idx=8, status="pending")
        claimed_2 = worker.claim_due_memes(1)
        asyncio.run(worker.process_single_ai_item(claimed_2[0]))
        assert call_count == 3

    with session_scope() as session:
        m = session.get(Meme, meme_id)
        assert m is not None
        assert m.analysis_status == "success"
        assert len(m.tags) == 15


def test_unconfigured_ai_does_not_mock_or_claim_tasks(db: Session) -> None:
    # OPENAI_API_KEY is empty by default -> unconfigured (fixes B-12)
    meme_id = _seed_meme(idx=9, status="pending")
    assert ai_analyzer.is_ai_configured() is False

    async def _run_briefly() -> None:
        await worker.start()
        try:
            worker.wake_ai()
            await asyncio.sleep(0.15)
        finally:
            await worker.stop()

    asyncio.run(_run_briefly())

    with session_scope() as session:
        m = session.get(Meme, meme_id)
        assert m is not None
        assert m.analysis_status == "pending"
        assert m.title == ""


def test_test_ai_helper(db: Session) -> None:
    unconf = asyncio.run(ai_analyzer.test_ai())
    assert unconf["ok"] is False
    assert "未配置" in unconf["error"]

    _configure_ai()
    with respx.mock(assert_all_called=True) as router:
        router.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(200, json=_chat_ok_json(title="测试通过"))
        )
        ok_res = asyncio.run(ai_analyzer.test_ai())
    assert ok_res["ok"] is True
    assert ok_res["parsed"] is True
    assert ok_res["result"]["title"] == "测试通过"


# ---------------------------------------------------------------------------
# 3. CONVENTIONS §2 ETA Unit Tests (AI Track & Maintenance Track)
# ---------------------------------------------------------------------------
def test_ai_eta_insufficient_window_returns_null() -> None:
    # 0 completions -> both rate_per_min and eta_s are None
    rate0, eta0 = worker.compute_ai_eta(
        [], now=1000.0, remaining=20, configured=True, paused=False
    )
    assert rate0 is None
    assert eta0 is None

    # 1 or 2 completions (< 3) -> eta_s is None
    rate2, eta2 = worker.compute_ai_eta(
        [980.0, 995.0], now=1000.0, remaining=20, configured=True, paused=False
    )
    assert rate2 == 2.0  # 2 items / min(span=1 min)
    assert eta2 is None


def test_ai_eta_speed_and_sliding_window_calculation() -> None:
    # Span < 1 min uses minimum 1.0 minute span: 6 items in 30s -> 6.0/min, remaining=15 -> 150s
    rate_short, eta_short = worker.compute_ai_eta(
        [970.0, 976.0, 982.0, 988.0, 994.0, 1000.0],
        now=1000.0,
        remaining=15,
        configured=True,
        paused=False,
    )
    assert rate_short == 6.0
    assert eta_short == 150

    # Multi-minute span: 21 items across 5 minutes (300s) -> 4.2/min, remaining=21 -> 300s
    times_5m = [700.0 + i * (300.0 / 20) for i in range(21)]
    rate_5m, eta_5m = worker.compute_ai_eta(
        times_5m,
        now=1000.0,
        remaining=21,
        configured=True,
        paused=False,
    )
    assert rate_5m == 4.2
    assert eta_5m == 300

    # Completions older than 10 minutes (>600s before now=2000) are evicted
    mixed = [1200.0, 1300.0, 1880.0, 1940.0, 2000.0]  # only last 3 within [1400, 2000], span=120s=2m -> 1.5/min
    rate_evict, eta_evict = worker.compute_ai_eta(
        mixed,
        now=2000.0,
        remaining=6,
        configured=True,
        paused=False,
    )
    assert rate_evict == 1.5
    assert eta_evict == 240

    # Window capped at latest 50 items
    sixty_items = [1000.0 + i * 2.0 for i in range(60)]  # now = 1118.0; latest 50 start at 1020.0 -> span=98s
    rate_cap, eta_cap = worker.compute_ai_eta(
        sixty_items,
        now=1118.0,
        remaining=50,
        configured=True,
        paused=False,
    )
    expected_raw = 50 / (98.0 / 60.0)
    assert rate_cap == round(expected_raw, 1)
    assert eta_cap == 98


def test_ai_eta_paused_unconfigured_or_zero_remaining_returns_null() -> None:
    times = [900.0, 930.0, 960.0, 990.0]
    # Paused -> eta_s is None
    _, eta_paused = worker.compute_ai_eta(
        times, now=1000.0, remaining=10, configured=True, paused=True
    )
    assert eta_paused is None

    # Unconfigured -> eta_s is None
    _, eta_unconf = worker.compute_ai_eta(
        times, now=1000.0, remaining=10, configured=False, paused=False
    )
    assert eta_unconf is None

    # Remaining == 0 -> eta_s is None
    _, eta_zero = worker.compute_ai_eta(
        times, now=1000.0, remaining=0, configured=True, paused=False
    )
    assert eta_zero is None


def test_maintenance_eta_calculation() -> None:
    # done < 3 -> None
    assert worker.compute_maintenance_eta(done=2, total=20, elapsed_s=4.0, running=True) is None
    # total == 0 -> None
    assert worker.compute_maintenance_eta(done=5, total=0, elapsed_s=4.0, running=True) is None
    # not running -> None
    assert worker.compute_maintenance_eta(done=5, total=20, elapsed_s=4.0, running=False) is None
    # done=5 in 10s -> 0.5/s; remaining=15 -> 30s
    assert worker.compute_maintenance_eta(done=5, total=20, elapsed_s=10.0, running=True) == 30

    prog = worker.MaintenanceProgress()
    prog.start_task("补全缩略图与哈希", total=40, now_mono=100.0)
    prog.done = 10
    snap = prog.to_dict(now_mono=105.0)  # 10 done in 5s = 2/s, remaining 30 -> 15s
    assert snap == {
        "running": True,
        "name": "补全缩略图与哈希",
        "done": 10,
        "total": 40,
        "eta_s": 15,
    }


# ---------------------------------------------------------------------------
# 4. Status Polling, Mutexes (Busy), Orphans/Reindex Maintenance, Lifecycle stop()
# ---------------------------------------------------------------------------
def test_get_status_logs_and_eta_snapshot(db: Session) -> None:
    _configure_ai()
    _seed_meme(idx=10, status="pending")
    _seed_meme(idx=11, status="pending")

    now_m = 5000.0
    for offset in (-60.0, -30.0, -10.0):
        worker.record_ai_completion(now_m + offset)

    e1 = append_log("INFO", "first log")
    e2 = append_log("WARNING", "second log")

    st = worker.get_status(since=e1["seq"])
    assert st["ai"]["configured"] is True
    assert st["ai"]["queue_pending"] == 2
    assert len(st["logs"]) == 1
    assert st["logs"][0]["seq"] == e2["seq"]
    assert st["latest_seq"] >= e2["seq"]
    assert "eta_s" in st["maintenance"]


def test_fetch_and_maintenance_mutex_busy_and_stop_cleanup(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    save_settings({"DISCORD_BOT_TOKEN": "bot-token-xyz"})

    gate = asyncio.Event()
    entered = asyncio.Event()

    async def _slow_sync_all(progress: worker.FetchProgress) -> dict[str, Any]:
        progress.source_total = 2
        progress.source_index = 1
        progress.messages_scanned = 10
        entered.set()
        await gate.wait()
        return {"ok": True}

    monkeypatch.setattr("app.services.sync.sync_all", _slow_sync_all)

    # Create an orphan file to test orphans maintenance too
    orphan_file = paths().uploads_dir / "orphan_unreferenced.png"
    paths().ensure_dirs()
    orphan_file.write_bytes(b"orphan-bytes")

    async def _scenario() -> None:
        await worker.start()
        try:
            t1 = asyncio.create_task(worker.run_fetch_all())
            await entered.wait()
            # Concurrent fetch returns busy (14.4)
            busy_res = await worker.run_fetch_all()
            assert busy_res == {"status": "busy"}
            assert worker.trigger_fetch_all() == {"status": "busy"}

            gate.set()
            done_res = await t1
            assert done_res["status"] == "ok"
            assert worker.get_status()["last_fetch"]["messages_scanned"] == 10

            # Run orphans maintenance
            maint_res = await worker.run_maintenance("orphans")
            assert maint_res["status"] == "ok"
            assert maint_res["deleted"] == 1
            assert not orphan_file.exists()

            # Run reindex maintenance
            reindex_res = await worker.run_maintenance("reindex")
            assert reindex_res["status"] == "ok"
        finally:
            await worker.stop()
            assert len(worker._tasks) == 0

    asyncio.run(_scenario())


def test_backfill_and_similar_maintenance_and_ai_round_summary(db: Session) -> None:
    """Verify startup/manual backfill generates missing thumb+hashes, similar recomputes pairs, and AI round writes _last_ai_summary."""
    _configure_ai()

    # Seed two assets with missing thumb_filename/phash/dhash (simulating migrated legacy rows)
    p_cfg = paths()
    p_cfg.ensure_dirs()
    png_bytes = _make_png_bytes((200, 100, 50))
    now = utcnow()
    for idx in (101, 102):
        sha = hashlib.sha256(png_bytes + f":{idx}".encode()).hexdigest()
        fname = f"legacy_{idx}.png"
        (p_cfg.uploads_dir / fname).write_bytes(png_bytes)
        with session_scope() as session:
            meme = Meme(
                source_type="discord",
                group_hash=sha,
                posted_at=now,
                created_at=now,
                analysis_status="pending",
                next_attempt_at=now - timedelta(seconds=2),
            )
            session.add(meme)
            session.flush()
            session.add(
                MemeAsset(
                    meme_id=meme.id,
                    sort_order=0,
                    filename=fname,
                    thumb_filename=None,
                    mime_type="image/png",
                    is_animated=False,
                    width=64,
                    height=64,
                    file_size=len(png_bytes),
                    sha256=sha,
                    phash=None,
                    dhash=None,
                )
            )

    backfill_res = asyncio.run(worker.run_maintenance("backfill"))
    assert backfill_res["status"] == "ok"
    assert backfill_res["updated"] == 2

    similar_res = asyncio.run(worker.run_maintenance("similar"))
    assert similar_res["status"] == "ok"
    assert similar_res["pairs"] >= 1

    # Run AI worker loop until both items finish and round drains -> _last_ai_summary persisted
    with respx.mock() as router:
        router.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(200, json=_chat_ok_json(title="回填并分析成功"))
        )

        async def _drain_ai() -> None:
            await worker.start()
            try:
                save_settings({"AI_CONCURRENCY": 4})  # hot-reload concurrency hook
                for _ in range(40):
                    st = worker.get_status()
                    if st["last_ai"] is not None and st["ai"]["queue_pending"] == 0:
                        break
                    await asyncio.sleep(0.05)
            finally:
                await worker.stop()

        asyncio.run(_drain_ai())

    final_status = worker.get_status()
    assert final_status["last_ai"] is not None
    assert final_status["last_ai"]["success"] == 2
    assert final_status["last_ai"]["failed"] == 0


def test_get_public_status_summary_eta_and_no_sensitive_leaks(db: Session) -> None:
    """Round 2 §2: public status exposes summary + tracks + ETA while stripping logs/pause_reason/current."""
    import time

    _configure_ai()
    _seed_meme(idx=201, status="success", due_offset_s=None, title="已公开梗图")
    pending_id = _seed_meme(idx=202, status="pending", due_offset_s=-2.0, title="未公开待分析敏感词XYZ")
    _seed_meme(idx=203, status="failed", due_offset_s=None)
    _seed_meme(idx=204, status="rejected", due_offset_s=None)

    append_log("ERROR", "SECRET_LOG_TRACE_MARKER sk-hidden-token-9999")
    worker.pause_ai("AI 鉴权或额度错误 (401): Invalid key sk-hidden-token-9999", by_auth=True)

    # Simulate an inflight item with unpublished internal title and active maintenance task
    now_m = time.monotonic()
    with worker._state_lock:
        worker._inflight[pending_id] = {
            "id": pending_id,
            "title": "INTERNAL_UNPUBLISHED_TITLE_XYZ",
            "images": 3,
        }
    for offset in (-50.0, -35.0, -20.0, -5.0):
        worker.record_ai_completion(now_m + offset)

    worker._fetch_progress.running = True
    worker._fetch_progress.source_index = 2
    worker._fetch_progress.source_total = 5
    worker._fetch_progress.source_name = "PRIVATE_DISCORD_CHANNEL_XYZ"

    worker._maintenance_progress.start_task("补全缩略图与哈希", total=20, now_mono=now_m - 10.0)
    worker._maintenance_progress.done = 5

    pub_paused = worker.get_public_status()
    assert set(pub_paused.keys()) == {
        "fetch",
        "ai",
        "maintenance",
        "last_fetch",
        "last_ai",
        "summary",
    }
    assert "logs" not in pub_paused
    assert "latest_seq" not in pub_paused
    assert "pause_reason" not in pub_paused["ai"]
    assert "current" not in pub_paused["ai"]
    assert pub_paused["fetch"]["source_name"] == ""
    assert pub_paused["fetch"]["source_index"] == 2
    assert pub_paused["fetch"]["source_total"] == 5
    assert pub_paused["ai"]["paused"] is True
    assert pub_paused["ai"]["active_count"] == 1
    assert pub_paused["ai"]["eta_s"] is None  # paused -> eta_s is null
    assert pub_paused["summary"] == {
        "total": 4,
        "success": 1,
        "pending": 1,
        "failed": 1,
    }
    assert pub_paused["maintenance"]["running"] is True
    assert isinstance(pub_paused["maintenance"]["eta_s"], int)
    assert pub_paused["maintenance"]["eta_s"] > 0

    serialized = json.dumps(pub_paused, ensure_ascii=False)
    assert "SECRET_LOG_TRACE_MARKER" not in serialized
    assert "sk-hidden-token-9999" not in serialized
    assert "Invalid key" not in serialized
    assert "INTERNAL_UNPUBLISHED_TITLE_XYZ" not in serialized
    assert "未公开待分析敏感词XYZ" not in serialized
    assert "PRIVATE_DISCORD_CHANNEL_XYZ" not in serialized

    # Admin status still retains source_name for the admin dashboard
    assert worker.get_status()["fetch"]["source_name"] == "PRIVATE_DISCORD_CHANNEL_XYZ"

    # Resume AI -> eta_s and rate_per_min are populated
    worker.resume_ai()
    pub_running = worker.get_public_status()
    assert pub_running["ai"]["paused"] is False
    assert pub_running["ai"]["rate_per_min"] == 4.0
    assert isinstance(pub_running["ai"]["eta_s"], int)
    assert pub_running["ai"]["eta_s"] > 0


