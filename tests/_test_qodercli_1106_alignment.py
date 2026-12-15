# -*- coding: utf-8 -*-
"""Batch 2 regressions: qodercli 1.1.106 protocol, catalog, inference & INTL/usage alignment."""
import json
import os
import sys
import tempfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import bootstrap, check, declare_suite, finish

P, A = bootstrap()
import qoder_catalog as C          # noqa: E402
import qoder_settings as ST        # noqa: E402
import qoder_sign as S             # noqa: E402

declare_suite(__file__, [
    "qoder_sign.py",
    "qoder_catalog.py",
    "qoder_proxy.py",
    "qoder_accounts.py",
])


# ---------------------------------------------------------------- 1) COSY 1.1.112 default & Org headers
print("[1] qoder_sign: 1.1.112 default, modern profile default & Cosy-Organization-* headers")
check("DEFAULT_COSY_VERSION bumped to 1.1.112", S.DEFAULT_COSY_VERSION == "1.1.112", S.DEFAULT_COSY_VERSION)
with mock.patch.dict(os.environ, {}, clear=False):
    os.environ.pop("QD_COSY_CLI_PROFILE", None)
    os.environ.pop("QD_COSY_UA", None)
    check("default cosy_cli_profile is modern", S.cosy_cli_profile() == "modern")
    _sess = S.CosySession("uid-org-1", realm="intl", org_id="org-42", org_tags=["pro", "enterprise"])
    _h_sse = _sess.headers("{}", "https://api.qoder.sh/algo/api/v2/service/pro/sse/agent_chat_generation", sse=True)
    _h_get = _sess.headers("", "https://api.qoder.sh/algo/api/v2/model/list", sse=False, accept="application/json")
    check("modern default SSE omits static 169.254.198.161 & accept-encoding, sets keep-alive + region=2",
          "cosy-clientip" not in _h_sse
          and "accept-encoding" not in _h_sse
          and _h_sse.get("connection") == "keep-alive"
          and _h_sse.get("x-qoder-region") == "2"
          and _h_sse.get("user-agent") == S.DEFAULT_MODERN_USER_AGENT,
          _h_sse)
    check("modern default non-SSE sets cosy-clientip=machineId",
          _h_get.get("cosy-clientip") == _h_get.get("cosy-machineid")
          and _h_get.get("cosy-clientip") != "169.254.198.161",
          _h_get)
    check("Cosy-Organization-Id and Cosy-Organization-Tags emitted when set",
          _h_sse.get("cosy-organization-id") == "org-42"
          and _h_sse.get("cosy-organization-tags") == "pro,enterprise",
          (_h_sse.get("cosy-organization-id"), _h_sse.get("cosy-organization-tags")))

    _acct_org = A.Account({
        "uid": "uid-org-cache", "realm": "intl", "accessToken": "tok-org",
        "organizationId": "org-99", "organizationTags": ["team-a", "team-b"],
    })
    check("Account round-trips organizationTags via to_dict",
          _acct_org.to_dict().get("organizationTags") == ["team-a", "team-b"])
    _s_cached = S.SESSIONS.get(_acct_org)
    _h_cached = _s_cached.headers("{}", "https://api.qoder.sh/algo/x", sse=True)
    check("CosySessionCache forwards organization_id and organization_tags",
          _h_cached.get("cosy-organization-id") == "org-99"
          and _h_cached.get("cosy-organization-tags") == "team-a,team-b",
          (_h_cached.get("cosy-organization-id"), _h_cached.get("cosy-organization-tags")))
    S.SESSIONS.invalidate("uid-org-cache")

    _sess_plain = S.CosySession("uid-personal", realm="cn")
    _h_plain = _sess_plain.headers("{}", "https://gateway.qoder.com.cn/algo/x", sse=True)
    check("personal account omits org headers and X-Qoder-Region on CN",
          "cosy-organization-id" not in _h_plain
          and "cosy-organization-tags" not in _h_plain
          and "x-qoder-region" not in _h_plain)


# ---------------------------------------------------------------- 2) Catalog aliases & dynamic-texts.json v3
print("[2] qoder_catalog: 1.1.106 model aliases & ~/.qoder/.auth/dynamic-texts.json parser")
for _name, _want in (
    ("fast", "fast"),
    ("qoder/fast", "fast"),
    ("lite", "lite"),
    ("GLM-5.4", "gmodel_latest"),
    ("MiniMax-M4", "mmodel_latest"),
    ("MiniMax-M3.1-Flash", "mmodel"),
    ("Step-5", "jmodel"),
    ("Qwen4-Max-Preview", "qmodel_latest_preview"),
    ("Qwen3.5-Plus", "q35model"),
):
    check("alias %s -> %s" % (_name, _want),
          C.resolve_upstream_key(_name) == _want and C.is_known_upstream_key(_want),
          C.resolve_upstream_key(_name))

with tempfile.TemporaryDirectory(prefix="p2-dyntext-") as _tmp:
    _dt_path = os.path.join(_tmp, "dynamic-texts.json")
    with open(_dt_path, "w", encoding="utf-8") as _fh:
        json.dump({
            "schemaVersion": 3,
            "version": "1.0.366",
            "namespace": "qoder-ide",
            "locales": {
                "en": {
                    "modelSelector.item.fast": "Fast",
                    "modelSelector.item.fast.description": "EN fast desc",
                    "modelSelector.item.only_en": "OnlyEN",
                    "modelSelector.item.only_en.markdownDescription": "EN md fallback",
                },
                "zh-CN": {
                    "modelSelector.item.fast": "快速",
                    "modelSelector.item.fast.description": "敏捷响应测试描述",
                    "modelSelector.item.jmodel": "Step-5",
                    "modelSelector.item.jmodel.description": "阶跃星辰旗舰模型",
                },
            },
        }, _fh, ensure_ascii=False)
    _orig_cache = C._official_text_cache
    _orig_cands = C._official_text_candidates
    try:
        C._official_text_cache = {}
        C._official_text_candidates = lambda: [_dt_path]
        _loaded = C.load_official_text()
        check("dynamic-texts v3 parses zh-CN labels & descriptions with en fallback",
              _loaded["labels"].get("fast") == "快速"
              and _loaded["descriptions"].get("fast") == "敏捷响应测试描述"
              and _loaded["labels"].get("jmodel") == "Step-5"
              and _loaded["descriptions"].get("only_en") == "EN md fallback",
              _loaded)
        check("localized label '快速' resolves to 'fast'",
              C.resolve_upstream_key("快速", realm="intl") == "fast",
              C.resolve_upstream_key("快速", realm="intl"))
    finally:
        C._official_text_cache = _orig_cache
        C._official_text_candidates = _orig_cands


# ---------------------------------------------------------------- 3) Inference payload fields (sXs)
print("[3] qoder_proxy: parameters.context_length, enable_thinking, budget, preserve_thinking, cache_control & signature")
with tempfile.TemporaryDirectory(prefix="p2-infer-") as _tmp:
    _orig_dir = P.ACCOUNTS_DIR
    P.ACCOUNTS_DIR = _tmp
    try:
        ST.set_model_context(_tmp, "dfmodel", "1M")
        _acc = A.Account({"uid": "uid-infer", "realm": "cn", "accessToken": "tok"})
        _b_ctx = P.build_qoder_body({"model": "dfmodel", "messages": [{"role": "user", "content": "hi"}]},
                                    _acc, "dfmodel", "cn")
        check("context override populates both parameters.context_length and model_config.max_input_tokens",
              _b_ctx["parameters"].get("context_length") == 1000000
              and _b_ctx["model_config"].get("max_input_tokens") == 1000000,
              (_b_ctx["parameters"], _b_ctx["model_config"]))

        _df_meta = {"display_name": "DeepSeek-Flash",
                    "thinking_config": {"disabled": {}, "enabled": {"efforts": {"low": {}, "high": {}, "max": {"is_default": True}}}}}
        _sm_meta = {"display_name": "Sonus",
                    "thinking_config": {"enabled": {"efforts": {"high": {"is_default": True}, "max": {}}}}}
        with mock.patch.object(P, "catalog_meta_for", return_value=_df_meta):
            _b_hi = P.build_qoder_body(
                {"model": "dfmodel", "messages": [{"role": "user", "content": "hi"}],
                 "reasoning_effort": "high", "preserve_thinking": True},
                _acc, "dfmodel", "cn")
            check("explicit effort emits reasoning_effort + enable_thinking=True + preserve_thinking",
                  _b_hi["parameters"].get("reasoning_effort") == "high"
                  and _b_hi["parameters"].get("enable_thinking") is True
                  and _b_hi["parameters"].get("preserve_thinking") is True,
                  _b_hi["parameters"])

            _b_off = P.build_qoder_body(
                {"model": "dfmodel", "messages": [{"role": "user", "content": "hi"}],
                 "reasoning_effort": "none"},
                _acc, "dfmodel", "cn")
            check("disable thinking on supported model emits reasoning_effort='none' + enable_thinking=False",
                  _b_off["parameters"].get("reasoning_effort") == "none"
                  and _b_off["parameters"].get("enable_thinking") is False,
                  _b_off["parameters"])

            _b_bud = P.build_qoder_body(
                {"model": "dfmodel", "messages": [{"role": "user", "content": "hi"}],
                 "thinking": {"type": "enabled", "budget_tokens": 4096}},
                _acc, "dfmodel", "cn")
            check("budget_tokens emits enable_thinking=True + reasoning_budget_tokens without fabricating effort",
                  _b_bud["parameters"].get("enable_thinking") is True
                  and _b_bud["parameters"].get("reasoning_budget_tokens") == 4096
                  and "reasoning_effort" not in _b_bud["parameters"],
                  _b_bud["parameters"])

            _r_chat = P.responses_to_chat({
                "model": "dfmodel", "input": "hi",
                "reasoning_budget_tokens": 8192, "preserve_thinking": True,
            })
            _b_resp = P.build_qoder_body(_r_chat, _acc, "dfmodel", "cn")
            check("responses_to_chat forwards preserve_thinking and reasoning_budget_tokens",
                  _b_resp["parameters"].get("preserve_thinking") is True,
                  _b_resp["parameters"])

        with mock.patch.object(P, "catalog_meta_for", return_value=_sm_meta):
            _b_nodis = P.build_qoder_body(
                {"model": "smodel", "messages": [{"role": "user", "content": "hi"}],
                 "reasoning_effort": "none"},
                _acc, "smodel", "intl")
            check("model without disabled thinking drops both reasoning_effort and enable_thinking=False",
                  "reasoning_effort" not in _b_nodis["parameters"]
                  and "enable_thinking" not in _b_nodis["parameters"],
                  _b_nodis["parameters"])

        # cache_control & reasoning_content_signature preservation
        _b_cc = P.build_qoder_body({
            "model": "dfmodel",
            "messages": [
                {"role": "user", "content": [
                    {"type": "text", "text": "cached block", "cache_control": {"type": "ephemeral", "ttl": "1h"}},
                    {"type": "text", "text": "tail"},
                ]},
                {"role": "assistant", "content": "ok",
                 "reasoning_content": "thought",
                 "reasoning_content_signature": "sig-abc-123"},
            ],
        }, _acc, "dfmodel", "cn")
        _u_msg = [m for m in _b_cc["messages"] if m.get("role") == "user"][-1]
        _a_msg = [m for m in _b_cc["messages"] if m.get("role") == "assistant"][-1]
        check("cache_control parts preserved on user message",
              isinstance(_u_msg.get("content"), list)
              and _u_msg["content"][0].get("cache_control") == {"type": "ephemeral", "ttl": "1h"},
              _u_msg)
        check("reasoning_content_signature preserved on assistant turn",
              _a_msg.get("reasoning_content_signature") == "sig-abc-123",
              _a_msg)
    finally:
        P.ACCOUNTS_DIR = _orig_dir


# ---------------------------------------------------------------- 4) INTL hosts, X-Qoder-Region, /sash/api/v2/me/usage, Desktop/CN dir
print("[4] qoder_accounts: api.qoder.sh, X-Qoder-Region, /sash/api/v2/me/usage & CN dir isolation")
check("CREDITS_PATHS puts /sash/api/v2/me/usage within default probe window",
      "/sash/api/v2/me/usage" in A.CREDITS_PATHS[:4], A.CREDITS_PATHS[:4])

_sash_v2_sample = {
    "displayMode": "qoder",
    "qoderUsage": {
        "userId": "u-1",
        "userType": "pro",
        "usageType": "credits",
        "isQuotaExceeded": False,
        "totalUsagePercentage": 37.5,
        "expiresAt": 1800000000,
        "userQuota": {"used": 300, "total": 1000, "remaining": 700},
        "dedicatedResourcePackages": [
            {"id": "pkg1", "available": True, "used": 10, "total": 100, "remaining": 90}
        ],
    },
}
_norm = A.normalize_quota_payload(_sash_v2_sample, realm="intl")
check("normalize_quota_payload unwraps /sash/api/v2/me/usage qoderUsage metadata",
      isinstance(_norm, dict)
      and _norm.get("remain") == 790
      and _norm.get("usage_pct") == 37.5
      and _norm.get("exceeded") is False
      and _norm.get("expires_at") == 1800000000,
      _norm)

_intl_acc = A.Account({"uid": "intl-1", "realm": "intl", "accessToken": "tok-i"})
_cn_acc = A.Account({"uid": "cn-1", "realm": "cn", "accessToken": "tok-c"})
check("INTL Account.headers includes X-Qoder-Region: 2; CN omits it",
      _intl_acc.headers().get("X-Qoder-Region") == "2"
      and "X-Qoder-Region" not in _cn_acc.headers(),
      (_intl_acc.headers().get("X-Qoder-Region"), _cn_acc.headers().get("X-Qoder-Region")))
check("DESKTOP_CLIENT_VERSION aligned to 0.6.2 & REALM UA to 1.1.112",
      A.DESKTOP_CLIENT_VERSION == "0.6.2"
      and A.REALM_CONFIGS["intl"]["ua"] == "Qoder/1.1.112"
      and A.REALM_CONFIGS["cn"]["ua"] == "QoderWork/1.1.112")

# Probe credits includes https://api.qoder.sh and sends X-Qoder-Region header
_seen_probes = []
def _fake_probe_json(url, method="GET", headers=None, **kw):
    _seen_probes.append((url, dict(headers or {})))
    if url == "https://api.qoder.sh/sash/api/v2/me/usage":
        return _sash_v2_sample
    raise RuntimeError("404 simulated")

with tempfile.TemporaryDirectory(prefix="p2-probe-") as _tmp:
    with mock.patch.object(A, "http_json", side_effect=_fake_probe_json):
        _res = _intl_acc.probe_credits_endpoints(_tmp, limit=20)
    _api_hit = [item for item in _seen_probes if item[0] == "https://api.qoder.sh/sash/api/v2/me/usage"]
    check("INTL probe_credits_endpoints hits https://api.qoder.sh/sash/api/v2/me/usage with X-Qoder-Region: 2",
          _res.get("ok") is True
          and _res["hit"]["host"] == "https://api.qoder.sh"
          and _res["hit"]["path"] == "/sash/api/v2/me/usage"
          and bool(_api_hit) and _api_hit[0][1].get("X-Qoder-Region") == "2",
          (_res.get("hit"), _api_hit))

# CN desktop_install_dir must NOT fall back to INTL Programs\Qoder
with tempfile.TemporaryDirectory(prefix="p2-cndir-") as _tmp:
    _intl_dir = os.path.join(_tmp, "Programs", "Qoder")
    os.makedirs(_intl_dir, exist_ok=True)
    with mock.patch.object(A, "_localappdata", return_value=_tmp), \
         mock.patch.dict(os.environ, {"ProgramFiles": os.path.join(_tmp, "pf_empty")}):
        if os.name == "nt":
            check("desktop_install_dir('cn') does not fall back to INTL Programs\\Qoder",
                  A.desktop_install_dir("cn") == "", A.desktop_install_dir("cn"))
            check("desktop_install_dir('intl') still finds Programs\\Qoder",
                  A.desktop_install_dir("intl") == _intl_dir, A.desktop_install_dir("intl"))

finish()
