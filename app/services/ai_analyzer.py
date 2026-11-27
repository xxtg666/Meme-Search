"""AI image analysis service (OpenAI-compatible vision chat completions)."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import hashlib
import io
import json
import logging
from pathlib import Path
import re
import time
from typing import Any

import httpx
from PIL import Image, ImageDraw
from pydantic import ValidationError

logger = logging.getLogger(__name__)

NO_JSON_MODE_KEY = "_ai_no_json_mode"

_SAFETY_FINISH_REASONS = frozenset(
    {"content_filter", "safety", "prohibited_content", "blocklist", "recitation"}
)
_SAFETY_KEYWORDS = (
    "safety",
    "content_policy",
    "content_filter",
    "prohibited_content",
    "blocked by safety",
    "unsafe content",
)
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class AIAnalysisError(Exception):
    """Base error for AI analysis failures."""


class AIAuthError(AIAnalysisError):
    """401/402/403 authentication or billing error; pauses the AI worker pool."""


class AIRejectedError(AIAnalysisError):
    """Content safety rejection; marks meme as rejected without retrying."""


class AIRetryableError(AIAnalysisError):
    """Temporary or output-validation error; retried with backoff."""


@dataclass
class AIAnalysisOutput:
    title: str
    description: str
    text_content: str
    tags: list[str]
    prompt_version: str
    raw_content: str = ""


def get_default_prompt(kind: str = "single") -> str:
    """Read built-in prompt template ('single' or 'multi')."""
    from app.settings import get_builtin_prompt

    target_kind = "multi" if kind == "multi" else "single"
    return get_builtin_prompt(target_kind)


def compute_prompt_version(prompt_text: str) -> str:
    """Return first 8 hex chars of SHA-256 of the effective prompt text."""
    return hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()[:8]


def get_prompt(is_multi: bool = False) -> tuple[str, str]:
    """Return (effective_prompt_text, prompt_version) for single or multi mode."""
    from app.settings import get_effective_prompt

    return get_effective_prompt("multi" if is_multi else "single")


def get_prompt_versions() -> dict[str, str]:
    """Return current prompt versions for both single and multi templates."""
    return {
        "single": get_prompt(False)[1],
        "multi": get_prompt(True)[1],
    }


def is_ai_configured() -> bool:
    """Return True iff OPENAI_API_BASE, OPENAI_API_KEY, and OPENAI_MODEL are all non-empty."""
    from app.settings import get_setting

    base = str(get_setting("OPENAI_API_BASE") or "").strip()
    key = str(get_setting("OPENAI_API_KEY") or "").strip()
    model = str(get_setting("OPENAI_MODEL") or "").strip()
    return bool(base and key and model)


def _model_signature(api_base: str, model: str) -> str:
    return f"{api_base.rstrip('/')}|{model.strip()}"


def _is_no_json_mode(sig: str) -> bool:
    from app.settings import get_internal

    raw = get_internal(NO_JSON_MODE_KEY, default=[])
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return False
    return isinstance(raw, list) and sig in raw


def _mark_no_json_mode(sig: str) -> None:
    from app.settings import get_internal, set_internal

    raw = get_internal(NO_JSON_MODE_KEY, default=[])
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = []
    items = [str(x) for x in raw] if isinstance(raw, list) else []
    if sig not in items:
        items.append(sig)
        set_internal(NO_JSON_MODE_KEY, items)


def strip_code_fences(text: str) -> str:
    """Remove optional surrounding markdown code fences from AI JSON response."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = _CODE_FENCE_RE.sub("", cleaned).strip()
    return cleaned


def _contains_safety_keyword(text: str) -> bool:
    lowered = text.lower()
    return any(kw in lowered for kw in _SAFETY_KEYWORDS)


def _extract_response_content(payload: dict[str, Any]) -> str:
    """Extract assistant text content from chat completions response, checking safety blocks."""
    prompt_fb = payload.get("promptFeedback") or payload.get("prompt_feedback")
    if isinstance(prompt_fb, dict):
        block_reason = str(
            prompt_fb.get("blockReason") or prompt_fb.get("block_reason") or ""
        )
        if block_reason:
            raise AIRejectedError(f"内容安全过滤拦截: {block_reason}")

    error_obj = payload.get("error")
    if isinstance(error_obj, dict):
        err_msg = json.dumps(error_obj, ensure_ascii=False)
        if _contains_safety_keyword(err_msg):
            raise AIRejectedError(f"内容安全拒绝: {error_obj.get('message') or err_msg}")
        raise AIRetryableError(f"AI 接口返回错误: {error_obj.get('message') or err_msg}")

    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raw_str = json.dumps(payload, ensure_ascii=False)[:300]
        if _contains_safety_keyword(raw_str):
            raise AIRejectedError(f"内容安全拒绝: {raw_str}")
        raise AIRetryableError(f"AI 响应缺少 choices: {raw_str}")

    choice = choices[0] if isinstance(choices[0], dict) else {}
    finish_reason = str(
        choice.get("finish_reason") or choice.get("finishReason") or ""
    ).strip()
    if finish_reason.lower() in _SAFETY_FINISH_REASONS:
        raise AIRejectedError(f"内容安全拒绝 (finish_reason={finish_reason})")

    message = choice.get("message")
    if not isinstance(message, dict):
        raise AIRetryableError("AI 响应缺少 message 对象")

    content = message.get("content")
    if isinstance(content, list):
        parts = [
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") in (None, "text")
        ]
        content = "".join(parts)
    if content is None:
        if _contains_safety_keyword(json.dumps(choice, ensure_ascii=False)):
            raise AIRejectedError("内容安全拒绝 (content 为空)")
        raise AIRetryableError("AI 响应 content 为空")
    return str(content)


def parse_and_validate_ai_json(
    raw_content: str,
    *,
    session: Any | None = None,
    initial_tags: list[str] | None = None,
) -> tuple[str, str, str, list[str]]:
    """Parse AI JSON text, clean/merge tags, and validate with MemeContentValidated (13.3)."""
    from app.schemas import MemeContentValidated

    cleaned = strip_code_fences(raw_content)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise AIRetryableError(f"AI 返回 JSON 解析失败: {exc}") from exc

    if not isinstance(data, dict):
        raise AIRetryableError("AI 返回的 JSON 不是对象")

    raw_tags = data.get("tags")
    if not isinstance(raw_tags, list):
        raise AIRetryableError("AI 返回的 tags 不是数组")
    ai_tag_list = [str(t) for t in raw_tags if t is not None]

    combined_raw = list(initial_tags or []) + ai_tag_list
    cleaned_tags = _clean_tags_with_session(session, combined_raw)[:15]

    raw_title = data.get("title")
    raw_desc = data.get("description")
    raw_text = data.get("text_content")

    try:
        validated = MemeContentValidated(
            title=str(raw_title) if raw_title is not None else "",
            description=str(raw_desc) if raw_desc is not None else "",
            text_content="" if raw_text is None else str(raw_text),
            tags=cleaned_tags,
        )
    except ValidationError as exc:
        raise AIRetryableError(f"AI 输出字段校验失败: {exc}") from exc

    return validated.title, validated.description, validated.text_content, validated.tags


def _clean_tags_with_session(session: Any | None, tags: list[str]) -> list[str]:
    """Clean tags via app.services.memes.clean_tags; open a session if db exists."""
    from app.services.memes import clean_tags
    from app.settings import paths

    if session is not None:
        return clean_tags(session, tags)
    if not paths().db_path.is_file():
        return clean_tags(None, tags)

    from app.database import session_scope

    with session_scope() as db:
        return clean_tags(db, tags)


def build_user_content(
    frames: list[tuple[str, bytes, str]],
    *,
    image_count: int,
    message_text: str = "",
    truncation_note: str | None = None,
) -> list[dict[str, Any]]:
    """Build OpenAI vision user content array per spec 13.2 & 11.5."""
    if image_count > 1:
        intro = (
            f"请严格按照系统提示规范整体分析同一条消息中的一组图片（共 {image_count} 张），"
            "只输出 JSON 对象结果，不包含任何额外说明。"
        )
    else:
        intro = "请严格按照系统提示规范分析提供的图片，只输出 JSON 对象结果，不包含任何额外说明。"

    lines = [intro]
    if truncation_note:
        lines.append(f"注意：{truncation_note}")
    if message_text and message_text.strip():
        lines.append(
            f"消息配文（仅作背景参考，不是图片中的文字）：{message_text.strip()}"
        )

    content: list[dict[str, Any]] = [{"type": "text", "text": "\n\n".join(lines)}]
    for label, img_bytes, mime_type in frames:
        if label:
            content.append({"type": "text", "text": label})
        b64 = base64.b64encode(img_bytes).decode("ascii")
        mime = mime_type or "image/jpeg"
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{b64}"},
            }
        )
    return content


def _prepare_frames_sync(
    image_inputs: list[Path] | list[bytes],
) -> tuple[list[tuple[str, bytes, str]], str | None]:
    """Invoke imaging's 11.5 AI frame preprocessor (`image_proc.prepare_ai_frames`)."""
    from app.services.image_proc import prepare_ai_frames

    frames, note = prepare_ai_frames(image_inputs)
    return list(frames), (str(note) if note else None)


def _extract_http_error_message(body_text: str) -> str:
    try:
        parsed = json.loads(body_text)
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and err.get("message"):
                return str(err["message"])
            if isinstance(err, str):
                return err
            if parsed.get("message"):
                return str(parsed["message"])
    except ValueError:
        pass
    return body_text.strip()[:300]


async def _post_chat_completion(
    *,
    api_base: str,
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
) -> dict[str, Any]:
    """Send chat completion request with automatic response_format fallback (13.2) and error classification (13.4)."""
    from app.services.http import ai_client

    url = f"{api_base.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    sig = _model_signature(api_base, model)
    use_json_mode = not _is_no_json_mode(sig)
    timeout = httpx.Timeout(300.0, connect=10.0)

    async def _do_post(client: httpx.AsyncClient, include_json_mode: bool) -> httpx.Response:
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
        }
        if include_json_mode:
            body["response_format"] = {"type": "json_object"}
        return await client.post(url, headers=headers, json=body, timeout=timeout)

    try:
        async with ai_client() as client:
            resp = await _do_post(client, use_json_mode)
            if (
                resp.status_code == 400
                and use_json_mode
                and "response_format" in resp.text.lower()
            ):
                logger.info("模型 %s 不支持 response_format，降级重试并记录", sig)
                _mark_no_json_mode(sig)
                resp = await _do_post(client, False)
    except httpx.TimeoutException as exc:
        raise AIRetryableError(f"AI 请求超时: {exc}") from exc
    except httpx.HTTPError as exc:
        raise AIRetryableError(f"AI 网络请求异常: {exc}") from exc

    status = resp.status_code
    body_text = resp.text

    if status in (401, 402, 403):
        detail = _extract_http_error_message(body_text) or f"HTTP {status}"
        raise AIAuthError(f"AI 鉴权或额度错误 ({status}): {detail}")

    if status != 200:
        detail = _extract_http_error_message(body_text) or body_text[:300]
        if _contains_safety_keyword(body_text):
            raise AIRejectedError(f"内容安全拒绝 ({status}): {detail}")
        raise AIRetryableError(f"AI 接口错误 ({status}): {detail}")

    try:
        data = resp.json()
    except ValueError as exc:
        raise AIRetryableError(f"AI 响应非合法 JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise AIRetryableError("AI 响应顶层结构不是 JSON 对象")
    return data


async def analyze_meme_images(
    image_inputs: list[Path] | list[bytes],
    *,
    message_text: str = "",
    initial_tags: list[str] | None = None,
) -> AIAnalysisOutput:
    """Run end-to-end AI vision analysis on a single or multi-image meme."""
    from app.schemas import utcnow
    from app.settings import get_setting

    if not is_ai_configured():
        raise AIRetryableError("AI 未配置")

    api_base = str(get_setting("OPENAI_API_BASE") or "").strip()
    api_key = str(get_setting("OPENAI_API_KEY") or "").strip()
    model = str(get_setting("OPENAI_MODEL") or "").strip()

    image_count = len(image_inputs)
    if image_count == 0:
        raise AIRetryableError("梗图没有可分析的图片资产")

    is_multi = image_count > 1
    prompt_text, prompt_version = get_prompt(is_multi=is_multi)
    now_str = utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
    system_prompt = f"{prompt_text}\n\n当前时间：{now_str}"

    frames, truncation_note = await asyncio.to_thread(_prepare_frames_sync, image_inputs)
    user_content = build_user_content(
        frames,
        image_count=image_count,
        message_text=message_text,
        truncation_note=truncation_note,
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]

    payload = await _post_chat_completion(
        api_base=api_base,
        api_key=api_key,
        model=model,
        messages=messages,
    )
    raw_content = _extract_response_content(payload)
    title, description, text_content, tags = await asyncio.to_thread(
        parse_and_validate_ai_json,
        raw_content,
        initial_tags=initial_tags,
    )
    return AIAnalysisOutput(
        title=title,
        description=description,
        text_content=text_content,
        tags=tags,
        prompt_version=prompt_version,
        raw_content=raw_content,
    )


def _generate_builtin_test_png() -> bytes:
    """Generate a tiny in-memory test meme PNG for settings connectivity test (13.5)."""
    img = Image.new("RGB", (160, 100), color=(245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.rectangle([10, 10, 150, 90], outline=(40, 40, 40), width=2)
    draw.text((48, 42), "OK MEME", fill=(20, 20, 20))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


async def test_ai() -> dict[str, Any]:
    """Send a test request with a small built-in image and return timing, raw output, and parse status (13.5)."""
    from app.schemas import utcnow
    from app.settings import get_setting

    model = str(get_setting("OPENAI_MODEL") or "").strip()
    if not is_ai_configured():
        return {
            "ok": False,
            "parsed": False,
            "elapsed_ms": 0,
            "duration_s": 0.0,
            "model": model,
            "raw_content": "",
            "result": None,
            "error": "AI 未配置：请先填写 OPENAI_API_BASE、OPENAI_API_KEY 和 OPENAI_MODEL",
        }

    api_base = str(get_setting("OPENAI_API_BASE") or "").strip()
    api_key = str(get_setting("OPENAI_API_KEY") or "").strip()

    started = time.perf_counter()
    raw_content = ""
    try:
        png_bytes = await asyncio.to_thread(_generate_builtin_test_png)
        prompt_text, _ = get_prompt(is_multi=False)
        now_str = utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
        messages = [
            {"role": "system", "content": f"{prompt_text}\n\n当前时间：{now_str}"},
            {
                "role": "user",
                "content": build_user_content(
                    [("[图1]", png_bytes, "image/png")],
                    image_count=1,
                ),
            },
        ]
        payload = await _post_chat_completion(
            api_base=api_base,
            api_key=api_key,
            model=model,
            messages=messages,
        )
        raw_content = _extract_response_content(payload)
        title, description, text_content, tags = await asyncio.to_thread(
            parse_and_validate_ai_json,
            raw_content,
        )
        elapsed_s = time.perf_counter() - started
        return {
            "ok": True,
            "parsed": True,
            "elapsed_ms": round(elapsed_s * 1000),
            "duration_s": round(elapsed_s, 2),
            "model": model,
            "raw_content": raw_content,
            "result": {
                "title": title,
                "description": description,
                "text_content": text_content,
                "tags": tags,
            },
            "error": "",
        }
    except Exception as exc:
        elapsed_s = time.perf_counter() - started
        return {
            "ok": False,
            "parsed": False,
            "elapsed_ms": round(elapsed_s * 1000),
            "duration_s": round(elapsed_s, 2),
            "model": model,
            "raw_content": raw_content,
            "result": None,
            "error": str(exc),
        }
