"""TTFT latency optimizations regression suite.

Verifies:
  1. qoder_http_pool layered timeouts (connect_timeout -> header_timeout -> stream timeout)
     plus TCP_NODELAY / SO_KEEPALIVE socket tuning.
  2. qoder_http_pool instant idle TLS drop (SSLEOFError < 1.5s)
     transparently rebuilds a fresh socket without replaying delayed POST errors
     or ConnectionResetError.
  3. qoder_upstream_client wires QD_UPSTREAM_CONNECT_TIMEOUT / QD_UPSTREAM_HEADER_TIMEOUT
     into qoder_http_pool.open_request and fails over cleanly to the next gateway host.
  4. qoder_images supports QD_IMAGE_TRANSCODE=fast (and automatic multi-image fast mode
     for heavy >=3-image >1 MiB batches in auto mode) with deterministic cache hits and
     zero regression to conservative single-image auto / off / strict guarantees.
"""
import base64
import http.client
import io
import os
import socket
import ssl
import sys
import tempfile
import time
import types
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *  # noqa: F401,F403

P, A = bootstrap()
import qoder_http_pool as HP
import qoder_images as QI
import qoder_upstream_client as UC

declare_suite(__file__, [
    "qoder_http_pool.py",
    "qoder_upstream_client.py",
    "qoder_images.py",
])


class _FakeResp:
    def __init__(self, status=200, body=b"ok"):
        self.status = status
        self.reason = "OK"
        self.headers = http.client.HTTPMessage()
        self._body = io.BytesIO(body)
        self._closed = False
        self.will_close = False

    def read(self, amt=None):
        return self._body.read() if amt is None else self._body.read(amt)

    def readline(self, amt=-1):
        return self._body.readline(amt)

    def close(self):
        self._closed = True

    def isclosed(self):
        return self._closed


# ---------------------------------------------------------------------------
# 1. Layered timeouts + socket tuning in qoder_http_pool
# ---------------------------------------------------------------------------
print("[ttft-1] qoder_http_pool layered timeouts and socket tuning")


class _RecordingSock:
    def __init__(self):
        self.timeouts = []
        self.opts = []
        self.ioctls = []

    def settimeout(self, t):
        self.timeouts.append(t)

    def gettimeout(self):
        return self.timeouts[-1] if self.timeouts else None

    def setsockopt(self, level, optname, value):
        self.opts.append((level, optname, value))

    def ioctl(self, control, option):
        self.ioctls.append((control, option))


class _PhasedConn:
    def __init__(self, connect_exc=None):
        self.timeout = None
        self.sock = None
        self.connect_exc = connect_exc
        self.events = []
        self.closed = False

    def connect(self):
        self.events.append(("connect", self.timeout))
        if self.connect_exc is not None:
            raise self.connect_exc
        self.sock = _RecordingSock()

    def request(self, method, target, body=None, headers=None):
        self.events.append(("request", self.timeout, self.sock.gettimeout() if self.sock else None))

    def getresponse(self):
        self.events.append(("getresponse", self.timeout, self.sock.gettimeout() if self.sock else None))
        return _FakeResp(200, b"stream-data")

    def close(self):
        self.closed = True


pool = HP.UpstreamHTTPPool()
phased = _PhasedConn()
req_post = urllib.request.Request("https://api.qoder.sh/chat", data=b"{}", method="POST")
with mock.patch.object(pool, "_make_conn", return_value=(phased, False, {})):
    resp = pool.open_request(
        req_post, timeout=600, connect_timeout=15, header_timeout=120, proxy_map={}
    )
    stream_sock_timeout = phased.sock.gettimeout()
    stream_conn_timeout = phased.timeout
    body = resp.read()
    resp.close()

check(
    "connect phase uses connect_timeout=15, request/getresponse use header_timeout=120",
    phased.events == [
        ("connect", 15),
        ("request", 120, 120),
        ("getresponse", 120, 120),
    ],
    phased.events,
)
check(
    "after HTTP 200 headers, socket timeout is restored to stream timeout=600",
    stream_sock_timeout == 600 and stream_conn_timeout == 600 and body == b"stream-data",
    (stream_sock_timeout, stream_conn_timeout, body),
)
check(
    "socket tuning enables TCP_NODELAY and SO_KEEPALIVE after connect",
    (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1) in phased.sock.opts
    and (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in phased.sock.opts,
    phased.sock.opts,
)

# Stalled connect raises URLError(TimeoutError) promptly without sending request
pool_ct = HP.UpstreamHTTPPool()
stalled_conn = _PhasedConn(connect_exc=socket.timeout("connect timed out"))
ct_err = None
with mock.patch.object(pool_ct, "_make_conn", return_value=(stalled_conn, False, {})):
    try:
        pool_ct.open_request(req_post, timeout=600, connect_timeout=15, header_timeout=120)
    except urllib.error.URLError as exc:
        ct_err = exc
check(
    "connect timeout aborts before request() and wraps TimeoutError in URLError",
    ct_err is not None
    and isinstance(ct_err.reason, (TimeoutError, socket.timeout))
    and stalled_conn.events == [("connect", 15)]
    and stalled_conn.closed is True,
    (ct_err, stalled_conn.events, stalled_conn.closed),
)


# ---------------------------------------------------------------------------
# 2. Instant idle TLS EOF / reset recovery vs delayed POST non-replay
# ---------------------------------------------------------------------------
print("[ttft-2] qoder_http_pool instant idle SSLEOFError recovery vs delayed non-replay")


class _IdleDropConn:
    def __init__(self, exc_on_getresponse, delay_monotonic=0.0):
        self.exc_on_getresponse = exc_on_getresponse
        self.delay_monotonic = delay_monotonic
        self.sock = _RecordingSock()
        self.timeout = 600
        self.closed = False
        self.calls = 0

    def request(self, *a, **kw):
        self.calls += 1

    def getresponse(self):
        if self.exc_on_getresponse is not None:
            raise self.exc_on_getresponse
        return _FakeResp(200, b"recovered")

    def close(self):
        self.closed = True


key = ("https", "api.qoder.sh", 443, "")

# Instant (<1.5s) SSLEOFError on reused pooled socket -> transparent fresh retry
pool_eof = HP.UpstreamHTTPPool()
stale_ssl = _IdleDropConn(ssl.SSLEOFError("EOF occurred in violation of protocol"))
fresh_ssl = _IdleDropConn(None)
pool_eof._idle[key] = [(stale_ssl, time.monotonic())]
with mock.patch.object(pool_eof, "_make_conn", return_value=(fresh_ssl, False, {})):
    r = pool_eof.open_request(req_post, timeout=600, connect_timeout=15, header_timeout=120)
    data = r.read()
    r.close()
check(
    "instant (<1.5s) SSLEOFError on reused socket rebuilds fresh connection once",
    data == b"recovered" and stale_ssl.calls == 1 and fresh_ssl.calls == 1
    and pool_eof.status()["stale_retries"] == 1,
    (data, stale_ssl.calls, fresh_ssl.calls, pool_eof.status()),
)

# Delayed (>=1.5s) SSLEOFError on reused pooled socket -> MUST NOT replay POST
pool_delayed = HP.UpstreamHTTPPool()
delayed_ssl = _IdleDropConn(ssl.SSLEOFError("EOF after 300s"))
pool_delayed._idle[key] = [(delayed_ssl, 100.0)]
fresh_calls = []
fake_clock = iter([100.0, 100.0, 400.0, 400.0])  # checkout, t_req, catch elapsed=300s
delayed_err = None
with mock.patch.object(HP.time, "monotonic", side_effect=lambda: next(fake_clock, 400.0)), \
     mock.patch.object(pool_delayed, "_make_conn",
                       side_effect=lambda *a, **kw: (fresh_calls.append(1) or _IdleDropConn(None), False, {})):
    try:
        pool_delayed.open_request(req_post, timeout=600, connect_timeout=15, header_timeout=120)
    except urllib.error.URLError as exc:
        delayed_err = exc
check(
    "delayed (>=1.5s) SSLEOFError on reused POST is NOT replayed inside pool",
    delayed_err is not None and isinstance(delayed_err.reason, ssl.SSLEOFError)
    and len(fresh_calls) == 0,
    (delayed_err, len(fresh_calls)),
)


# ---------------------------------------------------------------------------
# 3. qoder_upstream_client wires layered timeouts and fails over promptly
# ---------------------------------------------------------------------------
print("[ttft-3] qoder_upstream_client layered timeout env knobs & host failover")

with mock.patch.dict(os.environ, {}, clear=False):
    os.environ.pop("QD_UPSTREAM_CONNECT_TIMEOUT", None)
    os.environ.pop("QD_UPSTREAM_HEADER_TIMEOUT", None)
    check("default connect timeout is 15.0s", UC._upstream_connect_timeout() == 15.0,
          UC._upstream_connect_timeout())
    check("default header timeout is 120.0s", UC._upstream_header_timeout() == 120.0,
          UC._upstream_header_timeout())

with mock.patch.dict(os.environ, {
    "QD_UPSTREAM_CONNECT_TIMEOUT": "8",
    "QD_UPSTREAM_HEADER_TIMEOUT": "90",
}):
    check("custom connect/header timeouts respected",
          UC._upstream_connect_timeout() == 8.0 and UC._upstream_header_timeout() == 90.0)

with tempfile.TemporaryDirectory() as directory:
    acct_pool = A.AccountPool(directory, log=lambda *a, **k: None)
    acct = A.Account({"uid": "ttft-acct-1", "realm": "intl", "accessToken": "fake"})
    acct.enabled = True
    acct.expires_at = 0
    acct_pool.accounts.append(acct)

    seen_calls = []

    def _fake_pool_open(req, *, timeout=60, connect_timeout=None, header_timeout=None, proxy_map=None):
        seen_calls.append((req.full_url, timeout, connect_timeout, header_timeout))
        if len(seen_calls) == 1:
            raise urllib.error.URLError(socket.timeout("connect timed out"))
        return io.BytesIO(b"data: [DONE]\n\n")

    P._reset_gateway_host_health()
    try:
        with mock.patch.object(P, "POOL", acct_pool), \
             mock.patch.object(P, "SESSIONS",
                               types.SimpleNamespace(get=lambda a: types.SimpleNamespace(headers=lambda *a, **k: {}))), \
             mock.patch.object(P, "validate_public_http_url", side_effect=lambda u: u), \
             mock.patch.object(UC.qoder_http_pool, "open_request", side_effect=_fake_pool_open), \
             mock.patch.object(UC.qoder_http_pool, "pool_enabled", return_value=True), \
             mock.patch.object(P.time, "sleep"):
            resp, used_acct, _ = P.open_upstream(
                {"model": "DeepSeek-Flash", "messages": [{"role": "user", "content": "hi"}]},
                session_key="ttft-failover",
                target_realm="intl",
            )
            resp.close()
        check(
            "open_upstream passes connect_timeout=15 and header_timeout=120 and switches host on timeout",
            len(seen_calls) == 2
            and seen_calls[0][1:] == (600, 15.0, 120.0)
            and seen_calls[1][1:] == (600, 15.0, 120.0)
            and seen_calls[0][0] != seen_calls[1][0],
            seen_calls,
        )
    finally:
        P._reset_gateway_host_health()


# ---------------------------------------------------------------------------
# 4. qoder_images fast mode + automatic multi-image fast optimization
# ---------------------------------------------------------------------------
print("[ttft-4] qoder_images fast mode & automatic multi-image batch optimization")

Image = QI._codec()
if Image is not None:
    def _make_screenshot_jpeg(seed, w=2000, h=1240, quality=95):
        im = Image.new("RGB", (w, h))
        # High-frequency pattern so JPEG is realistic (~350-500KB)
        px = bytearray(w * h * 3)
        for y in range(h):
            row_off = y * w * 3
            for x in range(w):
                idx = row_off + x * 3
                px[idx] = (x * 7 + y * 3 + seed * 29) & 0xFF
                px[idx + 1] = (x * 11 + y * 5 + seed * 17) & 0xFF
                px[idx + 2] = ((x ^ y) + seed * 43) & 0xFF
        im = Image.frombytes("RGB", (w, h), bytes(px))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=quality)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

    shot1 = _make_screenshot_jpeg(1)
    shot2 = _make_screenshot_jpeg(2)
    shot3 = _make_screenshot_jpeg(3)

    with QI._LOCK:
        QI._CACHE.clear()
        QI._CACHE_BYTES = 0

    # Single JPEG in default auto mode stays untouched (backward compatibility)
    out_auto, st_auto = QI.normalize_url(shot1)
    check("single JPEG in default auto mode stays unchanged", out_auto == shot1 and st_auto == "unchanged", st_auto)

    # Explicit QD_IMAGE_TRANSCODE=fast compresses and resizes oversized JPEG to <= 1568px
    with mock.patch.dict(os.environ, {"QD_IMAGE_TRANSCODE": "fast"}):
        out_fast, st_fast = QI.normalize_url(shot1)
        out_fast_2, st_fast_2 = QI.normalize_url(shot1)
        check("QD_IMAGE_TRANSCODE=fast optimizes large JPEG",
              st_fast == "optimized" and len(out_fast) < len(shot1) * 0.75,
              (st_fast, len(shot1), len(out_fast)))
        check("fast mode result is deterministic and cached",
              out_fast_2 == out_fast and st_fast_2 == "cache_hit", st_fast_2)
        with Image.open(io.BytesIO(base64.b64decode(out_fast.split(",", 1)[1]))) as dec:
            check("fast mode caps longest edge at <= 1568px", max(dec.size) <= 1568, dec.size)
        check("status() reports mode='fast'", QI.status().get("mode") == "fast", QI.status())

    # Fast mode still preserves transparent PNG alpha and APNG animations
    with mock.patch.dict(os.environ, {"QD_IMAGE_TRANSCODE": "fast"}):
        alpha_im = Image.new("RGBA", (2000, 1200), (10, 20, 30, 120))
        abuf = io.BytesIO()
        alpha_im.save(abuf, format="PNG", compress_level=0)
        alpha_uri = "data:image/png;base64," + base64.b64encode(abuf.getvalue()).decode("ascii")
        alpha_out, _ = QI.normalize_url(alpha_uri)
        with Image.open(io.BytesIO(base64.b64decode(alpha_out.split(",", 1)[1]))) as dec_a:
            check("fast mode keeps alpha PNG lossless with alpha channel intact",
                  dec_a.format == "PNG" and dec_a.convert("RGBA").getpixel((0, 0))[3] == 120,
                  (dec_a.format, dec_a.size))

    # When OSS upload is enabled (default), auto mode stays byte-stable at >=3 images
    # so earlier images do not bust OSS URL cache or upstream Prompt Cache.
    with QI._LOCK:
        QI._CACHE.clear()
        QI._CACHE_BYTES = 0
    heavy_msgs = [
        {"role": "user", "content": [
            {"type": "text", "text": "s1"},
            {"type": "image_url", "image_url": {"url": shot1}},
        ]},
        {"role": "user", "content": [
            {"type": "text", "text": "s2"},
            {"type": "image_url", "image_url": {"url": shot2}},
        ]},
        {"role": "user", "content": [
            {"type": "text", "text": "s3"},
            {"type": "image_url", "image_url": {"url": shot3}},
        ]},
    ]
    prep_oss_on, stats_oss_on = QI.prepare_messages(heavy_msgs)
    check(
        "auto mode keeps >=3 JPEGs byte-stable when OSS upload is enabled (no mid-chat cache bust)",
        stats_oss_on["images"] == 3 and stats_oss_on["optimized"] == 0 and prep_oss_on == heavy_msgs,
        stats_oss_on,
    )

    # When OSS upload is off, auto mode automatically activates fast compression for heavy >=3-image >1MiB batches
    with mock.patch.dict(os.environ, {"QD_IMAGE_OSS_UPLOAD": "off"}):
        prep1, stats1 = QI.prepare_messages(heavy_msgs)
        prep2, stats2 = QI.prepare_messages(heavy_msgs)
        check(
            "auto mode upgrades heavy >=3-image >1MiB batch to fast compression when OSS upload is off",
            stats1["images"] == 3 and stats1["optimized"] == 3
            and stats1["bytes_after"] < stats1["bytes_before"] * 0.75,
            stats1,
        )
        check(
            "repeated turns produce byte-identical output for prompt prefix cache stability",
            prep1 == prep2,
        )

        # QD_IMAGE_TRANSCODE=strict disables automatic multi-image fast upgrade even when OSS is off
        with mock.patch.dict(os.environ, {"QD_IMAGE_TRANSCODE": "strict"}):
            prep_strict, stats_strict = QI.prepare_messages(heavy_msgs)
            check(
                "strict mode does not alter JPEGs even in multi-image batch",
                stats_strict["optimized"] == 0 and prep_strict == heavy_msgs,
                stats_strict,
            )

        # QD_IMAGE_TRANSCODE=off disables all compression even in multi-image batch
        with mock.patch.dict(os.environ, {"QD_IMAGE_TRANSCODE": "off"}):
            prep_off, stats_off = QI.prepare_messages(heavy_msgs)
            check(
                "off mode disables compression for multi-image batch too",
                stats_off["optimized"] == 0 and prep_off == heavy_msgs,
                stats_off,
            )
else:
    skip("qoder_images fast/multi-image tests", "Pillow unavailable")

finish()
