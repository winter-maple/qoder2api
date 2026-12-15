"""qoder_accounts.py —— Qoder 双区域账号池、OAuth 设备授权与凭证生命周期

覆盖与 WorkBuddy 网关同等完整的账号能力：

  - 双区域常量表 REALM_CONFIGS（国内 qoder.com.cn / 国际 qoder.com）
  - OAuth 设备授权（PKCE S256，浏览器授权 + /deviceToken/poll 轮询，
    dt- 30 天 / drt- 1 年）——免桌面客户端一键登录
  - PAT 导入（pt- 长期令牌 -> jobToken 交换 jt-/jrt-）
  - 按 token 前缀路由的刷新（drt- -> deviceToken/refresh；
    jrt- -> jobToken/refresh，失败回落 PAT 重新交换）
  - 每日签到 / 额度（quota）/ 套餐（plan）查询
  - 会话亲和（同一对话固定落到同一账号）与轮询负载
  - 账号导入导出（Dry-Run 预检）与 JSON 持久化（原子写）

架构说明（Phase 2 模块化）：
  - qoder_account_net.py     ：企业 VPC 端点、SSRF 校验、出站代理策略、HTTP JSON
  - qoder_account_helpers.py ：额度归一化、签到周期、退避数学、当日用量折叠、AccountAuthMixin
  - qoder_account_pool.py    ：SessionAffinity、AccountPool（选号、登录流、PAT/批量导入）
  - qoder_account_quota.py   ：AccountQuotaMixin、CreditsRefresher、CreditsUsageRefresher
  - qoder_account_import.py  ：桌面端凭据扫描、导入导出序列化与 DPAPI 加解密
  - qoder_machine_identity.py：原生桌面/CLI 机器身份桥接与磁盘缓存
  本文件保留核心 Account 实体、共享常量/锁状态及完整向后兼容重导出。
"""
import base64
import collections
import copy
import datetime
import fnmatch
import hashlib
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
import uuid
import weakref

import qoder_net_policy
from qoder_fingerprint import (derive_id, generate_request_id,
                               derive_machine_token, derive_machine_type,
                               vm_status)
from qoder_sign import COSY_MACHINE_OS, resolve_qoder_region

# Network, VPC, SSRF, proxy policy, and HTTP JSON live in qoder_account_net.py.
from qoder_account_net import (  # noqa: E402,F401
    VPC_DOMAIN_SUFFIX,
    _AccountProxyScope,
    _NoRedirectHandler,
    _PROXY_SCHEMES,
    _VpcEndpointScope,
    _VpcRedirectHandler,
    _configured_vpc_groups,
    _opener_for_request,
    _parse_windows_proxy_server,
    _proxy_map_from_env,
    _retryable,
    _validate_effective_proxy_map,
    _vpc_hosts,
    account_proxy_scope,
    effective_global_proxy_map,
    encrypt_accounts_enabled,
    get_global_proxy_config,
    http_json,
    is_configured_vpc_host,
    parse_vpc_endpoint,
    read_system_proxy_map,
    sanitize_proxy_url,
    set_global_proxy_config,
    upstream_clock_skew,
    validate_proxy_url,
    validate_public_http_url,
    vpc_config_error,
    vpc_configured,
    vpc_endpoint_hosts,
    vpc_instance,
)

# Quota normalization, checkin/backoff/daily-usage helpers, and AccountAuthMixin
# live in qoder_account_helpers.py.
from qoder_account_helpers import (  # noqa: E402,F401
    AccountAuthMixin,
    CHECKIN_WINDOW_HOUR_UTC8,
    DAILY_CAMPAIGN_MAX_SPAN_SECS,
    _HEADER_SAFE_RE,
    _HOSTNAME_HASH_LEN,
    _HOSTNAME_MAX_LEN,
    _QUOTA_BUCKETS,
    _UTC8,
    _bucket_from,
    _campaign_list_needs_retry,
    _canonical_usage_model_key,
    _cap_hostname,
    _device_expiry,
    _exponential_backoff,
    _header_safe_hostname,
    _hostname_hash,
    _human_delta,
    _machine_minimal_disabled,
    _make_pkce,
    _num_or_none,
    _parse_rfc3339_epoch,
    _scope_limit_value,
    _truthy,
    account_realm_config,
    breaker_backoff,
    campaign_label,
    campaign_needs_achievement,
    checkin_cycle_bounds,
    cli_auth_dirs,
    credits_source_path,
    degrade_backoff,
    desktop_version,
    detect_realm_from_domain,
    effective_remain,
    fold_daily_usage,
    gateway_candidates,
    get_realm_config,
    in_current_checkin_cycle,
    is_daily_campaign,
    is_reserved_account_uid,
    load_credits_sources,
    mark_openapi_missing,
    next_checkin_window,
    normalize_epoch,
    normalize_quota_payload,
    normalize_vpc_override,
    openapi_candidates,
    openapi_missing,
    parse_checkin_epoch,
    realm_config_for,
    save_credits_source,
    session_dead,
    shared_unlimited,
    soft_backoff,
    token_family,
    usage_log_path,
)

# ---------------------------------------------------------------------------
# 用量/积分：跨区域自动探测常量（issue #141）
# ---------------------------------------------------------------------------
CREDITS_PATHS = (
    "/api/v2/quota/usage",
    "/sash/api/v2/me/usage",
    "/api/v1/quota/usage",
    "/api/v2/quota",
    "/api/v2/user/quota",
    "/api/v2/me/quota",
    "/api/v2/credits/usage",
    "/api/v2/credits",
    "/api/v2/billing/quota",
    "/sash/api/v1/me/quota",
    "/sash/api/v1/me/credits",
    "/sash/api/v1/me/usage",
)
CREDITS_SOURCE_FILE = "credits-source.json"
_CREDITS_PROBE_TTL = 6 * 3600
_CREDITS_SOURCE_LOCK = threading.Lock()

# ---------------------------------------------------------------------------
# 企业 VPC 运行期状态（qoder_account_net 通过 _acc() 读取）
# ---------------------------------------------------------------------------
_VPC_CN = None
VPC_CONFIG_ERROR = ""
try:
    _VPC_CN = parse_vpc_endpoint(os.environ.get("QD_CN_VPC_ENDPOINT"))
except ValueError as exc:
    VPC_CONFIG_ERROR = str(exc)

_VPC_HOSTS = frozenset(
    urllib.parse.urlsplit(_VPC_CN[key]).hostname.lower()
    for key in ("website", "openapi", "gateway")
    if _VPC_CN and urllib.parse.urlsplit(_VPC_CN[key]).hostname
)

_VPC_ACCOUNTS = weakref.WeakSet()
_VPC_SCOPES = weakref.WeakSet()
_VPC_LOCK = threading.RLock()

# ---------------------------------------------------------------------------
# 区域常量（逆向自官方桌面/CLI 客户端）
# ---------------------------------------------------------------------------
REALM_CONFIGS = {
    "cn": {
        "name": "国内版 (China)",
        "openapi": (_VPC_CN or {}).get("openapi")
                   or "https://openapi.qoder.com.cn",
        "gateway": (_VPC_CN or {}).get("gateway")
                   or "https://gateway.qoder.com.cn",
        "website": (_VPC_CN or {}).get("website") or "https://qoder.com.cn",
        "domain": (_VPC_CN or {}).get("domain") or "qoder.com.cn",
        "vpc_instance": (_VPC_CN or {}).get("instance", ""),
        "client_id": "1c5e33e1-364d-4ce6-b02c-acaa81274a5c",
        "redirect_uri": "qoder-work-cn://",
        "ua": "QoderWork/1.1.112",
        "has_checkin": True,
        "send_client_id": True,    # CN 设备授权 URL: client_id + machine_id + redirect_uri
        "send_redirect_uri": True,
        "nonce_dashed": True,      # CN nonce 使用带横线 uuid
        "home_dir": ".qoder-cn",   # 官方客户端本地目录（凭证 / 模型目录缓存）
        "app_dir": "com.qodercn.app.stable",   # 桌面 App Roaming 数据目录
    },
    "intl": {
        "name": "国际版 (Global)",
        "openapi": "https://openapi.qoder.sh",
        "openapi_fallbacks": ("https://api.qoder.sh",),
        "gateway": os.environ.get("QD_INTL_GATEWAY") or "https://api.qoder.sh",
        "gateway_fallbacks": ("https://api3.qoder.sh", "https://api2.qoder.sh",
                              "https://api1.qoder.sh", "https://api.qoder.sh"),
        "security_inference": "https://api2.qoder.sh",
        "website": "https://qoder.com",
        "client_id": "e883ade2-e6e3-4d6d-adf7-f92ceff5fdcb",
        "redirect_uri": "qoder://aicoding.aicoding-agent/login-success",
        "domain": "qoder.com",
        "ua": "Qoder/1.1.112",
        "has_checkin": False,
        "send_client_id": True,    # Intl 设备授权 URL: client_id + machine_id (无 redirect_uri)
        "send_redirect_uri": False,
        "nonce_dashed": False,     # intl nonce 为 32-hex uuid-simple
        "home_dir": ".qoder",
        "app_dir": "com.qoder.app.stable",
    },
}

CLIENT_UA = "Go-http-client/2.0"
LOGIN_TTL_SECONDS = 600
# 账号文件写入锁（/tasks 并行刷新时多个字段各自 save，必须串行落盘）
_SAVE_LOCK = threading.RLock()
# 按稳定 UID 共享的运行期状态（刷新互斥锁、账号状态锁、并发租约表与条件变量）。
_UID_RUNTIME_LOCK = threading.Lock()
_UID_RUNTIME = weakref.WeakValueDictionary()


class _UidRuntimeState(object):
    __slots__ = (
        "__weakref__",
        "refresh_lock",
        "state_lock",
        "team_lock",
        "team_cond",
        "team_leases",
        "team_soft_leases",
        "team_leases_mono",
        "team_soft_leases_mono",
        "team_last_start",
        "team_last_start_mono",
        "team_client_ips",
    )

    def __init__(self):
        self.refresh_lock = threading.Lock()
        self.state_lock = threading.RLock()
        self.team_lock = threading.RLock()
        self.team_cond = threading.Condition(self.team_lock)
        self.team_leases = {}
        self.team_soft_leases = {}
        self.team_leases_mono = {}
        self.team_soft_leases_mono = {}
        self.team_last_start = 0.0
        self.team_last_start_mono = 0.0
        self.team_client_ips = {}


def _uid_runtime_for(uid):
    key = str(uid or "").strip()
    if not key:
        return _UidRuntimeState()
    with _UID_RUNTIME_LOCK:
        state = _UID_RUNTIME.get(key)
        if state is None:
            state = _UidRuntimeState()
            _UID_RUNTIME[key] = state
        return state


DEFAULT_USER_TYPE = "personal_professional_trial"

# 业务端点（全部挂 openapi 基址，纯 Bearer，无 COSY 签名）
PATH_DEVICE_POLL = "/api/v1/deviceToken/poll"
PATH_DEVICE_REFRESH = "/api/v1/deviceToken/refresh"
PATH_JOB_EXCHANGE = "/api/v1/jobToken/exchange"
PATH_JOB_REFRESH = "/api/v1/jobToken/refresh"
PATH_USERINFO = "/api/v1/userinfo"
PATH_QUOTA = "/api/v2/quota/usage"
PATH_PLAN = "/api/v2/user/plan"
PATH_CHECKIN_STATUS = "/sash/api/v1/me/daily-check-in/status"
PATH_CHECKIN_CLAIM = "/sash/api/v1/me/daily-check-in/claim"
PATH_PRO_ELIGIBILITY = "/sash/api/v1/me/pro-upgrade/eligibility"
PATH_PRO_CLAIM = "/sash/api/v1/me/pro-upgrade/claim"
PATH_CAMPAIGNS = "/sash/api/v1/me/campaigns"
PATH_CAMPAIGN_REWARD = "/sash/api/v1/me/campaigns/%s/reward"
PATH_CAMPAIGN_CLAIM = "/sash/api/v1/me/campaigns/%s/claim"
PATH_CREDIT_SUMMARY = "/sash/api/v1/ai-conversations/credits-summary"
PATH_CREDIT_HEATMAP = "/sash/api/v1/ai-conversations/credits-heatmap"
PATH_ACHIEVEMENTS = "/sash/api/v1/me/achievements"

# 桌面端专用请求头（活动平台必需；CLI=5 / QoderWork=6 / 桌面端=10）
DESKTOP_CLIENT_TYPE = "10"
DESKTOP_CLIENT_VERSION = "0.6.2"      # 可用 QD_DESKTOP_VERSION 覆盖
MACHINE_OS = COSY_MACHINE_OS          # 与推理链路共用同一取值
MACHINE_HOSTNAME = _header_safe_hostname(socket.gethostname())

# Native desktop/CLI machine identity, UMID bridge, and disk cache live in qoder_machine_identity.py.
from qoder_machine_identity import (  # noqa: E402,F401
    IDENTITY_VOTE_EXTEND_ROUNDS,
    IDENTITY_VOTE_ROUNDS,
    MACHINE_HEADERS_NATIVE,
    MACHINE_HEADERS_OMITTED,
    MACHINE_IDENTITY_NATIVE,
    NATIVE_IDENTITY_TTL,
    _IDENTITY_CACHE_LOCK,
    _NATIVE_IDENT_LOCK,
    _VM_CACHE_LOCK,
    _cli_umid_candidates,
    _consume_identity_reset,
    _first_identity_with_vote,
    _identity_branch_label,
    _identity_cache_corrupt_warned,
    _identity_cache_diff_warned,
    _identity_cache_enabled,
    _identity_cache_expired_entry_exists,
    _identity_cache_log,
    _identity_cache_reuse_logged,
    _identity_cache_ttl,
    _identity_cache_warn_corrupt,
    _identity_entry_expired,
    _identity_entry_to_ident,
    _identity_reset_done,
    _identity_vote_enabled,
    _identity_vote_key,
    _load_identity_cache,
    _localappdata,
    _native_exe_cache,
    _native_ident_cache,
    _purge_identity_seed,
    _read_identity_cache_doc,
    _read_ini,
    _runtime_info_env,
    _runtime_info_warn,
    _runtime_info_warned,
    _sample_identity,
    _save_identity_cache,
    _vm_cache,
    _write_identity_cache_doc,
    desktop_install_dir,
    local_vm_status,
    machine_identity_cache_path,
    native_machine_identity,
    read_cli_umid_cache,
    run_runtime_info,
    runtime_info_exe,
)

# 签到/活动/护栏/失败治理常量与运行期锁状态
CHECKIN_PROBE_TTL = 6 * 3600
CAMPAIGNS_TTL = 20
CREDIT_USAGE_TTL = 300
CLAIM_GAP_DEFAULT = 1.0
CAMPAIGN_DESKTOP_LOGIN_HINT = (
    "若仅在网页注册且从未登录，请用同一账号登录最新版 Qoder 官方桌面端，"
    "确认新人权益与活动后再刷新；实际资格和积分以上游为准。"
)
_CAMPAIGN_FAILURE_CN = {
    "REDEMPTION_CODE_OUT_OF_STOCK": "今日名额已发完（每日 10:00 刷新，次日再来）",
    "ACHIEVEMENT_NOT_COMPLETED": "需先完成新人任务（成就未完成）",
    "CAMPAIGN_NOT_ACTIVE": "活动已结束/未开始",
    "RISK_BLOCKED": "风控拦截（当前设备/账号不可领取）",
    "RISK_DEPENDENCY_UNAVAILABLE": "风控服务不可用，稍后重试",
}
CHECKIN_REASON_NOT_FOUND = "checkin_endpoint_not_found"
SESSION_DEAD_MARKERS = ("TOKEN_EXPIRE", "12153", "Offline user session not found")

_OPENAPI_404_LOCK = threading.Lock()
_OPENAPI_404 = {}          # (realm, path) -> ts；已知该端点在此区域不存在
_OPENAPI_404_TTL = 6 * 3600
_OPENAPI_404_MAX = 512

_QUOTA_LOCK = threading.Lock()          # R6：限额字段专用锁（不是 _SAVE_LOCK）
SOFT_RATE_BASE = 600.0
SOFT_RATE_MAX = 7200.0
BREAKER_THRESHOLD = 3
BREAKER_COOLDOWN = 1800.0
BREAKER_COOLDOWN_MAX = 21600.0
DEGRADE_THRESHOLD = 5
DEGRADE_COOLDOWN = 600.0
DEGRADE_COOLDOWN_MAX = 7200.0
DEFAULT_CREDITS_REFRESH_HOURS = 12.0
_QUOTA_REFRESHER_INTERVAL = 1800
_QUOTA_REFRESHER_PARK = 6 * 3600
_CREDITS_USAGE_INTERVAL = int(os.environ.get("QD_CREDITS_USAGE_INTERVAL") or 300)
_CREDITS_USAGE_BACKOFF_BASE = 60
_CREDITS_USAGE_BACKOFF_MAX = 900
_CREDITS_USAGE_MAX_PER_TICK = 8
USAGE_LOG_OVERRIDE = None
_EXPIRY_NEVER_EPOCH = 253402214400

# 网络安全 / DNS 缓存 / 全局与线程局部代理状态（qoder_account_net 通过 _acc() 访问）
_FAKEIP_NETS = qoder_net_policy.FAKEIP_NETS
_FAKEIP_V4_TRANSLATED = qoder_net_policy.FAKEIP_V4_TRANSLATED
_is_fake_ip = qoder_net_policy.is_fake_ip
_host_boundary_violation = qoder_net_policy.host_boundary_violation

_ORIG_GETADDRINFO = socket.getaddrinfo
_OFFICIAL_QODER_HOSTS = frozenset({
    "api.qoder.sh",
    "api1.qoder.sh",
    "api2.qoder.sh",
    "api3.qoder.sh",
    "openapi.qoder.sh",
    "gateway.qoder.com.cn",
    "openapi.qoder.com.cn",
})
_DNS_PUBLIC_CACHE = {}
_DNS_PUBLIC_CACHE_LOCK = threading.Lock()
_DNS_PUBLIC_CACHE_TTL = 60.0

_GLOBAL_PROXY_LOCK = threading.Lock()
_GLOBAL_PROXY_CFG = {"mode": "env", "url": ""}
_SYS_PROXY_CACHE = {"ts": 0.0, "map": {}}
_SYS_PROXY_CACHE_TTL = 2.0
ENCRYPTED_ACCOUNT_FIELDS = ("accessToken", "refreshToken", "personalToken")
_ACCOUNT_PROXY_CTX = threading.local()

# ---------------------------------------------------------------------------
# Account
# ---------------------------------------------------------------------------
RESERVED_ACCOUNT_UIDS = frozenset({
    "settings", "machine_identity", "usage", "usage-summary",
    "scheduler", "state", "models-cache", "max-output-limits",
    "agent-state", "credits-source", "account-order", "active_realm",
    # Windows reserved device names (case-insensitive)
    "con", "prn", "aux", "nul",
    "com1", "com2", "com3", "com4", "com5", "com6", "com7", "com8", "com9",
    "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6", "lpt7", "lpt8", "lpt9",
})

# Account check-in, campaign, credits methods and background refreshers live in qoder_account_quota.py.
from qoder_account_quota import (  # noqa: E402,F401
    AccountQuotaMixin,
    CreditsRefresher,
    CreditsUsageRefresher,
)


class Account(AccountAuthMixin, AccountQuotaMixin):
    def __init__(self, data, path=None):
        data = data or {}
        self.path = path
        self.uid = str(data.get("uid") or "")
        self.nickname = str(data.get("nickname") or "")
        # issue #69：账号备注（纯展示，不参与任何判定）
        self.note = str(data.get("note") or "")
        self.group = str(data.get("group") or "").strip()
        self.domain = str(data.get("domain") or "")
        self.realm = str(data.get("realm") or detect_realm_from_domain(self.domain))
        if self.realm not in REALM_CONFIGS:
            self.realm = "cn"
        self.vpc_source = "account"
        if "vpcEndpoint" in data:
            override = normalize_vpc_override(data["vpcEndpoint"])
        elif self.realm == "cn" and self.domain.lower().endswith("." + VPC_DOMAIN_SUFFIX):
            override = normalize_vpc_override(self.domain)
            self.vpc_source = "domain"
        else:
            override = None
        self.vpc_override = override
        cfg = realm_config_for(self.realm, override)
        self.vpc_endpoint = cfg.get("vpc_instance", "")
        if override is None:
            self.vpc_source = "default" if self.vpc_endpoint else "public"
        elif not override:
            self.vpc_source = "public"
        self.domain = cfg["domain"]
        with _VPC_LOCK:
            _VPC_ACCOUNTS.add(self)
        self.platform = str(data.get("platform") or "CLI")
        from qoder_sign import DPAPI_SECRET_PREFIX, unprotect_secret_str
        _raw_at = str(data.get("accessToken") or "")
        _raw_rt = str(data.get("refreshToken") or "")
        _raw_pt = str(data.get("personalToken") or "")
        self._encrypted_on_disk = any(
            s.startswith(DPAPI_SECRET_PREFIX) for s in (_raw_at, _raw_rt, _raw_pt)
        )
        self.access_token = unprotect_secret_str(_raw_at)
        self.refresh_token = unprotect_secret_str(_raw_rt)
        self.personal_token = unprotect_secret_str(_raw_pt)
        self.proxy_url, self.proxy_error = validate_proxy_url(data.get("proxyUrl"))
        self.expires_at = normalize_epoch(data.get("expiresAt"))
        self.added_at = data.get("addedAt") or time.time()
        self.source = str(data.get("source") or "oauth")
        self.enabled = data.get("enabled", True)
        self.last_error = str(data.get("lastError") or "")
        self.cooldown_until = float(data.get("cooldownUntil") or 0)
        # 按模型粒度的限流冷却：上游频控只针对单模型，不能拖垮整个账号。
        self.model_cooldowns = {}
        self.credits = data.get("credits") or None
        # #25-d：最近一次「不可信 quota 响应」的记录（含截断 raw 摘要）——
        # 供事后区分「上游真说超额」与「解析失败」（报告者最贵的教训）。
        self.last_quota_anomaly = data.get("lastQuotaAnomaly") or None
        # issue #43：使用驱动的余额刷新状态（**transient，不落盘**）——
        # 面板据此显示「待刷新 / 查询中 / 失败 + 最后成功时间」。
        self.credits_pending = False
        self.credits_refresh_state = "idle"     # idle|pending|refreshing|failed
        self.credits_refresh_error = ""
        self.credits_refresh_failures = 0
        self.credits_refresh_next = 0.0
        # issue #56：团队/企业账号的自用保护（并发闸门 + 最小间隔 + 客户端统计）。
        # 全部绑定到按 UID 共享的 _UidRuntimeState（内存态、不落盘），
        # 确保同 UID 重导入 / set_vpc 快照替换不会拆分刷新锁与并发租约边界。
        self._uid_runtime = _uid_runtime_for(self.uid)
        self._superseded = False
        # issue #40 后续：最近一次「上游返回全 0 退化体」的降级标记（面板显示 0*）
        self.credits_degraded = data.get("creditsDegraded") or None
        # ---- task-61：账号级预算护栏状态（默认全关；计数 None = 未知 -> fail-open）----
        self.reserve_credits = 0            # G1 余额地板（<=0 关）
        self.daily_token_limit = 0          # G2 当日 token 总额（<=0 关）
        self.daily_tokens_today = None      # None = 未折叠 -> 放行
        self.daily_credit_limit = 0         # G3 当日 credit 总额（<=0 关）
        self.daily_credits_today = None
        self.model_daily_token_limit = 0    # G4 单模型当日 token（<=0 关）
        self.model_daily_tokens = {}        # {model: tokens}
        self._daily_usage_day = ""          # 当日计数所属自然日（YYYY-MM-DD，用于跨日安全清零）
        self.free_models = frozenset()      # 目录 is_free 名单（与守卫同批推送，R3）
        self.expiring_window_days = 0       # R7：即将过期窗口（天），默认 0 = 关
        self.balance_until = 0.0            # 402 停放（时钟 = UTC+8 每日 10:00，R5）
        self.balance_reason = ""
        # task-74 失败治理三族（运行期状态，重启重置）：
        self.soft_streak = 0                # 连续软限流（429）计数，喂 cooldown_until
        self.fails = 0                      # 连续硬失败计数（喂熔断）
        self.degrade_count = 0              # 连续未知失败计数
        self.breaker_until = 0.0            # 硬错误熔断窗口截止（ready() 会挡）
        self.degrade_until = 0.0            # 未知错误降权窗口截止（不挡 ready）
        self.plan = str(data.get("plan") or "")
        self.last_checkin = data.get("lastCheckin") or None
        # 面板展示：最近一次积分变化（签到 +100 / 消耗 -35）与时间
        self.last_credits_delta = data.get("lastCreditsDelta")
        try:
            self.last_credits_delta_at = float(data.get("lastCreditsDeltaAt") or 0)
        except (TypeError, ValueError):
            self.last_credits_delta_at = 0.0
        # issue #102：禁用只表示「不接推理流量」，不等于「不签到」。
        # 默认关闭 = 维持历史行为（禁用即全停）。
        self.checkin_when_disabled = bool(data.get("checkinWhenDisabled"))
        self._credit_usage_cache = None   # (ts, payload) 官方积分消耗
        self._achievements_cache = None   # (ts, payload) 已获成就
        # 已领取活动的兑换码（如「奶茶免单卡」REDEMPTION_CODE）：活动只发一次，
        # 必须落盘持久化，否则网关重启后用户就找不回兑换码了。
        self.campaign_codes = dict(data.get("campaignCodes") or {})
        # 被"同人已领取"挡下的活动 -> 冷却截止时间戳。服务端按"人"去重（同机器/
        # 同身份多账号共用一张），被挡后反复重试没有意义，只会刷日志。
        self.campaign_blocked_until = dict(data.get("campaignBlockedUntil") or {})
        self.user_type = str(data.get("userType") or "") or DEFAULT_USER_TYPE
        self.organization_id = str(data.get("organizationId") or "")
        self.organization_name = str(data.get("organizationName") or "")
        _org_tags = data.get("organizationTags")
        if _org_tags is None:
            _org_tags = data.get("organization_tags")
        if isinstance(_org_tags, (list, tuple)):
            self.organization_tags = [str(t).strip() for t in _org_tags if str(t or "").strip()]
        elif isinstance(_org_tags, str) and _org_tags.strip():
            self.organization_tags = [t.strip() for t in _org_tags.split(",") if t.strip()]
        else:
            self.organization_tags = []
        # 签到能力：None=未探测 / True=接口存在 / False=接口不存在（404）。
        # 运行时探测而非按区域硬编码——官方随时可能在任一区域增删活动接口。
        self._checkin_cap = None
        self._checkin_cap_reason = ""
        self._checkin_cap_at = 0.0
        # 最近一次 campaign 平台状态快照（/sash/api/v1/me/campaigns）
        self.campaign_status = None
        # 活动列表短缓存 (at, payload)：该请求约 1–4 秒（上游最慢的一环），
        # 看板切换视图/账号会连续取，缓存后由"领取动作"显式失效。
        self._campaigns_cache = None
        # 活动平台用的机器身份来源：runtime-info(官方原生桥) / derived(派生回退)
        self.machine_identity_source = "derived"
        # 最近一次 desktop_headers() 实际是否携带 cosy-machine* 头：
        # native / omitted（未构造过时按 omitted 保守处理）；与身份来源正交
        self.machine_headers_state = MACHINE_HEADERS_OMITTED

    # -- 持久化 ------------------------------------------------------------
    def realm_config(self):
        return realm_config_for(self.realm, self.vpc_override)

    def endpoint_scope(self):
        cfg = self.realm_config()
        return (self.realm + ":vpc:" + cfg["vpc_instance"]
                if cfg.get("vpc_instance") else self.realm)

    def _credits_source_allowed(self, host):
        cfg = self.realm_config()
        if cfg.get("vpc_instance"):
            return host in (cfg["openapi"], cfg["website"])
        name = (urllib.parse.urlsplit(host).hostname or "").lower()
        return not name.endswith("." + VPC_DOMAIN_SUFFIX)

    # -- 按 UID 共享的运行期锁与租约属性 ----------------------------------
    def _ensure_uid_runtime(self):
        rt = getattr(self, "_uid_runtime", None)
        if rt is None:
            rt = _uid_runtime_for(getattr(self, "uid", ""))
            self._uid_runtime = rt
        return rt

    @property
    def _refresh_lock(self):
        return self._ensure_uid_runtime().refresh_lock

    @_refresh_lock.setter
    def _refresh_lock(self, value):
        self._ensure_uid_runtime().refresh_lock = value

    @property
    def _state_lock(self):
        return self._ensure_uid_runtime().state_lock

    @property
    def _team_lock(self):
        return self._ensure_uid_runtime().team_lock

    @_team_lock.setter
    def _team_lock(self, value):
        rt = self._ensure_uid_runtime()
        rt.team_lock = value
        rt.team_cond = threading.Condition(value) if value is not None else None

    @property
    def _team_cond(self):
        return self._ensure_uid_runtime().team_cond

    @_team_cond.setter
    def _team_cond(self, value):
        self._ensure_uid_runtime().team_cond = value

    @property
    def team_leases(self):
        return self._ensure_uid_runtime().team_leases

    @team_leases.setter
    def team_leases(self, value):
        rt = self._ensure_uid_runtime()
        if isinstance(value, dict):
            rt.team_leases.clear()
            rt.team_leases.update(value)
            for k in list(rt.team_leases_mono):
                if k not in rt.team_leases:
                    rt.team_leases_mono.pop(k, None)
        else:
            rt.team_leases = value

    @property
    def team_soft_leases(self):
        return self._ensure_uid_runtime().team_soft_leases

    @team_soft_leases.setter
    def team_soft_leases(self, value):
        rt = self._ensure_uid_runtime()
        if isinstance(value, dict):
            rt.team_soft_leases.clear()
            rt.team_soft_leases.update(value)
            for k in list(rt.team_soft_leases_mono):
                if k not in rt.team_soft_leases:
                    rt.team_soft_leases_mono.pop(k, None)
        else:
            rt.team_soft_leases = value

    @property
    def _team_leases_mono(self):
        return self._ensure_uid_runtime().team_leases_mono

    @property
    def _team_soft_leases_mono(self):
        return self._ensure_uid_runtime().team_soft_leases_mono

    @property
    def team_last_start(self):
        return self._ensure_uid_runtime().team_last_start

    @team_last_start.setter
    def team_last_start(self, value):
        self._ensure_uid_runtime().team_last_start = value

    @property
    def _team_last_start_mono(self):
        return self._ensure_uid_runtime().team_last_start_mono

    @_team_last_start_mono.setter
    def _team_last_start_mono(self, value):
        self._ensure_uid_runtime().team_last_start_mono = value

    @property
    def team_client_ips(self):
        return self._ensure_uid_runtime().team_client_ips

    @team_client_ips.setter
    def team_client_ips(self, value):
        rt = self._ensure_uid_runtime()
        if isinstance(value, dict):
            rt.team_client_ips.clear()
            rt.team_client_ips.update(value)
        else:
            rt.team_client_ips = value

    def to_dict(self):
        with self._state_lock:
            out = {
                "uid": self.uid,
                "nickname": self.nickname,
                "group": self.group,
                "domain": self.domain,
                "realm": self.realm,
                "vpcEndpoint": self.vpc_override,
                "platform": self.platform,
                "accessToken": self.access_token,
                "refreshToken": self.refresh_token,
                "personalToken": self.personal_token,
                "expiresAt": self.expires_at,
                "addedAt": self.added_at,
                "source": self.source,
                "enabled": self.enabled,
                "lastError": self.last_error,
                "cooldownUntil": self.cooldown_until,
                "credits": self.credits,
                "lastQuotaAnomaly": self.last_quota_anomaly,
                "creditsDegraded": self.credits_degraded,
                "plan": self.plan,
                "lastCheckin": self.last_checkin,
                "lastCreditsDelta": self.last_credits_delta,
                "lastCreditsDeltaAt": self.last_credits_delta_at,
                "checkinWhenDisabled": bool(self.checkin_when_disabled),
                "campaignCodes": dict(self.campaign_codes or {}),
                "campaignBlockedUntil": dict(self.campaign_blocked_until or {}),
                "userType": self.user_type,
                "organizationId": self.organization_id,
                "organizationName": self.organization_name,
                "note": self.note,
            }
            if self.organization_tags:
                out["organizationTags"] = list(self.organization_tags)
            if self.proxy_url:
                out["proxyUrl"] = self.proxy_url
            return out

    def set_proxy(self, raw):
        """设置并校验账号独立代理；非法时抛 ValueError（不修改原值）。"""
        norm, err = validate_proxy_url(raw)
        if err:
            raise ValueError(err)
        with self._state_lock:
            self.proxy_url = norm
            self.proxy_error = ""
            return self.proxy_url

    def effective_proxy_map(self):
        """返回该账号生效的代理映射；配置非法时 fail-closed 抛错（绝不静默直连）。"""
        if self.proxy_error:
            raise ValueError("invalid account proxy (fail-closed): %s" % self.proxy_error)
        if self.proxy_url == "direct":
            return {}
        if self.proxy_url:
            return {"http": self.proxy_url, "https": self.proxy_url}
        return effective_global_proxy_map()

    def inference_eligible(self):
        """能否接推理流量：启用 + 有凭证 + 代理配置合法（非法代理 fail-closed 拒选）。"""
        if self.proxy_error:
            return False
        return bool(self.enabled and self.access_token)

    def checkin_eligible(self):
        """能否参与签到/领福利（issue #102）。

        与推理口径解耦：只要凭证在，禁用账号也可以照常签到（账号级白拿的
        每日奖励），前提是该账号显式打开了「暂停期间仍签到」。
        凭证失效（无 access_token）或代理配置非法（fail-closed）一律不参与。
        """
        if not self.access_token or self.proxy_error:
            return False
        return bool(self.enabled or self.checkin_when_disabled)

    def is_team(self):
        """是否团队 / 企业账号（issue #90）。

        判定与 proxy 侧 _is_team_account 同源，优先级：
          1. userinfo 里带 organization_id / organization_name（OAuth 登录即有）；
          2. userType 含 team / enterprise（PAT 导入等路径）；
          3. 额度快照里有组织共享池（orgResourcePackage 等）。
        三者任一命中即算——企业号即使 userType 是个人风格，只要挂了组织就算。
        """
        if str(self.organization_id or "").strip() or \
                str(self.organization_name or "").strip():
            return True
        ut = str(self.user_type or "").lower()
        if "team" in ut or "enterprise" in ut:
            return True
        cred = self.credits if isinstance(self.credits, dict) else {}
        shared = cred.get("shared")
        if isinstance(shared, dict) and (shared.get("size") or shared.get("unlimited")):
            return True
        for pkg in cred.get("packages") or []:
            if isinstance(pkg, dict) and pkg.get("name") == "共享额度":
                return True
        return False

    def org_label(self):
        """企业/组织展示名（面板徽标用；没有组织返回空串）。"""
        name = str(self.organization_name or "").strip()
        if name:
            return name
        oid = str(self.organization_id or "").strip()
        return ("org " + oid[:8]) if oid else ""

    def public(self):
        exp = self.expires_at
        return {
            "uid": self.uid,
            "nickname": self.nickname or (self.uid[:8] if self.uid else "?"),
            "group": self.group,
            "domain": self.domain,
            "realm": self.realm,
            "vpcEndpoint": self.vpc_endpoint,
            "vpcOverride": self.vpc_override,
            "vpcSource": self.vpc_source,
            "platform": self.platform,
            "enabled": bool(self.enabled),
            "source": self.source,
            "tokenFamily": token_family(self),
            "expiresAt": exp,
            "expiresIn": _human_delta(exp - time.time()) if exp else None,
            "hasRefreshToken": bool(self.refresh_token),
            "hasPAT": bool(self.personal_token),
            "lastError": self.last_error,
            "inCooldown": self.cooldown_until > time.time(),
            "cooldownFor": round(max(0.0, self.cooldown_until - time.time())) or None,
            "addedAt": self.added_at,
            "file": os.path.basename(self.path) if self.path else None,
            "credits": self.credits,
            # issue #43：余额新鲜度（面板显示「最后成功查询时间 + 刷新状态」）
            "creditsUpdatedAt": (self.credits.get("updated_at")
                                 if isinstance(self.credits, dict) else None),
            "creditsUpdatedIso": (self.credits.get("updated_iso")
                                  if isinstance(self.credits, dict) else None),
            "creditsRefreshState": self.credits_refresh_state,
            "creditsRefreshError": self.credits_refresh_error,
            "creditsPending": bool(self.credits_pending),
            "creditsDegraded": self.credits_degraded,
            # task-61 护栏状态（面板三态：没开 / 开了但未知 / 已超额）
            "reserveCredits": self.reserve_credits,
            "reserveBlocked": self.reserve_blocked(),
            "dailyTokenLimit": self.daily_token_limit,
            "dailyTokensToday": self.daily_tokens_today,
            "dailyLimitBlocked": self.daily_limit_blocked(),
            "dailyCreditLimit": self.daily_credit_limit,
            "dailyCreditsToday": self.daily_credits_today,
            "creditLimitReached": self.credit_limit_reached(),
            "modelTokenBlocked": sorted(self.blocked_model_names()),
            "freeModelCount": len(self.free_models or ()),
            "expiringWindowDays": self.expiring_window_days,
            "expiringSoonDays": self.soonest_expiring_days(),
            "inExpiringWindow": self.in_expiring_window(),
            "balanceParked": self.balance_until > time.time(),
            "balanceUntil": self.balance_until or None,
            "softStreak": int(self.soft_streak),
            "breakerFor": round(max(0.0, self.breaker_until - time.time())) or None,
            "degradeFor": round(max(0.0, self.degrade_until - time.time())) or None,
            "plan": self.plan,
            "lastCheckin": self.last_checkin,
            # 运行时探测：None=未探测（照常尝试）/ True / False（本区域无接口）
            "canCheckin": self.can_checkin(),
            "isTeam": self.is_team(),
            "orgLabel": self.org_label(),
            "checkedInToday": self._checkin_stamped_today(),
            "lastCheckinDate": str(self.last_checkin or "")[:10],
            "lastCreditsDelta": self.last_credits_delta,
            "lastCreditsDeltaAt": self.last_credits_delta_at,
            "checkinWhenDisabled": bool(self.checkin_when_disabled),
            "checkinCapability": ("unknown" if self.checkin_capability()[0] is None
                                  else ("available" if self.checkin_capability()[0]
                                        else "not_found")),
            "checkinReason": self.checkin_capability()[1],
            "userType": self.user_type,
            "machineId": derive_id(self.uid, "machine"),
            "sessionId": derive_id(self.uid, "session"),
            # issue #74：#69 只给 to_dict（写文件/导出）加了 note，public()
            # （面板 /accounts 的数据源）漏了——保存后当场能看见，15 秒后
            # 轮询覆盖就消失。纯展示字段，加进来没有副作用。
            "note": self.note,
            "proxyUrl": sanitize_proxy_url(self.proxy_url),
            "proxyError": self.proxy_error,
        }

    def save(self, directory, *, encrypt=None):
        base = Path(directory).resolve()
        base.mkdir(parents=True, exist_ok=True)
        safe_uid = re.sub(r"[^A-Za-z0-9_-]", "_", str(self.uid or "")).strip("_ ")
        if is_reserved_account_uid(safe_uid):
            # 双重防线：即使上游没拦住，落盘这一步也不许覆盖系统文件。
            raise ValueError("reserved account uid: %r" % safe_uid)
        name = (safe_uid or uuid.uuid4().hex) + ".json"
        path = base / name
        tmp = base / (name + ".tmp")
        if not (path.is_relative_to(base) and tmp.is_relative_to(base)):
            raise ValueError("invalid path for account save")
        # 并发保护：快照生成与加密全部移入 _SAVE_LOCK（配合 _state_lock 保证字段一致），
        # 防止锁外构造的旧快照在取得锁后逻辑覆盖已落盘的新凭证或停用状态；
        # 同时拒绝已失效（被删除/替换/VPC 取代）的旧对象写回磁盘。
        with _SAVE_LOCK:
            if getattr(self, "_superseded", False):
                return str(path)  # obsolete/deleted account cannot overwrite disk state
            with self._state_lock:
                payload = self.to_dict()
            use_enc = (
                (encrypt_accounts_enabled() or bool(getattr(self, "_encrypted_on_disk", False)))
                if encrypt is None else bool(encrypt)
            )
            if use_enc:
                from qoder_sign import protect_secret_str
                for field in ENCRYPTED_ACCOUNT_FIELDS:
                    val = payload.get(field)
                    if val:
                        payload[field] = protect_secret_str(val)
            fd, tmp_str = tempfile.mkstemp(prefix=name + ".", suffix=".tmp", dir=str(base))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(payload, ensure_ascii=False, indent=2))
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except OSError:
                        pass
                try:
                    os.chmod(tmp_str, 0o600)
                except OSError:
                    pass
                os.replace(tmp_str, path)
            except Exception:
                try:
                    os.remove(tmp_str)
                except OSError:
                    pass
                raise
            self._encrypted_on_disk = bool(use_enc)
            self.path = str(path)
        return self.path

    def delete(self):
        with _SAVE_LOCK:
            self._superseded = True
            target = self.path
            self.path = None
            if target and os.path.exists(target):
                os.remove(target)

    # -- 健康与冷却 --------------------------------------------------------
    def ready(self, model=None, allow_refresh=True):
        if not self.enabled or not self.access_token or self.proxy_error:
            return False
        if self.cooldown_until > time.time():
            return False
        if model and self.model_cooldowns.get(model, 0.0) > time.time():
            return False
        # ---- task-61：账号级预算护栏（纯内存读，无网络分支；R1）----
        if self.balance_until > time.time():       # 402 停放（UTC+8 10:00 解封）
            return False
        if self.breaker_until > time.time():       # task-74 硬错误熔断窗口（自动恢复）
            return False
        if self.reserve_blocked():                 # G1 余额地板
            return False
        if self.daily_limit_blocked():             # G2 当日 token 总额
            return False
        if self.credit_limit_blocked(model):       # G3 当日 credit（free 豁免）
            return False
        if self.model_token_limit_blocked(model):  # G4 单模型当日 token
            return False
        # ---- 护栏结束（下面才是 token 过期 -> refresh 的最后手段）----
        exp = self.expires_at
        if not exp:
            return True
        remaining = exp - time.time()
        if remaining > 240:          # 剩余 >4 分钟直接用（jt- 24h / dt- 30d）
            return True
        if not allow_refresh:
            return remaining > 0
        if remaining > 0:
            if self.refresh(min_valid_secs=240):
                return True
            if not self.enabled:
                return False
            return (self.expires_at or 0) > time.time()
        return bool(self.refresh(min_valid_secs=240))

    # -- 账号级预算护栏（task-61，全部纯内存读）------------------------------
    def reserve_blocked(self):
        """G1 余额地板：remain <= reserve 即停（含等号）。三道短路 -> 放行。"""
        reserve = self.reserve_credits
        if not reserve or reserve <= 0:
            return False
        cred = self.credits
        if not isinstance(cred, dict):
            return False
        # issue #39：团队账号「套餐已用满 + 共享池仍有余额」按有效余额判定，
        # 否则共享额度白有、账号被误停。
        if shared_unlimited(cred):
            # issue #67：组织共享池 cap=-1（不设上限）——地板护栏不该拦，
            # 而且必须是**显式**语义，不能靠「数字很大所以碰巧没触发」。
            return False
        remain = effective_remain(cred)
        if remain is None:
            return False
        try:
            return int(float(remain)) <= int(reserve)
        except (TypeError, ValueError):
            return False

    def _daily_usage_stale(self):
        day = getattr(self, "_daily_usage_day", "")
        return bool(day) and day != time.strftime("%Y-%m-%d")

    def note_daily_usage(self, tokens=0, credit=0.0, model=None, day=None):
        """Record an incremental same-day usage update in memory so daily guards fire immediately."""
        today = str(day or time.strftime("%Y-%m-%d"))[:10]
        try:
            t = max(0, int(tokens or 0))
        except (TypeError, ValueError):
            t = 0
        try:
            c = max(0.0, float(credit or 0.0))
        except (TypeError, ValueError):
            c = 0.0
        mkey = _canonical_usage_model_key(model, realm=self.realm) if model else ""
        with _QUOTA_LOCK:
            if self._daily_usage_day and self._daily_usage_day != today:
                self.daily_tokens_today = 0
                self.daily_credits_today = 0.0
                self.model_daily_tokens = {}
            self._daily_usage_day = today
            self.daily_tokens_today = int(self.daily_tokens_today or 0) + t
            self.daily_credits_today = round(float(self.daily_credits_today or 0.0) + c, 6)
            if mkey and t > 0:
                if not isinstance(self.model_daily_tokens, dict):
                    self.model_daily_tokens = {}
                self.model_daily_tokens[mkey] = int(self.model_daily_tokens.get(mkey) or 0) + t

    def daily_limit_blocked(self):
        """G2 当日 token 总额。计数 None = 未折叠 -> fail-open（R2）。"""
        limit = self.daily_token_limit
        if not limit or limit <= 0 or self._daily_usage_stale():
            return False
        used = self.daily_tokens_today
        if used is None:
            return False
        try:
            return int(used) >= int(limit)
        except (TypeError, ValueError):
            return False

    def model_is_free(self, model):
        """目录 is_free 名单命中（空 model 恒 False）。"""
        return bool(model) and model in (self.free_models or ())

    def credit_limit_reached(self):
        """G3a 当日 credit 总额（账号级事实，与模型无关）。"""
        limit = self.daily_credit_limit
        if not limit or limit <= 0 or self._daily_usage_stale():
            return False
        used = self.daily_credits_today
        if used is None:
            return False
        try:
            return float(used) >= float(limit)
        except (TypeError, ValueError):
            return False

    def credit_limit_blocked(self, model=None):
        """G3 当日 credit 的模型感知包装：额度爆了免费模型照跑（唯一反向条件）。"""
        if not model or self.model_is_free(model):
            return False
        return self.credit_limit_reached()

    def model_token_limit_blocked(self, model=None):
        """G4 单模型当日 token 额（按规范模型键汇总与查表，防别名/大小写/前缀绕过）。"""
        limit = self.model_daily_token_limit
        if not limit or limit <= 0 or not model or self._daily_usage_stale():
            return False
        per = self.model_daily_tokens
        if not isinstance(per, dict) or not per:
            return False
        target = _canonical_usage_model_key(model, realm=self.realm)
        if not target:
            return False
        total = 0
        matched = False
        for k, v in list(per.items()):
            if k == target or k == model or _canonical_usage_model_key(k, realm=self.realm) == target:
                try:
                    total += int(v or 0)
                    matched = True
                except (TypeError, ValueError):
                    continue
        if not matched:
            return False
        try:
            return int(total) >= int(limit)
        except (TypeError, ValueError):
            return False

    def blocked_model_names(self):
        """当前超额的模型名集合（只服务日志：状态翻转才打印）。"""
        limit = self.model_daily_token_limit
        if not limit or limit <= 0 or self._daily_usage_stale() \
                or not isinstance(self.model_daily_tokens, dict):
            return set()
        agg = {}
        for name, used in list(self.model_daily_tokens.items()):
            mkey = _canonical_usage_model_key(name, realm=self.realm) or str(name)
            try:
                agg[mkey] = agg.get(mkey, 0) + int(used or 0)
            except (TypeError, ValueError):
                continue
        return {mkey for mkey, total in agg.items() if total >= int(limit)}

    @staticmethod
    def _is_sota_model(model):
        """判断模型是否属于 SOTA / 高阶模型（供专属积分包优先匹配使用）。"""
        m = str(model or "").strip().lower()
        if not m or m == "auto":
            return True
        if any(tok in m for tok in ("lite", "fast", "flash", "mini", "nano", "haiku")):
            return False
        return any(tok in m for tok in (
            "claude", "cmodel", "opus", "sonnet",
            "gpt-5", "gpt5", "gmodel", "o3", "o4",
            "gemini", "kmodel", "ultimate", "performance", "efficient",
            "deepseek-v4", "glm-5", "kimi-k2.5", "minimax-m2.5",
        ))

    def _package_matches_model(self, pkg, model):
        """判断单个积分包是否适用于目标模型，返回 (applicable, exclusive_bonus)。"""
        if not isinstance(pkg, dict):
            return False, False
        raw_models = (
            pkg.get("models")
            or pkg.get("exclusive_models")
            or pkg.get("applicable_models")
        )
        m_low = str(model or "").strip().lower()
        if isinstance(raw_models, (list, tuple)) and raw_models:
            if not m_low or m_low == "auto":
                return True, True
            cands = {m_low}
            try:
                ck = _canonical_usage_model_key(m_low, realm=self.realm)
                if ck:
                    cands.add(str(ck).strip().lower())
            except Exception:
                pass
            for pat in raw_models:
                p = str(pat or "").strip().lower()
                if not p:
                    continue
                if any(fnmatch.fnmatchcase(c, p) for c in cands):
                    return True, True
            return False, False

        kind = str(pkg.get("kind") or "").strip().lower()
        name_low = str(pkg.get("name") or "").strip().lower()
        is_exclusive = (kind == "sota" or "sota" in name_low or "专属" in name_low or "dedicated" in name_low)
        if is_exclusive:
            if not m_low or self._is_sota_model(m_low):
                return True, True
            return False, False
        return True, False

    def expiring_credit_summary(self, now=None, model=None):
        """汇总账号名下所有「还有余额、有限有效期」的积分包（兼容 packages 与 composition）。

        严格守卫：
          · 跳过 no_expiry / package_code == "enterprise" / is_expired / available=False / unlimited；
          · 跳过 remain <= 0、exp >= _EXPIRY_NEVER_EPOCH 或已过期 (days < 0)；
          · 绝不把响应顶层 expiresAt 映射到包级（保留 S1 E3 守卫）；
          · 当传入 model 时，过滤不匹配的专属包，并为命中的专属/SOTA 临期包标记 matched_exclusive。
        """
        cred = self.credits
        empty = {
            "soonest_days": None,
            "soonest_exclusive_days": None,
            "expiring_remain": 0,
            "exclusive_remain": 0,
            "matched_exclusive": False,
            "packages": [],
        }
        if not isinstance(cred, dict):
            return empty
        # Prefer canonical normalized composition (retains models/available/unlimited/package_code)
        # to avoid double-counting against legacy packages with different Chinese display names.
        comp_src = cred.get("composition")
        pkg_src = cred.get("packages")
        if isinstance(comp_src, list) and comp_src:
            sources = list(comp_src)
        elif isinstance(pkg_src, list) and pkg_src:
            sources = list(pkg_src)
        else:
            return empty

        now = now if now is not None else time.time()
        seen = set()
        items = []
        best = None
        best_excl = None
        expiring_remain = 0
        exclusive_remain = 0

        for pkg in sources:
            if not isinstance(pkg, dict):
                continue
            if pkg.get("no_expiry") or pkg.get("is_expired") or pkg.get("unlimited"):
                continue
            if pkg.get("available") is False:
                continue
            if str(pkg.get("package_code") or "").lower() == "enterprise":
                continue
            try:
                remain = float(pkg.get("remain") or 0)
            except (TypeError, ValueError):
                remain = 0.0
            if remain <= 0:
                continue

            # Always prefer dynamic (expires_at - now) over static snapshot days_left
            # so packages age accurately between credit refreshes.
            days = None
            exp_norm = None
            exp = pkg.get("expires_at")
            if exp is None:
                exp = pkg.get("expireAt")
            if exp is not None:
                try:
                    exp_f = float(exp)
                except (TypeError, ValueError):
                    exp_f = None
                if exp_f is not None:
                    if exp_f >= _EXPIRY_NEVER_EPOCH:
                        continue
                    exp_norm = int(round(exp_f))
                    days = (exp_f - now) / 86400.0
            if days is None:
                raw_days = pkg.get("days_left")
                if raw_days is None:
                    continue
                try:
                    days = float(raw_days)
                except (TypeError, ValueError):
                    continue
            if days <= 0:
                continue

            if model is not None:
                applicable, excl_bonus = self._package_matches_model(pkg, model)
                if not applicable:
                    continue
            else:
                _, excl_bonus = self._package_matches_model(pkg, None)

            dedup_key = (
                str(pkg.get("name") or "").strip(),
                int(remain),
                exp_norm if exp_norm is not None else round(days, 2),
            )
            if dedup_key in seen:
                continue
            seen.add(dedup_key)

            items.append({
                "name": str(pkg.get("name") or "额度"),
                "kind": str(pkg.get("kind") or "pack"),
                "remain": int(remain),
                "days_left": round(days, 2),
                "exclusive": bool(excl_bonus),
            })
            expiring_remain += int(remain)
            if best is None or days < best:
                best = days
            if excl_bonus:
                exclusive_remain += int(remain)
                if best_excl is None or days < best_excl:
                    best_excl = days

        items.sort(key=lambda x: (x["days_left"], not x["exclusive"], -x["remain"]))
        return {
            "soonest_days": best,
            "soonest_exclusive_days": best_excl,
            "expiring_remain": expiring_remain,
            "exclusive_remain": exclusive_remain,
            "matched_exclusive": best_excl is not None,
            "packages": items,
        }

    def soonest_expiring_days(self, now=None, model=None):
        """「还有余额、最早到期」的积分包剩余天数；无法判断返回 None。"""
        return self.expiring_credit_summary(now=now, model=model)["soonest_days"]

    def in_expiring_window(self, now=None, model=None, window_days=None):
        """是否落在「即将过期」窗口内（window <= 0 直接 False 短路）。"""
        window = window_days if (window_days is not None and window_days > 0) else self.expiring_window_days
        if not window or window <= 0:
            return False
        soonest = self.soonest_expiring_days(now=now, model=model)
        return soonest is not None and soonest <= float(window)

    def quota_blocked(self, model=None):
        """四条护栏的汇总：返回命中的那条（""=未命中）。面板用。"""
        if self.reserve_blocked():
            return "reserve"
        if self.daily_limit_blocked():
            return "daily_tokens"
        if self.credit_limit_blocked(model):
            return "daily_credits"
        if self.model_token_limit_blocked(model):
            return "model_tokens"
        return ""

    def note_balance_cooled(self, detail="", until=None):
        """402 停放：停到**本仓的额度重置窗口**（UTC+8 每日 10:00，R5）。

        与 G1 是两套机制（G1 预防性、无时钟；这里事后停放）。短冷却无意义——
        额度每日重置，几分钟后放出去只会再撞一次 402。
        """
        deadline = float(until) if until else float(next_checkin_window()[0])
        if deadline > self.balance_until:
            self.balance_until = deadline
        self.balance_reason = str(detail or "")[:200]
        return self.balance_until

    def revive_balance_cooldown(self):
        """只有**余额刷新看到 remain > 0** 才解 402 停放（不是通用 clear_error）。"""
        if not self.balance_until:
            return False
        cred = self.credits
        # issue #39：团队账号可能套餐 remain=0 但共享池仍有余额——按有效余额解封。
        if shared_unlimited(cred):
            # issue #67：无限共享池 = 有可用额度，402 停放应立即解除。
            self.balance_until = 0.0
            self.balance_reason = ""
            return True
        remain = effective_remain(cred)
        try:
            if remain is None or float(remain) <= 0:
                return False
        except (TypeError, ValueError):
            return False
        self.balance_until = 0.0
        self.balance_reason = ""
        return True

    def note_error(self, message, cooldown=60, single_account=False, model=None, until=None):
        """记录一次错误并设置冷却；**返回实际生效的冷却秒数**（#29）。

        日志要打真值：单号池（single_account）会被压到 3s，照请求值打会把
        3s 显示成 60s，误导 429/503 的排查。返回值对既有调用方零影响
        （它们都是语句式调用、忽略返回值）。
        """
        self.last_error = str(message)[:200]
        if model:
            wait = max(1.0, float(until) - time.time()) if until else (
                3.0 if single_account else float(cooldown))
            self.model_cooldowns[model] = time.time() + wait
            return wait
        actual_cooldown = 3 if single_account else cooldown
        self.cooldown_until = time.time() + actual_cooldown
        return actual_cooldown

    def throttle_wait(self, model=None):
        """Seconds until this account can serve `model` again (0 = right now)."""
        if not self.enabled or not self.access_token:
            return 0.0
        now = time.time()
        wait = max(0.0, self.cooldown_until - now,
                   self.breaker_until - now)
        if model:
            wait = max(wait, max(0.0, self.model_cooldowns.get(model, 0.0) - now))
        return wait

    def clear_error(self, model=None):
        if model:
            self.model_cooldowns.pop(model, None)
        else:
            self.model_cooldowns.clear()
        if self.last_error or self.cooldown_until:
            self.last_error = ""
            self.cooldown_until = 0

    # -- 失败治理三族（task-74；状态写入统一走 _QUOTA_LOCK）------------------
    def note_soft_rate(self, message):
        """三族一：账号级软限流（429 类）→ 指数退避，复用 cooldown_until。

        第 n 次连续软限流退避 min(600 * 2^(n-1), 7200) 秒（封顶 2 小时）。
        复位：note_success() 立即清零；或退避自然到期。退避不是封禁——本方
        法绝不改 enabled，账号只是稍后再试。
        """
        with _QUOTA_LOCK:
            self.last_error = str(message)[:200]
            self.soft_streak += 1
            wait = soft_backoff(self.soft_streak)
            deadline = time.time() + wait
            if deadline > self.cooldown_until:
                self.cooldown_until = deadline
        return wait

    def note_failure(self, message):
        """三族二：硬错误熔断——连续 >= BREAKER_THRESHOLD 次才起跳窗口。

        窗口期间 ready() 直接 False（不再重试）；窗口过后自动恢复（连续失败
        越多窗口越长，封顶 6 小时）。复位：note_success() 清计数与窗口。
        注意：凭证永久失效（session dead）仍走既有 enabled=False 路径，不是
        本族——那是必须重新登录，不是稍后自愈。
        """
        with _QUOTA_LOCK:
            self.last_error = str(message)[:200]
            self.fails += 1
            if self.fails >= BREAKER_THRESHOLD:
                wait = breaker_backoff(self.fails)
                deadline = time.time() + wait
                if deadline > self.breaker_until:
                    self.breaker_until = deadline
        return self.breaker_until

    def note_unknown_failure(self, message):
        """三族三：未知错误降权窗口——不是不可用。

        连续 >= DEGRADE_THRESHOLD 次后进入降权窗口：ready() 不受影响（账号仍
        可用），但 AccountPool._rotate_pick 两轮扫描会先跳过降权中的账号，只
        有没有更健康候选时才回落使用它（不楔死）。同时喂熔断计数（未知也可
        能真是硬错误）。复位：note_success() 清零；窗口自然到期隐式恢复。
        """
        with _QUOTA_LOCK:
            self.last_error = str(message)[:200]
            self.degrade_count += 1
            self.fails += 1
            now = time.time()
            if self.degrade_count >= DEGRADE_THRESHOLD:
                wait = degrade_backoff(self.degrade_count)
                deadline = now + wait
                if deadline > self.degrade_until:
                    self.degrade_until = deadline
            if self.fails >= BREAKER_THRESHOLD:
                wait = breaker_backoff(self.fails)
                deadline = now + wait
                if deadline > self.breaker_until:
                    self.breaker_until = deadline
        return self.degrade_until

    def degraded(self, now=None):
        """是否处于降权窗口（供选号排序降权；非阻断，不参与 ready）。"""
        now = now if now is not None else time.time()
        return self.degrade_until > now

    def note_success(self, model=None):
        """一次成功请求清空全部账号级惩罚（三族计数 + 软冷却 + 模型冷却）。

        三族的统一复位入口：成功后 soft_streak / fails / degrade_count 归零、
        breaker / degrade 窗口清零。刻意不动 balance_until——402 停放专属，
        只由 revive_balance_cooldown() 在余额刷新看到 remain>0 时解除（两套
        机制不合并，见 03 文档 2.9.4 的移植约定）。
        """
        with _QUOTA_LOCK:
            if model:
                self.model_cooldowns.pop(model, None)
            self.soft_streak = 0
            self.fails = 0
            self.degrade_count = 0
            self.breaker_until = 0.0
            self.degrade_until = 0.0
            self.last_error = ""
            self.cooldown_until = 0.0



# ---------------------------------------------------------------------------
# AccountPool & SessionAffinity (live in qoder_account_pool.py)
# ---------------------------------------------------------------------------
_ACTIVE_POOL = None

from qoder_account_pool import (  # noqa: E402,F401
    AccountPool,
    SessionAffinity,
    _pool_accounts_snapshot,
    add_to_pool,
)

# Local desktop credential scanning and bulk import/export live in qoder_account_import.py.
from qoder_account_import import (  # noqa: E402,F401
    EXPORT_FORMAT,
    EXPORT_VERSION,
    _EXPORT_METADATA_FIELDS,
    _cli_path_vpc,
    _coerce_account_rows,
    _import_desktop_file,
    _import_scanned_desktop_credential,
    _load_app_auth,
    _load_cli_user,
    _read_chromium_os_crypt_key,
    _roaming_app_dir,
    _scan_cli_auth_dirs,
    account_to_export,
    build_export_document,
    decrypt_accounts_in_dir,
    encrypt_accounts_in_dir,
    import_desktop_credential,
    import_local_credential_file,
    normalise_import_row,
    normalize_import_account,
    scan_desktop_credentials,
)
