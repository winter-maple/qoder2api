"""Upstream COSY transport client, multi-account failover, and team/traffic lease guard.

Extracted from qoder_proxy.py. Contains team/enterprise concurrency guard (#56),
adaptive traffic throttle state, realm inference routing, and open_upstream().
All symbols remain re-exported on qoder_proxy for full backward compatibility.
"""
import json
import os
import random
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import qoder_accounts
import qoder_http_pool
import qoder_image_upload
import qoder_keepalive
import qoder_routing
import qoder_settings
import qoder_sign
import qoder_traffic_guard
import qoder_webhooks

from qoder_accounts import gateway_candidates
from qoder_request_norm import reasoning_request
from qoder_sign import qoder_encode as _qoder_encode_orig
from qoder_tool_recovery import UpstreamStatus
from qoder_upstream_policy import (
    PayloadTooLarge,
    RateLimited,
    UpstreamQueued,
)


from qoder_runtime import get_runtime as _p, resolve_attr as _px


def qoder_encode(*args, **kwargs):
    return _px("qoder_encode", _qoder_encode_orig)(*args, **kwargs)


def _upstream_connect_timeout():
    """上游建连/代理 CONNECT/TLS 握手超时（秒，QD_UPSTREAM_CONNECT_TIMEOUT，默认 15s）。"""
    try:
        raw = os.environ.get("QD_UPSTREAM_CONNECT_TIMEOUT")
        if raw is not None and str(raw).strip():
            return max(2.0, min(120.0, float(raw)))
    except (TypeError, ValueError):
        pass
    return 15.0


def _upstream_header_timeout():
    """上游首响 HTTP 头超时（秒，QD_UPSTREAM_HEADER_TIMEOUT，默认 120s）。

    流式响应头到达后由连接池立即恢复完整 600s 流读超时；该上限仅防止网关或代理
    在首响前静默假死拖到 300–600s 才触发备用主机切换。
    """
    try:
        raw = os.environ.get("QD_UPSTREAM_HEADER_TIMEOUT")
        if raw is not None and str(raw).strip():
            return max(15.0, min(600.0, float(raw)))
    except (TypeError, ValueError):
        pass
    return 120.0


def _dns_resolve_timeout(*args, **kwargs):
    return _p()._dns_resolve_timeout(*args, **kwargs)

def _get_cosy_session(*args, **kwargs):
    return _p()._get_cosy_session(*args, **kwargs)

def _is_first_token_timeout(*args, **kwargs):
    return _p()._is_first_token_timeout(*args, **kwargs)

def _is_image_conversion_timeout(*args, **kwargs):
    return _p()._is_image_conversion_timeout(*args, **kwargs)

def _is_paid_confirm_required(*args, **kwargs):
    return _p()._is_paid_confirm_required(*args, **kwargs)

def _take_paid_confirm_retry(*args, **kwargs):
    return _p()._take_paid_confirm_retry(*args, **kwargs)

def _is_request_fault(*args, **kwargs):
    return _p()._is_request_fault(*args, **kwargs)

def _is_transient_transport(*args, **kwargs):
    return _p()._is_transient_transport(*args, **kwargs)

def _is_transient_upstream(*args, **kwargs):
    return _p()._is_transient_upstream(*args, **kwargs)

def _is_upstream_model_rejection(*args, **kwargs):
    return _p()._is_upstream_model_rejection(*args, **kwargs)

def _model_names_for_gate(*args, **kwargs):
    return _p()._model_names_for_gate(*args, **kwargs)

def _note_gateway_host_failure(*args, **kwargs):
    return _p()._note_gateway_host_failure(*args, **kwargs)

def _note_gateway_host_success(*args, **kwargs):
    return _p()._note_gateway_host_success(*args, **kwargs)

def _note_quota_cooldown(*args, **kwargs):
    return _p()._note_quota_cooldown(*args, **kwargs)

def _order_gateway_hosts(*args, **kwargs):
    return _p()._order_gateway_hosts(*args, **kwargs)

def _queue_scope(*args, **kwargs):
    return _p()._queue_scope(*args, **kwargs)

def _queue_wait_seconds(*args, **kwargs):
    return _p()._queue_wait_seconds(*args, **kwargs)

def _realm_ready_total(*args, **kwargs):
    return _p()._realm_ready_total(*args, **kwargs)

def _short_error_cooldown_wait(*args, **kwargs):
    return _p()._short_error_cooldown_wait(*args, **kwargs)

def _take_image_retry(*args, **kwargs):
    return _p()._take_image_retry(*args, **kwargs)

def assign_prefix_session(*args, **kwargs):
    return _p().assign_prefix_session(*args, **kwargs)

def auto_realm_reason(*args, **kwargs):
    return _p().auto_realm_reason(*args, **kwargs)

def build_qoder_body(*args, **kwargs):
    return _p().build_qoder_body(*args, **kwargs)

def conversation_identity(*args, **kwargs):
    return _p().conversation_identity(*args, **kwargs)

def derive_affinity_key(*args, **kwargs):
    return _p().derive_affinity_key(*args, **kwargs)

def detect_model_realm(*args, **kwargs):
    return _p().detect_model_realm(*args, **kwargs)

def exclusive_realm(*args, **kwargs):
    return _p().exclusive_realm(*args, **kwargs)

def fallback_realm_by_accounts(*args, **kwargs):
    return _p().fallback_realm_by_accounts(*args, **kwargs)

def log(*args, **kwargs):
    return _p().log(*args, **kwargs)

def note_queue_observation(*args, **kwargs):
    return _p().note_queue_observation(*args, **kwargs)

def note_risk(*args, **kwargs):
    return _p().note_risk(*args, **kwargs)

def queue_mode(*args, **kwargs):
    return _p().queue_mode(*args, **kwargs)

def realm_model_throttled(*args, **kwargs):
    return _p().realm_model_throttled(*args, **kwargs)

def resolve_request_model(*args, **kwargs):
    return _p().resolve_request_model(*args, **kwargs)

def retry_after_seconds(*args, **kwargs):
    return _p().retry_after_seconds(*args, **kwargs)

def validate_public_http_url(*args, **kwargs):
    return _p().validate_public_http_url(*args, **kwargs)


# ---------------------------------------------------------------------------
# issue #56：团队/企业订阅「自己工作用」的风险收敛
#
# 能避的风险（本模块负责）：
#   1) 单席位**并发打爆** —— 团队套餐按席位限流，一个账号被多路并发很容易撞
#      10605/RESOURCE_LIMIT；这里给每账号一个并发闸门（默认 1）。
#   2) **机器枪式**请求节奏 —— 请求启动之间加最小间隔 + 抖动，避免固定频率特征。
#   3) **误共享** —— 记录同一账号来自多少个不同客户端 IP；超过阈值打 WARN，
#      提醒你可能有人共用这把 Key（组织审计最先看到的就是这个）。
# 不能避的：额度归属、组织后台可见性、席位被回收、以及条款层面的问题。
# ---------------------------------------------------------------------------
_CLIENT_CTX = threading.local()
_TEAM_GUARD_LOG_LOCK = threading.Lock()
_TEAM_GUARD_LOG = {"warned_wait": False, "ips": {}}


def _team_guard_mode():
    raw = str(os.environ.get("QD_TEAM_GUARD") or "auto").strip().lower()
    if raw in ("1", "on", "true", "yes", "enable", "enabled"):
        return "on"
    if raw in ("0", "off", "false", "no", "disable", "disabled"):
        return "off"
    return "auto"


def _team_max_concurrency():
    try:
        configured = qoder_settings.team_max_concurrency(_p().ACCOUNTS_DIR)
        if configured is not None:
            return configured
    except Exception:
        pass
    try:
        return max(1, int(os.environ.get("QD_TEAM_MAX_CONCURRENCY") or 1))
    except Exception:
        return 1


def _team_min_gap():
    try:
        return max(0.0, float(os.environ.get("QD_TEAM_MIN_GAP_MS") or 400) / 1000.0)
    except Exception:
        return 0.4


def _is_team_account(account):
    """团队/企业账号判定（issue #56 / #90）。

    口径与 Account.is_team() 同源：组织字段（OAuth 登录即带）> userType > 共享额度池。
    issue #90 起因：userinfo 根本不返回 user_type，企业号只靠 userType 判定会漏，
    结果团队闸门/共享额度都不生效。
    """
    if account is None:
        return False
    probe = getattr(account, "is_team", None)
    if callable(probe):
        try:
            return bool(probe())
        except Exception:
            pass
    ut = str(getattr(account, "user_type", "") or "").lower()
    if "team" in ut or "enterprise" in ut:
        return True
    if str(getattr(account, "organization_id", "") or "").strip() \
            or str(getattr(account, "organization_name", "") or "").strip():
        return True
    cred = getattr(account, "credits", None)
    if isinstance(cred, dict):
        shared = cred.get("shared")
        if isinstance(shared, dict) and (shared.get("size")
                                        or shared.get("unlimited")):
            return True
        for pkg in cred.get("packages") or []:
            if isinstance(pkg, dict) and pkg.get("name") == "共享额度":
                return True
    return False


def _traffic_guard_mode():
    """issue #64：把「团队账号并发闸门」扩展成**对所有账号**生效的流量守卫。

    出口/IP 我们控制不了，但「自己把某个号打到并发过高/节奏异常」是能控的：
    - on   ：所有账号都走闸门（推荐给 intl / 数据中心出口场景）
    - off  ：全部关闭
    - 未设置：保持旧行为（只对团队账号生效）
    """
    raw = str(os.environ.get("QD_TRAFFIC_GUARD") or "").strip().lower()
    if raw in ("1", "on", "true", "yes", "enable", "enabled"):
        return "on"
    if raw in ("0", "off", "false", "no", "disable", "disabled"):
        return "off"
    return ""


_ADAPTIVE_THROTTLE = qoder_traffic_guard.AdaptiveThrottle()


def _team_guard_on(account):
    _traffic_guard_mode = _px("_traffic_guard_mode", globals()["_traffic_guard_mode"])
    forced = _traffic_guard_mode()
    if forced == "on":
        return True
    if forced == "off":
        return False
    mode = _team_guard_mode()
    if mode == "off":
        return False
    if mode == "on":
        return True
    return _is_team_account(account)


def _pop_pending_soft_lease(account):
    """取回本线程刚由 _team_acquire 登记的软放行租约 ID（一次性消费）。"""
    pending = getattr(_CLIENT_CTX, "pending_soft_lease", None)
    _CLIENT_CTX.pending_soft_lease = None
    if isinstance(pending, tuple) and len(pending) == 2 and pending[0] is account:
        return pending[1]
    return None


def _team_acquire(account, model=""):
    """拿一个账号并发租约（并发闸门 + 最小间隔 + 自适应节流 + 有上限软放行）。

    主租约返回非空租约 ID；超时进入有上限软放行时把软租约登记在线程上下文并返回
    None（保持既有 fail-open 约定，由 open_upstream 取出并在响应关闭时释放）；
    触及软放行硬上限时抛出 TrafficGuardRejected。
    """
    _traffic_guard_mode = _px("_traffic_guard_mode", globals()["_traffic_guard_mode"])
    _CLIENT_CTX.pending_soft_lease = None
    if not _team_guard_on(account):
        return None
    try:
        wait_secs = float(os.environ.get("QD_TEAM_WAIT_SECS") or 30)
    except Exception:
        wait_secs = 30.0
    t_enabled = qoder_traffic_guard.adaptive_throttle_enabled(_traffic_guard_mode())

    def _on_warn(kind, eff_limit, active, hard_cap):
        if kind == "soft":
            should_log = False
            with _TEAM_GUARD_LOG_LOCK:
                if not _TEAM_GUARD_LOG["warned_wait"]:
                    _TEAM_GUARD_LOG["warned_wait"] = True
                    should_log = True
            if should_log:
                log("team guard: concurrency limit %d reached for %s - "
                    "using bounded soft lease (%d/%d)"
                    % (eff_limit, account.uid[:8], active, hard_cap),
                    level="WARN", tag="chat")
        else:
            log("team guard: hard concurrency cap %d/%d reached for %s - rejecting with 429"
                % (active, hard_cap, account.uid[:8]), level="WARN", tag="chat")

    try:
        lid, is_soft = qoder_traffic_guard.acquire_lease(
            account,
            base_limit=_team_max_concurrency(),
            base_gap=_team_min_gap(),
            wait_secs=wait_secs,
            soft_mult=qoder_traffic_guard.soft_limit_multiplier(),
            throttle=_ADAPTIVE_THROTTLE,
            throttle_enabled=t_enabled,
            log_warn=_on_warn,
        )
        if is_soft:
            _CLIENT_CTX.pending_soft_lease = (account, lid)
            return None
        return lid
    except qoder_traffic_guard.TrafficGuardRejected:
        raise
    except Exception:
        return None


def _team_release(account, lease):
    qoder_traffic_guard.release_lease(account, lease)


def _team_note_client(account):
    """记录本账号见过的客户端 IP；过多说明可能被共用（issue #56）。"""
    if not _team_guard_on(account):
        return
    try:
        ip = getattr(_CLIENT_CTX, "ip", None)
        if not ip:
            return
        now = time.time()
        with account._team_lock:
            seen = {k: v for k, v in
                    (getattr(account, "team_client_ips", {}) or {}).items()
                    if now - v < 3600}
            seen[ip] = now
            account.team_client_ips = seen
            n = len(seen)
        limit = int(os.environ.get("QD_TEAM_MAX_CLIENTS") or 3)
        if n > limit:
            key = account.uid[:8]
            should_log = False
            with _TEAM_GUARD_LOG_LOCK:
                ips_map = _TEAM_GUARD_LOG["ips"]
                if len(ips_map) > 512:
                    stale_keys = [k for k, ts in ips_map.items() if now - ts > 3600]
                    for k in stale_keys:
                        ips_map.pop(k, None)
                    if len(ips_map) > 512:
                        ips_map.clear()
                last = ips_map.get(key, 0)
                if now - last > 1800:
                    ips_map[key] = now
                    should_log = True
            if should_log:
                log("team guard: account %s used from %d distinct clients in "
                    "the last hour - if this is a shared key, the org audit "
                    "will see it (issue #56)" % (account.uid[:8], n),
                    level="WARN", tag="chat")
    except Exception:
        pass


def _abort_upstream(resp):
    """Best-effort abort of a blocking upstream response (pooled or raw urllib HTTPResponse)."""
    if resp is None:
        return
    abort_fn = getattr(resp, "abort", None)
    if callable(abort_fn):
        try:
            abort_fn()
            return
        except Exception:
            pass
    # Raw urllib / http.client HTTPResponse (QD_HTTP_POOL=off or VPC host):
    # shut down and close the underlying raw socket so a blocked _reader thread exits promptly.
    for attr_chain in (("fp", "raw", "_sock"), ("fp", "_sock"), ("_sock",), ("sock",)):
        cur = resp
        for attr in attr_chain:
            cur = getattr(cur, attr, None)
            if cur is None:
                break
        if cur is not None:
            try:
                if hasattr(cur, "shutdown"):
                    cur.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                if hasattr(cur, "close"):
                    cur.close()
                return
            except Exception:
                pass
    closer = getattr(resp, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:
            pass


class _TeamLeaseResp(object):
    """把响应包一层：流式迭代与读阻塞期间周期心跳续租，关闭/退出时释放租约（issue #56）。"""

    _HEARTBEAT_INTERVAL = 30.0

    def __init__(self, resp, account, lease, heartbeat_token=None):
        self._resp = resp
        self._account = account
        self._lease = lease
        self._last_touch = time.monotonic()
        self._closed = False
        if heartbeat_token is not None:
            self._hb_token = heartbeat_token
            qoder_traffic_guard.bind_heartbeat_owner(heartbeat_token, self)
        else:
            self._hb_token = qoder_traffic_guard.register_heartbeat(
                account, lease, interval=self._HEARTBEAT_INTERVAL, owner=self)

    def _maybe_touch(self):
        now = time.monotonic()
        if now - self._last_touch >= self._HEARTBEAT_INTERVAL:
            self._last_touch = now
            qoder_traffic_guard.touch_lease(self._account, self._lease)

    def __getattr__(self, name):
        return getattr(self._resp, name)

    def __iter__(self):
        for chunk in self._resp:
            self._maybe_touch()
            yield chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def abort(self):
        """主动中断底层读阻塞（不提前释放租约，留给 close() 在读线程退出后释放）。"""
        _abort_upstream(self._resp)

    def close(self):
        _team_release = _px("_team_release", globals()["_team_release"])
        if self._closed:
            return
        self._closed = True
        hb_token = self._hb_token
        self._hb_token = None
        if hb_token is not None:
            qoder_traffic_guard.unregister_heartbeat(hb_token)
        try:
            self._resp.close()
        finally:
            _team_release(self._account, self._lease)




def _inference_realm(model, target_realm, allowed_uids):
    realm = target_realm or detect_model_realm(model) or _p().CURRENT_REALM
    owner = exclusive_realm(model)
    if owner and realm != owner:
        raise UpstreamStatus(400, "model is only available in realm '%s'; refusing cross-realm fallback" % owner)
    if target_realm:
        return realm
    if _p().POOL and allowed_uids is not None:
        other = "intl" if realm == "cn" else "cn"
        if (not owner and _p().POOL.count_ready(realm, model=model, allowed_uids=allowed_uids) == 0
                and _p().POOL.count_ready(other, model=model, allowed_uids=allowed_uids) > 0):
            return other
        return realm
    return fallback_realm_by_accounts(realm, model)


def open_upstream(payload, session_key=None, target_realm=None, usage_ctx=None,
                  only_account=None, on_queue=None):
    """构造 COSY 签名请求并打开上游 SSE。返回 (resp, account, encoded)。

    usage_ctx：可选**出参** dict。传入时回填本次请求的推理档位审计信息
    （effort_requested = 客户端原值；effort = 实际写进上游 parameters 的值，
    None 表示未下发）。不传 = 与改动前逐字节一致（旧调用点全部不传）。

    账号轮换规则：
      - 401/403：凭证被拒 -> 冷却该账号（单账号池时短冷却）换号
      - 429    ：模型粒度频控 -> 解析 reset 时间做模型冷却换号
      - 418/5xx/provider_error（瞬时上游故障）-> 同账号快速重试 2 次
                （1s/2s 退避），仍失败短冷却(15s/单账号3s)换号
      - 其他 4xx（客户端参数/请求形态问题）-> 快速失败，冷却换号，不重试；
        其中请求自身的确定性错误（413 出站超限/参数非法/内容审核，见
        _is_request_fault）换号结果不变：不冷却不换号，直接抛给客户端
      - 熔断/降权三族记账（note_failure/note_unknown_failure）延迟到同一
        请求换号成功后才落账：全池同样失败（断网/上游整体故障）不计入，
        避免网络恢复后全池仍被熔断锁死
    全部账号失败后抛 RateLimited 或最后一个错误。
    """
    urllib = _p().urllib
    time = _p().time
    _team_acquire = _px("_team_acquire", globals()["_team_acquire"])
    _team_note_client = _px("_team_note_client", globals()["_team_note_client"])
    _team_release = _px("_team_release", globals()["_team_release"])
    _traffic_guard_mode = _px("_traffic_guard_mode", globals()["_traffic_guard_mode"])
    if usage_ctx is None:
        usage_ctx = {}
    model = str(payload.get("model") or "")
    route = None
    allowed_uids = None
    if _p().POOL is not None:
        entry = usage_ctx.get("_key_entry") or getattr(_CLIENT_CTX, "key_entry", None) or {}
        if only_account is None or entry:
            try:
                _route_names = _model_names_for_gate(
                    model, realm=target_realm, include_raw_on_resolve=False)
                route = qoder_routing.resolve(
                    _p().ACCOUNTS_DIR, list(_p().POOL.accounts), model,
                    key=entry, explicit_realm=target_realm,
                    model_names=_route_names)
            except ValueError as error:
                raise UpstreamStatus(503, "routing configuration error: " + str(error))
            allowed_uids = route["allowed_uids"]
            if allowed_uids is not None and not allowed_uids:
                raise UpstreamStatus(403, "API Key / routing account scope has no eligible account")
            if route["realm"]:
                target_realm = route["realm"]
            usage_ctx["route_rule"] = (route["matched"] or {}).get("id") or ""
            if only_account is not None and allowed_uids is not None and only_account.uid not in allowed_uids:
                raise UpstreamStatus(403, "account is outside API Key / routing scope")
    # issue #128：整段对话复用同一上游会话身份（拿不到就 None = 旧行为）
    _conv = conversation_identity(payload, session_key)
    if only_account is not None and not target_realm:
        # issue #86：钉死账号时区域跟随该账号（自动路由可能把它换掉）
        target_realm = getattr(only_account, "realm", "") or None
    realm = _inference_realm(model, target_realm, allowed_uids)
    if not target_realm and realm != _p().CURRENT_REALM:
        log("request routed to realm %s (default=%s, model=%r)"
            % (realm, _p().CURRENT_REALM, model), tag="realm")
        usage_ctx["realm_reason"] = auto_realm_reason(model, realm)
    try:
        model_key = resolve_request_model(model, realm=realm)
    except ValueError as exc:
        raise UpstreamStatus(400, str(exc))
    usage_ctx.update(requested_model=model, upstream_model_key=model_key,
                     resolved_model=None)

    # issue #86：钉死账号时用它构造请求体（身份类字段必须与被测号一致）；
    # 否则用无副作用的 representative()，避免提前推进 POOL._cursor / 权重导致偶数池饿死。
    if only_account is not None:
        representative = only_account
    elif _p().POOL is not None:
        _rep_kw = {"allowed_uids": allowed_uids} if allowed_uids is not None else {}
        if callable(getattr(_p().POOL, "representative", None)):
            representative = _p().POOL.representative(realm=realm, **_rep_kw)
        else:
            representative = _p().POOL.pick(realm=realm, **_rep_kw)
    else:
        representative = None
    body_obj = build_qoder_body(payload, representative, model_key, realm=realm,
                                  conversation=_conv)
    if usage_ctx is not None:
        # 实际下发档位直接取自请求体（build_qoder_body 只在 norm 非 None 时写入），
        # 与真实出站内容同源，不做二次推算。
        usage_ctx["effort_requested"], usage_ctx["reasoning_intent"] = reasoning_request(payload)
        usage_ctx["effort"] = (body_obj.get("parameters") or {}).get(
            "reasoning_effort")
        # #26：本次实际出口（自动路由后可能与请求开始时不同）—— 调用方据此
        # 在响应头/日志里对用户可见，也让 usage 行与真实出账区一致。
        usage_ctx["realm"] = realm
        if route:
            usage_ctx["route_strategy"] = str(route.get("strategy") or "round-robin")
            if isinstance(route.get("matched"), dict):
                usage_ctx["route_rule"] = str(route["matched"].get("name") or route["matched"].get("id") or "")[:80]
    # Size only: custom encoding preserves padded Base64 length. Do not allocate
    # the encoded multi-MB body here: account/session fields are still provisional.
    # When official OSS image pre-upload is active for inline images, defer the wire
    # size check until after OSS URL substitution shrinks multi-MB data URIs.
    _can_oss_upload = (
        qoder_image_upload.enabled()
        and urllib.request.urlopen is _p()._ORIG_URLOPEN
        and qoder_image_upload.has_inline_images(body_obj.get("messages"))
    )
    if not _can_oss_upload:
        _plain = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
        _size = 4 * ((len(_plain) + 2) // 3)
        del _plain
        # issue #59：超限就地报 413，不发网络请求、不轮询账号（Broken pipe 会打爆账号池）
        if _size > _p().MAX_UPSTREAM_BODY_BYTES:
            log("outbound payload too large (%d bytes > %d) - refusing to send "
                "(issue #59)" % (_size, _p().MAX_UPSTREAM_BODY_BYTES),
                level="WARN", tag="chat")
            raise PayloadTooLarge(_size, _p().MAX_UPSTREAM_BODY_BYTES)

    client_session_key = session_key
    route_policy_active = bool(route and (route.get("configured") or route.get("tiers"))) and only_account is None
    route_policy = route.get("policy", {}) if route_policy_active else {}
    if not session_key:
        session_key = derive_affinity_key(body_obj.get("messages"))
        if session_key and _p().AFFINITY_DEBUG:
            log("affinity: derived %s for %d msgs"
                % (session_key, len(body_obj.get("messages") or [])))

    # issue #86：钉死账号按单账号池处理（冷却压到 3s、不跨号轮换）
    total = 1 if only_account is not None else _realm_ready_total(realm, model)
    if only_account is None and _p().POOL and allowed_uids is not None:
        total = _p().POOL.count_ready(realm, model=model, allowed_uids=allowed_uids)
    tried = set()
    route_round = 0
    route_round_retries = route_policy.get("request_retry", 0)
    route_account_cap = route_policy.get("max_retry_accounts", 0)
    route_affinity_key = session_key if route_policy.get("session_affinity", True) else None
    route_round_size = min(total, route_account_cap) if route_account_cap else total
    route_iteration_budget = (max(1, route_round_size)+2)*(1+route_round_retries) if route_policy_active else total+2
    last_error = None
    last_guard_exc = None
    last_429 = None
    last_429_detail = ""
    last_queue_wait = 0        # 队列 403（10605）解析出的 retryAfterSeconds
    # 排队预算按**请求**计（不是按账号）：否则 N 个账号各等满 6 轮，
    # 单请求会被拖到 3N 分钟（现场就出现过 197s）。
    queue_tries = 0
    queue_start = time.time()
    waited_cool = False
    # 熔断/降权三族（note_failure/note_unknown_failure）先记进 blame，延迟到
    # 「同一请求换号成功」才落账：全部账号同样失败时（本机断网、上游整体
    # 故障、超大包被 RST），逐个记账会把全池误打进 30 分钟熔断，网络恢复也
    # 解不开。换号后成功了，才说明先前失败的账号确实有问题。
    blame = []                     # [(绑定方法, message)]

    # 额外 +2 次迭代预算：只供“短错误冷却等待续上”使用（正常轮换仍由
    # tried 集合自然终止）。
    only_account_require_ready = bool(usage_ctx.get("_only_account_require_ready"))
    for _ in range(route_iteration_budget):
        if only_account is not None:
            if only_account_require_ready:
                # 缓存保活等非诊断指定账号入口：必须校验池内当前对象身份、启用状态与完整 ready(model) 护栏。
                live = _p().POOL.get(only_account.uid) if _p().POOL is not None else only_account
                if (live is not only_account
                        or getattr(only_account, "_superseded", False)
                        or not only_account.enabled
                        or not only_account.ready(model=model, allow_refresh=True)):
                    account = None
                else:
                    account = only_account if only_account.uid not in tried else None
            else:
                # issue #86：账号测试必须落在被点的那个号上，不能走会话粘性/轮询
                account = only_account if only_account.uid not in tried else None
        else:
            if route_account_cap and len(tried) >= route_account_cap:
                account = None
            elif route is not None and (route["matched"] or allowed_uids is not None or route_policy_active):
                account = qoder_routing.pick(_p().POOL, route, realm, model, route_affinity_key, tried) if _p().POOL else None
            else:
                account = _p().POOL.pick_for_session(realm=realm, session_key=session_key,
                                                exclude=tried, model=model) if _p().POOL else None
        if account is None:
            if route_policy_active and route_round < route_round_retries and tried:
                route_round += 1
                tried.clear()
                waited_cool = False
                usage_ctx["routing_round"] = route_round
                continue
            if (not waited_cool
                    and not (only_account is not None and only_account_require_ready)
                    and (not route_account_cap or len(tried) < route_account_cap)):
                wait = _short_error_cooldown_wait(realm, model,
                    exclude=tried, **({"allowed_uids": allowed_uids} if allowed_uids is not None else {}))
                if wait > 0:
                    waited_cool = True
                    log("accounts in short error-cooldown for '%s' "
                        "(%.1fs left) - waiting instead of failing"
                        % (model, wait), level="WARN", tag="chat")
                    time.sleep(wait + 0.25)
                    continue     # 冷却到期后重新 pick，服务该请求
            break
        if account.realm != realm and only_account is None:
            if session_key and _p().POOL:
                _p().POOL.affinity.unbind(session_key)
            continue
        tried.add(account.uid)
        _attempt_t0 = time.monotonic()
        def _trace_attempt(outcome, status=0, reason="", host_url="", retry_n=0):
            if not isinstance(usage_ctx, dict):
                return
            arr = usage_ctx.setdefault("attempts", [])
            if len(arr) >= 16:
                return
            try:
                _h = urllib.parse.urlsplit(host_url).hostname or ""
            except Exception:
                _h = ""
            arr.append({
                "uid": str(account.uid)[:8],
                "nickname": str(getattr(account, "nickname", "") or account.uid[:8])[:32],
                "realm": str(getattr(account, "realm", "") or ""),
                "host": _h[:64],
                "outcome": str(outcome)[:32],
                "status": int(status or 0),
                "ms": int(round((time.monotonic() - _attempt_t0) * 1000)),
                "retries": int(retry_n or 0),
                "round": int(route_round or 0),
                "reason": str(reason or "")[:80],
            })
        # 身份相关的 aliyun_user_type 需要真实账号
        body_obj["aliyun_user_type"] = account.user_type or \
            qoder_sign.DEFAULT_USER_TYPE
        # Resolve only after choosing the actual account, before signing.
        assign_prefix_session(body_obj, account, model_key,
                              client_session_key=client_session_key,
                              usage_ctx=usage_ctx,
                              # issue #136：session_id 用**窗口级** id（整段对话恒定），
                              # 不能用「一次提问」那个 id —— 否则每轮新提问缓存都归零。
                              fallback_session_id=((_conv or {}).get("window_id")
                                                   or (_conv or {}).get("id")))
        # 官方候选推理主机（国际版 api/api3/api2/api1）：近期 DNS/传输故障的主机
        # 会短期降权到队尾，签名只覆盖 path，换主机不影响签名有效性。
        hosts = _order_gateway_hosts(
            gateway_candidates(account.realm, qoder_accounts.account_realm_config(account)),
            background_probe=True)
        host_i = 0
        raw_url = hosts[host_i] + _p().CHAT_PATH
        outbound_body = body_obj
        if _can_oss_upload and hosts and getattr(account, "access_token", ""):
            try:
                _oss_sess = _get_cosy_session(account)
                _oss_msgs, _oss_stats = qoder_image_upload.prepare_messages_for_account(
                    body_obj.get("messages"),
                    account=account,
                    realm=account.realm or realm,
                    origin=hosts[0],
                    session=_oss_sess,
                    validate_url=validate_public_http_url,
                    logger=log,
                )
                if _oss_msgs is not body_obj.get("messages"):
                    outbound_body = dict(body_obj, messages=_oss_msgs)
                    if outbound_body.get("image_urls") or (
                            isinstance(outbound_body.get("chat_context"), dict)
                            and outbound_body["chat_context"].get("imageUrls")):
                        _new_urls = [
                            (part["image_url"].get("url")
                             if isinstance(part.get("image_url"), dict)
                             else part.get("image_url"))
                            for msg in _oss_msgs
                            if isinstance(msg, dict) and isinstance(msg.get("content"), list)
                            for part in msg["content"]
                            if isinstance(part, dict) and part.get("type") == "image_url"
                        ]
                        _new_urls = [u for u in _new_urls if isinstance(u, str) and u]
                        if outbound_body.get("image_urls"):
                            outbound_body["image_urls"] = _new_urls
                        if isinstance(outbound_body.get("chat_context"), dict) and outbound_body["chat_context"].get("imageUrls"):
                            _cc_copy = dict(outbound_body["chat_context"])
                            _cc_copy["imageUrls"] = _new_urls
                            outbound_body["chat_context"] = _cc_copy
            except Exception as _oss_exc:
                log("image oss pre-upload skipped (fail-open): %s" % str(_oss_exc)[:120],
                    level="WARN", tag="image")
        encoded = qoder_encode(
            json.dumps(outbound_body, ensure_ascii=False).encode("utf-8"))
        # Session/user_type may grow after preliminary preflight. Guard the actual
        # signed wire body as well, before acquiring leases or sending any bytes.
        if len(encoded) > _p().MAX_UPSTREAM_BODY_BYTES:
            log("outbound payload too large (%d bytes > %d) - refusing to send "
                "(issue #59)" % (len(encoded), _p().MAX_UPSTREAM_BODY_BYTES),
                level="WARN", tag="chat")
            raise PayloadTooLarge(len(encoded), _p().MAX_UPSTREAM_BODY_BYTES)

        # issue #56：团队账号的并发闸门 + 最小间隔（非团队账号直接返回 None）
        # 触顶时记录尝试并继续尝试池内其它可用账号，避免多号池因单号满槽直接 429。
        try:
            _team_lease = _team_acquire(account, model)
        except qoder_traffic_guard.TrafficGuardRejected as exc:
            _trace_attempt("concurrency_limit", status=429,
                           reason=str(getattr(exc, "detail", "") or exc)[:80],
                           host_url=raw_url)
            if session_key and _p().POOL and only_account is None:
                _p().POOL.affinity.unbind(session_key)
            if (last_guard_exc is None
                    or getattr(exc, "retry_after", 9999) < getattr(last_guard_exc, "retry_after", 9999)):
                last_guard_exc = exc
            log("account %s hit local concurrency guard (%s) - trying next account"
                % (account.uid[:8], str(getattr(exc, "detail", "") or exc)[:80]),
                level="WARN", tag="chat")
            continue
        if _team_lease is None:
            _team_lease = _pop_pending_soft_lease(account)
        # 租约心跳从拿到槽位即启动，覆盖建流、重试等待与首字前的全过程（避免长耗时建流被 600s 误回收）。
        _lease_hb_token = (
            qoder_traffic_guard.register_heartbeat(
                account, _team_lease, interval=_TeamLeaseResp._HEARTBEAT_INTERVAL)
            if _team_lease else None
        )
        _lease_transferred = False
        try:
            _team_note_client(account)

            # ---- 发起请求（瞬时上游故障同账号快速重试） ----
            resp = None
            last_exc = None
            detail = ""
            tries = 0                 # 瞬时故障重试计数（1s/2s 退避）
            paid_confirmed = bool(usage_ctx.get("_paid_confirmed"))
            while True:
                _req_t0 = time.monotonic()
                try:
                    sess = _get_cosy_session(account)
                    headers = sess.headers(encoded, raw_url, model_key=model_key,
                                           sse=True)
                    if paid_confirmed or usage_ctx.get("_paid_confirmed"):
                        headers["Cosy-Paid-Confirmed"] = "true"
                    _dns_t = (_p()._HOST_DNS_TIMEOUT
                              if (host_i + 1 < len(hosts) and _p()._HOST_DNS_TIMEOUT > 0.0)
                              else None)
                    with _dns_resolve_timeout(_dns_t):
                        chat_url = validate_public_http_url(raw_url)
                    req = urllib.request.Request(chat_url,
                                                 data=encoded.encode("utf-8"),
                                                 method="POST", headers=headers)
                    _ADAPTIVE_THROTTLE.note_request()
                    _acct_proxy_map = account.effective_proxy_map()
                    if qoder_accounts.is_configured_vpc_host(
                            urllib.parse.urlsplit(chat_url).hostname):
                        with qoder_accounts.account_proxy_scope(account):
                            resp = qoder_accounts._opener_for_request().open(req, timeout=600)
                    elif urllib.request.urlopen is not _p()._ORIG_URLOPEN:
                        # 单元测试打桩 urllib.request.urlopen 时保持兼容
                        resp = urllib.request.urlopen(req, timeout=600)
                    elif qoder_http_pool.pool_enabled():
                        resp = qoder_http_pool.open_request(
                            req,
                            timeout=600,
                            connect_timeout=_upstream_connect_timeout(),
                            header_timeout=_upstream_header_timeout(),
                            proxy_map=_acct_proxy_map,
                        )
                    else:
                        resp = qoder_accounts._opener_for_request(
                            proxy_map=_acct_proxy_map).open(req, timeout=600)
                    _note_gateway_host_success(hosts[host_i])
                    break
                except urllib.error.HTTPError as exc:
                    try:
                        detail = exc.read(600).decode("utf-8", "replace")
                    except Exception:
                        detail = ""
                    # 错误体只能读一次：把已读详情挂到异常上，处理器二次 read
                    # 会拿到残缺/空内容，统一从 qoder_detail 取。
                    try:
                        exc.qoder_detail = detail
                    except Exception:
                        pass
                    last_exc = exc
                    if _is_upstream_model_rejection(exc.code, detail):
                        detail = exc.qoder_detail = _p()._MODEL_REJECTION_DETAIL
                        exc.close()
                        # Keep request text and raw provider data out of this diagnostic.
                        log("upstream model rejected: status=%s realm=%s messages=%d tools=%d images=%d"
                            % (exc.code, realm, len(body_obj.get("messages") or []),
                               len(body_obj.get("tools") or []),
                               sum(1 for msg in body_obj.get("messages") or []
                                   for part in (msg.get("content") if isinstance(msg.get("content"), list) else [])
                                   if isinstance(part, dict) and part.get("type") == "image_url")),
                            level="WARN", tag="chat")
                        # Break to the common lease release and request-fault path.
                        break
                    # issue #38：上游排队 -> 等放行后重试同一账号（不把排队 JSON
                    # 交给客户端）。仅在预算与单轮上限内等待；超出即按原错误走
                    # 既有分类（fail-open 语义不变）。
                    note_queue_observation(_queue_scope(account, model_key, raw_url), detail)
                    if usage_ctx.get("_queue_probe_once"):
                        usage_ctx["_queue_probe_account"] = account
                    qwait = _queue_wait_seconds(detail)
                    if usage_ctx.get("_queue_probe_once"):
                        if qwait > 0:
                            raise UpstreamQueued(qwait, detail)
                        raise UpstreamStatus(exc.code, detail)
                    _can_wait = (qwait > 0 and queue_tries < _p().QUEUE_MAX_ROUNDS
                                 and qwait <= _p().QUEUE_WAIT_MAX_SECS
                                 and (time.time() - queue_start) + qwait
                                 <= _p().QUEUE_WAIT_BUDGET_SECS)
                    # issue #87：visible 模式由调用方（流式 handler）提供 on_queue，
                    # 它在**流内**发心跳+排队提示；fast 模式直接抛给 handler 返回 503。
                    if _can_wait and on_queue is not None:
                        queue_tries += 1
                        log("upstream queued on '%s' model '%s' - waiting %ds "
                            "(round %d/%d, visible)"
                            % (account.uid[:8], model, qwait, queue_tries,
                               _p().QUEUE_MAX_ROUNDS), level="WARN", tag="chat")
                        try:
                            on_queue(qwait, detail, queue_tries, _p().QUEUE_MAX_ROUNDS)
                        except Exception:
                            pass
                        time.sleep(qwait + 1 + random.uniform(0, _p().QUEUE_WAIT_JITTER_SECS))
                        continue
                    if qwait > 0 and queue_mode() != "wait":
                        raise UpstreamQueued(qwait, detail,
                                             int(time.time() - queue_start))
                    if _can_wait:
                        queue_tries += 1
                        log("upstream queued on '%s' model '%s' - waiting %ds "
                            "(round %d/%d)"
                            % (account.uid[:8], model, qwait, queue_tries,
                               _p().QUEUE_MAX_ROUNDS), level="WARN", tag="chat")
                        # 抖动 0~2s：多客户端同时被唤醒会一起打同一队列
                        time.sleep(qwait + 1 + random.uniform(0, _p().QUEUE_WAIT_JITTER_SECS))
                        continue
                    # 对齐 qodercli 1.1.109：上游要求付费确认（140-149 / MODEL_PAID_CONFIRM_REQUIRED）
                    # 无头反代默认自动带 Cosy-Paid-Confirmed: true 同账号立即重试 1 次（不冷却账号）
                    if _is_paid_confirm_required(detail):
                        if not paid_confirmed and _take_paid_confirm_retry(usage_ctx):
                            paid_confirmed = True
                            log("upstream requested paid confirmation (140-149) on '%s' model '%s' - "
                                "retrying once with Cosy-Paid-Confirmed: true"
                                % (account.uid[:8], model), level="WARN", tag="chat")
                            continue
                        break
                    # 429/401/403 与客户端参数错：立即进入分类，不重试
                    if exc.code in (429, 401, 403):
                        break
                    # 图片转换超时与首字超时不同：保留输入，只允许同账号重试一次。
                    # 重试耗尽后在外层直接上抛，不把整个账号池都拖入转换/冷却。
                    if _is_image_conversion_timeout(detail):
                        if _take_image_retry(usage_ctx):
                            tries += 1
                            log("image conversion timeout: one bounded retry, images retained",
                                level="WARN", tag="image")
                            time.sleep(1)
                            continue
                        break
                    # 首字超时：同账号重试几乎必然再超时（会拖到客户端 idle timeout），
                    # 直接 break 让外层换账号——换 worker 才有意义。
                    if _is_first_token_timeout(detail):
                        log("upstream first-token timeout on '%s' model '%s' - "
                            "rotating to another account instead of retrying"
                            % (account.uid[:8], model), level="WARN", tag="chat")
                        note_risk("timeout", detail, account=account)
                        break
                    if _is_transient_upstream(exc.code, detail) \
                            and tries < _p().TRANSIENT_MAX_RETRIES:
                        backoff = tries + 1      # 1s, 2s（tries 从 0 计）
                        log("transient upstream HTTP %d on '%s' model '%s' "
                            "(try %d/%d), retry in %ds"
                            % (exc.code, account.uid[:8], model, tries + 1,
                               _p().TRANSIENT_MAX_RETRIES + 1, backoff),
                            level="WARN", tag="chat")
                        tries += 1
                        time.sleep(backoff)
                        continue
                    break
                except Exception as exc:
                    if usage_ctx.get("_queue_probe_once"):
                        raise
                    last_exc = exc
                    detail = ""
                    # 传输层瞬时故障（TLS EOF / 连接重置 / 超时 / DNS 解析失败）：
                    # 若有多个官方候选域名，先将故障主机短期降权并立即切到下一个域名（免退避 sleep）；
                    # 仅在原地重试同一主机时才做 1s/2s 退避。
                    if _is_transient_transport(exc):
                        _req_elapsed_s = max(0.0, time.monotonic() - _req_t0)
                        if len(hosts) > 1:
                            _note_gateway_host_failure(hosts[host_i])
                        if host_i + 1 < len(hosts):
                            host_i += 1
                            raw_url = hosts[host_i] + _p().CHAT_PATH
                            log("transient transport error on '%s' model '%s' "
                                "(host %d/%d, after %.1fs): %s - switching gateway host to %s"
                                % (account.uid[:8], model, host_i + 1,
                                   len(hosts), _req_elapsed_s, str(exc)[:120],
                                   hosts[host_i]),
                                level="WARN", tag="chat")
                            continue
                        if tries < _p().TRANSIENT_MAX_RETRIES:
                            log("transient transport error on '%s' model '%s' "
                                "(try %d/%d, after %.1fs): %s - retry in %ds"
                                % (account.uid[:8], model, tries + 1,
                                   _p().TRANSIENT_MAX_RETRIES + 1,
                                   _req_elapsed_s, str(exc)[:120], tries + 1),
                                level="WARN", tag="chat")
                            tries += 1
                            time.sleep(tries)
                            continue
                    break

            if resp is not None:
                _trace_attempt("ok", status=200, host_url=raw_url, retry_n=tries)
                # 同一请求换号后成功了：先前失败的账号确实有问题，此刻才落三族账
                # （喂熔断/降权）。随后统一复位本账号；note_success 是
                # clear_error(model) 的超集，刻意不动 balance_until。
                for note, msg in blame:
                    note(msg)
                account.note_success(model=model)
                if qoder_keepalive.enabled() and only_account is None:
                    # 缓存保温：登记这条刚成功的真实对话（默认关闭，见
                    # qoder_keepalive 模块说明）。配套 issue：上游隐式前缀缓存
                    # 实测 ~5 分钟闲置过期，闲置后首发全量重写（0% 命中全价）。
                    # 只登记真实客户端流量：only_account 路径是账号测试/诊断探测。
                    try:
                        qoder_keepalive.observe(
                            payload, session_id=body_obj.get("session_id"),
                            account_uid=account.uid, realm=realm,
                            model=str(payload.get("model") or ""))
                    except Exception:
                        pass
                try:
                    resp._qd_model_audit = usage_ctx
                    resp._qd_queue_scope = _queue_scope(account, model_key, raw_url)
                except (AttributeError, TypeError):
                    pass
                if _team_lease:
                    # 关闭/退出时自动释放租约（handler 都走 with resp / resp.close）
                    wrapped = _TeamLeaseResp(
                        resp, account, _team_lease, heartbeat_token=_lease_hb_token)
                    _lease_hb_token = None
                    _lease_transferred = True
                    return wrapped, account, encoded
                return resp, account, encoded
        finally:
            # 无论异常上抛（含 UpstreamQueued / _queue_probe_once）还是本轮失败，
            # 只要租约未移交给 _TeamLeaseResp，就必须归还，避免重试自锁。
            if _lease_hb_token is not None and not _lease_transferred:
                qoder_traffic_guard.unregister_heartbeat(_lease_hb_token)
                _lease_hb_token = None
            if _team_lease is not None and not _lease_transferred:
                _team_release(account, _team_lease)
                _team_lease = None

        exc = last_exc
        # 重试多轮时同一个异常的 body 可能已被读空：detail 为空就走挂在异常上的
        # qoder_detail，否则排队判定会失灵、退回「凭证被拒」（现场 197s 后 key 失效）。
        if not detail:
            detail = getattr(exc, "qoder_detail", "") or ""
        # ---- 错误分类（与原有轮换语义一致） ----
        if isinstance(exc, urllib.error.HTTPError):
            if _is_paid_confirm_required(detail):
                _trace_attempt("paid_confirm_required", status=exc.code, reason=detail[:80], host_url=raw_url, retry_n=tries)
                log("paid confirmation required (HTTP %s) on '%s' model '%s': "
                    "no account rotation/cooldown"
                    % (exc.code, account.uid[:8], model), level="WARN", tag="chat")
                raise exc
            if _is_image_conversion_timeout(detail):
                log("image conversion timeout exhausted: no account rotation/cooldown",
                    level="WARN", tag="image")
                raise exc
            if exc.code == 429:
                _trace_attempt("rate_429", status=429, reason=detail[:80], host_url=raw_url, retry_n=tries)
                note_risk("rate", detail, account=account)
                _ADAPTIVE_THROTTLE.note_rate()
                account.note_error("HTTP 429 (model throttled)", model=model,
                                   cooldown=60)
                # task-74 三族之一：账号级软限流退避（连续才涨；单号池不接，
                # 免得一次排队就把唯一账号冷 10 分钟——那是变相打死）。
                if total > 1:
                    account.note_soft_rate("HTTP 429 upstream")
                log("account %s throttled on '%s' (429), retry in 60s"
                    % (account.uid[:8], model))
                if session_key and _p().POOL:
                    _p().POOL.affinity.unbind(session_key)
                last_error = exc
                last_429 = exc
                last_429_detail = detail
                continue
            if exc.code in (401, 403):
                _is_queue_http = bool(_queue_wait_seconds(detail))
                note_risk("queue" if _is_queue_http else "rejected", detail, account=account)
                if _is_queue_http:
                    _trace_attempt("queued_10605", status=exc.code, reason=detail[:80], host_url=raw_url, retry_n=tries)
                    # issue #69 现场：上游排队超过预算后仍返回 **HTTP 403 + 10605**。
                    # 这是模型级排队，**不是**账号问题——绝不能按「凭证被拒」处理：
                    # 冷却 60s 会把唯一账号打成「no usable account」，面板看起来
                    # 就像「Key 失效」。这里只记录、换号（如果有别的号），不惩罚。
                    last_429 = exc
                    last_429_detail = detail
                    last_queue_wait = _queue_wait_seconds(detail)
                    log("upstream still queued (HTTP %s / 10605) on '%s' model "
                        "'%s' after %ds - not penalising the account"
                        % (exc.code, account.uid[:8], model,
                           int(time.time() - queue_start)),
                        level="WARN", tag="chat")
                    last_error = exc
                    continue
                # issue #108：额度类 403 长冷却换号，不吃 single_account 的 3s clamp
                if _note_quota_cooldown(account, exc.code, detail, "HTTP", model=model):
                    _trace_attempt("quota_403", status=exc.code, reason=detail[:80], host_url=raw_url, retry_n=tries)
                    if session_key and _p().POOL:
                        _p().POOL.affinity.unbind(session_key)
                    last_error = exc
                    continue
                log("account %s rejected (HTTP %s), rotating"
                    % (account.uid[:8], exc.code))
                # issue #64：排队(10605)不解绑会话亲和——排队是模型级的，换号
                # 不会变快，反而造成「同会话在多账号间跳」的异常画像。
                if session_key and _p().POOL and not _is_queue_http:
                    _p().POOL.affinity.unbind(session_key)
                dead = qoder_accounts.session_dead(detail)
                _trace_attempt("relogin" if dead else "rejected", status=exc.code, reason=detail[:80], host_url=raw_url, retry_n=tries)
                account.note_error("HTTP %s %s" % (exc.code, detail[:80]),
                                   cooldown=300 if dead else 60,
                                   single_account=(total <= 1))
                if dead:
                    account.enabled = False
                    account.save(_p().ACCOUNTS_DIR) if account.path else None
                    log("account %s session dead (TOKEN_EXPIRE) - disabled"
                        % account.uid[:8], level="ERROR")
                    try:
                        _lbl = ("%s (%s)" % (account.nickname, account.uid[:8])) if account.nickname else account.uid[:8]
                        qoder_webhooks.emit(
                            _p().ACCOUNTS_DIR,
                            "needs_relogin",
                            "账号会话失效需重新登录",
                            "账号 %s 推理接口返回 TOKEN_EXPIRE，已自动停用并等待重新登录。" % _lbl,
                            subject="relogin:%s" % account.uid,
                            severity="error",
                            details={"account": _lbl, "realm": getattr(account, "realm", ""), "http": exc.code},
                        )
                    except Exception:
                        pass
                last_error = exc
                continue
            if _is_transient_upstream(exc.code, detail):
                _trace_attempt("transient", status=exc.code, reason=detail[:80], host_url=raw_url, retry_n=tries)
                # 重试后仍是瞬时故障：上游侧问题，短冷却换号（不重罚账号）
                if session_key and _p().POOL:
                    _p().POOL.affinity.unbind(session_key)
                account.note_error(
                    "HTTP %s upstream transient: %s" % (exc.code, detail[:80]),
                    cooldown=15, single_account=(total <= 1))
                # task-74 三族之二：延迟记账——同一请求换号成功后才喂熔断
                # 计数（3 次才起跳；单号池不接）
                if total > 1:
                    blame.append((account.note_failure,
                                  "HTTP %s upstream transient" % exc.code))
                log("upstream still transient (HTTP %d) after %d tries on "
                    "'%s' - short cooldown, rotating"
                    % (exc.code, _p().TRANSIENT_MAX_RETRIES + 1, account.uid[:8]),
                    level="WARN", tag="chat")
                last_error = exc
                continue
            # 其他 4xx（客户端参数/请求形态问题）：快速失败，冷却换号
            if 400 <= exc.code < 500:
                # issue #59 跟进：请求自身的确定性错误（413 出站超限/参数非法/
                # 内容审核）换号结果不变——轮换只会把全池冷 60s，其他用户跟着
                # 吃 503 "no usable account"。直接把原错误抛给客户端。
                if _is_request_fault(exc.code, detail):
                    _trace_attempt("client_fault", status=exc.code, reason=detail[:80], host_url=raw_url, retry_n=tries)
                    log("request-fault HTTP %s on '%s' model '%s' - request "
                        "itself is at fault: no rotation, no cooldown"
                        % (exc.code, account.uid[:8], model),
                        level="WARN", tag="chat")
                    raise exc
                if session_key and _p().POOL:
                    _p().POOL.affinity.unbind(session_key)
                _trace_attempt("http_4xx", status=exc.code, reason=detail[:80], host_url=raw_url, retry_n=tries)
                account.note_error("HTTP %s: %s" % (exc.code, detail[:80]),
                                   cooldown=60, single_account=(total <= 1))
                last_error = exc
                continue
            raise
        else:
            if session_key and _p().POOL:
                _p().POOL.affinity.unbind(session_key)
            if exc is not None:
                _trace_attempt("transport", status=0, reason=str(exc)[:80], host_url=raw_url, retry_n=tries)
                if _is_transient_transport(exc):
                    # 传输抖动重试耗尽：短冷却换号（不重罚账号）
                    account.note_error("transport transient: %s" % str(exc)[:100],
                                       cooldown=15, single_account=(total <= 1))
                    # task-74 三族之二（同族）：延迟记账——换号成功后才喂熔断计数
                    if total > 1:
                        blame.append((account.note_failure,
                                      "transport transient: %s"
                                      % type(exc).__name__))
                    log("upstream transport still failing after %d tries on "
                        "'%s' - short cooldown"
                        % (_p().TRANSIENT_MAX_RETRIES + 1, account.uid[:8]),
                        level="WARN", tag="chat")
                else:
                    account.note_error(str(exc)[:120], cooldown=60,
                                       single_account=(total <= 1))
                    # task-74 三族之三：延迟记账——换号成功后才进降权窗口
                    if total > 1:
                        blame.append((account.note_unknown_failure,
                                      str(exc)[:120]))
                last_error = exc
            continue

    # 循环耗尽仍未成功：丢弃 blame，不落三族账——所有试过的账号都同样失败，
    # 更像请求级或网络级故障，不是某个账号的问题。
    if blame:
        log("all tried accounts failed on '%s' - request/network level fault, "
            "not counting toward breaker/downgrade" % model,
            level="WARN", tag="chat")
    if last_error is not None:
        if last_429 is not None:
            # 排队（10605/403）用上游给的 retryAfterSeconds，其余走模型冷却口径
            raise RateLimited(last_429, last_429_detail,
                              wait=last_queue_wait
                              or retry_after_seconds(model, realm))
        raise last_error
    if last_guard_exc is not None:
        raise last_guard_exc
    throttled, wait = realm_model_throttled(realm, model)
    if throttled:
        raise RateLimited(None, "usage exceeds frequency limit", wait=wait)
    raise RuntimeError(
        "no usable account for realm '%s': all are disabled, cooling down, or expired"
        % realm)

