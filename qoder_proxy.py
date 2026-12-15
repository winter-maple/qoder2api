#!/usr/bin/env python3
"""Qoder -> OpenAI-compatible reverse proxy (CN + Intl dual realm).

把 Qoder 国内版 (qoder.com.cn) 与国际版 (qoder.com) 的原生服务封装为标准
OpenAI 兼容接口。上游链路：

    客户端 OpenAI 请求
      -> build_qoder_body()      (官方 baseprompt 模板 + 会话压平)
      -> qoder_encode()          (Qoder 自定义 Base64 变体)
      -> COSY 签名               (RSA 包裹 AES 会话密钥 + MD5 请求签名)
      -> POST {gateway}/algo/api/v2/service/pro/sse/agent_chat_generation
      -> SSE 信封解包            ({"headers","body","statusCodeValue"} 嵌套帧)
      -> 标准 OpenAI SSE / chat.completion 回给客户端

暴露：
    GET  /v1/models
    POST /v1/chat/completions     (stream=true / false)
    POST /v1/responses            (Responses API 双向转换)
    GET  /health
    以及看板全套管理接口 (accounts / usage / tasks / scheduler / settings / logs)

核心链路仅使用 Python 标准库；可选 Pillow 提供图片预处理（官方镜像内置）。

    python qoder_proxy.py                    # bind 127.0.0.1:8790
    python qoder_proxy.py --port 9000
    python qoder_proxy.py --api-key sk-local  # require a bearer token
"""
import argparse
import getpass
import copy
import atexit
import hashlib
from collections import deque, OrderedDict
import re
import json
import os
MAX_PAYLOAD_BYTES = int(os.environ.get("QD_MAX_PAYLOAD_BYTES", 50 * 1024 * 1024))  # 50MB limit
import ipaddress
import socket
import signal
import ssl
import sys
# Prevent __main__ double-import split-brain when launched via `python qoder_proxy.py`
# (otherwise `import qoder_proxy` in submodules loads a duplicate module with its own
# LOG_BUFFER / _usage / _ACTIVE_SERVER).
if __name__ == "__main__":
    sys.modules.setdefault("qoder_proxy", sys.modules[__name__])
import tempfile
import threading
import fnmatch
import time
import urllib.error
import urllib.parse
import urllib.request
import random
import uuid

import qoder_accounts
import qoder_activity
import qoder_anthropic
import qoder_anthropic_web

# issue #116：把宿主日志注入 anthropic 模块（它自己只 import 标准库）
import qoder_catalog
import qoder_fingerprint
import qoder_http_pool
import qoder_keepalive
import qoder_images
import qoder_cache
import qoder_identity_guard
import qoder_routing
import qoder_admin
import qoder_logpaths
import qoder_net_policy
import qoder_pricing
import qoder_settings
import qoder_session_cache
import qoder_sign
import qoder_traffic_guard
import qoder_updater
import qoder_webhooks
import qoder_webtools
import qoder_web_response
import qoder_wb_compat
from qoder_sign import qoder_encode, SESSIONS
from qoder_accounts import (get_realm_config, gateway_candidates,
                            local_vm_status)
from pathlib import Path

_ORIG_URLOPEN = urllib.request.urlopen

VERSION = "1.1.16"

CURRENT_REALM = os.environ.get("QD_PROXY_DEFAULT_REALM", "cn")


_FAKEIP_NETS = qoder_net_policy.FAKEIP_NETS
_FAKEIP_V4_TRANSLATED = qoder_net_policy.FAKEIP_V4_TRANSLATED
_is_fake_ip = qoder_net_policy.is_fake_ip
_host_boundary_violation = qoder_net_policy.host_boundary_violation

_DNS_PUBLIC_CACHE = {}
_DNS_PUBLIC_CACHE_LOCK = threading.Lock()
try:
    _HOST_DNS_TIMEOUT = max(0.0, float(os.environ.get("QD_HOST_DNS_TIMEOUT") or 2.0))
except (TypeError, ValueError):
    _HOST_DNS_TIMEOUT = 2.0

# 双区自动路由（#26 步1/步2）：默认开启。显式指定永远优先。
AUTO_REALM_ENABLED = os.environ.get("QD_AUTO_REALM", "1").lower() not in (
    "0", "false", "no", "off")

# 区域特供独占模型表（源自官方 catalog 快照差集）。
INTL_EXCLUSIVE_PREFIXES = getattr(qoder_catalog, "INTL_EXCLUSIVE_PREFIXES", ())
CN_EXCLUSIVE_PREFIXES = getattr(qoder_catalog, "CN_EXCLUSIVE_PREFIXES", ())
INTL_EXCLUSIVE = getattr(qoder_catalog, "INTL_EXCLUSIVE", set())
CN_EXCLUSIVE = getattr(qoder_catalog, "CN_EXCLUSIVE", set())

# Runtime facade, realm persistence & settings views live in qoder_runtime.py.
from qoder_runtime import (  # noqa: E402,F401
    GatewayRuntime,
    get_runtime,
    configured_keys,
    auth_required,
    identify_key,
    _realm_state_path,
    load_persisted_realm,
    save_persisted_realm,
    _refreshable_accounts,
    account_views,
    _CREDITS_SUMMARY_NOTE,
    credits_summary,
    free_model_names,
    runtime_settings_view,
    current_account,
)

# Model gates, SSRF/DNS validation, CORS/CSRF, login rate limit & prefix affinity live in qoder_http_security.py.
from qoder_http_security import (  # noqa: E402,F401
    _model_entry_names,
    _model_names_for_gate,
    is_model_banned,
    banned_model_message,
    key_model_message,
    _ORIG_GETADDRINFO,
    _OFFICIAL_QODER_HOSTS,
    _DNS_PUBLIC_CACHE_TTL,
    _DNS_INFLIGHT,
    _DNS_INFLIGHT_LOCK,
    _DNS_RESOLVE_TIMEOUT_LOCAL,
    _dns_resolve_timeout,
    _invalidate_dns_public_cache,
    _resolve_host_addrs,
    validate_public_http_url,
    detect_model_realm,
    auto_realm_reason,
    fallback_realm_by_accounts,
    exclusive_realm,
    CORS_PATH_PREFIXES,
    MANAGEMENT_PATH_PREFIXES,
    cors_origin_allowed,
    _normalize_origin,
    _is_loopback_origin,
    cors_allowed_origin,
    _same_origin_request_ok,
    _prune_login_attempts,
    _reserve_login_slot,
    _finish_login_slot,
    prefix_session_cache,
    assign_prefix_session,
    derive_affinity_key,
    _anthropic_sys_src,
    prompt_fingerprint,
)

_ORIG_VALIDATE_PUBLIC_URL = validate_public_http_url


from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs


# Process/server lifecycle, log ring buffer, update/shutdown & CLI live in qoder_cli.py.
from qoder_cli import (  # noqa: E402,F401
    IS_WINDOWS,
    START_SCRIPT,
    FIREWALL_SCRIPT,
    install_console_close_handler,
    port_owner_hint,
    _ExclusiveHTTPServer,
    _register_pid_file,
    serve_http_server,
    add_log_entry,
    log,
    get_logs,
    clear_logs,
    _sanitize_restart_argv,
    _update_allow_remote,
    _is_loopback,
    _before_forced_exit,
    _shutdown_allow_remote,
    shutdown_plan_info,
    schedule_shutdown,
    update_plan_info,
    apply_update_now,
    _pid_alive,
    classify_existing_instance,
    version_tuple,
    check_for_update,
    local_ip_addresses,
    acc_realm,
    open_upstream_for_ready_account,
    _keepalive_send,
    _write_local_account_backup,
    main,
)


CHAT_PATH = ("/algo/api/v2/service/pro/sse/agent_chat_generation"
             "?FetchKeys=llm_model_result&AgentId=agent_common&Encode=1")
MODELS_PATH = "/algo/api/v2/model/list?Encode=1"

# 官方 baseprompt 模板（与桌面端一致的请求体骨架）
BASEPROMPT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "baseprompt.json")
try:
    with open(BASEPROMPT_PATH, encoding="utf-8") as _bp_fh:
        BASEPROMPT = json.load(_bp_fh)
except Exception:
    BASEPROMPT = {}

NOISE_KEYS = ("extra_fields", "refusal", "reasoning_content")

# DeepSeek 上游 model key（官方目录：dmodel=DeepSeek-V4-Pro / dfmodel=DeepSeek-Flash）。
# 这族模型的多轮一致性与 reasoning_content 强相关，见 is_deepseek_model。
DEEPSEEK_MODEL_KEYS = ("dmodel", "dfmodel")


class BodyTooLarge(Exception):
    """Raised when a request body exceeds the configured cap."""

    def __init__(self, length):
        super(BodyTooLarge, self).__init__(length)
        self.length = length


class BadJSON(Exception):
    """Raised when a request body is present but not a JSON object."""

# UpstreamStatus, _new_id, strip_data_prefix, RECOVERY_STATS and tool-call recovery
# helpers live in qoder_tool_recovery.py and are re-exported below for compatibility.
from qoder_tool_recovery import (  # noqa: E402,F401
    RECOVERY_STATS,
    UpstreamStatus,
    _new_id,
    strip_data_prefix,
    TAG_START,
    DSML_CALLS_RE,
    DSML_INVOKE_RE,
    DSML_PARAM_RE,
    parse_dsml_tool_calls,
    LEAK_MARKER,
    LEAK_MARKER_ALT,
    _LEAK_MARKER_RE,
    _MARKER_CORE,
    _MARKER_OPEN_RE,
    _MARKER_OPEN_CANON,
    _marker_key,
    _marker_prefix_ok,
    _last_marker_span,
    _normalize_leak_marker,
    _DSML_CLOSE_TAG_RE,
    _strip_dsml_close_tail,
    _dsml_tail_holdable,
    BAD_ARGS_NOTICE,
    BAD_ARGS_ERROR_DETAIL,
    _LEAK_WARN_LOCK,
    _LEAK_WARN_STATE,
    _LEAK_WARN_INTERVAL,
    _log_unrecovered_leak,
    EMPTY_ECHO_ERROR_DETAIL,
    _echo_names_declared,
    _marker_only_echo,
    _leak_residue_present,
    _LEAK_STRUCT_RE,
    _LEAK_TAG_RE,
    _DSML_TOKEN_RE,
    _dsml_residue_present,
    _FENCE_RE,
    _outside_fences,
    _residue_text_only,
    _leak_garbage_only,
    _echo_names_all_undeclared,
    InvalidToolArguments,
    EmptyToolEcho,
    _JSON_FENCE,
    _strip_json_fence,
    _echo_with_bad_args,
    TOOL_RESULT_MARKER,
    TOOL_RESULT_CLOSE,
    _MARKER_HOLD_WINDOW,
    _HOLD_MAX_CHARS,
    _HOLD_MAX_FRAMES,
    _ECHO_LOOSE_RE,
    _repair_json_quotes,
    _repair_args_json,
    _salvage_echo_array,
    TOOL_CALL_OPEN,
    _CALL_TAG_OPEN_RE,
    _CALL_TAG_OPEN_ATTR_RE,
    _CALL_TAG_CLOSE_RE,
    _CALL_TAG_ATTR_NAME_RE,
    _CALL_TAG_NAME_RE,
    _CALL_TAG_LEAD_RE,
    _escape_unescaped_quotes,
    _loads_lenient,
    _make_tool_call,
    _parse_one_call_tag,
    parse_tool_call_tags,
    parse_leaked_tool_calls,
    _leak_body_offset,
    _leak_prefix_hold,
    _tool_names_from_payload,
    _json_array_prefix_ok,
    _find_marker_split,
    _marker_starts_at,
    _tool_tag_candidate,
    _still_leak_candidate,
    _leaked_partial_droppable,
    _tool_echo_head,
    _tool_echo_droppable,
    _tool_echo_prefix_hold,
    _echo_hold_candidate,
    _carry_delta,
    _content_chunk,
    _leak_chunk_frame,
    _frame_without_content,
    _sse_normalize_tool_call_indices,
    _sse_fill_tool_call_ids,
    _recover_leaked_tool_calls_inner,
    _dsml_tail_hold,
    _chunk_with_content,
    _sse_recover_dsml,
    _sse_guard_truncated_tool_args,
    _finish_only_frame,
    _sse_guard_nameless_tool_calls,
    _tool_tag_tail_hold,
    _strip_content_for_finish,
    _strip_content_and_finish,
    _sse_recover_tool_tags,
    _NAMED_TOOL_ECHO_RE,
    _raise_unstructured_tool_echo,
    _sse_guard_unstructured_tool_echo,
    _sse_guard_empty_tool_turn,
    recover_leaked_tool_calls,
)

_lock = threading.Lock()
_login_lock = threading.Lock()
_login_attempts = {}  # ip -> list of timestamp
_login_in_flight = {}  # ip -> count of concurrent PBKDF2 checks in flight
_LOGIN_GLOBAL_MAX_IN_FLIGHT = 16


_models_cache = {"intl": {"at": 0.0, "data": None}, "cn": {"at": 0.0, "data": None}}

# Usage accounting: every upstream response carries a usage block, and the
# proxy also records one JSONL line per request.
LOG_DIR = qoder_logpaths.resolve_log_root(os.path.dirname(os.path.abspath(__file__)))
USAGE_DIR = qoder_logpaths.resolve_usage_dir(os.path.dirname(os.path.abspath(__file__)))
USAGE_LOG = os.path.join(USAGE_DIR, "usage.jsonl")
USAGE_SUMMARY = os.path.join(USAGE_DIR, "usage-summary.json")
USAGE_FIELDS = ("prompt_tokens", "completion_tokens", "reasoning_tokens",
                "cached_tokens", "total_tokens", "credit",
                # issue #22：折扣时段对账要用的原价积分（数值，参与聚合）。
                # billable 是布尔值，**不做聚合**、只写进 JSONL 行（见 _extract_usage）。
                "original_credits")

# Web-panel access control. The panel is gated by its own password (default
# "admin"), independent of the /v1 API key. Sessions are signed tokens whose key
# lives in accounts/settings.json, so a restart no longer forces a re-login.
PANEL = qoder_settings.PanelSessions(lambda: ACCOUNTS_DIR)
API_KEY_FILE_SET = False
NETWORK_AUTH_REQUIRED = False


# Usage accounting, trace extraction, rotation & summary persistence live in qoder_usage_store.py.
from qoder_usage_store import (  # noqa: E402,F401
    _CREDIT_COEF_DEFAULT,
    _empty_stats,
    _extract_usage,
    realm_scope,
    row_matches_realm,
    credit_coefficients,
    split_credit,
    _apply_agent_trace_fields,
    _capture_chat_obj_trace,
    _maybe_rotate_usage_log,
    _mark_usage_summary_dirty,
    _atomic_write_text,
    _bounded_cache_put,
    flush_usage_summary,
    _persist_usage,
    record_usage,
    record_error,
)

_usage = _empty_stats()
_BILLED_WARN_AT = {}

_USAGE_IO_LOCK = threading.Lock()
_USAGE_SUMMARY_LAST_FLUSH = 0.0
_USAGE_SUMMARY_DIRTY = False
_USAGE_SUMMARY_REV = 0
_USAGE_SUMMARY_FLUSHED_REV = 0
try:
    _USAGE_SUMMARY_FLUSH_INTERVAL = max(
        0.0, float(os.environ.get("QD_USAGE_SUMMARY_INTERVAL", "30") or "30"))
except (TypeError, ValueError):
    _USAGE_SUMMARY_FLUSH_INTERVAL = 30.0
try:
    _USAGE_ROTATE_BYTES = max(
        0, int(float(os.environ.get("QD_USAGE_ROTATE_MB", "20") or "20") * 1024 * 1024))
except (TypeError, ValueError):
    _USAGE_ROTATE_BYTES = 20 * 1024 * 1024
try:
    _USAGE_ROTATE_KEEP = max(1, min(36, int(os.environ.get("QD_USAGE_ROTATE_KEEP", "6") or "6")))
except (TypeError, ValueError):
    _USAGE_ROTATE_KEEP = 6

atexit.register(flush_usage_summary)

# Usage log aggregation, time windows and dashboard analytics live in qoder_usage_stats.py.
from qoder_usage_stats import (  # noqa: E402,F401
    _pct,
    _epoch_or_none,
    _local_day_start,
    _local_midnight,
    range_window,
    range_query,
    _row_in_window,
    _perf_cache,
    _perf_lock,
    perf_stats,
    _perf_stats_uncached,
    _snap_cache,
    _snap_lock,
    usage_snapshot,
    _PRICING_LOCK,
    _PRICING_CACHE,
    _PRICING_OVERRIDES,
    _usage_snapshot_uncached,
    _tail_lines,
    count_usage_rows,
    _count_usage_rows_uncached,
    recent_usage,
    usage_by_account,
    _usage_by_account_uncached,
    usage_by_key,
    _usage_by_key_uncached,
    _series_cache,
    _series_lock,
    usage_timeseries,
    _usage_timeseries_uncached,
    DAILY_MAX_DAYS,
    DAILY_GROUPS,
    _daily_cache,
    _daily_lock,
    _iter_usage_rows_since,
    _daily_group_id,
    usage_daily,
    _iter_usage_rows_forward,
    _usage_log_size,
    _usage_log_head_ts,
    _iter_usage_rows_window,
    _usage_daily_uncached,
    _RNG,
    _PROVIDER_RULES,
    provider_of,
    _day_key,
    FULL_PRICE_PROMPT_MIN,
    compute_usage_stats,
    compute_usage_analytics,
    _USAGE_REPORT_CACHE,
    _usage_log_fingerprint,
    cached_usage_report,
)

POOL = None
# issue #43：使用驱动的余额刷新器（main() 里创建；单测/CLI 场景保持 None）
CREDITS_USAGE_REFRESHER = None
SCHEDULER = None
ACCOUNTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "accounts")
REALM_STATE_FILE = os.path.join(ACCOUNTS_DIR, "active_realm.json")


API_KEY = None
SYSTEM_PROMPT = None

# 按解析后的窗口边界分键：(since, until) -> (at, data)。
_byacct_cache = {}
_byacct_lock = threading.Lock()
_bykey_cache = {}
_bykey_lock = threading.Lock()

# 前缀会话亲和配置（实现位于 qoder_http_security.py）
AFFINITY_BY_PREFIX = os.environ.get("QD_AFFINITY_BY_PREFIX", "1").lower() not in (
    "0", "false", "no", "off")
AFFINITY_DEBUG = os.environ.get("QD_AFFINITY_DEBUG", "0").lower() in (
    "1", "true", "yes", "on")
try:
    AFFINITY_MAX_MSGS = int(os.environ.get("QD_AFFINITY_MAX_MSGS", "0") or 0)
except (TypeError, ValueError):
    AFFINITY_MAX_MSGS = 0

_PREFIX_SESSION_CACHE = None
_PREFIX_SESSION_CACHE_CONFIG = None
_PREFIX_SESSION_CACHE_LOCK = threading.Lock()


LOG_BUFFER = deque(maxlen=2000)
_LOG_LOCK = threading.Lock()
_LOG_COUNTER = 0

# issue #116：把宿主日志注入 anthropic 模块（它只 import 标准库，无法反向 import 本模块）
qoder_anthropic._bind_log(log)

# Dynamic COSY model catalog and model resolution live in qoder_models.py.
from qoder_models import (  # noqa: E402,F401
    NON_CHAT_MODELS,
    NON_CHAT_PREFIXES,
    NON_CHAT_SUFFIXES,
    is_chat_model,
    CN_UI_ORDER,
    INTL_UI_ORDER,
    _LIVE_VOLATILE_FIELDS,
    _GENERATION_SPECIFIC_FIELDS,
    merge_catalog,
    LOCAL_CATALOG_VERSIONS,
    local_catalog_files,
    read_local_models,
    _MODELS_DISK_CACHE_TTL,
    _normalize_realm_name,
    _models_cache_path,
    _save_models_cache,
    _load_models_cache,
    _register_live_names,
    _LIVE_NAMES_SYNC_AT,
    _LIVE_NAMES_LOCK,
    _ensure_live_names,
    resolve_model_key,
    _UNKNOWN_MODEL_WARN_AT,
    _UNKNOWN_MODEL_WARN_LOCK,
    unknown_model_policy,
    resolve_request_model,
    _chat_display_model,
    _capture_model_identity,
    _OFFLINE_MODELS_TTL,
    _offline_models_cache,
    _offline_models_memo_get,
    fetch_models,
    fetch_models_merged,
    _realm_enabled_account_count,
    _get_cosy_session,
    read_dynamic_models,
    _parse_hhmm,
    off_peak_active_now,
    model_entry,
)

# Request/response normalization, sanitization and reasoning effort live in qoder_request_norm.py.
from qoder_request_norm import (  # noqa: E402,F401
    normalize_usage_for_client,
    clean_chunk,
    _strip_empty_fc,
    clean_responses_frame,
    normalize_roles,
    SANITIZE_FEATURES,
    SANITIZE_REWRITES,
    SANITIZE_HDR_RE,
    SANITIZE_BARE_HDR_RE,
    SANITIZE_KV_RE,
    has_fingerprint,
    sanitize_text,
    sanitize_content,
    sanitize_tool_calls,
    sanitize_messages,
    EFFORT_RANK,
    _EFFORT_OFF,
    supported_efforts,
    catalog_meta_for,
    default_effort,
    thinking_can_disable,
    normalize_reasoning_effort,
    reasoning_request,
    requested_effort,
    reasoning_extra_params,
    is_deepseek_model,
    is_kimi_model,
    KIMI_TOOL_PROTOCOL_PROMPT,
    _apply_kimi_tool_protocol,
    backfill_reasoning_content,
    TOOLCHOICE_NONE_DROPS_TOOLS,
    normalize_tool_choice,
    normalize_tools,
    translate_max_completion_tokens,
)

# ---------------------------------------------------------------------------
# 一键更新（面板按钮 -> 下载 release -> 校验 -> 备份 -> 替换 -> 自动重启）
# ---------------------------------------------------------------------------
_LAUNCH_ARGV = list(sys.argv)                    # 更新后按原参数重启（原地剔除一次性口令参数）
_LAUNCH_ARGV[:] = _sanitize_restart_argv(_LAUNCH_ARGV)
APP_ROOT = os.path.dirname(os.path.abspath(__file__))
UPDATE_DISABLED = str(os.environ.get("QD_UPDATE_DISABLE") or "").strip().lower() \
    in ("1", "on", "true", "yes", "enable", "enabled")
_UPDATE_LOCK = threading.Lock()

SHUTDOWN_DISABLED = str(os.environ.get("QD_SHUTDOWN_DISABLE") or "").strip().lower() \
    in ("1", "on", "true", "yes", "enable", "enabled")
_ACTIVE_SERVER = None                  # main() 里绑定；plan 用它判断可执行性
_ACTIVE_DROP_PID = None                # main() 里绑定；强制退出/自更新重启前同步清理 PID
_SHUTDOWN_STARTED = False              # 一次进程只关一次（连点/并发去重）
_SHUTDOWN_LOCK = threading.Lock()

# 进程级启动时间：/health 回给外部（issue #89：判断「跑的是不是新版本」）
STARTED_AT = time.time()

# 项目新版本检测（对比 GitHub 最新 release；结果缓存 6 小时）
UPDATE_CHECK_URL = ("https://api.github.com/repos/winter-maple/"
                    "qoder2api/releases/latest")
UPDATE_CHECK_TTL = 6 * 3600
_UPDATE_CACHE_LOCK = threading.Lock()
_update_cache = {"at": 0.0, "data": None}

# Qoder request body construction and tool-history shaping live in qoder_body_builder.py.
from qoder_body_builder import (  # noqa: E402,F401
    MAX_UPSTREAM_BODY_BYTES,
    STRUCTURED_TOOL_HISTORY_WHITELIST,
    TOOL_RESULT_KEEP_DEFAULT,
    _STRUCTURED_LOG_ONCE,
    _TOOL_RESULT_SHRINK_MARGIN,
    _current_turn_start,
    _default_test_model,
    _flatten_content_text,
    _is_complete_json,
    _keep_toplevel_images,
    _quota_hint,
    _shrink_tool_result,
    _structured_mode,
    _structured_realms,
    _tool_ids_ok,
    _tool_result_keep_chars,
    _tool_result_scope,
    build_qoder_body,
    flatten_messages,
    structured_tool_history_enabled,
)


# Upstream error policy, queue/risk/host health, retry and limit caches live in qoder_upstream_policy.py.
from qoder_upstream_policy import (  # noqa: E402,F401
    CHECKIN_MIN_GAP,
    CONVERSATION_SHARE,
    EMPTY_UPSTREAM_STREAM_MESSAGE,
    ERROR_COOLDOWN_WAIT_MAX,
    PayloadTooLarge,
    QUEUE_MAX_ROUNDS,
    QUEUE_MODE,
    QUEUE_MSG_FAIL_ZH,
    QUEUE_MSG_WAIT_ZH,
    QUEUE_WAIT_BUDGET_SECS,
    QUEUE_WAIT_JITTER_SECS,
    QUEUE_WAIT_MAX_SECS,
    RISK_STATS,
    RateLimited,
    TOOL_ECHO_MODE,
    TRANSIENT_HTTP_CODES,
    TRANSIENT_MAX_RETRIES,
    UpstreamQueued,
    _AUTH_LIKE_CODE_RE,
    _BYOK_ENTERPRISE_SCENE,
    _CLIENT_FAULT_MARKERS,
    _CLOCK_SKEW,
    _CLOCK_SKEW_LOCK,
    _CONTENT_POLICY_MARKERS,
    _CONTEXT_LIMIT_MARKERS,
    _CONVERSATIONS,
    _CONV_LOCK,
    _CONV_MAX_ENTRIES,
    _CONV_TTL_SECS,
    _DAILY_CLIENT_HINT,
    _HOST_DEMOTE_GEN,
    _HOST_DEMOTE_MAX_TTL,
    _HOST_DEMOTE_TTL,
    _HOST_DEMOTE_LOCK,
    _HOST_DEMOTE_MAX,
    _HOST_DEMOTE_STREAK,
    _HOST_DEMOTE_UNTIL,
    _HOST_PROBE_INFLIGHT,
    _MAX_OUT_LIMITS,
    _MAX_OUT_LIMITS_LOCK,
    _MAX_OUT_LIMIT_TTL,
    _MAX_TOKENS_RANGE_RE,
    _MODEL_REJECTION_DETAIL,
    _NON_AUTH_ERROR_TYPES,
    _QUALITY_CACHE,
    _QUALITY_LOCK,
    _QUEUED_CLIENT_HINT,
    _QUEUE_OBSERVATIONS,
    _QUEUE_OBSERVATION_GAP,
    _QUEUE_OBSERVATION_LIMIT,
    _QUEUE_OBSERVATION_LOCK,
    _QUEUE_OBSERVATION_TTL,
    _QUOTA_112_COOLDOWN,
    _QUOTA_CLIENT_HINT,
    _REQUEST_FAULT_MARKERS,
    _RISK_LOCK,
    _alt_realm_ready,
    _as_rate_limited_for_queue,
    _catalog_max_output_tokens,
    _client_error_status,
    _context_token_count,
    _conversation_key_from_history,
    _conversation_window_key,
    _envelope_queue_action,
    _envelope_queue_wait,
    _envelope_retry_wait,
    _exc_http_status,
    _friendly_net_error,
    _handle_envelope_account_cooldown,
    _in_container,
    _is_attachment_limit_fault,
    _is_context_limit_fault,
    _is_empty_upstream,
    _is_first_token_timeout,
    _is_image_conversion_timeout,
    _is_paid_confirm_required,
    _is_request_fault,
    _is_transient_transport,
    _is_transient_upstream,
    _is_upstream_model_rejection,
    _load_max_out_limits,
    _max_out_limits_path,
    _measure_clock_skew,
    _model_context_snapshot,
    _neutralize_auth_codes,
    _note_gateway_host_failure,
    _note_gateway_host_failure_locked,
    _note_gateway_host_success,
    _note_quota_cooldown,
    _order_gateway_hosts,
    _passthrough_params_enabled,
    _peek_or_none,
    _prepend,
    _probe_gateway_tcp,
    _queue_budget,
    _queue_observation_prune,
    _queue_scope,
    _queue_wait_seconds,
    _quota_cooldown,
    _realm_ready_total,
    _reset_gateway_host_health,
    _resolve_upstream_key_safe,
    _save_max_out_limits,
    _short_error_cooldown_wait,
    _start_gateway_host_probe,
    _take_image_retry,
    _take_paid_confirm_retry,
    _to_int_status,
    aggregate_with_envelope_retry,
    anthropic_thinking_mode,
    auto_confirm_paid_enabled,
    clamp_max_tokens,
    conversation_identity,
    env_report,
    extract_session_key,
    friendly_upstream_error,
    learn_max_output_limit,
    load_persisted_outbound_proxy,
    max_output_limit,
    model_context_override,
    note_queue_observation,
    note_risk,
    quality_snapshot,
    queue_fields,
    queue_mode,
    queue_observation_snapshot,
    realm_model_throttled,
    retry_after_seconds,
    risk_snapshot,
    should_retry_envelope,
    tool_echo_mode,
    visible_queue_acquire,
)

_ADMIN_JOBS = qoder_admin.JobRegistry()

# Team/enterprise traffic lease guard and open_upstream transport live in qoder_upstream_client.py.
from qoder_upstream_client import (  # noqa: E402,F401
    _ADAPTIVE_THROTTLE,
    _CLIENT_CTX,
    _TEAM_GUARD_LOG,
    _TEAM_GUARD_LOG_LOCK,
    _TeamLeaseResp,
    _abort_upstream,
    _inference_realm,
    _is_team_account,
    _pop_pending_soft_lease,
    _team_acquire,
    _team_guard_mode,
    _team_guard_on,
    _team_max_concurrency,
    _team_min_gap,
    _team_note_client,
    _team_release,
    _traffic_guard_mode,
    open_upstream,
)

# Local hosted web tools helpers and WebToolsRoutesMixin live in qoder_web_tools.py.
from qoder_web_tools import (  # noqa: E402,F401
    WEB_TOOLS_MAX_ROUNDS,
    WebToolsRoutesMixin,
    _chat_chunks,
    _chat_chunks_iter,
    builtin_web_tool_names,
    rewrite_web_tools,
    web_tools_enabled,
    web_tools_settings_view,
)


# Upstream SSE framing, heartbeat pump, inner-error metrics and aggregation live in qoder_stream.py.
from qoder_stream import (  # noqa: E402,F401
    UpstreamStreamError,
    _INNER_ERR_LOCK,
    _INNER_ERR_STATS,
    _SSE_EXCEED_QUOTA_PREFIX,
    _SSE_NOTIFICATIONS_PREFIX,
    _SSE_NOT_EXCEED_QUOTA,
    _handle_sse_control_frame,
    _inner_error_kind,
    _upstream_stream_source,
    aggregate_stream,
    inner_error_snapshot,
    iter_inner_sse,
    note_inner_upstream_error,
    sse_with_heartbeat,
)




# Responses API translation and SSE streaming live in qoder_responses.py.
from qoder_responses import (  # noqa: E402,F401
    _clean_cache_control,
    _content_has_cache_control,
    _flatten_content,
    CUSTOM_TOOL_HINT,
    _UNSUPPORTED_TOOL_LOCK,
    _UNSUPPORTED_TOOL_LOG,
    _log_unsupported_tool,
    _is_custom_tool,
    _NS_MAX_DEPTH,
    _NS_CHILD_KEYS,
    _tool_declared_name,
    _is_namespace_tool,
    _flatten_ns_tools,
    _additional_tools_from_input,
    _responses_tool_declarations,
    _stamp_tool_namespace,
    custom_tool_names,
    _downgrade_custom_tool,
    _tools_for_chat,
    _unwrap_custom_input,
    _RESPONSES_IGNORED_ONCE,
    _note_ignored_responses,
    responses_to_chat,
    _responses_usage,
    _response_model_identity,
    _RESPONSES_INCOMPLETE_REASONS,
    chat_to_response,
    stream_responses_events,
    _responses_completed_quiet,
    _responses_failed_frame,
)

# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------
def _http_client_timeout():
    raw = os.environ.get("QD_HTTP_CLIENT_TIMEOUT")
    if raw is None or not str(raw).strip():
        return 60.0
    try:
        val = float(raw)
        return val if val > 0 else None
    except ValueError:
        return 60.0


from qoder_admin_routes import AdminRoutesMixin  # noqa: E402
from qoder_chat_routes import ChatRoutesMixin  # noqa: E402
from qoder_http_base import HttpBaseMixin  # noqa: E402
from qoder_inference_routes import InferenceRoutesMixin  # noqa: E402
from qoder_panel_routes import PanelRoutesMixin  # noqa: E402


class Handler(
    HttpBaseMixin,
    ChatRoutesMixin,
    PanelRoutesMixin,
    AdminRoutesMixin,
    InferenceRoutesMixin,
    WebToolsRoutesMixin,
    BaseHTTPRequestHandler,
):
    protocol_version = "HTTP/1.1"
    # Bound idle HTTP/1.1 keep-alive / stalled client sockets so they cannot pin
    # OS worker threads indefinitely.
    timeout = _http_client_timeout()
    # Which configured API key the caller used, set by _key_ok(). Its bound
    # realm decides the upstream exit for this request alone.
    key_entry = None
    server_version = "qd-proxy/" + VERSION

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors_headers(preflight=True)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _dispatch_api_method(self, method):
        self.key_entry = None
        self._body_consumed = False
        _CLIENT_CTX.key_entry = None
        try:
            _CLIENT_CTX.ip = self.client_address[0]
            _CLIENT_CTX.ua = (self.headers.get("User-Agent") or "")[:160]
        except Exception:
            pass
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path.startswith("/api/"):
            return qoder_wb_compat.handle_api(sys.modules[__name__], self, method, path, query)
        return self._unknown_path_error(path)

    def do_PUT(self):
        return self._dispatch_api_method("PUT")

    def do_PATCH(self):
        return self._dispatch_api_method("PATCH")

    def do_DELETE(self):
        return self._dispatch_api_method("DELETE")

    def do_GET(self):
        self.realm_used = ""
        self.realm_reason = ""
        self.key_entry = None
        self._body_consumed = False
        _CLIENT_CTX.key_entry = None
        try:
            _CLIENT_CTX.ip = self.client_address[0]
            _CLIENT_CTX.ua = (self.headers.get("User-Agent") or "")[:160]
        except Exception:
            pass
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path.startswith("/api/"):
            return qoder_wb_compat.handle_api(sys.modules[__name__], self, "GET", path, query)
        if qoder_wb_compat.should_serve_webui_get(sys.modules[__name__], self, path):
            if qoder_wb_compat.serve_static(sys.modules[__name__], self, path):
                return
        if self._is_panel_route(path) and not self._panel_ok():
            return self._error(401, "panel password required", "invalid_request_error")
        if path.startswith("/admin/"):
            return self._handle_admin_get(path, query)
        if path in ("/models/refresh", "/v1/models/refresh"):
            return self._handle_models_refresh_get()
        if path in ("/v1/models", "/models"):
            return self._handle_models_get(query)
        if self._handle_panel_get(path, query, parsed):
            return
        return self._unknown_path_error(path)

    def do_POST(self):
        try:
            p = self.path.split("?")[0]
            if p in ("/v1/chat/completions", "/chat/completions",
                     "/v1/responses", "/responses", "/v1/messages"):
                with qoder_wb_compat.track_inflight():
                    return self._do_POST()
            return self._do_POST()
        finally:
            self._sse_end()

    def _do_POST(self):
        self.realm_used = ""
        self.realm_reason = ""
        self.key_entry = None
        self._body_consumed = False
        _CLIENT_CTX.key_entry = None
        try:
            _CLIENT_CTX.ip = self.client_address[0]
            _CLIENT_CTX.ua = (self.headers.get("User-Agent") or "")[:160]
        except Exception:
            pass
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/"):
            return qoder_wb_compat.handle_api(
                sys.modules[__name__], self, "POST", path, parse_qs(parsed.query))
        if self._is_panel_route(path) or path == "/credits/probe":
            if not self._panel_ok():
                return self._error(401, "panel password required", "invalid_request_error", close_connection=True)
            if not _same_origin_request_ok(self.headers):
                return self._error(403, "cross-origin panel mutation blocked", "permission_error", close_connection=True)
        elif path in ("/panel/login", "/panel/logout", "/panel/password"):
            if path != "/panel/login" and not self._panel_ok():
                return self._error(401, "panel password required", "invalid_request_error", close_connection=True)
            if not _same_origin_request_ok(self.headers):
                return self._error(403, "cross-origin panel mutation blocked", "permission_error", close_connection=True)
        if path.startswith("/admin/"):
            if not self._panel_ok():
                return self._error(401, "panel password required", "invalid_request_error")
            body = self._payload_or_error()
            if body is None:
                return
            return self._handle_admin(path, body)
        if self._handle_panel_post(path):
            return
        if self._is_panel_route(path) and not self._panel_ok():
            return self._error(401, "panel password required", "invalid_request_error")
        is_account_route = (
            path.startswith("/accounts/")
            or path == "/realm"
            or path.startswith("/tasks")
            or path.startswith("/scheduler")
            or path.startswith("/logs")
        )
        if not is_account_route and path not in (
                "/v1/chat/completions", "/chat/completions",
                "/v1/responses", "/responses",
                "/v1/messages", "/v1/messages/count_tokens",
                "/diag/checkin", "/diag/queue", "/credits/probe"):
            if path in ("/v1/completions", "/completions"):
                return self._error(
                    404,
                    "the legacy /v1/completions API is not supported here: "
                    "this gateway speaks Chat Completions and Responses. "
                    "Use /v1/chat/completions with messages=[...] instead.",
                    "invalid_request_error")
            return self._unknown_path_error(path)
        if not self._authorized():
            return
        payload = self._payload_or_error(allow_list=(path == "/accounts/import"))
        if payload is None:
            return
        if path == "/diag/queue":
            if not self._panel_ok():
                return self._error(401, "panel password required", "invalid_request_error")
            return self._handle_diag_queue(payload)
        if path == "/diag/checkin":
            if not self._panel_ok():
                return self._error(401, "panel password required", "invalid_request_error")
            return self._handle_diag_checkin(payload)
        if is_account_route:
            if not _same_origin_request_ok(self.headers):
                return self._error(403, "cross-origin panel mutation blocked", "permission_error")
            return self._handle_accounts(path, payload)
        if path in ("/v1/chat/completions", "/chat/completions",
                    "/v1/responses", "/responses") and web_tools_enabled():
            _web_names = builtin_web_tool_names(payload.get("tools") or [])
            if path in ("/v1/responses", "/responses"):
                _additional, _ = _flatten_ns_tools(_additional_tools_from_input(payload.get("input")))
                _web_names.update(builtin_web_tool_names(_additional))
            if _web_names:
                return self._handle_web_tools(path, payload, _web_names)
        if path in ("/v1/responses", "/responses"):
            return self._handle_responses(payload)
        if path in ("/v1/messages", "/v1/messages/count_tokens"):
            return self._handle_anthropic(path, payload)
        return self._handle_chat_completions(payload)


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    main()
