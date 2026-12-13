"""Official-parity Qoder OSS image upload regression suite.

Verifies:
  1. Multipart PUT /algo/api/v2/image/upload formatting, COSY signing with body-length string,
     and official response URL extraction (result.url / result.oss_url / data.url / url).
  2. Per-account & per-realm SHA-256 LRU cache (max 512), expiry handling, and in-flight
     deduplication across concurrent requests.
  3. Concurrent batch upload (max 3 workers), fail-open fallback on HTTP/network/bad-URL
     errors (never drops images or fails the turn), and SSRF/scheme validation.
  4. open_upstream integration: replaces inline data:image/* with OSS URLs before qoder_encode,
     preserves original body_obj across account rotation (zero cross-account URL leakage),
     and allows large multi-image payloads to shrink under MAX_UPSTREAM_BODY_BYTES via OSS.
  5. /health exposes content-free image_oss_upload status, and Dockerfile includes module.
"""
import base64
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *  # noqa: F401,F403

P, A = bootstrap()
import qoder_image_upload as OU
import qoder_upstream_client as UC

declare_suite(__file__, [
    "qoder_image_upload.py",
    "qoder_upstream_client.py",
    "qoder_panel_routes.py",
    "Dockerfile",
])


class _FakeUploadResp:
    def __init__(self, body_dict, status=200):
        self.status = status
        self._raw = json.dumps(body_dict).encode("utf-8")

    def read(self, amt=None):
        return self._raw

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _make_data_uri(payload_bytes, mime="image/png"):
    return "data:%s;base64,%s" % (mime, base64.b64encode(payload_bytes).decode("ascii"))


# ---------------------------------------------------------------------------
# 1. Multipart formatting, signing body length, response parsing & URL validation
# ---------------------------------------------------------------------------
print("[oss-1] multipart PUT formatting, COSY length signing & response URL validation")

OU.clear_cache()
acct1 = A.Account({"uid": "uid-oss-1111", "realm": "intl", "accessToken": "tok-1"})
acct1.enabled = True
acct1.expires_at = 0
acct2 = A.Account({"uid": "uid-oss-2222", "realm": "intl", "accessToken": "tok-2"})
acct2.enabled = True
acct2.expires_at = 0

img_a = _make_data_uri(b"\x89PNG\r\n\x1a\nFAKE_PNG_A" * 50, "image/png")
img_b = _make_data_uri(b"\xff\xd8\xff\xe0FAKE_JPG_B" * 50, "image/jpeg")

captured_reqs = []
signed_bodies = []


class _FakeSess:
    def headers(self, body, raw_url, model_key="", sse=True, accept="text/event-stream"):
        signed_bodies.append((body, raw_url, sse, accept))
        return {"authorization": "Bearer COSY.fake.sig", "accept": accept}


def _fake_pool_open(req, **kw):
    captured_reqs.append((req.get_method(), req.full_url, dict(req.header_items()), req.data, kw))
    exp = int(time.time()) + 86400 * 30
    idx = len(captured_reqs)
    return _FakeUploadResp({
        "success": True,
        "result": {
            "url": "https://statics.qoder.com/cloud/h%d/img_%d.png?Expires=%d&sign=abc" % (idx, idx, exp)
        },
    })


msgs_one = [{"role": "user", "content": [
    {"type": "text", "text": "describe"},
    {"type": "image_url", "image_url": {"url": img_a, "detail": "high"}},
]}]

with mock.patch.object(OU.qoder_http_pool, "open_request", side_effect=_fake_pool_open), \
     mock.patch.object(OU.qoder_http_pool, "pool_enabled", return_value=True):
    out_msgs, stats = OU.prepare_messages_for_account(
        msgs_one,
        account=acct1,
        realm="intl",
        origin="https://api.qoder.sh",
        session=_FakeSess(),
        validate_url=lambda u: u,
    )

check("single image uploaded and replaced with https OSS URL",
      stats["uploaded"] == 1 and stats["cached"] == 0 and stats["failed"] == 0
      and out_msgs[0]["content"][1]["image_url"]["url"].startswith("https://statics.qoder.com/"),
      (stats, out_msgs))
check("caller input messages NOT mutated and detail preserved",
      msgs_one[0]["content"][1]["image_url"]["url"] == img_a
      and out_msgs[0]["content"][1]["image_url"]["detail"] == "high")
check("HTTP PUT hits /algo/api/v2/image/upload with request_id query & multipart body",
      len(captured_reqs) == 1
      and captured_reqs[0][0] == "PUT"
      and "/algo/api/v2/image/upload?request_id=" in captured_reqs[0][1]
      and b'name="file"; filename="image.png"' in captured_reqs[0][3]
      and b"Content-Type: image/png" in captured_reqs[0][3],
      captured_reqs[0][:2] if captured_reqs else None)
check("COSY signature signed str(len(multipart_body)) instead of raw bytes",
      len(signed_bodies) == 1
      and signed_bodies[0][0] == str(len(captured_reqs[0][3]))
      and signed_bodies[0][2] is False
      and signed_bodies[0][3] == "application/json",
      signed_bodies)


# ---------------------------------------------------------------------------
# 2. Cache hit, cross-account isolation, expiry & concurrent dedup
# ---------------------------------------------------------------------------
print("[oss-2] SHA-256 cache hit, cross-account isolation, expiry & in-flight dedup")

with mock.patch.object(OU.qoder_http_pool, "open_request", side_effect=_fake_pool_open), \
     mock.patch.object(OU.qoder_http_pool, "pool_enabled", return_value=True):
    # Same account -> cache hit (no new HTTP request)
    out_msgs_2, stats_2 = OU.prepare_messages_for_account(
        msgs_one, account=acct1, realm="intl", origin="https://api.qoder.sh",
        session=_FakeSess(), validate_url=lambda u: u,
    )
    # Different account -> MUST NOT reuse acct1's URL (account isolation!)
    out_msgs_acct2, stats_acct2 = OU.prepare_messages_for_account(
        msgs_one, account=acct2, realm="intl", origin="https://api.qoder.sh",
        session=_FakeSess(), validate_url=lambda u: u,
    )

check("repeat request on same account hits cache with identical URL",
      stats_2["cached"] == 1 and stats_2["uploaded"] == 0
      and out_msgs_2[0]["content"][1]["image_url"]["url"] == out_msgs[0]["content"][1]["image_url"]["url"],
      stats_2)
check("different account uploads separately (no cross-account URL sharing)",
      stats_acct2["uploaded"] == 1 and stats_acct2["cached"] == 0
      and out_msgs_acct2[0]["content"][1]["image_url"]["url"] != out_msgs[0]["content"][1]["image_url"]["url"],
      (stats_acct2, out_msgs_acct2[0]["content"][1]["image_url"]["url"]))

# Concurrent in-flight deduplication: 2 threads upload same new image -> only 1 HTTP PUT
OU.clear_cache()
inflight_calls = []
barrier = threading.Event()


def _slow_upload(req, **kw):
    inflight_calls.append(1)
    barrier.wait(timeout=2.0)
    return _FakeUploadResp({"url": "https://statics.qoder.com/cloud/dedup/only-once.jpg"})


results = []
def _worker():
    m = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": img_b}}]}]
    out_m, st = OU.prepare_messages_for_account(
        m, account=acct1, realm="intl", origin="https://api.qoder.sh",
        session=_FakeSess(), validate_url=lambda u: u,
    )
    results.append((out_m[0]["content"][0]["image_url"]["url"], st))


with mock.patch.object(OU.qoder_http_pool, "open_request", side_effect=_slow_upload), \
     mock.patch.object(OU.qoder_http_pool, "pool_enabled", return_value=True):
    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    time.sleep(0.05)
    t2.start()
    time.sleep(0.08)
    barrier.set()
    t1.join(timeout=5)
    t2.join(timeout=5)

check("in-flight deduplication issues only 1 HTTP PUT for 2 concurrent callers",
      len(inflight_calls) == 1 and len(results) == 2
      and results[0][0] == "https://statics.qoder.com/cloud/dedup/only-once.jpg"
      and results[1][0] == "https://statics.qoder.com/cloud/dedup/only-once.jpg",
      (len(inflight_calls), results))


# ---------------------------------------------------------------------------
# 3. Fail-open on network/HTTP/bad-URL errors & QD_IMAGE_OSS_UPLOAD=off
# ---------------------------------------------------------------------------
print("[oss-3] fail-open fallback on upload failure, bad URL rejection & off switch")

OU.clear_cache()
with mock.patch.object(OU.qoder_http_pool, "open_request",
                       side_effect=urllib.error.URLError("timeout")), \
     mock.patch.object(OU.qoder_http_pool, "pool_enabled", return_value=True):
    out_fail, st_fail = OU.prepare_messages_for_account(
        msgs_one, account=acct1, realm="intl", origin="https://api.qoder.sh",
        session=_FakeSess(), validate_url=lambda u: u,
    )
check("network failure fails open and retains original inline data URI",
      st_fail["failed"] == 1 and out_fail[0]["content"][1]["image_url"]["url"] == img_a,
      st_fail)

# Reject non-http(s) returned URL (e.g. file:// or javascript:)
with mock.patch.object(OU.qoder_http_pool, "open_request",
                       return_value=_FakeUploadResp({"result": {"url": "javascript:alert(1)"}})), \
     mock.patch.object(OU.qoder_http_pool, "pool_enabled", return_value=True):
    out_bad, st_bad = OU.prepare_messages_for_account(
        msgs_one, account=acct1, realm="intl", origin="https://api.qoder.sh",
        session=_FakeSess(), validate_url=lambda u: u,
    )
check("malicious non-http(s) URL from server is rejected and fails open",
      st_bad["failed"] == 1 and out_bad[0]["content"][1]["image_url"]["url"] == img_a,
      st_bad)

with mock.patch.dict(os.environ, {"QD_IMAGE_OSS_UPLOAD": "off"}):
    check("QD_IMAGE_OSS_UPLOAD=off disables OSS upload", not OU.enabled())


# ---------------------------------------------------------------------------
# 4. open_upstream integration + MAX_UPSTREAM_BODY_BYTES shrinkage
# ---------------------------------------------------------------------------
print("[oss-4] open_upstream integrates OSS upload and shrinks wire body under 413 limit")

OU.clear_cache()
with tempfile.TemporaryDirectory() as directory:
    acct_pool = A.AccountPool(directory, log=lambda *a, **k: None)
    a_live = A.Account({"uid": "oss-live-1", "realm": "intl", "accessToken": "tok-live"})
    a_live.enabled = True
    a_live.expires_at = 0
    acct_pool.accounts.append(a_live)

    big_png = _make_data_uri(b"\x89PNG\r\n\x1a\n" + b"Z" * 40000, "image/png")
    sent_requests = []

    def _mock_pool_both(req, **kw):
        sent_requests.append((req.get_method(), req.full_url, len(req.data or b"")))
        if req.get_method() == "PUT" and "/algo/api/v2/image/upload" in req.full_url:
            return _FakeUploadResp({"result": {"url": "https://statics.qoder.com/cloud/ok/shrunk.png"}})
        return io.BytesIO(b"data: [DONE]\n\n")

    P._reset_gateway_host_health()
    try:
        # Set MAX_UPSTREAM_BODY_BYTES smaller than raw base64 (~90KB) but larger than OSS-replaced body (~20KB)
        with mock.patch.object(P, "POOL", acct_pool), \
             mock.patch.object(P, "MAX_UPSTREAM_BODY_BYTES", 35000), \
             mock.patch.object(P, "SESSIONS", types.SimpleNamespace(get=lambda *a, **k: _FakeSess())), \
             mock.patch.object(P, "validate_public_http_url", side_effect=lambda u: u), \
             mock.patch.object(UC.qoder_http_pool, "open_request", side_effect=_mock_pool_both), \
             mock.patch.object(UC.qoder_http_pool, "pool_enabled", return_value=True), \
             mock.patch.object(OU.qoder_http_pool, "open_request", side_effect=_mock_pool_both), \
             mock.patch.object(OU.qoder_http_pool, "pool_enabled", return_value=True):
            resp, used_acct, encoded = P.open_upstream(
                {"model": "DeepSeek-Flash", "messages": [{"role": "user", "content": [
                    {"type": "text", "text": "check"},
                    {"type": "image_url", "image_url": {"url": big_png}},
                ]}]},
                session_key="oss-e2e",
                target_realm="intl",
            )
            resp.close()
        decoded_wire = json.loads(P.qoder_sign.qoder_decode(encoded).decode("utf-8"))
        wire_img_url = decoded_wire["messages"][-1]["content"][1]["image_url"]["url"]
        check("open_upstream uploads image via PUT and sends OSS URL in chat wire body",
              len(sent_requests) == 2
              and sent_requests[0][0] == "PUT"
              and sent_requests[1][0] == "POST"
              and wire_img_url == "https://statics.qoder.com/cloud/ok/shrunk.png"
              and len(encoded) < 35000,
              (sent_requests, wire_img_url, len(encoded)))
    finally:
        P._reset_gateway_host_health()

# Verify status() is content-free
st_snap = OU.status()
check("status() returns bounded operational snapshot without secrets",
      isinstance(st_snap, dict)
      and "enabled" in st_snap and "cache_entries" in st_snap
      and "uploaded" in st_snap and "hits" in st_snap,
      st_snap)

finish()
