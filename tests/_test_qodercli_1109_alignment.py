# -*- coding: utf-8 -*-
"""qodercli 1.1.109 alignment regressions:
1. Version baseline, UA headers, modern profile aliases & UMID / Dockerfile pin (1.1.109).
2. Paid-confirmation protocol: 140-149 / MODEL_PAID_CONFIRM_REQUIRED -> bounded 1-shot retry
   with Cosy-Paid-Confirmed: true (QD_COSY_AUTO_CONFIRM_PAID toggle) and zero account cooldown.
3. Deterministic request-fault codes 80411 (context length) and 80412 (too many attachments).
4. Model catalog retiring badge & retire_at passthrough.
"""
import io
import os
import sys
import tempfile
import types
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import ROOT, bootstrap, check, declare_suite, finish

P, A = bootstrap()
import _install_umid as UMID       # noqa: E402
import qoder_models as QM          # noqa: E402
import qoder_sign as S             # noqa: E402
import qoder_wb_telemetry as WT    # noqa: E402

declare_suite(__file__, [
    "qoder_sign.py",
    "qoder_accounts.py",
    "qoder_upstream_policy.py",
    "qoder_upstream_client.py",
    "qoder_models.py",
    "qoder_wb_telemetry.py",
    "_install_umid.py",
    "Dockerfile",
])


# ================================================================ 1) 1.1.112 baseline & pins
print("[1] qodercli 1.1.112 version baseline, UA headers & UMID/Dockerfile pin")
check("DEFAULT_COSY_VERSION is 1.1.112", S.DEFAULT_COSY_VERSION == "1.1.112", S.DEFAULT_COSY_VERSION)
check("REALM_CONFIGS UAs aligned to 1.1.112",
      A.REALM_CONFIGS["intl"]["ua"] == "Qoder/1.1.112"
      and A.REALM_CONFIGS["cn"]["ua"] == "QoderWork/1.1.112",
      (A.REALM_CONFIGS["intl"]["ua"], A.REALM_CONFIGS["cn"]["ua"]))
check("PINNED_QODERCLI_VERSION is 1.1.112",
      UMID.PINNED_QODERCLI_VERSION == "1.1.112", UMID.PINNED_QODERCLI_VERSION)
_docker = open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8").read()
check("Dockerfile ARG QODERCLI_VERSION is 1.1.112",
      "ARG QODERCLI_VERSION=1.1.112" in _docker)
for _prof in ("1.1.108", "1.1.109", "1.1.110", "1.1.111", "1.1.112",
              "cli1108", "cli1109", "cli1110", "cli1111", "cli1112"):
    with mock.patch.dict(os.environ, {"QD_COSY_CLI_PROFILE": _prof}, clear=False):
        check("QD_COSY_CLI_PROFILE=%s resolves to modern" % _prof,
              S.cosy_cli_profile() == "modern", S.cosy_cli_profile())


# ================================================================ 2) Paid-confirm detection & retry
print("[2] 140-149 / MODEL_PAID_CONFIRM_REQUIRED & Cosy-Paid-Confirmed: true")
for _body in (
    '{"code":"140","message":"confirm credits"}',
    '{"code":145,"message":"confirm credits"}',
    '{"code":"149","subCode":"MODEL_PAID_CONFIRM_REQUIRED"}',
    '{"message":"{\\"code\\":\\"142\\",\\"subCode\\":\\"MODEL_PAID_CONFIRM_REQUIRED\\"}"}',
    '{"subCode":"MODEL_PAID_CONFIRM_REQUIRED"}',
):
    check("paid-confirm positive: %s" % _body[:44], P._is_paid_confirm_required(_body))

for _neg in (
    '{"code":"112","message":"quota exhausted"}',
    '{"code":"11140","message":"rate limit"}',
    '{"code":"1400","message":"other"}',
    '{"tokens":145,"status":200}',
    "",
):
    check("paid-confirm negative guard: %s" % (_neg[:44] or "<empty>"),
          not P._is_paid_confirm_required(_neg))

_f_paid_msg, _f_paid_kind = P.friendly_upstream_error(
    403, '{"code":"140","subCode":"MODEL_PAID_CONFIRM_REQUIRED"}')
check("friendly_upstream_error classifies 140 as paid_confirm_required",
      _f_paid_kind == "paid_confirm_required" and "Credits" in _f_paid_msg,
      (_f_paid_kind, _f_paid_msg))

_paid_payload = {"model": "Qwen3.8-Flash", "messages": [{"role": "user", "content": "hi"}]}
_paid_detail = '{"code":"140","subCode":"MODEL_PAID_CONFIRM_REQUIRED","message":"confirm credits"}'

class _FakeOkResp:
    status = 200
    def close(self):
        pass

with tempfile.TemporaryDirectory(prefix="q109-paid-") as _dir:
    _pool = A.AccountPool(_dir, log=lambda *a, **k: None)
    for _i in range(2):
        _acc = A.Account({"uid": "paid-acc-%d" % _i, "realm": "cn", "accessToken": "tok-%d" % _i})
        _acc.enabled, _acc.expires_at = True, 0
        _pool.accounts.append(_acc)

    _seen_headers = []
    def _paid_then_ok(request, **kwargs):
        _seen_headers.append({k.lower(): v for k, v in request.header_items()})
        if len(_seen_headers) == 1:
            raise urllib.error.HTTPError(
                request.full_url, 403, "Forbidden", {}, io.BytesIO(_paid_detail.encode("utf-8")))
        return _FakeOkResp()

    _sess = types.SimpleNamespace(headers=lambda *a, **k: {"content-type": "application/json"})
    with mock.patch.dict(os.environ, {"QD_COSY_AUTO_CONFIRM_PAID": "1"}, clear=False), \
         mock.patch.multiple(P, POOL=_pool, ACCOUNTS_DIR=_dir,
                             SESSIONS=types.SimpleNamespace(get=lambda a: _sess)), \
         mock.patch.object(P, "validate_public_http_url", side_effect=lambda x: x), \
         mock.patch.object(P.urllib.request, "urlopen", side_effect=_paid_then_ok), \
         mock.patch.object(P.time, "sleep") as _sleep_mock:
        _resp, _used_acc, _ = P.open_upstream(_paid_payload, session_key="paid-s1", target_realm="cn")
    check("auto-confirm retries once on same account with Cosy-Paid-Confirmed: true",
          len(_seen_headers) == 2
          and "cosy-paid-confirmed" not in _seen_headers[0]
          and _seen_headers[1].get("cosy-paid-confirmed") == "true"
          and _sleep_mock.call_count == 0
          and all(_a.cooldown_until == 0 and _a.fails == 0 for _a in _pool.accounts),
          (_seen_headers, _sleep_mock.call_count))

    # Bounded to 1 retry if upstream still returns 140 even after Cosy-Paid-Confirmed: true
    _always_140_calls = []
    def _always_140(request, **kwargs):
        _always_140_calls.append({k.lower(): v for k, v in request.header_items()})
        raise urllib.error.HTTPError(
            request.full_url, 403, "Forbidden", {}, io.BytesIO(_paid_detail.encode("utf-8")))

    _caught = None
    with mock.patch.dict(os.environ, {"QD_COSY_AUTO_CONFIRM_PAID": "1"}, clear=False), \
         mock.patch.multiple(P, POOL=_pool, ACCOUNTS_DIR=_dir,
                             SESSIONS=types.SimpleNamespace(get=lambda a: _sess)), \
         mock.patch.object(P, "validate_public_http_url", side_effect=lambda x: x), \
         mock.patch.object(P.urllib.request, "urlopen", side_effect=_always_140):
        try:
            P.open_upstream(_paid_payload, session_key="paid-s2", target_realm="cn")
        except urllib.error.HTTPError as _exc:
            _caught = _exc
    check("persistent 140 stops after 1 confirmed retry without cooling/rotating pool",
          _caught is not None and _caught.code == 403
          and len(_always_140_calls) == 2
          and _always_140_calls[1].get("cosy-paid-confirmed") == "true"
          and all(_a.cooldown_until == 0 and _a.fails == 0 for _a in _pool.accounts),
          (len(_always_140_calls), _caught))

    # Auto-confirm disabled -> 1 attempt only, no header, no cooldown
    _off_calls = []
    def _off_140(request, **kwargs):
        _off_calls.append({k.lower(): v for k, v in request.header_items()})
        raise urllib.error.HTTPError(
            request.full_url, 403, "Forbidden", {}, io.BytesIO(_paid_detail.encode("utf-8")))

    _caught_off = None
    with mock.patch.dict(os.environ, {"QD_COSY_AUTO_CONFIRM_PAID": "0"}, clear=False), \
         mock.patch.multiple(P, POOL=_pool, ACCOUNTS_DIR=_dir,
                             SESSIONS=types.SimpleNamespace(get=lambda a: _sess)), \
         mock.patch.object(P, "validate_public_http_url", side_effect=lambda x: x), \
         mock.patch.object(P.urllib.request, "urlopen", side_effect=_off_140):
        try:
            P.open_upstream(_paid_payload, session_key="paid-s3", target_realm="cn")
        except urllib.error.HTTPError as _exc:
            _caught_off = _exc
    check("QD_COSY_AUTO_CONFIRM_PAID=0 makes 1 attempt, omits header, zero cooldown",
          _caught_off is not None and len(_off_calls) == 1
          and "cosy-paid-confirmed" not in _off_calls[0]
          and all(_a.cooldown_until == 0 and _a.fails == 0 for _a in _pool.accounts),
          (_off_calls, _caught_off))

# SSE envelope layer paid-confirm handling
_env_ctx = {}
_env_exc = P.UpstreamStatus(403, '{"code":"142","message":"confirm credits"}')
with mock.patch.dict(os.environ, {"QD_COSY_AUTO_CONFIRM_PAID": "1"}, clear=False):
    check("SSE envelope 142 allows exactly 1 reopen and marks _paid_confirmed=True",
          P.should_retry_envelope(_env_exc, emitted_bytes=False, attempt=0, usage_ctx=_env_ctx) is True
          and _env_ctx.get("_paid_confirmed") is True
          and P.should_retry_envelope(_env_exc, emitted_bytes=False, attempt=1, usage_ctx=_env_ctx) is False,
          _env_ctx)
_env_acc = A.Account({"uid": "env-paid-1", "realm": "cn", "accessToken": "tok"})
P._handle_envelope_account_cooldown(_env_acc, _env_exc, session_key="s", model="m")
check("SSE envelope 142 does not penalise account",
      _env_acc.cooldown_until == 0 and _env_acc.fails == 0)


# ================================================================ 3) 80411 & 80412 deterministic faults
print("[3] Official codes 80411 (context length) and 80412 (too many attachments)")
_b80411 = '{"code":"80411","message":"The input is too long for this model."}'
_b80412 = '{"code":"80412","message":"There are too many images or documents."}'
check("80411 recognized as context_length_exceeded request fault",
      P._is_context_limit_fault(400, _b80411) and P._is_request_fault(400, _b80411)
      and P.friendly_upstream_error(400, _b80411)[1] == "context_length_exceeded")
check("80412 recognized as too_many_attachments request fault",
      P._is_attachment_limit_fault(400, _b80412) and P._is_request_fault(400, _b80412)
      and P.friendly_upstream_error(400, _b80412)[1] == "too_many_attachments")
check("80412 is not retried via SSE envelope",
      P.should_retry_envelope(P.UpstreamStatus(400, _b80412), emitted_bytes=False, attempt=0) is False)


# ================================================================ 4) Model catalog retiring badge
print("[4] Model catalog retiring tag & retire_at passthrough")
_entry = QM.model_entry(
    "legacy-model",
    {
        "key": "legacy-model",
        "display_name": "Legacy Model",
        "tags": ["retiring"],
        "retire_at": "2027-01-15T00:00:00Z",
    },
    realm="intl",
)
check("model_entry preserves retiring=True and retire_at",
      _entry.get("retiring") is True and _entry.get("retire_at") == "2027-01-15T00:00:00Z",
      (_entry.get("retiring"), _entry.get("retire_at")))

_raw_meta = {
    "key": "legacy-model",
    "display_name": "Legacy Model",
    "tags": ["retiring"],
    "retire_at": "2027-01-15T00:00:00Z",
}
_fake_px = types.SimpleNamespace(
    CURRENT_REALM="intl",
    _lock=P._lock,
    _models_cache={"intl": {"at": __import__("time").time(), "data": [("legacy-model", _raw_meta)]}},
    _offline_models_cache={},
    _load_models_cache=lambda qr: [],
    _save_models_cache=lambda qr, l: None,
    model_entry=QM.model_entry,
    supported_efforts=lambda mid, realm=None: [],
    is_model_banned=lambda mid, realm=None: False,
    qoder_catalog=P.qoder_catalog,
)
_cat = WT._build_model_catalog(_fake_px, ui_realm="global")
_m0 = _cat["models"][0]
check("_build_model_catalog emits retiring tag and retiring/retire_at fields",
      _m0.get("retiring") is True
      and _m0.get("retire_at") == "2027-01-15T00:00:00Z"
      and "retiring" in (_m0.get("tags") or []),
      _m0)

finish()
