"""唯一入库管线与远程安全下载（规格第 10 节）。

所有入口（Discord 增量同步、单条消息导入、本地上传、远程直链）均通过本模块的
``ingest_meme`` 入库。

客户端选择说明（规格 10.3）：
``download_remote`` 使用独立的短生命周期 ``httpx.AsyncClient``，而不复用
``app/services/http.py`` 中的 Discord / AI 常驻客户端，理由如下：
1. 远程导入为后台管理员低频手动操作（单次 ≤ 10 条），无需常驻连接池；
2. 必须强制 ``follow_redirects=False`` 手动逐跳校验 SSRF、``trust_env=False`` 防止环境变量绕过，
   并设置独立的 30 秒总超时，与 Discord（鉴权头/限流）及 AI（300 秒长超时）配置隔离；
3. 短生命周期客户端天然支持 ``respx`` 在单元测试中无副作用拦截。
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import ipaddress
import logging
import os
from pathlib import Path
import socket
import tempfile
from typing import Any, Literal
import urllib.parse

import httpx
from sqlalchemy import delete, or_, select
from sqlalchemy.exc import IntegrityError

from app.services import image_proc

logger = logging.getLogger(__name__)

MAX_FILE_SIZE = 30 * 1024 * 1024  # 30MB 单文件上限（规格 10.3 / 27）
REMOTE_TIMEOUT_SECONDS = 30.0     # 远程下载总超时 30 秒（规格 10.3 / 27）
MAX_REDIRECTS = 5                 # 手动跟随重定向最多 5 次（规格 10.3 / 27）
MAX_REMOTE_URLS = 10              # 单次远程导入最多 10 个链接（规格 10.3 / 18.2 / 27）
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

IngestKind = Literal["created", "exists", "skipped", "invalid"]

# 正在入库中的 group_hash 集合，用于同一进程内的并发去重保护（规格 10.2 第 5 步）
processing_hashes: set[str] = set()


class RemoteDownloadError(ValueError):
    """远程图片安全下载失败（URL 非法、SSRF 拦截、超时、超限、HTTP 错误等）。"""


@dataclass
class IngestImage:
    data: bytes
    discord_item_id: str | None = None
    discord_message_id: str | None = None
    is_spoiler: bool = False


@dataclass
class IngestMeta:
    source_type: str                 # discord / upload / remote
    manual: bool                     # 管理员手动操作 = True
    source_id: int | None = None
    discord_message_id: str | None = None
    discord_url: str | None = None
    original_url: str | None = None
    message_text: str = ""
    posted_at: datetime | None = None   # 空则用当前时间
    is_nsfw: bool = False
    is_spoiler: bool = False
    initial_tags: list[str] = field(default_factory=list)


@dataclass
class DroppedImage:
    """被剔除的已存在重复图片记录（规格 10.1 / 18.2）。"""

    index: int
    meme_id: int

    def to_dict(self) -> dict[str, int]:
        return {"index": self.index, "meme_id": self.meme_id}


@dataclass
class IngestResult:
    """入库结果（规格 10.1 / 18.2）。"""

    kind: IngestKind
    meme_id: int | None = None
    message: str = ""
    unblocked: bool = False
    dropped: list[DroppedImage] = field(default_factory=list)

    def to_dict(self, index: int | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": self.kind,
            "meme_id": self.meme_id,
            "message": self.message,
            "unblocked": self.unblocked,
            "dropped": [d.to_dict() for d in self.dropped],
        }
        if index is not None:
            payload["index"] = index
        return payload


@dataclass(slots=True)
class _ValidatedImage:
    orig_index: int
    data: bytes
    sha256: str
    decoded: image_proc.DecodedImage
    discord_item_id: str | None
    discord_message_id: str | None
    is_spoiler: bool


@dataclass(slots=True)
class _PreparedAsset:
    candidate: _ValidatedImage
    filename: str
    thumb_filename: str
    preview_filename: str | None
    phash: str
    dhash: str


def compute_group_hash(sha256_list: Sequence[str]) -> str:
    """计算梗图 group_hash（规格 8.6）：单图取自身 sha256，多图按顺序 `|` 拼接再取 sha256。"""
    if not sha256_list:
        raise ValueError("sha256_list 不能为空")
    if len(sha256_list) == 1:
        return sha256_list[0]
    joined = "|".join(sha256_list)
    return hashlib.sha256(joined.encode("ascii")).hexdigest()


def _normalize_utc(dt: datetime | None, fallback: datetime) -> datetime:
    """统一转换为 naive UTC datetime（与 schemas.utcnow 一致）。"""
    if dt is None:
        return fallback
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _get_proxy_url() -> str | None:
    """读取运行配置中的代理地址（未就绪或为空时返回 None）。"""
    try:
        from app import settings

        val = settings.get_setting("PROXY_URL")
        if isinstance(val, str) and val.strip():
            return val.strip()
    except Exception:
        pass
    return None


def _get_download_concurrency() -> int:
    """读取运行配置中的下载并发数（默认 8）。"""
    try:
        from app import settings

        val = int(settings.get_setting("DOWNLOAD_CONCURRENCY"))
        return max(1, min(32, val))
    except Exception:
        return 8


def _get_storage_dirs() -> tuple[Path, Path]:
    """动态读取当前 uploads 与 thumbs 目录（兼容测试期切换 DATA_DIR）。"""
    from app import settings

    if hasattr(settings, "paths"):
        p = settings.paths()
        if isinstance(p, dict):
            return Path(p["uploads"]), Path(p["thumbs"])
        if hasattr(p, "uploads_dir") and hasattr(p, "thumbs_dir"):
            return Path(p.uploads_dir), Path(p.thumbs_dir)
        if hasattr(p, "uploads") and hasattr(p, "thumbs"):
            return Path(p.uploads), Path(p.thumbs)
    return Path(settings.UPLOADS_DIR), Path(settings.THUMBS_DIR)


def _is_forbidden_ip(ip_str: str) -> bool:
    """判断 IP 是否为私网、回环、链路本地、多播、未指定或保留地址。"""
    cleaned = ip_str.split("%", 1)[0]
    addr = ipaddress.ip_address(cleaned)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (
        not addr.is_global
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
    )


async def resolve_host_ips(hostname: str, port: int) -> list[str]:
    """解析域名对应的全部 IP 地址（供 SSRF 校验及单元测试替身使用）。"""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    seen: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        ip_str = sockaddr[0]
        if ip_str not in seen:
            seen.append(ip_str)
    return seen


async def validate_remote_url(url: str) -> str:
    """校验远程 URL 协议与目标全部解析 IP，阻断 SSRF（规格 10.3）。"""
    raw = (url or "").strip()
    if not raw:
        raise RemoteDownloadError("URL 不能为空")

    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError as exc:
        raise RemoteDownloadError(f"无效的 URL：{exc}") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise RemoteDownloadError(f"仅允许 http/https 协议，拒绝：{parsed.scheme or '空协议'}")

    hostname = parsed.hostname
    if not hostname:
        raise RemoteDownloadError("URL 缺少有效主机名")

    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise RemoteDownloadError("URL 端口无效") from exc

    # 若主机名本身是标准 IP 字面量，直接校验；否则通过 DNS 解析全部 IP 并逐个校验
    try:
        ipaddress.ip_address(hostname.split("%", 1)[0])
        ips = [hostname]
    except ValueError:
        try:
            ips = await resolve_host_ips(hostname, port)
        except OSError as exc:
            raise RemoteDownloadError(f"域名解析失败：{hostname}") from exc

    if not ips:
        raise RemoteDownloadError(f"域名未解析到任何 IP：{hostname}")

    for ip_str in ips:
        try:
            forbidden = _is_forbidden_ip(ip_str)
        except ValueError as exc:
            raise RemoteDownloadError(f"解析到非法 IP 地址：{ip_str}") from exc
        if forbidden:
            raise RemoteDownloadError(f"安全限制：禁止访问内网或保留地址（{ip_str}）")

    return raw


async def download_remote(url: str) -> bytes:
    """安全下载远程图片字节（规格 10.3）。

    - 仅允许 http / https
    - 解析域名全部 IP，任一命中内网/回环/链路本地/保留地址立即拒绝
    - 手动跟随重定向（最多 5 次），每一跳重新执行协议与 DNS IP 校验
    - 流式读取，超过 30MB 立即中止
    - 全程总超时 30 秒
    """
    current_url = (url or "").strip()
    if not current_url:
        raise RemoteDownloadError("URL 不能为空")

    proxy = _get_proxy_url()
    timeout = httpx.Timeout(REMOTE_TIMEOUT_SECONDS, connect=min(10.0, REMOTE_TIMEOUT_SECONDS))

    try:
        async with asyncio.timeout(REMOTE_TIMEOUT_SECONDS):
            async with httpx.AsyncClient(
                follow_redirects=False,
                timeout=timeout,
                proxy=proxy,
                trust_env=False,
            ) as client:
                for hop in range(MAX_REDIRECTS + 1):
                    current_url = await validate_remote_url(current_url)

                    async with client.stream("GET", current_url) as resp:
                        if resp.status_code in _REDIRECT_STATUSES:
                            if hop >= MAX_REDIRECTS:
                                raise RemoteDownloadError(
                                    f"重定向次数超过上限（最多 {MAX_REDIRECTS} 次）"
                                )
                            location = resp.headers.get("location", "").strip()
                            if not location:
                                raise RemoteDownloadError("重定向响应缺少 Location 头")
                            current_url = urllib.parse.urljoin(str(resp.url), location)
                            continue

                        if resp.status_code != 200:
                            raise RemoteDownloadError(f"远程下载失败：HTTP {resp.status_code}")

                        cl_header = resp.headers.get("content-length")
                        if cl_header is not None:
                            try:
                                cl_size: int | None = int(cl_header)
                            except ValueError:
                                cl_size = None
                            if cl_size is not None and cl_size > MAX_FILE_SIZE:
                                raise RemoteDownloadError("远程文件超过 30MB 上限")

                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in resp.aiter_bytes():
                            total += len(chunk)
                            if total > MAX_FILE_SIZE:
                                raise RemoteDownloadError("远程文件超过 30MB 上限")
                            chunks.append(chunk)

                        data = b"".join(chunks)
                        if not data:
                            raise RemoteDownloadError("远程响应内容为空")
                        return data

                raise RemoteDownloadError(f"重定向次数超过上限（最多 {MAX_REDIRECTS} 次）")
    except RemoteDownloadError:
        raise
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise RemoteDownloadError("远程下载超时（超过 30 秒）") from exc
    except httpx.HTTPError as exc:
        raise RemoteDownloadError(f"远程网络请求失败：{exc}") from exc


def _write_file_if_absent(target: Path, content: bytes) -> bool:
    """原子写入文件（临时文件 + os.replace）。若目标已存在则直接复用并返回 False。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        return False

    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.stem}_",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        try:
            os.replace(tmp_name, target)
            return True
        except PermissionError:
            # Windows 下若同名内容哈希文件刚被并发读打开，复用已有文件并清理临时文件
            if target.exists():
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                return False
            raise
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _decode_and_hash_batch(
    images: Sequence[IngestImage],
    manual: bool,
) -> tuple[list[_ValidatedImage], list[str]]:
    """步骤 1–2：解码校验全部输入图片并计算 sha256（同步函数，由 to_thread 调用）。"""
    validated: list[_ValidatedImage] = []
    errors: list[str] = []
    multi = len(images) > 1

    for idx, item in enumerate(images):
        prefix = f"第 {idx + 1} 张无效：" if multi else ""
        if not item.data:
            errors.append(f"{prefix}图片数据为空")
            if not manual:
                return [], errors
            continue
        if len(item.data) > MAX_FILE_SIZE:
            errors.append(f"{prefix}文件超过 30MB 上限")
            if not manual:
                return [], errors
            continue

        try:
            decoded = image_proc.decode_and_validate(item.data)
        except image_proc.InvalidImageError as exc:
            errors.append(f"{prefix}{exc}")
            if not manual:
                return [], errors
            continue

        sha256 = hashlib.sha256(decoded.data).hexdigest()
        validated.append(
            _ValidatedImage(
                orig_index=idx,
                data=decoded.data,
                sha256=sha256,
                decoded=decoded,
                discord_item_id=item.discord_item_id or None,
                discord_message_id=item.discord_message_id or None,
                is_spoiler=bool(item.is_spoiler),
            )
        )

    if errors:
        return [], errors
    return validated, []


def _prepare_and_write_assets(
    candidates: Sequence[_ValidatedImage],
    uploads_dir: Path,
    thumbs_dir: Path,
) -> tuple[list[_PreparedAsset], list[Path]]:
    """步骤 6：写原图、缩略图、动态预览并计算感知哈希（同步函数，由 to_thread 调用）。"""
    prepared: list[_PreparedAsset] = []
    newly_created: list[Path] = []

    try:
        for cand in candidates:
            short_hash = cand.sha256[:16]
            filename = f"{short_hash}.{cand.decoded.ext}"
            upload_path = uploads_dir / filename
            if _write_file_if_absent(upload_path, cand.data):
                newly_created.append(upload_path)

            thumb_filename = f"{short_hash}.webp"
            thumb_path = thumbs_dir / thumb_filename
            if not thumb_path.exists():
                thumb_bytes = image_proc.make_thumbnail(cand.data)
                if _write_file_if_absent(thumb_path, thumb_bytes):
                    newly_created.append(thumb_path)

            phash, dhash = image_proc.compute_hashes(cand.data)

            preview_filename: str | None = None
            anim_name = f"{short_hash}_anim.webp"
            anim_path = thumbs_dir / anim_name
            if anim_path.exists():
                preview_filename = anim_name
            else:
                preview_bytes = image_proc.make_animated_preview(cand.data)
                if preview_bytes is not None:
                    preview_filename = anim_name
                    if _write_file_if_absent(anim_path, preview_bytes):
                        newly_created.append(anim_path)

            prepared.append(
                _PreparedAsset(
                    candidate=cand,
                    filename=filename,
                    thumb_filename=thumb_filename,
                    preview_filename=preview_filename,
                    phash=phash,
                    dhash=dhash,
                )
            )
        return prepared, newly_created
    except BaseException:
        for path in newly_created:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _cleanup_unreferenced_new_files(newly_created: Sequence[Path]) -> None:
    """写库失败时删除本次新写入且未被已提交资产引用的文件。"""
    if not newly_created:
        return

    referenced_names: set[str] = set()
    try:
        from app.database import session_scope
        from app.models import MemeAsset

        names = [p.name for p in newly_created]
        with session_scope() as session:
            rows = session.execute(
                select(
                    MemeAsset.filename,
                    MemeAsset.thumb_filename,
                    MemeAsset.preview_filename,
                ).where(
                    or_(
                        MemeAsset.filename.in_(names),
                        MemeAsset.thumb_filename.in_(names),
                        MemeAsset.preview_filename.in_(names),
                    )
                )
            ).all()
            for fn, tf, pf in rows:
                if fn:
                    referenced_names.add(fn)
                if tf:
                    referenced_names.add(tf)
                if pf:
                    referenced_names.add(pf)
    except Exception:
        pass

    for path in newly_created:
        if path.name not in referenced_names:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("清理失败入库的新文件出错 %s: %s", path, exc)


def _find_existing_meme_id(group_hash: str, sha256_list: Sequence[str]) -> int | None:
    """并发冲突后反查已落库的 meme_id。"""
    try:
        from app.database import session_scope
        from app.models import Meme, MemeAsset

        with session_scope() as session:
            mid = session.execute(
                select(Meme.id).where(Meme.group_hash == group_hash)
            ).scalar_one_or_none()
            if mid is not None:
                return int(mid)
            if sha256_list:
                mid = session.execute(
                    select(MemeAsset.meme_id)
                    .where(MemeAsset.sha256.in_(list(sha256_list)))
                    .order_by(MemeAsset.id.asc())
                    .limit(1)
                ).scalar_one_or_none()
                if mid is not None:
                    return int(mid)
    except Exception:
        pass
    return None


def _sync_hash_index_new_assets(
    created_meme_id: int,
    inserted_assets: Sequence[tuple[int, str, str]],
) -> None:
    """步骤 8a：同步内存感知哈希索引并写入 similar_pairs（兼容 hash_index 的签名）。"""
    try:
        from app.services import hash_index
    except ImportError:
        return

    # 优先适配 hash_index 提供的批量/单条新资产注册并计算 similar_pairs 的入口
    if hasattr(hash_index, "register_new_assets"):
        hash_index.register_new_assets(created_meme_id, inserted_assets)
        return
    if hasattr(hash_index, "on_assets_added"):
        hash_index.on_assets_added(
            [
                (asset_id, created_meme_id, phash, dhash)
                for asset_id, phash, dhash in inserted_assets
            ]
        )
        return

    for asset_id, phash, dhash in inserted_assets:
        if hasattr(hash_index, "add_asset_and_compute_similar"):
            hash_index.add_asset_and_compute_similar(
                asset_id=asset_id,
                meme_id=created_meme_id,
                phash=phash,
                dhash=dhash,
            )
        elif hasattr(hash_index, "add_asset"):
            hash_index.add_asset(
                asset_id=asset_id,
                meme_id=created_meme_id,
                phash=phash,
                dhash=dhash,
            )
            if hasattr(hash_index, "compute_similar_for_asset"):
                hash_index.compute_similar_for_asset(asset_id)


def _notify_ai_worker() -> None:
    """步骤 8b：唤醒 AI worker 消费新入队任务。"""
    try:
        from app.services import worker

        if hasattr(worker, "wake_ai"):
            worker.wake_ai()
    except ImportError:
        pass
    except Exception as exc:
        logger.debug("唤醒 AI worker 失败（可能尚未启动）: %s", exc)


async def ingest_meme(images: list[IngestImage], meta: IngestMeta) -> IngestResult:
    """唯一入库管线（规格 10.1 & 10.2）。"""
    if not images:
        return IngestResult(kind="invalid", message="未提供图片")

    # 1–2. 解码校验 + 计算 sha256
    validated, errors = await asyncio.to_thread(_decode_and_hash_batch, images, meta.manual)
    if errors:
        return IngestResult(kind="invalid", message="；".join(errors))

    from app.database import session_scope
    from app.models import Meme, MemeAsset, Tombstone
    from app.schemas import utcnow
    from app.services.memes import clean_tags

    # 组内去重（避免同一条消息内两张完全相同的图片触发 meme_assets.filename 唯一约束冲突）
    deduped_batch: list[_ValidatedImage] = []
    seen_batch_shas: set[str] = set()
    seen_batch_items: set[str] = set()
    for v in validated:
        if v.sha256 in seen_batch_shas:
            continue
        if v.discord_item_id and v.discord_item_id in seen_batch_items:
            continue
        seen_batch_shas.add(v.sha256)
        if v.discord_item_id:
            seen_batch_items.add(v.discord_item_id)
        deduped_batch.append(v)

    # 3–4. 逐张查重（L0 discord_item_id + L1 sha256 + 墓碑）与 group_hash 查重
    candidates: list[_ValidatedImage] = []
    dropped: list[DroppedImage] = []
    unblocked = False
    unblocked_shas: set[str] = set()
    unblocked_item_ids: set[str] = set()

    all_shas = [v.sha256 for v in deduped_batch]
    all_item_ids = [v.discord_item_id for v in deduped_batch if v.discord_item_id]

    with session_scope() as session:
        existing_by_sha: dict[str, int] = {}
        if all_shas:
            for sha, mid in session.execute(
                select(MemeAsset.sha256, MemeAsset.meme_id)
                .where(MemeAsset.sha256.in_(all_shas))
                .order_by(MemeAsset.id.asc())
            ).all():
                existing_by_sha.setdefault(sha, int(mid))

        existing_by_item: dict[str, int] = {}
        if all_item_ids:
            for did, mid in session.execute(
                select(MemeAsset.discord_item_id, MemeAsset.meme_id)
                .where(MemeAsset.discord_item_id.in_(all_item_ids))
                .order_by(MemeAsset.id.asc())
            ).all():
                if did:
                    existing_by_item.setdefault(did, int(mid))

        tombstone_shas: set[str] = set()
        if all_shas:
            tombstone_shas.update(
                s
                for (s,) in session.execute(
                    select(Tombstone.sha256).where(Tombstone.sha256.in_(all_shas))
                ).all()
                if s
            )

        tombstone_items: set[str] = set()
        if all_item_ids:
            tombstone_items.update(
                d
                for (d,) in session.execute(
                    select(Tombstone.discord_item_id).where(
                        Tombstone.discord_item_id.in_(all_item_ids)
                    )
                ).all()
                if d
            )

        for v in deduped_batch:
            existing_mid = existing_by_sha.get(v.sha256)
            if existing_mid is None and v.discord_item_id:
                existing_mid = existing_by_item.get(v.discord_item_id)

            if existing_mid is not None:
                dropped.append(DroppedImage(index=v.orig_index, meme_id=existing_mid))
                continue

            in_tombstone = v.sha256 in tombstone_shas or (
                bool(v.discord_item_id) and v.discord_item_id in tombstone_items
            )
            if in_tombstone:
                if not meta.manual:
                    continue
                unblocked = True
                unblocked_shas.add(v.sha256)
                if v.discord_item_id:
                    unblocked_item_ids.add(v.discord_item_id)

            candidates.append(v)

        if not candidates:
            if meta.manual:
                primary_id = dropped[0].meme_id if dropped else None
                if len(images) == 1 and primary_id is not None:
                    msg = f"已存在于 #{primary_id}"
                else:
                    msg = "；".join(
                        f"第 {d.index + 1} 张已存在于 #{d.meme_id}" for d in dropped
                    ) or "图片已存在"
                return IngestResult(
                    kind="exists",
                    meme_id=primary_id,
                    message=msg,
                    dropped=dropped,
                )
            return IngestResult(
                kind="skipped",
                meme_id=dropped[0].meme_id if len(dropped) == 1 else None,
                message="重复或墓碑图片，已跳过",
                dropped=dropped,
            )

        group_hash = compute_group_hash([c.sha256 for c in candidates])
        existing_group_id = session.execute(
            select(Meme.id).where(Meme.group_hash == group_hash)
        ).scalar_one_or_none()
        if existing_group_id is not None:
            eid = int(existing_group_id)
            return IngestResult(
                kind="exists",
                meme_id=eid,
                message=f"已存在于 #{eid}",
                dropped=dropped,
            )

    # 5. 并发保护：同步检查并登记 processing_hashes（事件循环单线程下原子）
    if group_hash in processing_hashes:
        eid = _find_existing_meme_id(group_hash, [c.sha256 for c in candidates])
        msg = f"已存在于 #{eid}" if eid is not None else "该图片正在入库或已存在"
        return IngestResult(kind="exists", meme_id=eid, message=msg, dropped=dropped)

    processing_hashes.add(group_hash)
    newly_created_files: list[Path] = []
    try:
        # 6. 写原图、缩略图、动态预览、计算感知哈希
        uploads_dir, thumbs_dir = _get_storage_dirs()
        prepared_assets, newly_created_files = await asyncio.to_thread(
            _prepare_and_write_assets,
            candidates,
            uploads_dir,
            thumbs_dir,
        )

        # 7. 单事务写库（手动解除墓碑 + memes + meme_assets）
        created_meme_id: int
        inserted_asset_hashes: list[tuple[int, str, str]] = []
        try:
            with session_scope() as session:
                if meta.manual and (unblocked_shas or unblocked_item_ids):
                    conds = []
                    if unblocked_shas:
                        conds.append(Tombstone.sha256.in_(list(unblocked_shas)))
                    if unblocked_item_ids:
                        conds.append(Tombstone.discord_item_id.in_(list(unblocked_item_ids)))
                    session.execute(delete(Tombstone).where(or_(*conds)))

                now = utcnow()
                posted_at = _normalize_utc(meta.posted_at, now)
                cleaned_tags = clean_tags(session, list(meta.initial_tags or []))
                spoiler = bool(meta.is_spoiler or any(c.is_spoiler for c in candidates))

                meme = Meme(
                    source_type=meta.source_type,
                    source_id=meta.source_id,
                    title="",
                    description="",
                    text_content="",
                    tags=cleaned_tags,
                    group_hash=group_hash,
                    discord_url=meta.discord_url,
                    original_url=meta.original_url,
                    discord_message_id=meta.discord_message_id,
                    message_text=meta.message_text or "",
                    is_spoiler=spoiler,
                    is_nsfw=bool(meta.is_nsfw),
                    posted_at=posted_at,
                    created_at=now,
                    analysis_status="pending",
                    next_attempt_at=now,
                    retry_count=0,
                    error_message="",
                    is_manual_edited=False,
                    prompt_version="",
                )
                session.add(meme)
                session.flush()
                created_meme_id = int(meme.id)

                for sort_order, prep in enumerate(prepared_assets):
                    cand = prep.candidate
                    asset = MemeAsset(
                        meme_id=created_meme_id,
                        sort_order=sort_order,
                        filename=prep.filename,
                        thumb_filename=prep.thumb_filename,
                        preview_filename=prep.preview_filename,
                        mime_type=cand.decoded.mime_type,
                        is_animated=cand.decoded.is_animated,
                        width=cand.decoded.width,
                        height=cand.decoded.height,
                        file_size=len(cand.data),
                        sha256=cand.sha256,
                        phash=prep.phash,
                        dhash=prep.dhash,
                        discord_item_id=cand.discord_item_id,
                        discord_message_id=cand.discord_message_id or meta.discord_message_id,
                    )
                    session.add(asset)
                    session.flush()
                    inserted_asset_hashes.append((int(asset.id), prep.phash, prep.dhash))
        except IntegrityError:
            await asyncio.to_thread(_cleanup_unreferenced_new_files, newly_created_files)
            eid = _find_existing_meme_id(group_hash, [c.sha256 for c in candidates])
            msg = f"已存在于 #{eid}" if eid is not None else "图片已存在"
            return IngestResult(kind="exists", meme_id=eid, message=msg, dropped=dropped)
        except BaseException:
            await asyncio.to_thread(_cleanup_unreferenced_new_files, newly_created_files)
            raise

        # 8. 收尾：同步感知哈希内存索引 & similar_pairs，并唤醒 AI worker
        await asyncio.to_thread(
            _sync_hash_index_new_assets,
            created_meme_id,
            inserted_asset_hashes,
        )
        _notify_ai_worker()

        parts = [f"新增 #{created_meme_id}"]
        if unblocked:
            parts[0] += "（已解除墓碑）"
        if meta.manual and dropped:
            parts.extend(f"第 {d.index + 1} 张已存在于 #{d.meme_id}" for d in dropped)
        return IngestResult(
            kind="created",
            meme_id=created_meme_id,
            message="；".join(parts),
            unblocked=unblocked,
            dropped=dropped,
        )
    finally:
        processing_hashes.discard(group_hash)


async def import_remote_urls(
    urls: Sequence[str],
    *,
    merge: bool = False,
    tags: list[str] | None = None,
    is_spoiler: bool = False,
    is_nsfw: bool = False,
) -> list[dict[str, Any]]:
    """并发安全下载多个远程 URL 并入库，返回逐条导入结果项（规格 10.3 / 18.2）。

    供 ``POST /api/admin/import/urls`` 直接调用。单次最多接受 10 个链接。
    """
    if len(urls) > MAX_REMOTE_URLS:
        raise ValueError(f"单次最多提交 {MAX_REMOTE_URLS} 个链接")
    if not urls:
        return []

    sem = asyncio.Semaphore(_get_download_concurrency())

    async def _fetch_one(idx: int, raw_url: str) -> tuple[int, str, bytes | None, str | None]:
        cleaned = (raw_url or "").strip()
        if not cleaned:
            return idx, "", None, "链接为空"
        async with sem:
            try:
                content = await download_remote(cleaned)
                return idx, cleaned, content, None
            except RemoteDownloadError as exc:
                return idx, cleaned, None, str(exc)

    downloaded = await asyncio.gather(*(_fetch_one(i, u) for i, u in enumerate(urls)))
    tag_list = list(tags or [])

    if merge:
        failed = [
            IngestResult(
                kind="invalid",
                message=f"第 {idx + 1} 个链接下载失败：{err}",
            ).to_dict(index=idx)
            for idx, _u, _data, err in downloaded
            if err is not None
        ]
        if failed:
            return failed

        ingest_images = [IngestImage(data=data) for _i, _u, data, _err in downloaded if data is not None]
        first_url = downloaded[0][1] if downloaded else None
        res = await ingest_meme(
            ingest_images,
            IngestMeta(
                source_type="remote",
                manual=True,
                original_url=first_url,
                is_spoiler=is_spoiler,
                is_nsfw=is_nsfw,
                initial_tags=tag_list,
            ),
        )
        return [res.to_dict(index=0)]

    results: list[dict[str, Any]] = []
    for idx, clean_url, data, err in downloaded:
        if err is not None or data is None:
            results.append(
                IngestResult(kind="invalid", message=err or "远程下载失败").to_dict(index=idx)
            )
            continue
        res = await ingest_meme(
            [IngestImage(data=data)],
            IngestMeta(
                source_type="remote",
                manual=True,
                original_url=clean_url,
                is_spoiler=is_spoiler,
                is_nsfw=is_nsfw,
                initial_tags=tag_list,
            ),
        )
        results.append(res.to_dict(index=idx))
    return results


async def import_upload_files(
    files: Sequence[bytes],
    *,
    merge: bool = False,
    tags: list[str] | None = None,
    is_spoiler: bool = False,
    is_nsfw: bool = False,
) -> list[dict[str, Any]]:
    """处理本地上传的图片字节列表并入库，返回逐条导入结果项（规格 18.2）。

    供 ``POST /api/admin/import/upload`` 直接调用。
    """
    if not files:
        return []

    tag_list = list(tags or [])
    if merge:
        res = await ingest_meme(
            [IngestImage(data=b) for b in files],
            IngestMeta(
                source_type="upload",
                manual=True,
                is_spoiler=is_spoiler,
                is_nsfw=is_nsfw,
                initial_tags=tag_list,
            ),
        )
        return [res.to_dict(index=0)]

    results: list[dict[str, Any]] = []
    for idx, content in enumerate(files):
        res = await ingest_meme(
            [IngestImage(data=content)],
            IngestMeta(
                source_type="upload",
                manual=True,
                is_spoiler=is_spoiler,
                is_nsfw=is_nsfw,
                initial_tags=tag_list,
            ),
        )
        results.append(res.to_dict(index=idx))
    return results
