from __future__ import annotations

import hashlib
import inspect
import json
import os
import secrets
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from sqlalchemy.exc import OperationalError

REPO_ROOT: Path = Path(__file__).resolve().parent.parent
LEGACY_DEFAULT_ADMIN_KEY = "your_admin_secret_key_change_this"

SettingType = Literal["str", "int", "text"]


@dataclass(frozen=True)
class Setting:
    type: SettingType
    default: str | int
    secret: bool = False
    label: str = ""
    help: str = ""
    min: int | None = None
    max: int | None = None


@dataclass(frozen=True)
class AppPaths:
    data_dir: Path
    uploads_dir: Path
    thumbs_dir: Path
    logs_dir: Path
    db_path: Path
    admin_key_path: Path
    secret_path: Path
    prompts_dir: Path
    templates_dir: Path
    static_dir: Path

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.thumbs_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)


SETTINGS: dict[str, Setting] = {
    "DISCORD_BOT_TOKEN": Setting(
        type="str",
        default="",
        secret=True,
        label="Discord Bot Token",
        help="用于抓取频道与帖子消息的机器人 Token",
    ),
    "OPENAI_API_BASE": Setting(
        type="str",
        default="https://api.openai.com/v1",
        secret=False,
        label="OpenAI API Base",
        help="OpenAI 兼容接口地址（不含 /chat/completions）",
    ),
    "OPENAI_API_KEY": Setting(
        type="str",
        default="",
        secret=True,
        label="OpenAI API Key",
        help="OpenAI 兼容接口密钥",
    ),
    "OPENAI_MODEL": Setting(
        type="str",
        default="gemini-2.5-pro",
        secret=False,
        label="AI 模型",
        help="用于视觉分析的模型名称",
    ),
    "PROXY_URL": Setting(
        type="str",
        default="",
        secret=False,
        label="代理地址",
        help="HTTP/SOCKS 代理地址，留空表示不使用代理",
    ),
    "PUBLIC_BASE_URL": Setting(
        type="str",
        default="",
        secret=False,
        label="公开访问地址",
        help="分享页生成绝对链接用；留空则从请求头自动推断",
    ),
    "FETCH_INTERVAL_MINUTES": Setting(
        type="int",
        default=30,
        secret=False,
        label="抓取间隔（分钟）",
        help="定时同步 Discord 来源的间隔时间（5–1440）",
        min=5,
        max=1440,
    ),
    "DOWNLOAD_CONCURRENCY": Setting(
        type="int",
        default=8,
        secret=False,
        label="下载并发数",
        help="同时下载图片的最大并发数（1–32）",
        min=1,
        max=32,
    ),
    "AI_CONCURRENCY": Setting(
        type="int",
        default=3,
        secret=False,
        label="AI 并发数",
        help="同时调用 AI 分析的最大并发数（1–16）",
        min=1,
        max=16,
    ),
    "MAX_RETRY_ATTEMPTS": Setting(
        type="int",
        default=10,
        secret=False,
        label="最大重试次数",
        help="AI 临时失败后的最大重试次数（1–50）",
        min=1,
        max=50,
    ),
    "SIMILAR_THRESHOLD": Setting(
        type="int",
        default=8,
        secret=False,
        label="疑似重复阈值",
        help="后台显示的 pHash 汉明距离上限（0–12）",
        min=0,
        max=12,
    ),
    "PROMPT_SINGLE": Setting(
        type="text",
        default="",
        secret=False,
        label="单图分析提示词",
        help="留空表示使用内置默认单图提示词（app/prompts/single.md）",
    ),
    "PROMPT_MULTI": Setting(
        type="text",
        default="",
        secret=False,
        label="多图分析提示词",
        help="留空表示使用内置默认多图提示词（app/prompts/multi.md）",
    ),
}

INTERNAL_KEYS: frozenset[str] = frozenset(
    {"_ai_no_json_mode", "_last_fetch_summary", "_last_ai_summary", "_migration_notice"}
)


def _compute_paths() -> AppPaths:
    raw = os.environ.get("DATA_DIR", "").strip() or "./data"
    p = Path(raw)
    if not p.is_absolute():
        p = (REPO_ROOT / p).resolve()
    else:
        p = p.resolve()
    return AppPaths(
        data_dir=p,
        uploads_dir=p / "uploads",
        thumbs_dir=p / "thumbs",
        logs_dir=p / "logs",
        db_path=p / "memes.db",
        admin_key_path=p / ".admin_key",
        secret_path=p / ".secret",
        prompts_dir=REPO_ROOT / "app" / "prompts",
        templates_dir=REPO_ROOT / "templates",
        static_dir=REPO_ROOT / "static",
    )


_current_paths: AppPaths = _compute_paths()
DATA_DIR: Path = _current_paths.data_dir
UPLOADS_DIR: Path = _current_paths.uploads_dir
THUMBS_DIR: Path = _current_paths.thumbs_dir
LOGS_DIR: Path = _current_paths.logs_dir
PROMPTS_DIR: Path = _current_paths.prompts_dir
TEMPLATES_DIR: Path = _current_paths.templates_dir
STATIC_DIR: Path = _current_paths.static_dir

_hooks_lock = threading.RLock()
_change_hooks: dict[str, list[Callable[..., Any]]] = {}
_printed_generated_keys: set[str] = set()


def refresh_paths() -> AppPaths:
    """按当前环境变量 DATA_DIR 重新解析路径常量（无磁盘副作用）。"""
    global _current_paths, DATA_DIR, UPLOADS_DIR, THUMBS_DIR, LOGS_DIR
    _current_paths = _compute_paths()
    DATA_DIR = _current_paths.data_dir
    UPLOADS_DIR = _current_paths.uploads_dir
    THUMBS_DIR = _current_paths.thumbs_dir
    LOGS_DIR = _current_paths.logs_dir
    return _current_paths


def paths() -> AppPaths:
    """获取当前生效的路径集合；若环境变量 DATA_DIR 变化会自动同步。"""
    computed = _compute_paths()
    if computed.data_dir != _current_paths.data_dir:
        return refresh_paths()
    return _current_paths


def _parse_env_value(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        inner = val[1:-1]
        return (
            inner.replace("\\n", "\n")
            .replace("\\r", "\r")
            .replace("\\t", "\t")
            .replace('\\"', '"')
            .replace("\\\\", "\\")
        )
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1]
    # 未加引号时去掉行内注释（空白后跟 # 或以 # 开头）
    if val.startswith("#"):
        return ""
    for idx, ch in enumerate(val):
        if ch == "#" and idx > 0 and val[idx - 1].isspace():
            val = val[:idx]
            break
    return val.strip()


def load_dotenv(env_path: Path | str | None = None, *, override: bool = False) -> dict[str, str]:
    """自写 .env 解析器（E-01）：支持 # 注释、引号，默认不覆盖已有环境变量。"""
    target = Path(env_path) if env_path is not None else (REPO_ROOT / ".env")
    loaded: dict[str, str] = {}
    if not target.is_file():
        refresh_paths()
        return loaded
    content = target.read_text(encoding="utf-8")
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") and "=" in line:
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = _parse_env_value(raw_val)
        loaded[key] = value
        if override or key not in os.environ:
            os.environ[key] = value
    refresh_paths()
    return loaded


def get_host() -> str:
    return os.environ.get("HOST", "").strip() or "0.0.0.0"


def get_port() -> int:
    raw = os.environ.get("PORT", "").strip()
    if not raw:
        return 5000
    try:
        return int(raw)
    except ValueError:
        return 5000


def get_forwarded_allow_ips() -> str:
    return os.environ.get("FORWARDED_ALLOW_IPS", "").strip() or "127.0.0.1"


def get_admin_key() -> str:
    """获取管理密钥（7.4）：环境变量 -> data/.admin_key -> 自动生成 32 字节随机密钥。"""
    env_key = os.environ.get("ADMIN_SECRET_KEY", "").strip()
    if env_key and env_key != LEGACY_DEFAULT_ADMIN_KEY:
        return env_key

    p = paths()
    if p.admin_key_path.is_file():
        file_key = p.admin_key_path.read_text(encoding="utf-8").strip()
        if file_key and file_key != LEGACY_DEFAULT_ADMIN_KEY:
            return file_key

    new_key = secrets.token_urlsafe(32)
    p.data_dir.mkdir(parents=True, exist_ok=True)
    p.admin_key_path.write_text(new_key + "\n", encoding="utf-8")
    try:
        os.chmod(p.admin_key_path, 0o600)
    except OSError:
        pass

    if new_key not in _printed_generated_keys:
        _printed_generated_keys.add(new_key)
        banner = (
            "\n" + "=" * 68 + "\n"
            f"  [Meme-Search] 已自动生成管理后台密钥（保存于 {p.admin_key_path}）：\n"
            f"  {new_key}\n"
            "  请使用此密钥登录 /admin。如需修改，请编辑 .env 或 data/.admin_key 后重启。\n"
            + "=" * 68
        )
        print(banner, flush=True)
    return new_key


def is_env_locked(key: str) -> bool:
    """C-01：存在同名且非空的环境变量时锁定。"""
    val = os.environ.get(key)
    return val is not None and val != ""


def mask_secret(value: str) -> str:
    """C-02：secret 打码，返回 前3位****后4位；空串返回空串，过短（≤8）全打码。"""
    if not value:
        return ""
    if len(value) <= 8:
        return "********"
    return f"{value[:3]}****{value[-4:]}"


def _coerce_for_read(spec: Setting, raw: Any) -> Any:
    if spec.type == "int":
        try:
            v = int(str(raw).strip())
        except (ValueError, TypeError):
            return spec.default
        if spec.min is not None and v < spec.min:
            return spec.min
        if spec.max is not None and v > spec.max:
            return spec.max
        return v
    if spec.type == "text":
        return str(raw).replace("\r\n", "\n") if raw is not None else str(spec.default)
    return str(raw).strip() if raw is not None else str(spec.default)


def _validate_for_write(key: str, spec: Setting, raw: Any) -> str:
    if spec.type == "int":
        if isinstance(raw, bool):
            raise ValueError(f"{key} 必须为整数")
        try:
            v = int(str(raw).strip() if isinstance(raw, str) else raw)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{key} 必须为整数") from exc
        if spec.min is not None and v < spec.min:
            raise ValueError(f"{key} 不能小于 {spec.min}")
        if spec.max is not None and v > spec.max:
            raise ValueError(f"{key} 不能大于 {spec.max}")
        return str(v)
    if not isinstance(raw, str):
        raise ValueError(f"{key} 必须为字符串")
    if spec.type == "text":
        return raw.replace("\r\n", "\n")
    return raw.strip()


def _read_db_row(key: str) -> str | None:
    p = paths()
    if not p.db_path.is_file():
        return None
    from app.database import session_scope
    from app.models import SystemSetting

    try:
        with session_scope() as session:
            row = session.get(SystemSetting, key)
            return row.value if row is not None else None
    except OperationalError:
        return None


def get_setting(key: str) -> Any:
    """读取运行配置项（7.2/7.3）：环境变量锁定优先，否则读 system_settings，缺省回退默认值。"""
    if key not in SETTINGS:
        raise KeyError(f"未知运行配置项: {key}")
    spec = SETTINGS[key]
    if is_env_locked(key):
        return _coerce_for_read(spec, os.environ[key])
    db_val = _read_db_row(key)
    if db_val is None:
        return spec.default
    return _coerce_for_read(spec, db_val)


def on_change(key: str, fn: Callable[..., Any]) -> Callable[[], None]:
    """注册运行配置热生效钩子（C-03）。回调可接收 (new_value) 或无参 ()；返回取消注册函数。"""
    if key not in SETTINGS:
        raise KeyError(f"未知运行配置项: {key}")
    with _hooks_lock:
        callbacks = _change_hooks.setdefault(key, [])
        if fn not in callbacks:
            callbacks.append(fn)

    def _unsubscribe() -> None:
        with _hooks_lock:
            lst = _change_hooks.get(key)
            if lst and fn in lst:
                lst.remove(fn)

    return _unsubscribe


def _fire_hooks(key: str, new_val: Any) -> None:
    with _hooks_lock:
        callbacks = list(_change_hooks.get(key, ()))
    for fn in callbacks:
        sig = inspect.signature(fn)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        if len(params) == 0 and not has_varargs:
            fn()
        else:
            fn(new_val)


def save_settings(updates: Mapping[str, Any]) -> None:
    """校验并保存运行配置到 system_settings，值变化时触发 on_change 热生效钩子。"""
    if not updates:
        return
    for key in updates:
        if key not in SETTINGS:
            raise ValueError(f"未知配置项: {key}")

    from app.database import init_db, session_scope
    from app.models import SystemSetting

    if not paths().db_path.is_file():
        init_db()

    to_persist: dict[str, str] = {}
    old_values: dict[str, Any] = {}

    for key, raw_val in updates.items():
        spec = SETTINGS[key]
        if is_env_locked(key):
            # C-01：环境变量锁定项忽略修改，保持只读
            continue
        current_val = get_setting(key)
        if spec.secret:
            # C-02：secret 留空（或原样回传打码值）表示不修改
            if raw_val is None or raw_val == "":
                continue
            if current_val and isinstance(raw_val, str) and raw_val == mask_secret(str(current_val)):
                continue
        serialized = _validate_for_write(key, spec, raw_val)
        to_persist[key] = serialized
        old_values[key] = current_val

    if not to_persist:
        return

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with session_scope() as session:
        for key, serialized in to_persist.items():
            row = session.get(SystemSetting, key)
            if row is None:
                session.add(SystemSetting(key=key, value=serialized, updated_at=now))
            else:
                row.value = serialized
                row.updated_at = now

    for key in to_persist:
        new_val = get_setting(key)
        if new_val != old_values[key]:
            _fire_hooks(key, new_val)


def get_internal(key: str, default: Any = None) -> Any:
    """读取内部状态键（_ 开头），自动做 JSON 反序列化；不存在时返回 default。"""
    if not key.startswith("_"):
        raise ValueError(f"内部配置键必须以下划线开头: {key}")
    raw = _read_db_row(key)
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return raw


def set_internal(key: str, value: Any) -> None:
    """写入内部状态键（_ 开头），自动做 JSON 序列化；value 为 None 时删除该键。"""
    if not key.startswith("_"):
        raise ValueError(f"内部配置键必须以下划线开头: {key}")
    from app.database import init_db, session_scope
    from app.models import SystemSetting

    if not paths().db_path.is_file():
        init_db()

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with session_scope() as session:
        row = session.get(SystemSetting, key)
        if value is None:
            if row is not None:
                session.delete(row)
            return
        serialized = json.dumps(value, ensure_ascii=False)
        if row is None:
            session.add(SystemSetting(key=key, value=serialized, updated_at=now))
        else:
            row.value = serialized
            row.updated_at = now


def get_builtin_prompt(kind: Literal["single", "multi"]) -> str:
    """读取内置默认提示词文件内容（app/prompts/{single|multi}.md）。"""
    prompt_file = paths().prompts_dir / f"{kind}.md"
    if prompt_file.is_file():
        return prompt_file.read_text(encoding="utf-8")
    return ""


def get_effective_prompt(kind: Literal["single", "multi"]) -> tuple[str, str]:
    """返回 (实际生效提示词内容, prompt_version 即 SHA-256 前 8 位)（13.1）。"""
    setting_key = "PROMPT_SINGLE" if kind == "single" else "PROMPT_MULTI"
    custom = str(get_setting(setting_key) or "")
    content = custom if custom.strip() else get_builtin_prompt(kind)
    version = hashlib.sha256(content.encode("utf-8")).hexdigest()[:8] if content else ""
    return content, version


def get_settings_for_admin() -> dict[str, Any]:
    """生成后台系统设置页响应数据（打码 secret、标注环境变量锁定、附带提示词版本信息）。"""
    items: list[dict[str, Any]] = []
    values: dict[str, Any] = {}
    for key, spec in SETTINGS.items():
        locked = is_env_locked(key)
        raw_val = get_setting(key)
        has_value = bool(raw_val) if spec.secret else True
        display_val = mask_secret(str(raw_val)) if spec.secret else raw_val
        values[key] = display_val
        items.append(
            {
                "key": key,
                "type": spec.type,
                "value": display_val,
                "default": spec.default,
                "secret": spec.secret,
                "has_value": has_value,
                "locked": locked,
                "lock_reason": "由环境变量锁定" if locked else "",
                "label": spec.label,
                "help": spec.help,
                "min": spec.min,
                "max": spec.max,
            }
        )

    _, single_ver = get_effective_prompt("single")
    _, multi_ver = get_effective_prompt("multi")
    return {
        "items": items,
        "values": values,
        "prompts": {
            "single": {
                "version": single_ver,
                "default_content": get_builtin_prompt("single"),
                "is_custom": bool(str(get_setting("PROMPT_SINGLE") or "").strip()),
            },
            "multi": {
                "version": multi_ver,
                "default_content": get_builtin_prompt("multi"),
                "is_custom": bool(str(get_setting("PROMPT_MULTI") or "").strip()),
            },
        },
    }
