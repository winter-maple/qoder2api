# -*- coding: utf-8 -*-
"""Bounded, deterministic inline-image normalization; never fetches remote URLs.

Pillow is optional for native installations. Missing codecs, unsupported formats,
animations and decode failures retain the original image; transparency stays lossless. No image
is removed, no network request or file write is performed by this module.
"""
import base64
import hashlib
import io
import os
import threading
from collections import OrderedDict

_LOCK = threading.Lock()
_CACHE = OrderedDict()
_CACHE_BYTES = 0
_MAX_CACHE_BYTES = 32 * 1024 * 1024
_MAX_CACHE_ITEMS = 32
_MAX_DECODE_BYTES = 16 * 1024 * 1024
_MAX_PIXELS = 32 * 1024 * 1024


_OFF_VALUES = frozenset(("0", "off", "false", "no", "disabled"))
_FAST_VALUES = frozenset(("fast", "aggressive"))
_STRICT_VALUES = frozenset(("strict",))
_AUTO_MIMES = frozenset(("image/png", "image/bmp", "image/tiff", "image/x-ms-bmp"))
_FAST_MIMES = _AUTO_MIMES | frozenset(("image/jpeg", "image/jpg", "image/webp"))


def _codec():
    try:
        from PIL import Image
        return Image
    except ImportError:
        return None


def _exif_transpose(image):
    try:
        from PIL import ImageOps
        return ImageOps.exif_transpose(image)
    except Exception:
        return None


def mode():
    """Return active image transcode policy: 'off', 'strict', 'auto', or 'fast'."""
    raw = str(os.environ.get("QD_IMAGE_TRANSCODE", "auto")).strip().lower()
    if raw in _OFF_VALUES:
        return "off"
    if raw in _FAST_VALUES:
        return "fast"
    if raw in _STRICT_VALUES:
        return "strict"
    return "auto"


def enabled():
    return mode() != "off"


def _fast_max_edge():
    try:
        raw = os.environ.get("QD_IMAGE_MAX_EDGE")
        if raw is not None and str(raw).strip():
            return max(512, min(4096, int(raw)))
    except (TypeError, ValueError):
        pass
    return 1568


def _fast_jpeg_quality():
    try:
        raw = os.environ.get("QD_IMAGE_JPEG_QUALITY")
        if raw is not None and str(raw).strip():
            return max(50, min(95, int(raw)))
    except (TypeError, ValueError):
        pass
    return 82


def _multi_fast_min_images():
    try:
        raw = os.environ.get("QD_IMAGE_MULTI_FAST_COUNT")
        if raw is not None and str(raw).strip():
            return max(2, min(64, int(raw)))
    except (TypeError, ValueError):
        pass
    return 3


def _multi_fast_min_bytes():
    try:
        raw = os.environ.get("QD_IMAGE_MULTI_FAST_BYTES")
        if raw is not None and str(raw).strip():
            return max(256 * 1024, min(16 * 1024 * 1024, int(raw)))
    except (TypeError, ValueError):
        pass
    return 1024 * 1024


def status():
    """Content-free operational snapshot, suitable for the public health endpoint."""
    with _LOCK:
        size, count = _CACHE_BYTES, len(_CACHE)
    return {"enabled": enabled(), "mode": mode(), "codec_available": _codec() is not None,
            "cache_entries": count, "cache_bytes": size}


def _put(key, value):
    global _CACHE_BYTES
    weight = len(value[0])
    if weight > _MAX_CACHE_BYTES:
        return
    with _LOCK:
        previous = _CACHE.pop(key, None)
        if previous:
            _CACHE_BYTES -= len(previous[0])
        _CACHE[key] = value
        _CACHE_BYTES += weight
        while _CACHE and (len(_CACHE) > _MAX_CACHE_ITEMS
                          or _CACHE_BYTES > _MAX_CACHE_BYTES):
            _, old = _CACHE.popitem(last=False)
            _CACHE_BYTES -= len(old[0])


def normalize_url(url, *, fast=False):
    """Return (URL, state). Deterministic for equal bytes; never deletes images.

    In conservative ``auto``/``strict`` mode (default for single/small-count images):
    no resizing, metadata preserved; opaque PNG/BMP/TIFF >=256 KiB choose optimized
    PNG or quality-95 JPEG only when saving >=20%.

    In ``fast`` mode (explicit ``QD_IMAGE_TRANSCODE=fast``, or auto-selected by
    ``prepare_messages`` for heavy multi-image batches >=3 images & >1 MiB):
    caps longest edge to ``QD_IMAGE_MAX_EDGE`` (default 1568px), respects EXIF
    orientation, preserves animations and alpha transparency, and re-encodes opaque
    images as JPEG (quality ``QD_IMAGE_JPEG_QUALITY``, default 82) when saving >=15%.
    """
    if not isinstance(url, str) or not url.startswith("data:image/"):
        return url, "reference"
    active_mode = mode()
    if active_mode == "off":
        return url, "disabled"
    use_fast = bool(fast) or (active_mode == "fast")
    header, sep, encoded = url.partition(",")
    mime = header[5:].split(";", 1)[0].lower()
    if not sep or not header.lower().endswith(";base64"):
        return url, "unsupported"
    allowed_mimes = _FAST_MIMES if use_fast else _AUTO_MIMES
    if mime not in allowed_mimes:
        return url, "unchanged"
    if len(encoded) > (_MAX_DECODE_BYTES * 4 // 3 + 4):
        return url, "too_large"
    min_raw = 64 * 1024 if use_fast else 256 * 1024
    if len(encoded) < min_raw * 4 // 3:
        return url, "small"
    max_edge = _fast_max_edge() if use_fast else 0
    jpeg_quality = _fast_jpeg_quality() if use_fast else 95
    digest = hashlib.sha256(url.encode("utf-8")).digest()
    key = ("fast", max_edge, jpeg_quality, digest) if use_fast else ("auto", digest)
    with _LOCK:
        hit = _CACHE.get(key)
        if hit:
            _CACHE.move_to_end(key)
            return hit[0], "cache_hit"
    Image = _codec()
    if Image is None:
        return url, "codec_missing"
    try:
        raw = base64.b64decode(encoded, validate=True)
        with Image.open(io.BytesIO(raw)) as image:
            if (image.width * image.height > _MAX_PIXELS
                    or image.width <= 0 or image.height <= 0):
                return url, "too_many_pixels"
            if getattr(image, "n_frames", 1) != 1:
                return url, "animated"
            # Fully decode before saving. Keep pixel dimensions and alpha.
            image.load()
            alpha = "A" in image.getbands() or "transparency" in image.info
            if alpha:
                alpha = image.convert("RGBA").getchannel("A").getextrema() != (255, 255)
            if use_fast:
                if image.info.get("icc_profile") or image.mode not in (
                        "RGB", "RGBA", "L", "LA", "P", "1"):
                    return url, "colour_profile"
                if image.getexif().get(274, 1) != 1:
                    work = _exif_transpose(image)
                    if work is None:
                        return url, "orientation"
                else:
                    work = image
                converted = work.convert("RGBA" if alpha else "RGB")
                w, h = converted.size
                if max(w, h) > max_edge:
                    scale = max_edge / float(max(w, h))
                    new_size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
                    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
                    converted = converted.resize(new_size, resample)
                out_buf = io.BytesIO()
                if alpha:
                    converted.save(out_buf, format="PNG", optimize=True)
                    out_mime = "image/png"
                else:
                    converted.save(out_buf, format="JPEG", quality=jpeg_quality,
                                   optimize=True, progressive=False)
                    out_mime = "image/jpeg"
                data = out_buf.getvalue()
                if len(data) > len(raw) * 0.85:
                    result = (url, "unchanged")
                else:
                    result = ("data:%s;base64,%s" % (
                        out_mime, base64.b64encode(data).decode("ascii")), "optimized")
            else:
                # Orientation metadata must not be discarded without transforming pixels.
                if image.getexif().get(274, 1) != 1:
                    return url, "orientation"
                # Nontrivial colour profiles/high bit depth need colour-managed
                # conversion. Do not silently reinterpret or quantize those inputs.
                if image.info.get("icc_profile") or image.mode not in (
                        "RGB", "RGBA", "L", "LA", "P", "1"):
                    return url, "colour_profile"
                if (image.getexif() or getattr(image, "text", None)
                        or any(k in image.info for k in ("gamma", "srgb", "chromaticity", "dpi", "aspect"))):
                    # Colour/rendering metadata and provenance must not silently vanish.
                    return url, "metadata"
                converted = image.convert("RGBA" if alpha else "RGB")
                candidates = [(raw, mime)]
                if not alpha:
                    jpg = io.BytesIO()
                    converted.save(jpg, format="JPEG", quality=95, subsampling=0,
                                   optimize=True, progressive=False)
                    candidates.append((jpg.getvalue(), "image/jpeg"))
                # Opaque screenshots usually benefit from JPEG immediately; avoid
                # spending several seconds recompressing a PNG we will not send.
                if alpha or min(len(x[0]) for x in candidates) > len(raw) * 0.8:
                    png = io.BytesIO()
                    converted.save(png, format="PNG", optimize=True)
                    candidates.append((png.getvalue(), "image/png"))
                data, out_mime = min(candidates, key=lambda item: len(item[0]))
                if len(data) > len(raw) * 0.8:
                    result = (url, "unchanged")
                else:
                    result = ("data:%s;base64,%s" % (
                        out_mime, base64.b64encode(data).decode("ascii")), "optimized")
    except getattr(Image, "DecompressionBombError", ()):
        return url, "too_many_pixels"
    except Exception:
        # Invalid/unsupported media is not silently deleted or replaced by text.
        return url, "decode_failed"
    _put(key, result)
    return result


def _oss_upload_enabled():
    """Mirror QD_IMAGE_OSS_UPLOAD without importing network modules into qoder_images."""
    raw = str(os.environ.get("QD_IMAGE_OSS_UPLOAD", "on")).strip().lower()
    return raw not in _OFF_VALUES


def prepare_messages(messages):
    """Copy only changed message/part objects; preserve order and all metadata."""
    active_mode = mode()
    # When OSS pre-upload is active, avoid mid-conversation auto-fast switching at
    # >=3 images so earlier images keep stable SHA-256 bytes (preserving both OSS
    # URL cache hits and upstream Prompt Cache). Keep multi-image auto-fast as the
    # automatic fallback when QD_IMAGE_OSS_UPLOAD=off.
    allow_multi_fast = (active_mode == "auto") and (not _oss_upload_enabled())
    inline_count = 0
    inline_chars = 0
    if allow_multi_fast:
        for message in messages:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "image_url":
                    continue
                image_url = part.get("image_url")
                url = image_url.get("url") if isinstance(image_url, dict) else image_url
                if isinstance(url, str) and url.startswith("data:image/"):
                    inline_count += 1
                    inline_chars += len(url)
    use_fast = (
        active_mode == "fast"
        or (allow_multi_fast
            and inline_count >= _multi_fast_min_images()
            and inline_chars >= _multi_fast_min_bytes())
    )
    output = []
    seen = {}
    stats = {"images": 0, "optimized": 0, "bytes_before": 0,
             "bytes_after": 0, "codec_missing": 0,
             "mode": "fast" if use_fast else active_mode}
    for message in messages:
        if not isinstance(message, dict):
            output.append(message)
            continue
        content = message.get("content")
        if not isinstance(content, list):
            output.append(message)
            continue
        parts = []
        changed = False
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "image_url":
                parts.append(part)
                continue
            image_url = part.get("image_url")
            url = image_url.get("url") if isinstance(image_url, dict) else image_url
            if not isinstance(url, str):
                parts.append(part)
                continue
            stats["images"] += 1
            if url not in seen:
                seen[url] = normalize_url(url, fast=use_fast)
            replacement, state = seen[url]
            stats["bytes_before"] += len(url)
            stats["bytes_after"] += len(replacement)
            stats["codec_missing"] += int(state == "codec_missing")
            if replacement == url:
                parts.append(part)
                continue
            stats["optimized"] += 1
            changed = True
            new = dict(part)
            new["image_url"] = (dict(image_url, url=replacement)
                                if isinstance(image_url, dict) else replacement)
            parts.append(new)
        output.append(dict(message, content=parts) if changed else message)
    return output, stats
