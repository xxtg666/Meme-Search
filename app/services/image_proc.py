from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import io
import math
import os
from pathlib import Path
import tempfile
import warnings

from PIL import Image, ImageOps, ImageSequence, UnidentifiedImageError

MAX_IMAGE_PIXELS = 80_000_000
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

THUMB_MAX_WIDTH = 480
THUMB_LONG_RATIO = 2.4
THUMB_WEBP_QUALITY = 80

PREVIEW_MIN_BYTES = 2 * 1024 * 1024
PREVIEW_MAX_FRAMES = 400
PREVIEW_MAX_WIDTH = 480
PREVIEW_WEBP_QUALITY = 70
PREVIEW_KEEP_RATIO = 0.8

AI_LONG_RATIO = 3.5
AI_LONG_MIN_HEIGHT = 3000
AI_MAX_FRAMES = 12
AI_MAX_SIDE_NORMAL = 2048
AI_MAX_SIDE_DEGRADED = 1536
AI_MAX_SIDE_FALLBACK = 1024
AI_PASSTHROUGH_MAX_BYTES = 4 * 1024 * 1024
AI_TOTAL_MAX_BYTES = 15 * 1024 * 1024
AI_JPEG_QUALITY = 88

_DIRECT_FORMATS: dict[str, tuple[str, str]] = {
    "JPEG": ("image/jpeg", "jpg"),
    "PNG": ("image/png", "png"),
    "GIF": ("image/gif", "gif"),
    "WEBP": ("image/webp", "webp"),
}
_CONVERT_TO_PNG_FORMATS = frozenset({"BMP", "TIFF"})

# Precomputed orthonormal 32-point DCT-II basis for top-left 8 frequencies.
_DCT_N = 32
_DCT_K = 8
_DCT_COS: tuple[tuple[float, ...], ...] = tuple(
    tuple(
        (math.sqrt(1.0 / _DCT_N) if u == 0 else math.sqrt(2.0 / _DCT_N))
        * math.cos(((2 * n + 1) * u * math.pi) / (2.0 * _DCT_N))
        for n in range(_DCT_N)
    )
    for u in range(_DCT_K)
)


class InvalidImageError(ValueError):
    """Raised when input bytes cannot be decoded as a supported safe image."""


@dataclass(slots=True)
class DecodedImage:
    format: str
    mime_type: str
    ext: str
    width: int
    height: int
    is_animated: bool
    n_frames: int
    data: bytes


def _exif_orientation(img: Image.Image) -> int:
    try:
        exif = img.getexif()
        return int(exif.get(0x0112, 1)) if exif else 1
    except Exception:
        return 1


def _has_transparency(img: Image.Image) -> bool:
    if img.mode in ("RGBA", "LA", "PA"):
        return True
    if "A" in img.getbands():
        return True
    return img.mode == "P" and "transparency" in img.info


def _composite_on_white_rgb(img: Image.Image) -> Image.Image:
    if _has_transparency(img):
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(bg, rgba).convert("RGB")
    if img.mode == "RGB":
        return img
    return img.convert("RGB")


def _atomic_write_bytes(target: Path, content: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.stem}_",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def decode_and_validate(data: bytes) -> DecodedImage:
    """Validate image bytes (11.1) and convert BMP/TIFF to PNG when needed."""
    if not data:
        raise InvalidImageError("图片数据为空")

    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as probe:
                raw_format = (probe.format or "").upper()
                if probe.width <= 0 or probe.height <= 0:
                    raise InvalidImageError("图片尺寸无效")
                if probe.width * probe.height > MAX_IMAGE_PIXELS:
                    raise InvalidImageError("图片像素超过上限（8000 万像素）")
                probe.verify()
    except InvalidImageError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise InvalidImageError("图片像素超过上限（8000 万像素）") from exc
    except (UnidentifiedImageError, SyntaxError, OSError, ValueError) as exc:
        raise InvalidImageError("无法识别或已损坏的图片文件") from exc

    if raw_format not in _DIRECT_FORMATS and raw_format not in _CONVERT_TO_PNG_FORMATS:
        label = raw_format or "未知"
        raise InvalidImageError(f"不支持的图片格式：{label}")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as img:
                if img.width * img.height > MAX_IMAGE_PIXELS:
                    raise InvalidImageError("图片像素超过上限（8000 万像素）")
                is_animated = bool(getattr(img, "is_animated", False))
                n_frames = max(1, int(getattr(img, "n_frames", 1)))
                orientation = _exif_orientation(img)
                img.seek(0)
                img.load()

                if raw_format in _CONVERT_TO_PNG_FORMATS:
                    transposed = ImageOps.exif_transpose(img)
                    if transposed.mode not in ("1", "L", "LA", "P", "RGB", "RGBA"):
                        transposed = (
                            transposed.convert("RGBA")
                            if _has_transparency(transposed)
                            else transposed.convert("RGB")
                        )
                    buf = io.BytesIO()
                    transposed.save(buf, format="PNG")
                    return DecodedImage(
                        format="PNG",
                        mime_type="image/png",
                        ext="png",
                        width=transposed.width,
                        height=transposed.height,
                        is_animated=False,
                        n_frames=1,
                        data=buf.getvalue(),
                    )

                mime_type, ext = _DIRECT_FORMATS[raw_format]
                if is_animated and n_frames > 1:
                    if orientation in (5, 6, 7, 8):
                        width, height = img.height, img.width
                    else:
                        width, height = img.width, img.height
                else:
                    transposed = ImageOps.exif_transpose(img)
                    width, height = transposed.width, transposed.height
                    is_animated = False
                    n_frames = 1

                return DecodedImage(
                    format=raw_format,
                    mime_type=mime_type,
                    ext=ext,
                    width=width,
                    height=height,
                    is_animated=is_animated,
                    n_frames=n_frames,
                    data=data,
                )
    except InvalidImageError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise InvalidImageError("图片像素超过上限（8000 万像素）") from exc
    except (UnidentifiedImageError, SyntaxError, OSError, ValueError) as exc:
        raise InvalidImageError("图片解码失败或文件已损坏") from exc


def inspect_image_header(source: bytes | str | Path) -> tuple[int, int, str, bool]:
    """Read header metadata (width, height, mime_type, is_animated) without generating thumbnails."""
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    stream: io.BytesIO | Path
    if isinstance(source, (bytes, bytearray)):
        stream = io.BytesIO(source)
    else:
        stream = Path(source)
    with Image.open(stream) as img:
        raw_format = (img.format or "").upper()
        if raw_format in _DIRECT_FORMATS:
            mime_type = _DIRECT_FORMATS[raw_format][0]
        elif raw_format in _CONVERT_TO_PNG_FORMATS:
            mime_type = "image/png"
        else:
            mime_type = Image.MIME.get(raw_format, "application/octet-stream")
        is_animated = bool(getattr(img, "is_animated", False)) and int(getattr(img, "n_frames", 1)) > 1
        orientation = _exif_orientation(img)
        if orientation in (5, 6, 7, 8):
            width, height = img.height, img.width
        else:
            width, height = img.width, img.height
        return width, height, mime_type, is_animated


def _extract_first_frame(data: bytes | Image.Image) -> Image.Image:
    if isinstance(data, Image.Image):
        img = data
        if getattr(img, "is_animated", False):
            img.seek(0)
        orientation = _exif_orientation(img)
        frame = img.copy()
        if orientation != 1:
            frame = ImageOps.exif_transpose(frame)
        return frame

    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    with Image.open(io.BytesIO(data)) as img:
        orientation = _exif_orientation(img)
        img.seek(0)
        frame = img.copy()
        if orientation != 1:
            # Copy lacks original EXIF in some formats, so transpose via ImageOps method map or before copy.
            img.seek(0)
            if not getattr(img, "is_animated", False):
                frame = ImageOps.exif_transpose(img).copy()
            else:
                frame = _transpose_by_orientation(frame, orientation)
        return frame


def _transpose_by_orientation(frame: Image.Image, orientation: int) -> Image.Image:
    ops = {
        2: Image.Transpose.FLIP_LEFT_RIGHT,
        3: Image.Transpose.ROTATE_180,
        4: Image.Transpose.FLIP_TOP_BOTTOM,
        5: Image.Transpose.TRANSPOSE,
        6: Image.Transpose.ROTATE_270,
        7: Image.Transpose.TRANSVERSE,
        8: Image.Transpose.ROTATE_90,
    }
    op = ops.get(orientation)
    return frame.transpose(op) if op is not None else frame


def make_thumbnail(data: bytes) -> bytes:
    """Generate WebP thumbnail bytes (11.2): first frame, crop top 2.4x if tall, width <= 480, q=80."""
    frame = _extract_first_frame(data)
    has_alpha = _has_transparency(frame)
    work = frame.convert("RGBA") if has_alpha else frame.convert("RGB")

    w, h = work.size
    if w > 0 and (h / w) > THUMB_LONG_RATIO:
        crop_h = max(1, min(h, round(THUMB_LONG_RATIO * w)))
        work = work.crop((0, 0, w, crop_h))
        w, h = work.size

    if w > THUMB_MAX_WIDTH:
        new_w = THUMB_MAX_WIDTH
        new_h = max(1, round(h * THUMB_MAX_WIDTH / w))
        work = work.resize((new_w, new_h), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    work.save(buf, format="WEBP", quality=THUMB_WEBP_QUALITY)
    return buf.getvalue()


def write_thumbnail(data: bytes, thumbs_dir: str | Path, sha256: str) -> str:
    """Generate and atomically write `{sha256[:16]}.webp` into `thumbs_dir`, returning filename."""
    thumb_bytes = make_thumbnail(data)
    filename = f"{sha256[:16]}.webp"
    _atomic_write_bytes(Path(thumbs_dir) / filename, thumb_bytes)
    return filename


def _to_hash_grayscale(data: bytes | Image.Image) -> Image.Image:
    frame = _extract_first_frame(data)
    rgb = _composite_on_white_rgb(frame)
    return rgb.convert("L")


def _dhash_from_gray(gray: Image.Image) -> str:
    small = gray.resize((9, 8), Image.Resampling.LANCZOS)
    pixels = list(small.getdata())
    bits = 0
    for r in range(8):
        row_offset = r * 9
        for c in range(8):
            bits = (bits << 1) | (1 if pixels[row_offset + c] > pixels[row_offset + c + 1] else 0)
    return f"{bits:016x}"


def _phash_from_gray(gray: Image.Image) -> str:
    small = gray.resize((_DCT_N, _DCT_N), Image.Resampling.LANCZOS)
    pixels = list(small.getdata())

    # Separable 2D DCT-II: first along x for all 32 rows (output 32 x 8), then along y (output 8 x 8).
    row_dct: list[list[float]] = []
    for y in range(_DCT_N):
        base = y * _DCT_N
        row = pixels[base : base + _DCT_N]
        row_dct.append(
            [
                sum(row[x] * cos_v[x] for x in range(_DCT_N))
                for cos_v in _DCT_COS
            ]
        )

    coeffs: list[float] = []
    for u in range(_DCT_K):
        cos_u = _DCT_COS[u]
        for v in range(_DCT_K):
            coeffs.append(sum(row_dct[y][v] * cos_u[y] for y in range(_DCT_N)))

    ac = sorted(coeffs[1:])  # 63 AC coefficients (excluding [0][0])
    median = ac[31]

    bits = 0
    threshold = median + 1e-9
    for idx, val in enumerate(coeffs):
        if idx == 0:
            bit = 0
        else:
            bit = 1 if val > threshold else 0
        bits = (bits << 1) | bit
    return f"{bits:016x}"


def compute_dhash(data: bytes | Image.Image) -> str:
    """Compute 64-bit dHash as 16-char lowercase hex string (11.3)."""
    return _dhash_from_gray(_to_hash_grayscale(data))


def compute_phash(data: bytes | Image.Image) -> str:
    """Compute 64-bit pHash (pure Python 32x32 DCT) as 16-char lowercase hex string (11.3)."""
    return _phash_from_gray(_to_hash_grayscale(data))


def compute_hashes(data: bytes | Image.Image) -> tuple[str, str]:
    """Compute `(phash, dhash)` in a single decode/preprocess pass (11.3)."""
    gray = _to_hash_grayscale(data)
    return _phash_from_gray(gray), _dhash_from_gray(gray)


def hamming_distance(hash_a: str, hash_b: str) -> int:
    """Compute Hamming distance between two 16-char hex hashes (11.3)."""
    return (int(hash_a, 16) ^ int(hash_b, 16)).bit_count()


def make_animated_preview(data: bytes) -> bytes | None:
    """Generate animated WebP preview bytes when eligible (11.4), or None if skipped/discarded."""
    orig_size = len(data)
    if orig_size <= PREVIEW_MIN_BYTES:
        return None

    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    with Image.open(io.BytesIO(data)) as img:
        raw_format = (img.format or "").upper()
        is_animated = bool(getattr(img, "is_animated", False))
        n_frames = int(getattr(img, "n_frames", 1))
        if not is_animated or n_frames <= 1:
            return None
        if raw_format not in ("GIF", "PNG"):
            return None
        if n_frames > PREVIEW_MAX_FRAMES:
            return None

        w, h = img.size
        if w > PREVIEW_MAX_WIDTH:
            target_size: tuple[int, int] | None = (
                PREVIEW_MAX_WIDTH,
                max(1, round(h * PREVIEW_MAX_WIDTH / w)),
            )
        else:
            target_size = None

        default_dur = img.info.get("duration", 100)
        raw_loop = img.info.get("loop", 0)
        loop = int(raw_loop) if isinstance(raw_loop, (int, float)) and raw_loop >= 0 else 0

        frames: list[Image.Image] = []
        durations: list[int] = []
        for frame in ImageSequence.Iterator(img):
            dur = frame.info.get("duration", default_dur)
            if dur is None:
                dur_ms = 100
            else:
                dur_ms = max(0, int(round(float(dur))))
            durations.append(dur_ms)

            rgba = frame.convert("RGBA")
            if target_size is not None:
                rgba = rgba.resize(target_size, Image.Resampling.LANCZOS)
            frames.append(rgba)

    if len(frames) <= 1:
        return None

    buf = io.BytesIO()
    frames[0].save(
        buf,
        format="WEBP",
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=loop,
        quality=PREVIEW_WEBP_QUALITY,
    )
    preview_bytes = buf.getvalue()
    if len(preview_bytes) >= orig_size * PREVIEW_KEEP_RATIO:
        return None
    return preview_bytes


def write_animated_preview(data: bytes, thumbs_dir: str | Path, sha256: str) -> str | None:
    """Generate and atomically write `{sha256[:16]}_anim.webp` if eligible, returning filename or None."""
    preview_bytes = make_animated_preview(data)
    if preview_bytes is None:
        return None
    filename = f"{sha256[:16]}_anim.webp"
    _atomic_write_bytes(Path(thumbs_dir) / filename, preview_bytes)
    return filename


@dataclass(slots=True)
class _RawFrameSpec:
    label: str
    image: Image.Image
    raw_bytes: bytes | None
    raw_mime: str | None
    can_passthrough: bool


def _read_input_bytes(item: bytes | str | Path) -> bytes:
    if isinstance(item, bytes):
        return item
    if isinstance(item, bytearray):
        return bytes(item)
    return Path(item).read_bytes()


def _resize_max_side(img: Image.Image, max_side: int) -> Image.Image:
    w, h = img.size
    longest = max(w, h)
    if longest <= max_side:
        return img
    if w >= h:
        new_w = max_side
        new_h = max(1, round(h * max_side / w))
    else:
        new_h = max_side
        new_w = max(1, round(w * max_side / h))
    return img.resize((new_w, new_h), Image.Resampling.LANCZOS)


def _encode_ai_spec(spec: _RawFrameSpec, max_side: int) -> tuple[str, bytes, str]:
    w, h = spec.image.size
    needs_resize = max(w, h) > max_side
    if (
        spec.can_passthrough
        and not needs_resize
        and spec.raw_bytes is not None
        and spec.raw_mime is not None
        and len(spec.raw_bytes) <= AI_PASSTHROUGH_MAX_BYTES
    ):
        return (spec.label, spec.raw_bytes, spec.raw_mime)

    rgb = _composite_on_white_rgb(spec.image)
    if needs_resize:
        rgb = _resize_max_side(rgb, max_side)
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=AI_JPEG_QUALITY)
    return (spec.label, buf.getvalue(), "image/jpeg")


def _build_normal_specs_for_image(idx: int, raw_bytes: bytes) -> list[_RawFrameSpec]:
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    with Image.open(io.BytesIO(raw_bytes)) as img:
        raw_format = (img.format or "").upper()
        is_animated = bool(getattr(img, "is_animated", False))
        n_frames = max(1, int(getattr(img, "n_frames", 1)))
        orientation = _exif_orientation(img)

        if is_animated and n_frames > 1:
            indices = list(dict.fromkeys([0, n_frames // 2, n_frames - 1]))
            total_f = len(indices)
            specs: list[_RawFrameSpec] = []
            for pos, frame_idx in enumerate(indices, start=1):
                img.seek(frame_idx)
                frame = img.convert("RGBA")
                if orientation != 1:
                    frame = _transpose_by_orientation(frame, orientation)
                label = f"[图{idx}-帧{pos}/{total_f}]" if total_f > 1 else f"[图{idx}]"
                specs.append(
                    _RawFrameSpec(
                        label=label,
                        image=frame,
                        raw_bytes=None,
                        raw_mime=None,
                        can_passthrough=False,
                    )
                )
            return specs

        img.seek(0)
        transposed = ImageOps.exif_transpose(img).copy()
        w, h = transposed.size

        if w > 0 and (h / w) > AI_LONG_RATIO and h > AI_LONG_MIN_HEIGHT:
            k = max(2, min(3, math.ceil(h / (3.0 * w))))
            slice_h = min(h, math.ceil((h / k) * 1.1))
            specs = []
            for s in range(k):
                if s == k - 1:
                    y0 = h - slice_h
                else:
                    y0 = round(s * (h - slice_h) / (k - 1))
                cropped = transposed.crop((0, y0, w, y0 + slice_h))
                specs.append(
                    _RawFrameSpec(
                        label=f"[图{idx}-片段{s + 1}/{k}]",
                        image=cropped,
                        raw_bytes=None,
                        raw_mime=None,
                        can_passthrough=False,
                    )
                )
            return specs

        can_passthrough = (
            raw_format in ("JPEG", "PNG", "WEBP")
            and orientation == 1
        )
        raw_mime = _DIRECT_FORMATS[raw_format][0] if raw_format in _DIRECT_FORMATS else None
        return [
            _RawFrameSpec(
                label=f"[图{idx}]",
                image=transposed,
                raw_bytes=raw_bytes if can_passthrough else None,
                raw_mime=raw_mime if can_passthrough else None,
                can_passthrough=can_passthrough,
            )
        ]


def _build_single_frame_spec(idx: int, raw_bytes: bytes) -> _RawFrameSpec:
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    with Image.open(io.BytesIO(raw_bytes)) as img:
        raw_format = (img.format or "").upper()
        is_animated = bool(getattr(img, "is_animated", False)) and int(getattr(img, "n_frames", 1)) > 1
        orientation = _exif_orientation(img)
        img.seek(0)
        if is_animated:
            frame = img.convert("RGBA")
            if orientation != 1:
                frame = _transpose_by_orientation(frame, orientation)
            return _RawFrameSpec(
                label=f"[图{idx}]",
                image=frame,
                raw_bytes=None,
                raw_mime=None,
                can_passthrough=False,
            )

        transposed = ImageOps.exif_transpose(img).copy()
        can_passthrough = raw_format in ("JPEG", "PNG", "WEBP") and orientation == 1
        raw_mime = _DIRECT_FORMATS[raw_format][0] if raw_format in _DIRECT_FORMATS else None
        return _RawFrameSpec(
            label=f"[图{idx}]",
            image=transposed,
            raw_bytes=raw_bytes if can_passthrough else None,
            raw_mime=raw_mime if can_passthrough else None,
            can_passthrough=can_passthrough,
        )


def prepare_ai_frames(
    images: Sequence[bytes | str | Path],
) -> tuple[list[tuple[str, bytes, str]], str | None]:
    """Prepare AI input frames per section 11.5.

    Returns `(frames, truncation_note)` where:
    - `frames` is `[(label, encoded_bytes, mime_type), ...]`
    - `truncation_note` is `"共 N 张，只提供了前 12 张"` when `len(images) > 12`, else `None`.
    """
    total_images = len(images)
    if total_images == 0:
        return [], None

    raw_list = [_read_input_bytes(item) for item in images[: AI_MAX_FRAMES + 1] if total_images > AI_MAX_FRAMES]
    if total_images > AI_MAX_FRAMES:
        # Definitely exceeds 12 frames since each image produces >= 1 frame.
        degraded = True
        chosen_raw = [_read_input_bytes(item) for item in images[:AI_MAX_FRAMES]]
        specs = [_build_single_frame_spec(i + 1, b) for i, b in enumerate(chosen_raw)]
        note: str | None = f"共 {total_images} 张，只提供了前 {AI_MAX_FRAMES} 张"
    else:
        del raw_list
        all_raw = [_read_input_bytes(item) for item in images]
        specs = []
        for i, b in enumerate(all_raw):
            specs.extend(_build_normal_specs_for_image(i + 1, b))
        if len(specs) > AI_MAX_FRAMES:
            degraded = True
            specs = [_build_single_frame_spec(i + 1, b) for i, b in enumerate(all_raw[:AI_MAX_FRAMES])]
        else:
            degraded = False
        note = None

    max_side = AI_MAX_SIDE_DEGRADED if degraded else AI_MAX_SIDE_NORMAL
    encoded = [_encode_ai_spec(spec, max_side) for spec in specs]

    total_bytes = sum(len(item[1]) for item in encoded)
    if total_bytes > AI_TOTAL_MAX_BYTES:
        encoded = [
            _encode_ai_spec(
                _RawFrameSpec(
                    label=spec.label,
                    image=spec.image,
                    raw_bytes=None,
                    raw_mime=None,
                    can_passthrough=False,
                ),
                AI_MAX_SIDE_FALLBACK,
            )
            for spec in specs
        ]

    return encoded, note
