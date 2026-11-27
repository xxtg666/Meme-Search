from __future__ import annotations

import hashlib
import json
import re
from typing import Any

SEP_TOKEN = "qzsepzq"

STOP_CHARS: frozenset[str] = frozenset("的了是在着吗呢吧啊哦嗯呀么之与和及")

# ASCII 字母数字连续段 或 中日韩字符连续段
_CJK_RANGE = (
    r"\u3040-\u309f"
    r"\u30a0-\u30ff"
    r"\u3130-\u318f"
    r"\u31f0-\u31ff"
    r"\u3400-\u4dbf"
    r"\u4e00-\u9fff"
    r"\uac00-\ud7af"
    r"\uf900-\ufaff"
    r"\uff66-\uff9f"
    r"\U00020000-\U0002ebef"
)
_SEGMENT_RE = re.compile(f"([A-Za-z0-9]+|[{_CJK_RANGE}]+)")
_CJK_CHAR_RE = re.compile(f"[{_CJK_RANGE}]")


def is_cjk_char(ch: str) -> bool:
    """判断单个字符是否为中日韩字符。"""
    return len(ch) == 1 and bool(_CJK_CHAR_RE.match(ch))


def _tokenize_line_bi(line: str) -> list[str]:
    tokens: list[str] = []
    for match in _SEGMENT_RE.finditer(line):
        seg = match.group(0)
        first = seg[0]
        if ("0" <= first <= "9") or ("A" <= first <= "Z") or ("a" <= first <= "z"):
            tokens.append(seg.lower())
        else:
            if len(seg) == 1:
                tokens.append(seg)
            else:
                tokens.extend(seg[i : i + 2] for i in range(len(seg) - 1))
    return tokens


def tokenize_bi(text: str | None) -> str:
    """二元组/英文单词分词（15.1）。

    英文和数字连续段转小写单词；中日韩连续段切相邻二元组（单字段输出单字）；
    跨行（含标签间换行）插入占位词 qzsepzq，防止跨段短语误匹配。
    """
    if not text:
        return ""
    line_groups: list[str] = []
    for line in str(text).splitlines():
        tokens = _tokenize_line_bi(line)
        if tokens:
            line_groups.append(" ".join(tokens))
    if not line_groups:
        return ""
    return f" {SEP_TOKEN} ".join(line_groups)


def tokenize_uni(text: str | None) -> str:
    """单字分词（15.1）：提取每个中日韩字符并过滤停用字。"""
    if not text:
        return ""
    chars = [ch for ch in _CJK_CHAR_RE.findall(str(text)) if ch not in STOP_CHARS]
    return " ".join(chars)


def tags_text(tags_json: str | list[Any] | None) -> str:
    """将 JSON 标签数组（或 Python 列表）按换行拼接供 FTS 索引使用。"""
    if not tags_json:
        return ""
    items: Any
    if isinstance(tags_json, str):
        try:
            items = json.loads(tags_json)
        except (ValueError, TypeError):
            return ""
    else:
        items = tags_json
    if not isinstance(items, list):
        return ""
    return "\n".join(str(item) for item in items if isinstance(item, str) and item)


def rand_key(meme_id: int | None, seed: str | int | None) -> int:
    """确定性随机排序键（15.4）：blake2b(f"{seed}:{id}") 前 8 字节转有符号 64 位整数。"""
    raw = f"{seed if seed is not None else ''}:{meme_id if meme_id is not None else 0}".encode("utf-8")
    digest = hashlib.blake2b(raw, digest_size=8).digest()
    return int.from_bytes(digest, byteorder="big", signed=True)
