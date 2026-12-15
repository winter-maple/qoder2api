# -*- coding: utf-8 -*-
"""qodercli 1.1.107 alignment regressions:
1. Version baseline, UA headers, modern profile aliases & UMID / Dockerfile pin (1.1.107).
2. Deterministic context-limit (prompt_too_long) fault classification: no retry, no account rotation/cooldown.
3. Catalog max_output_tokens scoped to server_scene == "byok_enterprise"; learned limits still govern all models.
"""
import io
import json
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
import qoder_sign as S             # noqa: E402

declare_suite(__file__, [
    "qoder_sign.py",
    "qoder_accounts.py",
    "qoder_proxy.py",
    "_install_umid.py",
    "Dockerfile",
])


# ================================================================ 1) >= 1.1.107 baseline & pins
print("[1] qodercli >= 1.1.107 version baseline, UA headers & UMID/Dockerfile pin")
check("DEFAULT_COSY_VERSION is >= 1.1.107",
      S._parse_semver(S.DEFAULT_COSY_VERSION) >= (1, 1, 107), S.DEFAULT_COSY_VERSION)
check("REALM_CONFIGS UAs aligned to DEFAULT_COSY_VERSION",
      A.REALM_CONFIGS["intl"]["ua"] == "Qoder/%s" % S.DEFAULT_COSY_VERSION
      and A.REALM_CONFIGS["cn"]["ua"] == "QoderWork/%s" % S.DEFAULT_COSY_VERSION,
      (A.REALM_CONFIGS["intl"]["ua"], A.REALM_CONFIGS["cn"]["ua"]))
check("PINNED_QODERCLI_VERSION matches DEFAULT_COSY_VERSION",
      UMID.PINNED_QODERCLI_VERSION == S.DEFAULT_COSY_VERSION, UMID.PINNED_QODERCLI_VERSION)
_docker = open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8").read()
check("Dockerfile ARG QODERCLI_VERSION matches DEFAULT_COSY_VERSION",
      ("ARG QODERCLI_VERSION=%s" % S.DEFAULT_COSY_VERSION) in _docker)
for _prof in ("1.1.107", "cli1107", "1.1.109", "cli1109", "1.1.112", "cli1112"):
    with mock.patch.dict(os.environ, {"QD_COSY_CLI_PROFILE": _prof}, clear=False):
        check("QD_COSY_CLI_PROFILE=%s resolves to modern" % _prof,
              S.cosy_cli_profile() == "modern", S.cosy_cli_profile())


# ================================================================ 2) Context-limit fault classification
print("[2] Context-limit (prompt_too_long) deterministic fault classification")
_CTX_BODIES = (
    '{"code":"provider_error","message":"Input exceeds the context window of this model"}',
    '{"type":"provider_error","message":"input exceeds the model\'s context limit (200000)"}',
    '{"error":{"code":"context_length_exceeded","message":"maximum context length reached"}}',
    '{"code":"context_window_exceeded","message":"prompt is too long: 215000 tokens"}',
    '{"code":"model_context_window_exceeded","message":"Prompt exceeds max length"}',
    '{"message":"Range of input length should be [1, 131072]"}',
    '{"message":"Request payload size exceeds model limit: too many tokens"}',
)
for _code in (400, 413, 418, 422):
    for _body in _CTX_BODIES:
        check("HTTP %d context-limit recognized as deterministic request fault" % _code,
              P._is_context_limit_fault(_code, _body)
              and P._is_request_fault(_code, _body)
              and not P._is_transient_upstream(_code, _body),
              (_code, _body))

_f_msg, _f_kind = P.friendly_upstream_error(400, _CTX_BODIES[0])
check("friendly_upstream_error classifies context-limit as context_length_exceeded without transient wording",
      _f_kind == "context_length_exceeded"
      and "上下文" in _f_msg
      and "Input exceeds the context window" in _f_msg
      and "瞬时故障" not in _f_msg,
      (_f_kind, _f_msg))

# Negative guards: auth / quota / rate-limit / 5xx / generic transient provider_error must NOT match
for _bad_code, _bad_body in (
    (401, '{"message":"input exceeds the context window"}'),
    (403, '{"code":"112","message":"quota limit reached: input exceeds the context window"}'),
    (429, '{"message":"too many tokens per minute rate limit"}'),
    (500, '{"message":"input exceeds the context window"}'),
    (503, '{"message":"context_length_exceeded"}'),
    (400, '{"code":"provider_error","message":"upstream timeout"}'),
    (418, '{"code":"provider_error","message":"Error in upstream response"}'),
):
    check("negative guard: (%d, %s) not misclassified as context-limit" % (_bad_code, _bad_body[:40]),
          not P._is_context_limit_fault(_bad_code, _bad_body))
check("generic 418 provider_error remains transient",
      P._is_transient_upstream(418, '{"code":"provider_error","message":"Error in upstream response"}'))

# End-to-end open_upstream(): zero retries, zero sleep, zero rotation, zero cooldown, zero unbind
_ctx_payload = {
    "model": "Qwen3.8-Flash",
    "messages": [{"role": "user", "content": "oversized prompt"}],
}
_ctx_detail = '{"code":"provider_error","message":"input exceeds the model\'s context limit"}'
with tempfile.TemporaryDirectory(prefix="q107-ctx-") as _dir:
    _pool = A.AccountPool(_dir, log=lambda *a, **k: None)
    for _i in range(2):
        _acc = A.Account({"uid": "ctx-acc-%d" % _i, "realm": "cn", "accessToken": "tok-%d" % _i})
        _acc.enabled, _acc.expires_at = True, 0
        _pool.accounts.append(_acc)

    def _fail_ctx(request, **kwargs):
        raise urllib.error.HTTPError(
            request.full_url, 400, "Bad Request", {}, io.BytesIO(_ctx_detail.encode("utf-8"))
        )

    _sess = types.SimpleNamespace(headers=lambda *a, **k: {})
    with mock.patch.multiple(P, POOL=_pool, ACCOUNTS_DIR=_dir,
                             SESSIONS=types.SimpleNamespace(get=lambda a: _sess)), \
         mock.patch.object(P, "validate_public_http_url", side_effect=lambda x: x), \
         mock.patch.object(P.urllib.request, "urlopen", side_effect=_fail_ctx) as _req_mock, \
         mock.patch.object(P.time, "sleep") as _sleep_mock, \
         mock.patch.object(_pool.affinity, "unbind") as _unbind_mock:
        _caught = None
        try:
            P.open_upstream(_ctx_payload, session_key="win-ctx", target_realm="cn")
        except urllib.error.HTTPError as _exc:
            _caught = _exc
        check("open_upstream raises original HTTP 400 on context-limit",
              _caught is not None and _caught.code == 400
              and "context limit" in getattr(_caught, "qoder_detail", ""),
              _caught)
        check("open_upstream performs single attempt with no sleep, rotation, or affinity unbind",
              _req_mock.call_count == 1 and not _sleep_mock.called and not _unbind_mock.called,
              (_req_mock.call_count, _sleep_mock.called, _unbind_mock.called))
    check("all accounts stay healthy with zero cooldown",
          all(not a.last_error and a.cooldown_until == 0 for a in _pool.accounts))

# SSE envelope 400/418 context-limit: no reopen, no account cooldown, no affinity unbind
for _st in (400, 418):
    _wire = io.BytesIO(("data: " + json.dumps({"statusCodeValue": _st, "body": _ctx_detail}) + "\n\n").encode())
    try:
        list(P.iter_inner_sse(_wire))
        check("SSE %d context-limit must raise UpstreamStatus" % _st, False)
    except P.UpstreamStatus as _exc:
        _acc_m = mock.Mock()
        with mock.patch.object(P, "POOL", mock.Mock()) as _pm:
            P._handle_envelope_account_cooldown(_acc_m, _exc, "test-model", "win-ctx")
            check("SSE %d context-limit neither cools account nor unbinds affinity" % _st,
                  not _acc_m.note_error.called and not _pm.affinity.unbind.called)
        check("SSE %d context-limit does not reopen before output" % _st,
              not P.should_retry_envelope(_exc, False, 0))


# ================================================================ 3) max_output_limit byok_enterprise boundary
print("[3] max_output_limit & model_entry: catalog max_output_tokens scoped to byok_enterprise")
_orig_usage = P.USAGE_DIR
with tempfile.TemporaryDirectory(prefix="q107-maxout-") as _utmp:
    P.USAGE_DIR = _utmp
    P._MAX_OUT_LIMITS.clear()
    try:
        _sys_meta = {"key": "qmodel_test", "display_name": "System Model", "max_output_tokens": 32000}
        _chat_meta = {"key": "qmodel_chat", "display_name": "Chat Model",
                      "server_scene": "chat", "max_output_tokens": 32000}
        _byok_meta = {"key": "ent_byok_1", "display_name": "Enterprise BYOK",
                      "server_scene": "byok_enterprise", "max_output_tokens": 16384}
        _byok_camel = {"key": "ent_byok_2", "display_name": "Enterprise BYOK Camel",
                       "serverScene": "byok_enterprise", "maxOutputTokens": 24576}

        check("_catalog_max_output_tokens ignores system/chat models and honors byok_enterprise",
              P._catalog_max_output_tokens(_sys_meta) is None
              and P._catalog_max_output_tokens(_chat_meta) is None
              and P._catalog_max_output_tokens(_byok_meta) == 16384
              and P._catalog_max_output_tokens(_byok_camel) == 24576)

        with mock.patch.object(P, "catalog_meta_for", return_value=_sys_meta):
            check("system model with catalog max_output_tokens=32000 does not clamp 65536",
                  P.max_output_limit("qmodel_test", "intl") is None
                  and P.clamp_max_tokens(65536, "qmodel_test", "intl") == (65536, False))
            _me_sys = P.model_entry("qmodel_test", _sys_meta, realm="intl")
            check("system model_entry omits unlearned catalog max_output_tokens",
                  "max_output_tokens" not in _me_sys and "max_completion_tokens" not in _me_sys,
                  _me_sys)

        with mock.patch.object(P, "catalog_meta_for", return_value=_byok_meta):
            check("byok_enterprise model honors catalog max_output_tokens=16384 in clamp_max_tokens",
                  P.max_output_limit("ent_byok_1", "intl") == 16384
                  and P.clamp_max_tokens(65536, "ent_byok_1", "intl") == (16384, True))
            _me_byok = P.model_entry("ent_byok_1", _byok_meta, realm="intl")
            check("byok_enterprise model_entry exposes catalog max_output_tokens",
                  _me_byok.get("max_output_tokens") == 16384
                  and _me_byok.get("max_completion_tokens") == 16384,
                  _me_byok)

        # Learned runtime limit still governs system models and overrides BYOK catalog fallback
        P.learn_max_output_limit('Range of max_tokens should be [1, 65536]', "qmodel_test", "intl")
        with mock.patch.object(P, "catalog_meta_for", return_value=_sys_meta):
            check("learned runtime limit still clamps system model and populates model_entry",
                  P.max_output_limit("qmodel_test", "intl") == 65536
                  and P.clamp_max_tokens(128000, "qmodel_test", "intl") == (65536, True)
                  and P.model_entry("qmodel_test", _sys_meta, realm="intl").get("max_output_tokens") == 65536)
    finally:
        P._MAX_OUT_LIMITS.clear()
        P.USAGE_DIR = _orig_usage

finish()
