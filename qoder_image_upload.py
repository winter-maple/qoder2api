# -*- coding: utf-8 -*-
"""Official-parity Qoder OSS image pre-uploader with per-account SHA-256 LRU cache.

Aligns with official qodercli (1.1.111) ``ImagePrepare`` / ``Tp.uploadImage``:
- Uploads inline ``data:image/*;base64,...`` attachments once via
  ``PUT {gateway}/algo/api/v2/image/upload?request_id=<hex>`` as multipart/form-data.
- Signs with ``CosySession.headers(str(len(body)), url, sse=False, accept="application/json")``
  (matching WASM ``wasmSigningBody(String(body.length)).ignoreSignedBody()``).
- Caches returned OSS URLs in a bounded 512-entry LRU keyed by
  ``(account_uid, realm, origin, sha256(mediaType + base64))`` to prevent cross-account
  leakage and avoid re-uploading or re-converting historical images on every turn.
- Deduplicates concurrent in-flight uploads and fails open to the original data URI on
  any error/timeout so inference turns are never broken or penalized.
"""
import base64
from collections import OrderedDict
import concurrent.futures
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import qoder_accounts
import qoder_http_pool

UPLOAD_PATH = "/algo/api/v2/image/upload"
_OFF_VALUES = frozenset(("0", "off", "false", "no", "disabled"))
_SUPPORTED_MIMES = frozenset((
    "image/png",
    "image/jpeg",
    "image/jpg",
    "image/gif",
    "image/webp",
    "image/bmp",
    "image/tiff",
))
_MAX_UPLOAD_BYTES = 16 * 1024 * 1024
_MAX_CACHE_ITEMS = 512
_DEFAULT_CACHE_TTL_S = 6 * 3600
_MAX_CACHE_TTL_S = 23 * 3600
_EXPIRY_SAFETY_MARGIN_S = 3600

_LOCK = threading.Lock()
_CACHE = OrderedDict()   # key -> (url, expires_at)
_PENDING = {}            # key -> {"event": threading.Event, "url": str|None, "error": str|None}
_STATS = {
    "hits": 0,
    "uploaded": 0,
    "failed": 0,
    "dedup_waits": 0,
    "bytes_saved": 0,
}


def enabled():
    """QD_IMAGE_OSS_UPLOAD=off disables OSS pre-upload (default: on)."""
    raw = str(os.environ.get("QD_IMAGE_OSS_UPLOAD", "on")).strip().lower()
    return raw not in _OFF_VALUES


def per_image_timeout():
    """Single-image upload timeout in seconds (QD_IMAGE_OSS_TIMEOUT, default 15s)."""
    try:
        raw = os.environ.get("QD_IMAGE_OSS_TIMEOUT")
        if raw is not None and str(raw).strip():
            return max(3.0, min(60.0, float(raw)))
    except (TypeError, ValueError):
        pass
    return 15.0


def batch_timeout():
    """Batch upload timeout in seconds (QD_IMAGE_OSS_BATCH_TIMEOUT, default 30s)."""
    try:
        raw = os.environ.get("QD_IMAGE_OSS_BATCH_TIMEOUT")
        if raw is not None and str(raw).strip():
            return max(5.0, min(120.0, float(raw)))
    except (TypeError, ValueError):
        pass
    return 30.0


def concurrency():
    """Max concurrent image uploads per request (QD_IMAGE_OSS_CONCURRENCY, default 3)."""
    try:
        raw = os.environ.get("QD_IMAGE_OSS_CONCURRENCY")
        if raw is not None and str(raw).strip():
            return max(1, min(6, int(raw)))
    except (TypeError, ValueError):
        pass
    return 3


def clear_cache():
    """Reset in-memory OSS URL cache and stats (for tests or credential resets)."""
    with _LOCK:
        _CACHE.clear()
        _PENDING.clear()
        for k in _STATS:
            _STATS[k] = 0


def status():
    """Content-free operational snapshot for /health (no URLs or secrets)."""
    now = time.time()
    with _LOCK:
        expired = [k for k, (_, exp) in _CACHE.items() if exp <= now]
        for k in expired:
            _CACHE.pop(k, None)
        snap = {
            "enabled": enabled(),
            "cache_entries": len(_CACHE),
            "max_entries": _MAX_CACHE_ITEMS,
            "hits": _STATS["hits"],
            "uploaded": _STATS["uploaded"],
            "failed": _STATS["failed"],
            "dedup_waits": _STATS["dedup_waits"],
            "bytes_saved": _STATS["bytes_saved"],
        }
    return snap


def has_inline_images(messages):
    """Fast O(N) check for whether messages contain any inline data:image/ parts."""
    if not isinstance(messages, list):
        return False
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
                return True
    return False


def _parse_data_uri(uri):
    """Return (mime, b64_payload) if supported inline base64 image, else (None, None)."""
    if not isinstance(uri, str) or not uri.startswith("data:image/"):
        return None, None
    header, sep, encoded = uri.partition(",")
    if not sep or not header.lower().endswith(";base64"):
        return None, None
    mime = header[5:].split(";", 1)[0].strip().lower()
    if mime not in _SUPPORTED_MIMES or not encoded:
        return None, None
    if len(encoded) > (_MAX_UPLOAD_BYTES * 4 // 3 + 4):
        return None, None
    return mime, encoded


def _ext_for_mime(mime):
    sub = mime.split("/", 1)[1].split("+", 1)[0].strip() if "/" in mime else "png"
    if not sub:
        return "png"
    return "jpg" if sub == "jpeg" else sub


def _build_multipart(raw_bytes, mime):
    boundary = "----qodercli-" + uuid.uuid4().hex
    filename = "image." + _ext_for_mime(mime)
    head = (
        "--%s\r\n"
        'Content-Disposition: form-data; name="file"; filename="%s"\r\n'
        "Content-Type: %s\r\n\r\n"
    ) % (boundary, filename, mime)
    tail = "\r\n--%s--\r\n" % boundary
    body = head.encode("utf-8") + raw_bytes + tail.encode("utf-8")
    return body, "multipart/form-data; boundary=" + boundary


def _extract_and_validate_url(obj, allow_http=False):
    if not isinstance(obj, dict):
        return None
    candidates = [obj.get("url")]
    for subkey in ("result", "data"):
        sub = obj.get(subkey)
        if isinstance(sub, dict):
            candidates.append(sub.get("url"))
            candidates.append(sub.get("oss_url"))
    for raw in candidates:
        if not isinstance(raw, str):
            continue
        url = raw.strip()
        if not url or any(ch in url for ch in " \r\n\t"):
            continue
        try:
            parsed = urllib.parse.urlsplit(url)
        except ValueError:
            continue
        allowed_schemes = ("https", "http") if allow_http else ("https",)
        if parsed.scheme.lower() in allowed_schemes and parsed.hostname:
            return url
    return None


def _compute_cache_expiry(url, now=None):
    ts = time.time() if now is None else float(now)
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        raw_exp = (qs.get("Expires") or qs.get("expires") or [None])[0]
        if raw_exp is not None:
            exp_ts = float(raw_exp)
            usable = exp_ts - _EXPIRY_SAFETY_MARGIN_S
            if usable <= ts + 60.0:
                return 0.0
            return min(usable, ts + _MAX_CACHE_TTL_S)
    except (TypeError, ValueError):
        pass
    return ts + _DEFAULT_CACHE_TTL_S


def _cache_get(key):
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is None:
            return None
        url, exp = hit
        if exp <= now:
            _CACHE.pop(key, None)
            return None
        _CACHE.move_to_end(key)
        return url


def _cache_put(key, url, expires_at):
    if expires_at <= time.time():
        return
    with _LOCK:
        _CACHE.pop(key, None)
        _CACHE[key] = (url, expires_at)
        while len(_CACHE) > _MAX_CACHE_ITEMS:
            _CACHE.popitem(last=False)


def _upload_single_http(raw_bytes, mime, *, account, origin, session, validate_url, timeout_s):
    body, content_type = _build_multipart(raw_bytes, mime)
    req_id = uuid.uuid4().hex
    raw_url = origin.rstrip("/") + UPLOAD_PATH + "?request_id=" + req_id
    upload_url = validate_url(raw_url) if callable(validate_url) else raw_url

    headers = session.headers(str(len(body)), upload_url, sse=False, accept="application/json")
    headers = dict(headers or {})
    # Replace/remove any case-variant Content-Type or Content-Length set by session.headers()
    for existing in [k for k in headers if k.lower() in ("content-type", "content-length")]:
        headers.pop(existing, None)
    headers["Content-Type"] = content_type
    headers["Content-Length"] = str(len(body))
    headers["AI-CLIENT-TIMESTAMP"] = str(int(time.time()))
    headers["X-Request-ID"] = req_id

    req = urllib.request.Request(upload_url, data=body, method="PUT", headers=headers)
    acct_proxy_map = account.effective_proxy_map() if hasattr(account, "effective_proxy_map") else {}
    host = urllib.parse.urlsplit(upload_url).hostname
    is_vpc = bool(host and qoder_accounts.is_configured_vpc_host(host))

    if is_vpc:
        with qoder_accounts.account_proxy_scope(account):
            resp = qoder_accounts._opener_for_request().open(req, timeout=timeout_s)
    elif qoder_http_pool.pool_enabled():
        resp = qoder_http_pool.open_request(
            req,
            timeout=timeout_s,
            connect_timeout=min(10.0, timeout_s),
            header_timeout=timeout_s,
            proxy_map=acct_proxy_map,
        )
    else:
        resp = qoder_accounts._opener_for_request(
            proxy_map=acct_proxy_map).open(req, timeout=timeout_s)

    with resp:
        raw_resp = resp.read(256 * 1024)
    obj = json.loads(raw_resp.decode("utf-8", "replace"))
    oss_url = _extract_and_validate_url(obj, allow_http=is_vpc)
    if not oss_url:
        raise ValueError("image upload response did not include a valid URL")
    return oss_url


def upload_one_uri(uri, *, account, realm, origin, session, validate_url, timeout_s=None):
    """Upload one inline data URI with per-account SHA-256 LRU caching and in-flight dedup.

    Returns ``(url_or_original, state)`` where state is one of:
    ``"cached"``, ``"uploaded"``, ``"skipped"``, ``"failed"``.
    Never raises: fails open to the original URI on any error.
    """
    mime, encoded = _parse_data_uri(uri)
    if not mime or not encoded:
        return uri, "skipped"

    uid = str(getattr(account, "uid", "") or "")
    norm_origin = str(origin or "").strip().rstrip("/")
    if not uid or not norm_origin:
        return uri, "skipped"

    digest = hashlib.sha256((mime + "\0" + encoded).encode("utf-8")).digest()
    key = (uid, str(realm or ""), norm_origin, digest)

    cached_url = _cache_get(key)
    if cached_url:
        with _LOCK:
            _STATS["hits"] += 1
        return cached_url, "cached"

    # In-flight deduplication across concurrent requests for the same account+image
    wait_entry = None
    is_owner = False
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None and hit[1] > time.time():
            _CACHE.move_to_end(key)
            _STATS["hits"] += 1
            return hit[0], "cached"
        wait_entry = _PENDING.get(key)
        if wait_entry is None:
            wait_entry = {"event": threading.Event(), "url": None, "error": None}
            _PENDING[key] = wait_entry
            is_owner = True
        else:
            _STATS["dedup_waits"] += 1

    eff_timeout = per_image_timeout() if timeout_s is None else float(timeout_s)

    if not is_owner:
        if wait_entry["event"].wait(timeout=eff_timeout) and wait_entry["url"]:
            return wait_entry["url"], "cached"
        return uri, "failed"

    try:
        raw_bytes = base64.b64decode(encoded, validate=True)
        if not raw_bytes or len(raw_bytes) > _MAX_UPLOAD_BYTES:
            raise ValueError("decoded image size out of bounds")
        oss_url = _upload_single_http(
            raw_bytes,
            mime,
            account=account,
            origin=norm_origin,
            session=session,
            validate_url=validate_url,
            timeout_s=eff_timeout,
        )
        exp_at = _compute_cache_expiry(oss_url)
        _cache_put(key, oss_url, exp_at)
        wait_entry["url"] = oss_url
        with _LOCK:
            _STATS["uploaded"] += 1
        return oss_url, "uploaded"
    except Exception as exc:
        wait_entry["error"] = str(exc)[:160]
        with _LOCK:
            _STATS["failed"] += 1
        return uri, "failed"
    finally:
        wait_entry["event"].set()
        with _LOCK:
            if _PENDING.get(key) is wait_entry:
                _PENDING.pop(key, None)


def prepare_messages_for_account(messages, *, account, realm, origin, session,
                                 validate_url=None, logger=None):
    """Replace inline data:image/* parts with per-account OSS URLs without mutating input.

    Returns ``(new_messages, stats)``. Any upload error fails open to the original URI.
    """
    stats = {
        "images": 0,
        "uploaded": 0,
        "cached": 0,
        "failed": 0,
        "skipped": 0,
        "bytes_before": 0,
        "bytes_after": 0,
    }
    if not enabled() or not isinstance(messages, list):
        return messages, stats

    unique_uris = []
    seen_set = set()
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
                stats["images"] += 1
                if url not in seen_set:
                    seen_set.add(url)
                    unique_uris.append(url)

    if not unique_uris:
        return messages, stats

    # Resolve cached entries immediately without spawning threads
    resolved = {}
    to_upload = []
    per_t = per_image_timeout()
    for uri in unique_uris:
        mime, encoded = _parse_data_uri(uri)
        if not mime or not encoded:
            resolved[uri] = (uri, "skipped")
            continue
        uid = str(getattr(account, "uid", "") or "")
        norm_origin = str(origin or "").strip().rstrip("/")
        digest = hashlib.sha256((mime + "\0" + encoded).encode("utf-8")).digest()
        hit = _cache_get((uid, str(realm or ""), norm_origin, digest))
        if hit:
            with _LOCK:
                _STATS["hits"] += 1
            resolved[uri] = (hit, "cached")
        else:
            to_upload.append(uri)

    if to_upload:
        deadline = time.monotonic() + batch_timeout()
        if len(to_upload) == 1:
            u = to_upload[0]
            resolved[u] = upload_one_uri(
                u, account=account, realm=realm, origin=origin,
                session=session, validate_url=validate_url, timeout_s=per_t,
            )
        else:
            workers = min(concurrency(), len(to_upload))
            pool = concurrent.futures.ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="qd-img-oss"
            )
            fut_map = {}
            try:
                for u in to_upload:
                    rem = max(2.0, min(per_t, deadline - time.monotonic()))
                    fut = pool.submit(
                        upload_one_uri,
                        u,
                        account=account,
                        realm=realm,
                        origin=origin,
                        session=session,
                        validate_url=validate_url,
                        timeout_s=rem,
                    )
                    fut_map[fut] = u
                wait_s = max(0.5, deadline - time.monotonic())
                done, not_done = concurrent.futures.wait(fut_map.keys(), timeout=wait_s)
                for fut in done:
                    u = fut_map[fut]
                    try:
                        resolved[u] = fut.result()
                    except Exception:
                        resolved[u] = (u, "failed")
                for fut in not_done:
                    u = fut_map[fut]
                    fut.cancel()
                    resolved[u] = (u, "failed")
            finally:
                # Never block caller if a slow upload worker is still draining
                pool.shutdown(wait=False)

    # Tally unique-upload stats and rebuild messages without mutating caller input
    for _, state in resolved.values():
        if state in stats:
            stats[state] += 1

    any_replaced = any(rep != orig for orig, (rep, _) in resolved.items())
    if not any_replaced:
        for uri in unique_uris:
            stats["bytes_before"] += len(uri)
            stats["bytes_after"] += len(uri)
        return messages, stats

    output = []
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
            if not isinstance(url, str) or url not in resolved:
                parts.append(part)
                continue
            rep, _ = resolved[url]
            stats["bytes_before"] += len(url)
            stats["bytes_after"] += len(rep)
            if rep == url:
                parts.append(part)
                continue
            changed = True
            new_part = dict(part)
            new_part["image_url"] = (
                dict(image_url, url=rep) if isinstance(image_url, dict) else rep
            )
            parts.append(new_part)
        output.append(dict(message, content=parts) if changed else message)

    saved = max(0, stats["bytes_before"] - stats["bytes_after"])
    if saved:
        with _LOCK:
            _STATS["bytes_saved"] += saved
    if logger and (stats["uploaded"] or stats["cached"] or stats["failed"]):
        try:
            logger(
                "image oss upload: images=%d uploaded=%d cached=%d failed=%d chars=%d->%d"
                % (stats["images"], stats["uploaded"], stats["cached"], stats["failed"],
                   stats["bytes_before"], stats["bytes_after"]),
                tag="image",
            )
        except Exception:
            pass
    return output, stats
