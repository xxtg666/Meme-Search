"""查询语法解析、FTS5 全文检索、排序筛选、以图搜图与找相似（第 15 节）。"""

from __future__ import annotations

import hashlib
import logging
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, selectinload

logger = logging.getLogger(__name__)

ALL_BI_COLS: tuple[str, ...] = ("title_bi", "tags_bi", "text_bi", "desc_bi", "msg_bi")
ALL_UNI_COLS: tuple[str, ...] = ("title_uni", "tags_uni", "text_uni", "desc_uni", "msg_uni")

FIELD_BI_COLS: dict[str, tuple[str, ...]] = {
    "all": ALL_BI_COLS,
    "text": ("text_bi",),
    "title": ("title_bi",),
}
FIELD_UNI_COLS: dict[str, tuple[str, ...]] = {
    "all": ALL_UNI_COLS,
    "text": ("text_uni",),
    "title": ("title_uni",),
}

BM25_EXPR = "bm25(memes_fts, 10.0, 10.0, 8.0, 8.0, 6.0, 6.0, 2.0, 2.0, 1.0, 1.0)"
_SYNTAX_PUNCT_RE = re.compile(r'[\s*"():|\-#]+')
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ---------------------------------------------------------------------------
# AST 定义（15.3）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FtsLeaf:
    cols: tuple[str, ...]
    phrase: str
    prefix: bool = False
    field: str = "all"
    raw: str = ""


@dataclass(frozen=True)
class TagLeaf:
    tag: str


@dataclass(frozen=True)
class LikeLeaf:
    field: str
    substring: str


@dataclass(frozen=True)
class NotNode:
    child: AstNode


@dataclass(frozen=True)
class OrNode:
    children: tuple[AstNode, ...]


@dataclass(frozen=True)
class AndNode:
    children: tuple[AstNode, ...]


AstNode = FtsLeaf | TagLeaf | LikeLeaf | NotNode | OrNode | AndNode


@dataclass(frozen=True)
class _LexToken:
    kind: str  # "TERM" | "OR" | "AND"
    negated: bool = False
    field: str = "all"  # "all" | "tag" | "text" | "title"
    value: str = ""
    quoted: bool = False


@dataclass
class SearchPlan:
    """将 AST 编译为 FTS5 MATCH 表达式 + 额外 SQL WHERE 片段。"""

    fts_match: str | None = None
    where_clauses: list[str] = field(default_factory=list)
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class SearchParams:
    """公开与后台列表共用的查询参数。"""

    q: str = ""
    sort: str | None = None
    seed: str = ""
    type: str = "all"  # all | multi | single | animated
    source_id: int | None = None
    date_from: datetime | str | None = None
    date_to: datetime | str | None = None
    hide_sensitive: bool = False
    ids: str | Sequence[int] | None = None
    page: int = 1
    page_size: int = 24
    # 后台附加筛选（18.2 / 21.3）
    status: str | None = None
    manual_edited: bool | None = None
    outdated_prompt: bool | None = None
    sensitive: bool | str | None = None
    current_single_prompt_version: str | None = None
    current_multi_prompt_version: str | None = None


@dataclass
class SearchResult:
    total: int
    page: int
    page_size: int
    has_more: bool
    items: list[Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "page": self.page,
            "page_size": self.page_size,
            "has_more": self.has_more,
            "items": self.items,
        }


# ---------------------------------------------------------------------------
# 词法分析与语法解析（15.3 纯函数）
# ---------------------------------------------------------------------------


def _get_tokenizers(
    tokenize_bi_fn: Callable[[str], str] | None,
    tokenize_uni_fn: Callable[[str], str] | None,
) -> tuple[Callable[[str], str], Callable[[str], str]]:
    if tokenize_bi_fn is not None and tokenize_uni_fn is not None:
        return tokenize_bi_fn, tokenize_uni_fn
    from app.services.tokenizer import tokenize_bi, tokenize_uni

    return tokenize_bi_fn or tokenize_bi, tokenize_uni_fn or tokenize_uni


def _read_quoted(s: str, pos: int) -> tuple[str, int]:
    """从 s[pos] == '\"' 开始读取引号内容，支持 \"\" 转义；未闭合引号读到末尾。"""
    pos += 1
    buf: list[str] = []
    n = len(s)
    while pos < n:
        ch = s[pos]
        if ch == '"':
            if pos + 1 < n and s[pos + 1] == '"':
                buf.append('"')
                pos += 2
                continue
            pos += 1
            break
        buf.append(ch)
        pos += 1
    return "".join(buf), pos


def _read_unquoted(s: str, pos: int) -> tuple[str, int]:
    """读取非空白且非 | 的片段；若中间遇到引号则一并吸收。"""
    buf: list[str] = []
    n = len(s)
    while pos < n:
        ch = s[pos]
        if ch.isspace() or ch == "|":
            break
        if ch == '"':
            inner, pos = _read_quoted(s, pos)
            buf.append(inner)
            continue
        buf.append(ch)
        pos += 1
    return "".join(buf), pos


def _lex_query(q: str) -> list[_LexToken]:
    tokens: list[_LexToken] = []
    n = len(q)
    pos = 0

    while pos < n:
        while pos < n and q[pos].isspace():
            pos += 1
        if pos >= n:
            break

        if q[pos] == "|":
            tokens.append(_LexToken(kind="OR"))
            pos += 1
            continue

        # 检查可选负号
        negated = False
        start = pos
        if q[pos] == "-":
            # 连续 '-'（如 '--'）或孤立 '-' 交由后续空值过滤忽略
            negated = True
            pos += 1
            if pos >= n or q[pos].isspace() or q[pos] == "|":
                continue

        # 直接引号短语："..." 或 -"..."
        if pos < n and q[pos] == '"':
            val, pos = _read_quoted(q, pos)
            if val.strip():
                tokens.append(
                    _LexToken(kind="TERM", negated=negated, field="all", value=val, quoted=True)
                )
            continue

        # 检查字段前缀：#xx / tag:xx / text:xx / title:xx
        field_name = "all"
        lower_rest = q[pos : pos + 6].lower()
        if q[pos] == "#":
            field_name = "tag"
            pos += 1
        elif lower_rest.startswith("tag:"):
            field_name = "tag"
            pos += 4
        elif lower_rest.startswith("text:"):
            field_name = "text"
            pos += 5
        elif lower_rest.startswith("title:"):
            field_name = "title"
            pos += 6

        if field_name != "all":
            if pos >= n or q[pos].isspace() or q[pos] == "|":
                continue
            if q[pos] == '"':
                val, pos = _read_quoted(q, pos)
                quoted = True
            else:
                val, pos = _read_unquoted(q, pos)
                quoted = False
            if val.strip():
                tokens.append(
                    _LexToken(
                        kind="TERM",
                        negated=negated,
                        field=field_name,
                        value=val,
                        quoted=quoted,
                    )
                )
            continue

        # 普通未加引号词；回退到包含单个 '-' 的情况已由 negated 记录
        val, pos = _read_unquoted(q, pos)
        if not negated and val == "OR" and q[start:pos] == "OR":
            tokens.append(_LexToken(kind="OR"))
        elif not negated and val == "AND" and q[start:pos] == "AND":
            tokens.append(_LexToken(kind="AND"))
        elif val.strip("-").strip() or val.strip():
            tokens.append(
                _LexToken(kind="TERM", negated=negated, field="all", value=val, quoted=False)
            )

    return _normalize_operator_tokens(tokens)


def _normalize_operator_tokens(tokens: list[_LexToken]) -> list[_LexToken]:
    """将孤立的 OR / AND 还原为普通检索词（T-07 输入 OR/AND 不报错），去掉悬挂的 |。"""
    if not tokens:
        return []
    has_term = any(t.kind == "TERM" for t in tokens)
    if not has_term:
        # 整串只有运算符：若是单词 OR / AND，当作普通词检索；若只是 | 则为空
        word_ops = [
            _LexToken(kind="TERM", value=t.kind.lower())
            for t in tokens
            if t.kind in ("AND")
        ]
        if word_ops:
            return word_ops
        return []

    cleaned: list[_LexToken] = []
    for tok in tokens:
        if tok.kind in ("OR", "AND"):
            if not cleaned or cleaned[-1].kind in ("OR", "AND"):
                continue
            cleaned.append(tok)
        else:
            cleaned.append(tok)
    while cleaned and cleaned[-1].kind in ("OR", "AND"):
        cleaned.pop()
    return cleaned


def normalize_tag_text(raw: str) -> str:
    """按 16.5 前半规则清洗单个标签文本（不含数据库别名表映射）。"""
    s = raw.strip()
    while s.startswith("#"):
        s = s[1:].strip()
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"[A-Z]+", lambda m: m.group(0).lower(), s)
    return s


def _build_leaf(
    tok: _LexToken,
    tokenize_bi_fn: Callable[[str], str],
    tokenize_uni_fn: Callable[[str], str],
) -> AstNode | None:
    if tok.field == "tag":
        norm = normalize_tag_text(tok.value)
        if not norm:
            return None
        leaf: AstNode = TagLeaf(tag=norm)
        return NotNode(leaf) if tok.negated else leaf

    single_line = tok.value.replace("\r", " ").replace("\n", " ").strip()
    if not single_line:
        return None

    has_ascii_alnum = any(c.isascii() and c.isalnum() for c in single_line)
    bi = tokenize_bi_fn(single_line).strip()
    # 移除可能因特殊分隔产生的占位符（单行用户输入不应跨段匹配占位词）
    bi_tokens = [t for t in bi.split() if t != "qzsepzq"]
    bi_clean = " ".join(bi_tokens)
    uni_clean = tokenize_uni_fn(single_line).strip()

    bi_cols = FIELD_BI_COLS[tok.field]
    uni_cols = FIELD_UNI_COLS[tok.field]

    node: AstNode | None = None
    if not has_ascii_alnum and len(bi_tokens) == 1 and len(bi_tokens[0]) == 1:
        # 单个中日韩字符：非停用字走 *_uni，停用字退回 LIKE（15.3）
        if uni_clean:
            first_uni = uni_clean.split()[0]
            node = FtsLeaf(cols=uni_cols, phrase=first_uni, prefix=False, field=tok.field, raw=single_line)
        else:
            node = LikeLeaf(field=tok.field, substring=bi_tokens[0])
    elif bi_clean:
        # 含 2 个及以上字，或含英文/数字：在 *_bi 列做短语匹配；未加引号且末尾英文词 ≥3 字母加前缀 *
        last_tok = bi_tokens[-1]
        ascii_letters = sum(1 for c in last_tok if c.isascii() and c.isalpha())
        is_ascii_word = all(c.isascii() and c.isalnum() for c in last_tok)
        use_prefix = (not tok.quoted) and is_ascii_word and ascii_letters >= 3
        node = FtsLeaf(
            cols=bi_cols,
            phrase=bi_clean,
            prefix=use_prefix,
            field=tok.field,
            raw=single_line,
        )
    else:
        # 分词结果为空：若去除了查询语法标点仍有实际符号（如 emoji/特殊符号），用 LIKE，否则忽略
        rem = _SYNTAX_PUNCT_RE.sub("", single_line)
        if rem:
            node = LikeLeaf(field=tok.field, substring=rem)
        else:
            return None

    return NotNode(node) if tok.negated else node


def parse_search_query(
    q: str | None,
    *,
    tokenize_bi_fn: Callable[[str], str] | None = None,
    tokenize_uni_fn: Callable[[str], str] | None = None,
) -> AstNode | None:
    """将查询串解析为 AST（OR 优先级高于隐式/显式 AND：`a b | c` == `a AND (b OR c)`）。"""
    if not q or not q.strip():
        return None
    bi_fn, uni_fn = _get_tokenizers(tokenize_bi_fn, tokenize_uni_fn)
    lex_tokens = _lex_query(q)
    if not lex_tokens:
        return None

    # 先按 AND（隐式相邻或显式 AND）切分出若干个 OR 组；OR 连接相邻词
    and_groups: list[list[_LexToken]] = []
    current_or_group: list[_LexToken] = []
    expect_or_rhs = False

    for tok in lex_tokens:
        if tok.kind == "OR":
            if current_or_group:
                expect_or_rhs = True
            continue
        if tok.kind == "AND":
            expect_or_rhs = False
            if current_or_group:
                and_groups.append(current_or_group)
                current_or_group = []
            continue
        # tok.kind == "TERM"
        if expect_or_rhs or not current_or_group:
            current_or_group.append(tok)
            expect_or_rhs = False
        else:
            and_groups.append(current_or_group)
            current_or_group = [tok]

    if current_or_group:
        and_groups.append(current_or_group)

    and_children: list[AstNode] = []
    for group in and_groups:
        or_children: list[AstNode] = []
        for tok in group:
            leaf = _build_leaf(tok, bi_fn, uni_fn)
            if leaf is not None:
                or_children.append(leaf)
        if not or_children:
            continue
        if len(or_children) == 1:
            and_children.append(or_children[0])
        else:
            and_children.append(OrNode(children=tuple(or_children)))

    if not and_children:
        return None
    if len(and_children) == 1:
        return and_children[0]
    return AndNode(children=tuple(and_children))


# ---------------------------------------------------------------------------
# AST -> FTS5 MATCH + SQL WHERE 生成器（15.3 纯逻辑）
# ---------------------------------------------------------------------------


def format_fts_leaf(leaf: FtsLeaf) -> str:
    """将 FtsLeaf 转为安全的 FTS5 子表达式（双引号包裹，内部引号双写）。"""
    escaped = leaf.phrase.replace('"', '""')
    quoted = f'"{escaped}"*' if leaf.prefix else f'"{escaped}"'
    if len(leaf.cols) == 1:
        return f"{leaf.cols[0]} : {quoted}"
    cols_str = " ".join(leaf.cols)
    return f"{{{cols_str}}} : {quoted}"


def _is_pure_positive_fts(node: AstNode) -> bool:
    """判断节点是否可完全表示为单个正向 FTS5 表达式。"""
    if isinstance(node, FtsLeaf):
        return True
    if isinstance(node, OrNode):
        return bool(node.children) and all(_is_pure_positive_fts(c) for c in node.children)
    if isinstance(node, AndNode):
        pos = [c for c in node.children if _is_pure_positive_fts(c)]
        neg = [
            c
            for c in node.children
            if isinstance(c, NotNode) and _is_pure_positive_fts(c.child)
        ]
        return bool(pos) and len(pos) + len(neg) == len(node.children)
    return False


def render_fts_expr(node: AstNode) -> str:
    """将纯正向 FTS 子树渲染为 FTS5 MATCH 字符串。"""
    if isinstance(node, FtsLeaf):
        return format_fts_leaf(node)
    if isinstance(node, OrNode):
        parts = [f"({render_fts_expr(c)})" for c in node.children]
        return " OR ".join(parts)
    if isinstance(node, AndNode):
        pos_parts = [
            f"({render_fts_expr(c)})" for c in node.children if _is_pure_positive_fts(c)
        ]
        neg_parts = [
            f"({render_fts_expr(c.child)})"
            for c in node.children
            if isinstance(c, NotNode) and _is_pure_positive_fts(c.child)
        ]
        pos_expr = " AND ".join(pos_parts)
        if not neg_parts:
            return pos_expr
        neg_union = " OR ".join(neg_parts)
        return f"({pos_expr}) NOT ({neg_union})"
    raise TypeError(f"Node is not pure positive FTS: {node!r}")


def escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _like_sql_for_field(field_name: str, param_name: str) -> str:
    if field_name == "title":
        return f"memes.title LIKE :{param_name} ESCAPE '\\'"
    if field_name == "text":
        return f"memes.text_content LIKE :{param_name} ESCAPE '\\'"
    return (
        f"(memes.title LIKE :{param_name} ESCAPE '\\'"
        f" OR tags_text(memes.tags) LIKE :{param_name} ESCAPE '\\'"
        f" OR memes.text_content LIKE :{param_name} ESCAPE '\\'"
        f" OR memes.description LIKE :{param_name} ESCAPE '\\'"
        f" OR memes.message_text LIKE :{param_name} ESCAPE '\\')"
    )


def build_search_plan(
    ast: AstNode | None,
    *,
    resolve_tag_set: Callable[[str], Sequence[str]] | None = None,
    include_non_success_fallback: bool = False,
) -> SearchPlan:
    """将 AST 编译为 SearchPlan（主 FTS5 MATCH + 附加 SQL WHERE 条件与命名参数）。"""
    plan = SearchPlan()
    if ast is None:
        return plan

    counter = 0

    def next_param(prefix: str, val: Any) -> str:
        nonlocal counter
        counter += 1
        name = f"{prefix}_{counter}"
        plan.params[name] = val
        return name

    def compile_sql_node(node: AstNode) -> str:
        if _is_pure_positive_fts(node):
            p = next_param("fts_sub", render_fts_expr(node))
            fts_in = f"memes.id IN (SELECT rowid FROM memes_fts WHERE memes_fts MATCH :{p})"
            if include_non_success_fallback and isinstance(node, FtsLeaf) and node.raw:
                lp = next_param("ns_like", f"%{escape_like(node.raw)}%")
                like_part = _like_sql_for_field(node.field, lp)
                return f"({fts_in} OR (memes.analysis_status != 'success' AND {like_part}))"
            return fts_in

        if isinstance(node, TagLeaf):
            tags = list(resolve_tag_set(node.tag)) if resolve_tag_set else [node.tag]
            if not tags:
                tags = [node.tag]
            p_names = [f":{next_param('tag', t)}" for t in tags]
            in_list = ", ".join(p_names)
            return f"EXISTS (SELECT 1 FROM json_each(memes.tags) WHERE json_each.value IN ({in_list}))"

        if isinstance(node, LikeLeaf):
            p = next_param("like", f"%{escape_like(node.substring)}%")
            return _like_sql_for_field(node.field, p)

        if isinstance(node, NotNode):
            if _is_pure_positive_fts(node.child):
                p = next_param("fts_neg", render_fts_expr(node.child))
                if include_non_success_fallback and isinstance(node.child, FtsLeaf) and node.child.raw:
                    lp = next_param("ns_nlike", f"%{escape_like(node.child.raw)}%")
                    like_part = _like_sql_for_field(node.child.field, lp)
                    return (
                        f"(memes.id NOT IN (SELECT rowid FROM memes_fts WHERE memes_fts MATCH :{p})"
                        f" AND NOT (memes.analysis_status != 'success' AND {like_part}))"
                    )
                return f"memes.id NOT IN (SELECT rowid FROM memes_fts WHERE memes_fts MATCH :{p})"
            return f"NOT ({compile_sql_node(node.child)})"

        if isinstance(node, OrNode):
            return "(" + " OR ".join(compile_sql_node(c) for c in node.children) + ")"

        if isinstance(node, AndNode):
            return "(" + " AND ".join(compile_sql_node(c) for c in node.children) + ")"

        raise TypeError(f"Unsupported AST node: {node!r}")

    # 后台包含非 success 状态时，走统一 SQL 子查询 + 非 success LIKE 兜底，避免 JOIN memes_fts 漏掉待处理项
    if include_non_success_fallback:
        plan.where_clauses.append(compile_sql_node(ast))
        return plan

    top_items = list(ast.children) if isinstance(ast, AndNode) else [ast]
    pos_fts: list[AstNode] = []
    neg_fts: list[AstNode] = []
    other_nodes: list[AstNode] = []

    for item in top_items:
        if _is_pure_positive_fts(item):
            pos_fts.append(item)
        elif isinstance(item, NotNode) and _is_pure_positive_fts(item.child):
            neg_fts.append(item.child)
        else:
            other_nodes.append(item)

    if pos_fts:
        pos_expr = " AND ".join(f"({render_fts_expr(c)})" for c in pos_fts)
        if neg_fts:
            neg_expr = " OR ".join(f"({render_fts_expr(c)})" for c in neg_fts)
            plan.fts_match = f"({pos_expr}) NOT ({neg_expr})"
        else:
            plan.fts_match = pos_expr if len(pos_fts) > 1 else render_fts_expr(pos_fts[0])
    elif neg_fts:
        # 15.3：只有排除词时：结果 = 全部可见梗图 WHERE id NOT IN (FTS 匹配)
        neg_expr = " OR ".join(f"({render_fts_expr(c)})" for c in neg_fts)
        p = next_param("fts_only_neg", neg_expr)
        plan.where_clauses.append(
            f"memes.id NOT IN (SELECT rowid FROM memes_fts WHERE memes_fts MATCH :{p})"
        )

    for node in other_nodes:
        plan.where_clauses.append(compile_sql_node(node))

    return plan


# ---------------------------------------------------------------------------
# 标签别名展开（15.3）
# ---------------------------------------------------------------------------


def expand_tag_aliases(session: Session, raw_tag: str) -> list[str]:
    """集合 = 标签清洗后的值 + 它的别名目标 + 所有指向该目标的别名。"""
    from app.models import TagAlias

    norm = normalize_tag_text(raw_tag)
    if not norm:
        return []

    result_set: set[str] = {norm}
    row = session.get(TagAlias, norm)
    canonical = norm
    if row is not None and row.target_tag:
        canonical = row.target_tag
        result_set.add(canonical)

    siblings = session.scalars(
        select(TagAlias.source_tag).where(
            TagAlias.target_tag.in_(list(result_set))
        )
    ).all()
    result_set.update(siblings)
    return sorted(result_set)


# ---------------------------------------------------------------------------
# 日期、提示词版本与参数归一化辅助
# ---------------------------------------------------------------------------


def _parse_datetime(val: datetime | str | None, *, end_of_day: bool = False) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        if val.tzinfo is not None:
            return val.astimezone(timezone.utc).replace(tzinfo=None)
        return val
    s = val.strip()
    if not s:
        return None
    if _DATE_ONLY_RE.match(s):
        dt = datetime.strptime(s, "%Y-%m-%d")
        if end_of_day:
            return dt.replace(hour=23, minute=59, second=59, microsecond=999999)
        return dt
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _coerce_params(params: SearchParams | Mapping[str, Any] | None, kwargs: dict[str, Any]) -> SearchParams:
    if isinstance(params, SearchParams):
        if not kwargs:
            return params
        data = {**params.__dict__, **kwargs}
    elif isinstance(params, Mapping):
        data = {**dict(params), **kwargs}
    else:
        data = dict(kwargs)

    # 兼容路由参数名 from / to
    if "from" in data and "date_from" not in data:
        data["date_from"] = data.pop("from")
    if "to" in data and "date_to" not in data:
        data["date_to"] = data.pop("to")

    allowed = SearchParams.__dataclass_fields__.keys()
    filtered = {k: v for k, v in data.items() if k in allowed}
    return SearchParams(**filtered)


def _resolve_prompt_versions(sp: SearchParams) -> tuple[str, str]:
    single_v = sp.current_single_prompt_version
    multi_v = sp.current_multi_prompt_version
    if single_v is not None and multi_v is not None:
        return single_v, multi_v

    from app.settings import get_effective_prompt

    if single_v is None:
        _, single_v = get_effective_prompt("single")
    if multi_v is None:
        _, multi_v = get_effective_prompt("multi")
    return single_v, multi_v


def _parse_ids_filter(ids: str | Sequence[int] | None) -> list[int] | None:
    """None 或空字符串表示不按 ID 筛选；显式空列表或无有效数字的字符串返回 []。"""
    if ids is None:
        return None
    if isinstance(ids, str):
        s = ids.strip()
        if not s:
            return None
        parsed: list[int] = []
        for part in s.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                parsed.append(int(part))
            except ValueError:
                continue
        return parsed
    return [int(x) for x in ids]


# ---------------------------------------------------------------------------
# 搜索执行（15.3 / 15.4，含永不 500 的 LIKE 兜底）
# ---------------------------------------------------------------------------


def _build_common_filters(
    sp: SearchParams,
    *,
    visible_only: bool,
    sql_params: dict[str, Any],
) -> list[str]:
    clauses: list[str] = []

    if visible_only:
        clauses.append("memes.analysis_status = 'success'")
    elif sp.status and sp.status != "all":
        sql_params["f_status"] = sp.status
        clauses.append("memes.analysis_status = :f_status")

    meme_type = (sp.type or "all").lower()
    if meme_type == "multi":
        clauses.append(
            "(SELECT COUNT(*) FROM meme_assets WHERE meme_assets.meme_id = memes.id) > 1"
        )
    elif meme_type == "single":
        clauses.append(
            "(SELECT COUNT(*) FROM meme_assets WHERE meme_assets.meme_id = memes.id) = 1"
        )
    elif meme_type == "animated":
        clauses.append(
            "EXISTS (SELECT 1 FROM meme_assets WHERE meme_assets.meme_id = memes.id AND meme_assets.is_animated = 1)"
        )

    if sp.source_id is not None:
        sql_params["f_source_id"] = int(sp.source_id)
        clauses.append(
            "memes.source_id IN (SELECT id FROM meme_sources WHERE id = :f_source_id OR parent_source_id = :f_source_id)"
        )

    dt_from = _parse_datetime(sp.date_from, end_of_day=False)
    if dt_from is not None:
        sql_params["f_from"] = dt_from.strftime("%Y-%m-%d %H:%M:%S.%f")
        clauses.append("memes.posted_at >= :f_from")

    dt_to = _parse_datetime(sp.date_to, end_of_day=True)
    if dt_to is not None:
        sql_params["f_to"] = dt_to.strftime("%Y-%m-%d %H:%M:%S.%f")
        clauses.append("memes.posted_at <= :f_to")

    if sp.hide_sensitive:
        clauses.append("(memes.is_spoiler = 0 AND memes.is_nsfw = 0)")

    if not visible_only:
        if sp.manual_edited is not None:
            sql_params["f_manual"] = 1 if sp.manual_edited else 0
            clauses.append("memes.is_manual_edited = :f_manual")

        if sp.outdated_prompt is True:
            single_pv, multi_pv = _resolve_prompt_versions(sp)
            sql_params["f_single_pv"] = single_pv
            sql_params["f_multi_pv"] = multi_pv
            clauses.append(
                "("
                "((SELECT COUNT(*) FROM meme_assets WHERE meme_assets.meme_id = memes.id) <= 1 AND memes.prompt_version != :f_single_pv)"
                " OR "
                "((SELECT COUNT(*) FROM meme_assets WHERE meme_assets.meme_id = memes.id) > 1 AND memes.prompt_version != :f_multi_pv)"
                ")"
            )
        elif sp.outdated_prompt is False:
            single_pv, multi_pv = _resolve_prompt_versions(sp)
            sql_params["f_single_pv"] = single_pv
            sql_params["f_multi_pv"] = multi_pv
            clauses.append(
                "("
                "((SELECT COUNT(*) FROM meme_assets WHERE meme_assets.meme_id = memes.id) <= 1 AND memes.prompt_version = :f_single_pv)"
                " OR "
                "((SELECT COUNT(*) FROM meme_assets WHERE meme_assets.meme_id = memes.id) > 1 AND memes.prompt_version = :f_multi_pv)"
                ")"
            )

        if sp.sensitive is not None and sp.sensitive != "" and sp.sensitive != "all":
            if sp.sensitive is True or str(sp.sensitive).lower() in ("true", "1", "any", "sensitive"):
                clauses.append("(memes.is_spoiler = 1 OR memes.is_nsfw = 1)")
            elif str(sp.sensitive).lower() == "spoiler":
                clauses.append("memes.is_spoiler = 1")
            elif str(sp.sensitive).lower() == "nsfw":
                clauses.append("memes.is_nsfw = 1")
            elif sp.sensitive is False or str(sp.sensitive).lower() in ("false", "0", "none"):
                clauses.append("(memes.is_spoiler = 0 AND memes.is_nsfw = 0)")

    id_list = _parse_ids_filter(sp.ids)
    if id_list is not None:
        if not id_list:
            clauses.append("1 = 0")
        else:
            placeholders: list[str] = []
            for idx, mid in enumerate(id_list):
                pname = f"f_id_{idx}"
                sql_params[pname] = mid
                placeholders.append(f":{pname}")
            clauses.append(f"memes.id IN ({', '.join(placeholders)})")

    return clauses


def _load_memes_in_order(session: Session, ids: list[int]) -> list[Any]:
    if not ids:
        return []
    from app.models import Meme

    stmt = select(Meme).where(Meme.id.in_(ids))
    opts = []
    if hasattr(Meme, "assets"):
        opts.append(selectinload(Meme.assets))
    if hasattr(Meme, "source"):
        opts.append(selectinload(Meme.source))
    if opts:
        stmt = stmt.options(*opts)

    rows = session.scalars(stmt).all()
    by_id = {m.id: m for m in rows}
    return [by_id[mid] for mid in ids if mid in by_id]


def _resolve_order_sql(
    sort_mode: str,
    *,
    has_fts_join: bool,
    seed: str,
    sql_params: dict[str, Any],
) -> str:
    if sort_mode == "relevance":
        if has_fts_join:
            return f"{BM25_EXPR} ASC, memes.posted_at DESC, memes.id DESC"
        return "memes.posted_at DESC, memes.id DESC"
    if sort_mode == "random":
        sql_params["f_seed"] = seed or "default"
        return "rand_key(memes.id, :f_seed) ASC, memes.id DESC"
    if sort_mode in ("created_at", "created"):
        return "memes.created_at DESC, memes.id DESC"
    if sort_mode == "created_at_asc":
        return "memes.created_at ASC, memes.id ASC"
    if sort_mode == "posted_at_asc":
        return "memes.posted_at ASC, memes.id ASC"
    return "memes.posted_at DESC, memes.id DESC"


def _execute_query(
    session: Session,
    sp: SearchParams,
    *,
    visible_only: bool,
    force_like_fallback: bool = False,
) -> SearchResult:
    page = max(1, int(sp.page or 1))
    page_size = min(100, max(1, int(sp.page_size or 24)))
    offset = (page - 1) * page_size
    q_raw = (sp.q or "").strip()

    if sp.sort:
        sort_mode = sp.sort.lower()
    elif visible_only:
        sort_mode = "relevance" if q_raw else "time"
    else:
        sort_mode = "relevance" if q_raw else "created_at"

    sql_params: dict[str, Any] = {}
    where_clauses = _build_common_filters(sp, visible_only=visible_only, sql_params=sql_params)

    has_fts_join = False
    if q_raw:
        if force_like_fallback:
            for idx, word in enumerate(q_raw.split()):
                w = word.lstrip("-")
                if not w:
                    continue
                pname = f"fb_like_{idx}"
                sql_params[pname] = f"%{escape_like(w)}%"
                like_expr = _like_sql_for_field("all", pname)
                if word.startswith("-") and len(word) > 1:
                    where_clauses.append(f"NOT {like_expr}")
                else:
                    where_clauses.append(like_expr)
        else:
            ast = parse_search_query(q_raw)
            include_non_success = (not visible_only) and (sp.status != "success")
            plan = build_search_plan(
                ast,
                resolve_tag_set=lambda t: expand_tag_aliases(session, t),
                include_non_success_fallback=include_non_success,
            )
            sql_params.update(plan.params)
            if plan.fts_match is not None:
                has_fts_join = True
                sql_params["fts_main"] = plan.fts_match
                where_clauses.append("memes_fts MATCH :fts_main")
            where_clauses.extend(plan.where_clauses)

    from_clause = (
        "memes JOIN memes_fts ON memes_fts.rowid = memes.id"
        if has_fts_join
        else "memes"
    )
    where_sql = " AND ".join(where_clauses) if where_clauses else "1 = 1"
    order_sql = _resolve_order_sql(
        sort_mode, has_fts_join=has_fts_join, seed=sp.seed, sql_params=sql_params
    )

    count_sql = f"SELECT COUNT(*) FROM {from_clause} WHERE {where_sql}"
    total = int(session.execute(text(count_sql), sql_params).scalar_one())

    page_params = {**sql_params, "p_limit": page_size, "p_offset": offset}
    ids_sql = (
        f"SELECT memes.id FROM {from_clause} "
        f"WHERE {where_sql} "
        f"ORDER BY {order_sql} "
        f"LIMIT :p_limit OFFSET :p_offset"
    )
    ids = [int(r[0]) for r in session.execute(text(ids_sql), page_params).fetchall()]
    items = _load_memes_in_order(session, ids)
    has_more = (offset + len(items)) < total

    return SearchResult(
        total=total,
        page=page,
        page_size=page_size,
        has_more=has_more,
        items=items,
    )


def search_memes(
    session: Session,
    params: SearchParams | Mapping[str, Any] | None = None,
    *,
    visible_only: bool = True,
    **kwargs: Any,
) -> SearchResult:
    """统一梗图检索入口（公开 `/api/memes`、`/api/search` 与后台 `/api/admin/memes` 共用）。

    任何查询解析或 SQL 错误都会自动回退到原始词 LIKE 查询，绝不抛出 500。
    """
    sp = _coerce_params(params, kwargs)
    try:
        return _execute_query(session, sp, visible_only=visible_only, force_like_fallback=False)
    except Exception as exc:
        logger.warning("FTS search failed for q=%r, falling back to LIKE: %s", sp.q, exc)
        try:
            return _execute_query(
                session, sp, visible_only=visible_only, force_like_fallback=True
            )
        except Exception as fallback_exc:
            logger.error("LIKE fallback also failed for q=%r: %s", sp.q, fallback_exc)
            page = max(1, int(sp.page or 1))
            page_size = min(100, max(1, int(sp.page_size or 24)))
            return SearchResult(
                total=0, page=page, page_size=page_size, has_more=False, items=[]
            )


# ---------------------------------------------------------------------------
# 以图搜图与找相似（15.5 + 二轮视觉/标签双层相似）
# ---------------------------------------------------------------------------

SIMILAR_VISUAL_MAX_PHASH = 16
SIMILAR_VISUAL_MAX_DHASH = 13
IMAGE_SEARCH_MAX_PHASH = 16
IMAGE_SEARCH_MAX_DHASH = 12

# 泛滥/通用元标签：单标签命中时不作为独立召回依据，IDF 权重亦适当降权
_GENERIC_SIMILAR_TAGS: frozenset[str] = frozenset(
    {
        "搞笑",
        "沙雕",
        "梗图",
        "日常",
        "表情包",
        "幽默",
        "好笑",
        "多图",
        "长图",
        "动图",
        "截图",
        "聊天截图",
        "聊天记录",
        "连续截图",
        "吐槽",
        "网友评论",
        "段子",
        "趣味",
    }
)


@dataclass
class SimilarHit:
    """找相似单条命中结果（二轮规格 §3）。"""

    meme: Any
    distance: int | None = None
    match_type: Literal["visual", "tag"] = "visual"
    shared_tags: list[str] = field(default_factory=list)


def _is_generic_tag(tag: str, df: int, total_docs: int) -> bool:
    if tag in _GENERIC_SIMILAR_TAGS:
        return True
    if total_docs >= 3 and df >= total_docs:
        return True
    if total_docs >= 15 and df > total_docs * 0.5:
        return True
    return False


def _query_hash_index(
    session: Session,
    phash: str,
    *,
    dhash: str | None = None,
    exclude_meme_id: int | None = None,
    max_distance: int = SIMILAR_VISUAL_MAX_PHASH,
    max_dhash_distance: int | None = None,
) -> list[tuple[int, int]]:
    """调用 imaging 的 hash_index.search_by_hash，返回 [(meme_id, min_distance), ...]（按距离升序）。"""
    from app.services import hash_index

    raw_hits = hash_index.search_by_hash(
        phash,
        dhash,
        max_distance=max_distance,
        max_dhash_distance=max_dhash_distance,
        limit=None,
        exclude_meme_id=exclude_meme_id,
        session=session,
    )
    return [(int(m.meme_id), int(m.distance)) for m in raw_hits]


def _hydrate_similar_hits(
    session: Session,
    hits: list[tuple[int, int]],
    *,
    visible_only: bool,
    limit: int,
) -> list[tuple[Any, int]]:
    if not hits:
        return []
    candidate_ids = [mid for mid, _ in hits]
    memes = _load_memes_in_order(session, candidate_ids)
    by_id = {
        m.id: m
        for m in memes
        if (not visible_only or m.analysis_status == "success")
    }
    results: list[tuple[Any, int]] = []
    seen: set[int] = set()
    for mid, dist in hits:
        if mid in seen or mid not in by_id:
            continue
        seen.add(mid)
        results.append((by_id[mid], dist))
        if len(results) >= limit:
            break
    return results


def search_by_image(
    session: Session,
    image_bytes: bytes,
    *,
    visible_only: bool = True,
    limit: int = 50,
    max_distance: int = IMAGE_SEARCH_MAX_PHASH,
    max_dhash_distance: int | None = IMAGE_SEARCH_MAX_DHASH,
) -> list[tuple[Any, int]]:
    """15.5 以图搜图（二轮放宽至 phash<=16 / dhash<=12）：解码校验并计算感知哈希，返回 [(Meme, distance), ...]。

    非合法图片会抛出 `app.services.image_proc.InvalidImageError`。
    """
    from app.services.image_proc import compute_hashes, decode_and_validate

    decoded = decode_and_validate(image_bytes)
    phash, dhash = compute_hashes(decoded.data)
    hits = _query_hash_index(
        session,
        phash,
        dhash=dhash,
        exclude_meme_id=None,
        max_distance=max_distance,
        max_dhash_distance=max_dhash_distance,
    )
    return _hydrate_similar_hits(session, hits, visible_only=visible_only, limit=limit)


def _find_tag_similar_hits(
    session: Session,
    *,
    target_tags: list[str],
    excluded_ids: set[int],
    visible_only: bool,
    limit: int,
) -> list[SimilarHit]:
    """第二层：基于 SQLite json_each 与 IDF 加权的标签/主题相似召回。"""
    if not target_tags or limit <= 0:
        return []

    status_where = "m.analysis_status = 'success'" if visible_only else "1 = 1"
    total_docs = int(
        session.execute(
            text(f"SELECT COUNT(*) FROM memes AS m WHERE {status_where}")
        ).scalar_one()
    )
    if total_docs <= 1:
        return []

    tag_params: dict[str, Any] = {}
    tag_placeholders: list[str] = []
    for idx, t in enumerate(target_tags):
        pname = f"st_{idx}"
        tag_params[pname] = t
        tag_placeholders.append(f":{pname}")
    tag_in = ", ".join(tag_placeholders)

    # 计算目标标签在可见语料中的文档频率 df
    df_rows = session.execute(
        text(
            f"SELECT j.value AS tag, COUNT(DISTINCT m.id) AS df "
            f"FROM memes AS m, json_each(m.tags) AS j "
            f"WHERE {status_where} AND j.value IN ({tag_in}) "
            f"GROUP BY j.value"
        ),
        tag_params,
    ).fetchall()
    df_map: dict[str, int] = {str(r[0]): int(r[1]) for r in df_rows}

    # 查询共享标签的候选梗图（排除自身及已命中视觉项）
    cand_params = dict(tag_params)
    ex_clause = ""
    if excluded_ids:
        ex_placeholders: list[str] = []
        for idx, eid in enumerate(sorted(excluded_ids)):
            pname = f"ex_{idx}"
            cand_params[pname] = eid
            ex_placeholders.append(f":{pname}")
        ex_clause = f" AND m.id NOT IN ({', '.join(ex_placeholders)})"

    cand_rows = session.execute(
        text(
            f"SELECT DISTINCT m.id, j.value AS tag, m.posted_at "
            f"FROM memes AS m, json_each(m.tags) AS j "
            f"WHERE {status_where} AND j.value IN ({tag_in}){ex_clause}"
        ),
        cand_params,
    ).fetchall()
    if not cand_rows:
        return []

    tag_rank = {t: i for i, t in enumerate(target_tags)}
    shared_by_meme: dict[int, list[str]] = {}
    posted_by_meme: dict[int, str] = {}
    for mid_raw, tag_raw, posted_raw in cand_rows:
        mid = int(mid_raw)
        tag = str(tag_raw)
        shared_by_meme.setdefault(mid, []).append(tag)
        if mid not in posted_by_meme:
            posted_by_meme[mid] = str(posted_raw or "")

    target_tag_count = len(target_tags)
    scored: list[tuple[float, int, str, int, list[str]]] = []
    for mid, shared in shared_by_meme.items():
        shared_ordered = sorted(set(shared), key=lambda t: tag_rank.get(t, 9999))
        shared_cnt = len(shared_ordered)
        non_generic_cnt = sum(
            1
            for t in shared_ordered
            if not _is_generic_tag(t, df_map.get(t, 1), total_docs)
        )
        # 准入门槛：需含足够区分度的非泛标签，拒绝纯泛标签组合及「1 泛标签 + 1 普通标签」误召回
        if non_generic_cnt >= 2:
            admitted = True
        elif shared_cnt >= 3 and non_generic_cnt >= 1:
            admitted = True
        elif target_tag_count <= 2 and non_generic_cnt >= 1:
            admitted = True
        else:
            admitted = False

        if not admitted:
            continue

        score = 0.0
        for t in shared_ordered:
            df = max(1, df_map.get(t, 1))
            idf = math.log((total_docs + 1.0) / (df + 0.5))
            if _is_generic_tag(t, df, total_docs):
                idf *= 0.25
            score += idf

        scored.append(
            (round(score, 9), shared_cnt, posted_by_meme.get(mid, ""), mid, shared_ordered)
        )

    if not scored:
        return []

    # 按 IDF 加权总分降序、共同标签数降序、posted_at 降序、id 降序排列
    scored.sort(key=lambda x: (x[0], x[1], x[2], x[3]), reverse=True)
    top_scored = scored[:limit]

    ordered_ids = [item[3] for item in top_scored]
    shared_lookup = {item[3]: item[4] for item in top_scored}
    memes = _load_memes_in_order(session, ordered_ids)

    return [
        SimilarHit(
            meme=m,
            distance=None,
            match_type="tag",
            shared_tags=shared_lookup.get(m.id, []),
        )
        for m in memes
    ]


def find_similar_memes_detailed(
    session: Session,
    meme_id: int,
    *,
    visible_only: bool = True,
    limit: int = 50,
    max_distance: int = SIMILAR_VISUAL_MAX_PHASH,
    max_dhash_distance: int | None = SIMILAR_VISUAL_MAX_DHASH,
) -> list[SimilarHit] | None:
    """两层找相似（二轮规格 §3）：
    1. 视觉相似（match_type="visual"）：遍历目标梗图全部资产，联合 pHash<=16 / dHash<=13 召回。
    2. 标签相似（match_type="tag"）：用 IDF 加权共享标签补足至 limit，严格过滤泛滥单标签与无关图。
    梗图不存在或（visible_only=True 时）非 success 返回 None。
    """
    from app.models import Meme
    from app.services import hash_index

    stmt = select(Meme).where(Meme.id == meme_id).options(selectinload(Meme.assets))
    meme = session.scalars(stmt).first()
    if meme is None or (visible_only and meme.analysis_status != "success"):
        return None

    target_tags = list(
        dict.fromkeys(t for t in (meme.tags or []) if isinstance(t, str) and t)
    )
    target_tag_set = set(target_tags)

    # 第一层：全资产视觉相似
    hashed_assets = [
        a
        for a in sorted(meme.assets or [], key=lambda x: (x.sort_order, x.id))
        if a.phash
    ]
    visual_hits: list[SimilarHit] = []
    if hashed_assets:
        hash_index.ensure_meme_loaded(meme_id, session=session)
        # cand_id -> (effective_dist, hash_index_order_rank)
        best_visual_by_meme: dict[int, tuple[int, int]] = {}
        for asset in hashed_assets:
            hits = _query_hash_index(
                session,
                asset.phash,
                dhash=asset.dhash,
                exclude_meme_id=meme_id,
                max_distance=max_distance,
                max_dhash_distance=max_dhash_distance,
            )
            for rank_idx, (cand_id, dist) in enumerate(hits):
                cand_key = (dist, rank_idx)
                prev = best_visual_by_meme.get(cand_id)
                if prev is None or cand_key < prev:
                    best_visual_by_meme[cand_id] = cand_key

        ranked_visual = [
            (cand_id, key[0])
            for cand_id, key in sorted(
                best_visual_by_meme.items(),
                key=lambda item: (item[1][0], item[1][1], -item[0]),
            )
        ]
        hydrated = _hydrate_similar_hits(
            session, ranked_visual, visible_only=visible_only, limit=limit
        )
        for cand_meme, dist in hydrated:
            shared = [
                t
                for t in dict.fromkeys(cand_meme.tags or [])
                if t in target_tag_set
            ]
            visual_hits.append(
                SimilarHit(
                    meme=cand_meme,
                    distance=dist,
                    match_type="visual",
                    shared_tags=shared,
                )
            )

    # 第二层：IDF 加权标签相似
    remaining = limit - len(visual_hits)
    tag_hits: list[SimilarHit] = []
    if target_tags and remaining > 0:
        excluded_ids = {meme_id} | {h.meme.id for h in visual_hits}
        tag_hits = _find_tag_similar_hits(
            session,
            target_tags=target_tags,
            excluded_ids=excluded_ids,
            visible_only=visible_only,
            limit=remaining,
        )

    return visual_hits + tag_hits


def find_similar_memes(
    session: Session,
    meme_id: int,
    *,
    visible_only: bool = True,
    limit: int = 50,
    max_distance: int = SIMILAR_VISUAL_MAX_PHASH,
    max_dhash_distance: int | None = SIMILAR_VISUAL_MAX_DHASH,
) -> list[tuple[Any, int]] | None:
    """15.5 找相似兼容入口：内部委托 find_similar_memes_detailed，标签命中 distance 用 99 兜底。"""
    detailed = find_similar_memes_detailed(
        session,
        meme_id,
        visible_only=visible_only,
        limit=limit,
        max_distance=max_distance,
        max_dhash_distance=max_dhash_distance,
    )
    if detailed is None:
        return None
    return [
        (hit.meme, hit.distance if hit.distance is not None else 99)
        for hit in detailed
    ]


# ---------------------------------------------------------------------------
# 热门标签与标签联想（供 18.1 公开接口使用）
# ---------------------------------------------------------------------------


def get_popular_tags(
    session: Session,
    limit: int = 30,
    *,
    visible_only: bool = True,
) -> list[dict[str, Any]]:
    lim = min(200, max(1, int(limit or 30)))
    where_clause = "WHERE m.analysis_status = 'success'" if visible_only else ""
    sql = text(
        f"SELECT j.value AS tag, COUNT(*) AS cnt "
        f"FROM memes AS m, json_each(m.tags) AS j "
        f"{where_clause} "
        f"GROUP BY j.value "
        f"ORDER BY cnt DESC, tag ASC "
        f"LIMIT :lim"
    )
    rows = session.execute(sql, {"lim": lim}).fetchall()
    return [{"tag": str(r[0]), "count": int(r[1])} for r in rows]


def suggest_tags(
    session: Session,
    prefix: str = "",
    limit: int = 15,
    *,
    visible_only: bool = True,
) -> list[dict[str, Any]]:
    lim = min(100, max(1, int(limit or 15)))
    norm_prefix = normalize_tag_text(prefix)
    if not norm_prefix:
        return get_popular_tags(session, limit=lim, visible_only=visible_only)

    status_filter = "m.analysis_status = 'success' AND " if visible_only else ""
    sql = text(
        f"SELECT j.value AS tag, COUNT(*) AS cnt "
        f"FROM memes AS m, json_each(m.tags) AS j "
        f"WHERE {status_filter} j.value LIKE :pat ESCAPE '\\' "
        f"GROUP BY j.value "
        f"ORDER BY CASE WHEN j.value LIKE :prefix_pat ESCAPE '\\' THEN 0 ELSE 1 END, cnt DESC, tag ASC "
        f"LIMIT :lim"
    )
    esc = escape_like(norm_prefix)
    rows = session.execute(
        sql,
        {"pat": f"%{esc}%", "prefix_pat": f"{esc}%", "lim": lim},
    ).fetchall()
    return [{"tag": str(r[0]), "count": int(r[1])} for r in rows]
