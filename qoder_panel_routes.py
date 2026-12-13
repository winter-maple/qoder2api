"""Legacy/direct panel & diagnostics GET/POST routes mixin for Handler.

Extracted from ``qoder_proxy.py`` so ``Handler.do_GET`` and ``Handler._do_POST``
stay concise dispatchers while every health, diagnostics, credits, usage,
settings, accounts, and update route remains 100% behaviorally identical.

Zero external dependencies (Python standard library only).
"""

import json
import os
import time
from urllib.parse import parse_qs, urlparse

import qoder_accounts
import qoder_activity
import qoder_http_pool
import qoder_image_upload
import qoder_images
import qoder_pricing
import qoder_settings
import qoder_traffic_guard
import qoder_updater
import qoder_wb_compat
from qoder_runtime import get_runtime


class PanelRoutesMixin(object):
    """Direct HTTP GET/POST handlers for health, usage, settings, accounts & updates."""

    def _handle_panel_get(self, path, query, parsed):
        """Dispatch direct GET routes; return True if handled, False to fall through."""
        r = get_runtime()
        if path in ("/", "/dashboard", "/ui"):
            self._error(
                503,
                "WebUI not built: run 'cd web && npm run build:export'",
                "service_unavailable",
            )
            return True
        if path == "/panel/status":
            info = {
                "panel_password_required": True,
                "panel_password_is_default": qoder_settings.panel_password_is_default(r.ACCOUNTS_DIR),
                "authenticated": self._panel_ok(),
            }
            info["api_key_set"] = bool(r.API_KEY)
            self._json(200, info, extra_headers={"Cache-Control": "no-store"})
            return True
        if path in ("/ping", "/healthz", "/livez", "/readyz"):
            body = b"pong\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._send_cors_headers()
            self.end_headers()
            self.wfile.write(body)
            return True
        if path == "/update/check":
            _u = parse_qs(urlparse(self.path).query)
            _force = bool(_u.get("force", [None])[0])
            if _force and not r._same_origin_request_ok(self.headers):
                self._error(403, "cross-origin state-changing GET blocked", "permission_error")
                return True
            try:
                self._json(200, r.check_for_update(force=_force))
            except Exception as exc:
                self._error(500, "update check failed: %s" % exc)
            return True
        if path == "/update/plan":
            if not self._panel_ok():
                self._error(401, "panel password required", "invalid_request_error")
                return True
            _info = r.update_plan_info()
            _loopback = self._client_is_direct_loopback()
            _reasons = []
            if _info.get("disabled"):
                _reasons.append("已被环境变量禁用（QD_UPDATE_DISABLE=1）")
            if _info.get("container"):
                _reasons.append("运行在容器里：请改用镜像更新")
            if not _loopback and not r._update_allow_remote():
                _reasons.append("仅允许在本机打开面板执行（或设置 QD_UPDATE_ALLOW_REMOTE=1）")
            if not _info.get("has_update"):
                if _info.get("lookup_failed"):
                    _reasons.append("无法访问 GitHub（限流或网络不可达），稍后重试或检查代理")
                else:
                    _reasons.append("当前已是最新版本")
            _info["client_is_loopback"] = bool(_loopback)
            _info["can_apply"] = bool(_info.get("can_apply")) and not _reasons
            _info["apply_blocked_reasons"] = _reasons
            self._json(200, _info)
            return True
        if path == "/diag/vm":
            _q = parse_qs(urlparse(self.path).query)
            _force_vm = bool(_q.get("force", [None])[0])
            if _force_vm and not r._same_origin_request_ok(self.headers):
                self._error(403, "cross-origin state-changing GET blocked", "permission_error")
                return True
            try:
                _realm = r._normalize_realm_name(_q.get("realm", [None])[0], default=r.CURRENT_REALM)
                _st = r.local_vm_status(_realm, force=_force_vm)
                _exe = qoder_accounts.runtime_info_exe(_realm)
                _raw = qoder_accounts.run_runtime_info(_realm) or {}
                _vmi = _raw.get("vmInfo") if isinstance(_raw.get("vmInfo"), dict) else {}
                _st["bridge_exe"] = _exe or ""
                _st["bridge_available"] = bool(_exe)
                _st["bridge_vm_info"] = {
                    k: _vmi.get(k) for k in ("isVm", "brand", "percentage", "vmTypeCode") if k in _vmi
                }
                _st["local_evidence"] = list(_st.get("evidence") or [])
                self._json(200, _st)
            except Exception as exc:
                self._error(500, "vm status failed: %s" % exc)
            return True
        if path == "/health":
            client_ip = (self.client_address or [""])[0]
            if (
                r.NETWORK_AUTH_REQUIRED
                and not r._is_loopback(client_ip)
                and not self._key_ok()
                and not self._panel_ok()
            ):
                self._json(
                    200,
                    {
                        "ok": True,
                        "service": "qoder-proxy",
                        "api_key_required": r.auth_required(),
                    },
                )
                return True
            rep = r.current_account()
            info = {
                "ok": True,
                "service": "qoder-proxy",
                "version": r.VERSION,
                "pid": os.getpid(),
                "started_at": int(r.STARTED_AT),
                "started_iso": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r.STARTED_AT)),
                "realm": r.CURRENT_REALM,
                "accounts": len(r.POOL.accounts) if r.POOL else 0,
                "accounts_ready": r.POOL.count_ready() if r.POOL else 0,
                "api_key_required": r.auth_required(),
                "risk": r.risk_snapshot(),
                "queue_observation": r.queue_observation_snapshot(),
                "env": r.env_report(),
                "quality": r.quality_snapshot(),
                "image_preflight": qoder_images.status(),
                "image_oss_upload": qoder_image_upload.status(),
                "analytics_cache": r._USAGE_REPORT_CACHE.status(),
                "adaptive_throttle": r._ADAPTIVE_THROTTLE.snapshot(
                    enabled=qoder_traffic_guard.adaptive_throttle_enabled(r._traffic_guard_mode())
                ),
                "http_pool": qoder_http_pool.status(),
            }
            if self._key_ok():
                info.update({
                    "uid": rep.uid if rep else None,
                    "domain": rep.domain if rep else None,
                    "issuer": "qoder" if rep else None,
                    "credential_file": os.path.basename(rep.path) if rep and rep.path else None,
                    "expires_at": rep.expires_at if rep else None,
                })
            self._json(200, info)
            return True
        if path == "/realm":
            self._json(
                200,
                {
                    "current": r.CURRENT_REALM,
                    "options": ["intl", "cn"],
                    "auto_enabled": bool(r.AUTO_REALM_ENABLED),
                    "auto_env": "QD_AUTO_REALM",
                },
            )
            return True
        if path in ("/usage", "/v1/usage"):
            if not self._authorized():
                return True
            req_realm = query.get("realm", [None])[0] or self.headers.get("X-Realm") or r.CURRENT_REALM
            self._json(200, r.usage_snapshot(realm=req_realm))
            return True
        if path == "/pricing":
            if not self._authorized():
                return True
            _ov = r._PRICING_OVERRIDES()
            _seen = set()
            try:
                with open(r.USAGE_LOG, encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            _seen.add(json.loads(line).get("model") or "")
                        except Exception:
                            continue
            except Exception:
                pass
            _unpriced = sorted(m for m in _seen if m and qoder_pricing.price_for(m, _ov) is None)
            self._json(
                200,
                {
                    "ok": True,
                    "table": qoder_pricing.table(r.USAGE_DIR),
                    "unpriced": _unpriced,
                    "note": "参考 OpenRouter 公布价折算，仅用于估算，不能用于结算；"
                            "可在 usage/pricing-overrides.json 覆盖单价",
                },
            )
            return True
        if path == "/accounts/credits/usage":
            if not self._authorized():
                return True
            if not r._same_origin_request_ok(self.headers):
                self._error(403, "cross-origin state-changing GET blocked", "permission_error")
                return True
            want_uid = (query.get("uid") or [None])[0]
            want_realm = (query.get("realm") or [None])[0]
            rows = []
            daily_sum = {}
            total = peak = 0.0
            peak_date = ""
            for acc in (r.POOL.accounts if r.POOL else []):
                if want_uid and acc.uid != want_uid:
                    continue
                if want_realm and getattr(acc, "realm", "") != want_realm:
                    continue
                try:
                    cu = acc.fetch_credit_usage()
                except Exception as exc:
                    cu = {"ok": False, "error": str(exc)[:120]}
                rows.append({
                    "uid": acc.uid,
                    "nickname": acc.nickname or acc.uid[:8],
                    "realm": getattr(acc, "realm", ""),
                    "ok": bool(cu.get("ok")),
                    "total": cu.get("total") or 0,
                    "peak": cu.get("peak") or 0,
                    "peak_date": cu.get("peak_date") or "",
                    "error": cu.get("error") or "",
                })
                if not cu.get("ok"):
                    continue
                total += float(cu.get("total") or 0)
                if float(cu.get("peak") or 0) >= peak:
                    peak = float(cu.get("peak") or 0)
                    peak_date = cu.get("peak_date") or peak_date
                for item in (cu.get("daily") or []):
                    d = item.get("date") or ""
                    if d:
                        daily_sum[d] = daily_sum.get(d, 0.0) + float(item.get("value") or 0)
            daily = [{"date": k, "value": round(v, 4)} for k, v in sorted(daily_sum.items())]
            self._json(
                200,
                {
                    "accounts": rows,
                    "total": round(total, 4),
                    "peak": round(peak, 4),
                    "peak_date": peak_date,
                    "daily": daily,
                    "unit": "credits",
                },
            )
            return True
        if path == "/accounts/credits/grants":
            if not self._authorized():
                return True
            rows = []
            snap_at = None
            for acc in (r.POOL.accounts if r.POOL else []):
                cred = getattr(acc, "credits", None)
                if not isinstance(cred, dict):
                    continue
                at = cred.get("updated_at")
                if at and (snap_at is None or at > snap_at):
                    snap_at = at
                for pkg in cred.get("packages") or []:
                    if not isinstance(pkg, dict):
                        continue
                    rows.append({
                        "account": getattr(acc, "nickname", "") or (getattr(acc, "uid", "") or "")[:8],
                        "realm": getattr(acc, "realm", "") or "",
                        "name": pkg.get("name") or "",
                        "size": pkg.get("size"),
                        "remain": pkg.get("remain"),
                        "used": pkg.get("used"),
                        "expires_at": pkg.get("expires_at"),
                        "updated_at": at,
                    })
            rows.sort(key=lambda row: (row.get("updated_at") or 0), reverse=True)
            total_size = sum(int(row["size"] or 0) for row in rows)
            total_remain = sum(int(row["remain"] or 0) for row in rows)
            self._json(
                200,
                {
                    "ok": True,
                    "rows": rows,
                    "summary": {
                        "count": len(rows),
                        "size": total_size,
                        "remain": total_remain,
                        "snapshot_at": snap_at,
                    },
                    "note": "来自最近一次积分刷新/签到的快照，不是实时上游数据",
                },
            )
            return True
        if path == "/accounts/activity":
            if not self._authorized():
                return True
            try:
                limit = int((query.get("limit") or ["200"])[0])
            except Exception:
                limit = 200
            rows = qoder_activity.recent(r.USAGE_DIR, limit=limit)
            ok_count = sum(1 for row in rows if row.get("ok"))
            earned = sum(
                int(row.get("amount") or 0)
                for row in rows
                if row.get("kind") == "checkin" and row.get("ok")
            )
            self._json(
                200,
                {
                    "ok": True,
                    "rows": rows,
                    "summary": {
                        "count": len(rows),
                        "ok": ok_count,
                        "failed": len(rows) - ok_count,
                        "earned_credits": earned,
                    },
                    "note": "本机动作流水（签到/领取），30 天保留，不代表上游发放明细",
                },
            )
            return True
        if path == "/usage/remaining":
            if not self._authorized():
                return True
            now = time.time()
            used = {}
            try:
                with open(r.USAGE_LOG, encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            row = json.loads(line)
                        except Exception:
                            continue
                        ts = row.get("at") or row.get("ts") or row.get("time") or 0
                        try:
                            ts = float(ts)
                        except Exception:
                            continue
                        if now - ts > 86400:
                            continue
                        if row.get("error"):
                            continue
                        uid = row.get("account") or ""
                        slot = used.setdefault(uid[:8], {"credit": 0.0, "tokens": 0})
                        slot["credit"] += float(row.get("credit") or 0)
                        slot["tokens"] += int(row.get("total_tokens") or 0)
            except Exception:
                pass
            out = []
            for acc in (r.POOL.accounts if r.POOL else []):
                cred = getattr(acc, "credits", None) or {}
                remain = qoder_accounts.effective_remain(cred)
                key = (getattr(acc, "uid", "") or "")[:8]
                day = used.get(key) or {"credit": 0.0, "tokens": 0}
                days = None
                if isinstance(remain, (int, float)) and day["credit"] > 0:
                    days = round(float(remain) / day["credit"], 1)
                out.append({
                    "account": getattr(acc, "nickname", "") or key,
                    "uid": key,
                    "realm": getattr(acc, "realm", "") or "",
                    "remain": remain,
                    "used_24h_credit": round(day["credit"], 2),
                    "used_24h_tokens": day["tokens"],
                    "days_left": days,
                    "unlimited": qoder_accounts.shared_unlimited(cred),
                })
            out.sort(key=lambda row: (row["days_left"] is None, row["days_left"] or 0))
            self._json(
                200,
                {"ok": True, "rows": out, "window_hours": 24, "note": "按近 24h 消耗线性外推，仅供参考"},
            )
            return True
        if path == "/usage/recent":
            if not self._authorized():
                return True
            try:
                limit = max(1, min(1000, int((query.get("limit") or ["100"])[0])))
            except ValueError:
                limit = 100
            try:
                page = max(1, int((query.get("page") or ["1"])[0]))
            except ValueError:
                page = 1
            req_realm = query.get("realm", [None])[0] or self.headers.get("X-Realm") or r.CURRENT_REALM
            self._json(200, r.recent_usage(limit, realm=req_realm, page=page))
            return True
        if path == "/credits/probe":
            if not self._panel_ok():
                self._error(401, "panel password required", "invalid_request_error")
                return True
            if not r._same_origin_request_ok(self.headers):
                self._error(403, "cross-origin state-changing GET blocked", "permission_error")
                return True
            _q = parse_qs(urlparse(self.path).query)
            self._handle_credits_probe({
                "uid": (_q.get("uid") or [""])[0],
                "realm": (_q.get("realm") or [None])[0],
                "limit": (_q.get("limit") or [None])[0],
            })
            return True
        if path == "/credits/summary":
            if not self._authorized():
                return True
            self._json(200, r.credits_summary())
            return True
        if path == "/accounts/credits":
            if not self._authorized():
                return True
            if not r._same_origin_request_ok(self.headers):
                self._error(403, "cross-origin state-changing GET blocked", "permission_error")
                return True
            targets, skipped = r._refreshable_accounts(r.POOL.accounts if r.POOL else [])
            for a in targets:
                res = a.fetch_credits()
                if isinstance(res, dict) and res.get("ok") and r.CREDITS_USAGE_REFRESHER is not None:
                    r.CREDITS_USAGE_REFRESHER.mark_manual(a.uid)
            self._json(
                200,
                {"accounts": r.account_views(), "skipped": skipped, "refreshed": len(targets)},
            )
            return True
        if path == "/accounts":
            if not self._authorized():
                return True
            self._json(
                200,
                {
                    "accounts": r.account_views(
                        realm=query.get("realm", [None])[0] or r.CURRENT_REALM
                    ),
                    "storage": r.ACCOUNTS_DIR,
                    "usable": r.POOL.count_ready() if r.POOL else 0,
                },
            )
            return True
        if path == "/accounts/export":
            if not self._authorized():
                return True
            realm = (query.get("realm") or [None])[0] or None
            if realm not in ("intl", "cn"):
                realm = None
            if any(
                value.lower() not in ("0", "false", "no")
                for value in parse_qs(parsed.query, keep_blank_values=True).get("secrets", [])
            ):
                self._error(
                    403,
                    "credential export is available only through the local backup command",
                    "permission_error",
                )
                return True
            uids = []
            for raw in query.get("uid") or []:
                uids.extend(part.strip() for part in str(raw).split(",") if part.strip())
            if uids:
                known = {a.uid for a in (r.POOL.accounts if r.POOL else [])}
                missing = [u for u in uids if u not in known]
                if missing:
                    self._error(
                        404,
                        "no such account: %s" % ", ".join(missing[:5]),
                        "invalid_request_error",
                    )
                    return True
            doc = qoder_accounts.build_export_document(
                r.POOL.accounts if r.POOL else [],
                realm=realm,
                include_secrets=False,
                uids=uids or None,
            )
            if (query.get("download") or ["0"])[0] in ("1", "true", "yes"):
                stamp = time.strftime("%Y%m%d-%H%M%S")
                if len(uids) == 1:
                    label = uids[0][:8]
                else:
                    label = realm + "-" if realm else ""
                name = "qoder-accounts-%s%s.json" % (label, stamp)
                self._download(name, doc)
                return True
            self._json(200, doc, extra_headers={"Cache-Control": "no-store"})
            return True
        if path == "/accounts/login/poll":
            if not self._authorized():
                return True
            state = (query.get("state") or [""])[0]
            self._json(200, r.POOL.poll_login(state))
            return True
        if path == "/usage/analytics":
            if not self._authorized():
                return True
            req_range, req_since, req_until = r.range_query(query)
            self._json(
                200,
                r.cached_usage_report("analytics", range=req_range, since=req_since, until=req_until),
            )
            return True
        if path == "/usage/stats":
            if not self._authorized():
                return True
            req_range, req_since, req_until = r.range_query(query)
            self._json(
                200,
                r.cached_usage_report("stats", range=req_range, since=req_since, until=req_until),
            )
            return True
        if path == "/usage/by-account":
            if not self._authorized():
                return True
            req_range, req_since, req_until = r.range_query(query)
            self._json(
                200,
                {"accounts": r.usage_by_account(range=req_range, since=req_since, until=req_until)},
            )
            return True
        if path == "/usage/by-key":
            if not self._authorized():
                return True
            req_range, req_since, req_until = r.range_query(query)
            self._json(
                200,
                {"keys": r.usage_by_key(range=req_range, since=req_since, until=req_until)},
            )
            return True
        if path == "/usage/perf":
            if not self._authorized():
                return True
            try:
                sample = max(10, min(20000, int((query.get("sample") or ["5000"])[0])))
            except ValueError:
                sample = 5000
            req_realm = query.get("realm", [None])[0] or self.headers.get("X-Realm") or r.CURRENT_REALM
            req_range, req_since, req_until = r.range_query(query)
            self._json(
                200,
                r.perf_stats(sample, realm=req_realm, range=req_range, since=req_since, until=req_until),
            )
            return True
        if path == "/usage/timeseries":
            if not self._authorized():
                return True
            req_realm = query.get("realm", [None])[0] or self.headers.get("X-Realm") or r.CURRENT_REALM
            req_range, req_since, req_until = r.range_query(query)
            self._json(
                200,
                r.usage_timeseries(
                    realm=req_realm,
                    range=req_range,
                    since=req_since,
                    until=req_until,
                    bucket_seconds=(query.get("bucket") or [None])[0],
                ),
            )
            return True
        if path == "/usage/daily":
            if not self._authorized():
                return True
            req_realm = query.get("realm", [None])[0] or self.headers.get("X-Realm") or r.CURRENT_REALM
            self._json(
                200,
                r.usage_daily(
                    days=(query.get("days") or ["7"])[0],
                    group=(query.get("group") or ["model"])[0],
                    realm=req_realm,
                ),
            )
            return True
        if path == "/tasks":
            if not self._authorized():
                return True
            import qoder_tasks

            uid = (query.get("uid") or [None])[0]
            realm_q = (query.get("realm") or [None])[0]
            if realm_q not in ("cn", "intl"):
                realm_q = None
            view = qoder_tasks.fetch_tasks_view(r.POOL, realm=realm_q, uid=uid)
            self._json(200, view)
            return True
        if path == "/scheduler":
            if not self._authorized():
                return True
            self._json(200, r.SCHEDULER.status() if r.SCHEDULER else {"enabled": False, "msg": "未运行"})
            return True
        if path == "/settings":
            if not self._authorized():
                return True
            self._json(200, r.runtime_settings_view())
            return True
        if path == "/logs":
            if not self._authorized():
                return True
            try:
                limit = int(query.get("limit", ["200"])[0])
            except (ValueError, TypeError):
                limit = 200
            level = query.get("level", [""])[0]
            tag = query.get("tag", [""])[0]
            search = query.get("search", [""])[0]
            try:
                since_id = int(query.get("since_id", ["0"])[0])
            except (ValueError, TypeError):
                since_id = 0
            self._json(
                200, r.get_logs(limit=limit, level=level, tag=tag, search=search, since_id=since_id)
            )
            return True
        if path == "/logs/export":
            if not self._authorized():
                return True
            log_data = r.get_logs(limit=5000)
            lines = [
                "[%s] [%s] [%s] %s" % (item["ts"], item["level"], item["tag"], item["msg"])
                for item in log_data["logs"]
            ]
            text_content = "\n".join(lines).encode("utf-8")
            filename = "qd-proxy-%s.log" % time.strftime("%Y%m%d-%H%M%S")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % filename)
            self.send_header("Content-Length", str(len(text_content)))
            self._send_cors_headers()
            self.end_headers()
            self.wfile.write(text_content)
            return True
        if path == "/settings/reveal":
            if not self._panel_ok():
                self._error(401, "panel password required", "invalid_request_error")
                return True
            if qoder_settings.panel_password_is_default(r.ACCOUNTS_DIR):
                self._error(403, "panel password must be provisioned locally", "permission_error")
                return True
            wanted = (query.get("id") or [""])[0]
            for entry in r.configured_keys():
                if entry.get("id") == wanted:
                    self._json(
                        200,
                        {"id": wanted, "key": entry.get("key") or ""},
                        extra_headers={"Cache-Control": "no-store"},
                    )
                    return True
            self._error(404, "no such key", "invalid_request_error")
            return True
        return False

    def _handle_panel_post(self, path):
        """Dispatch direct panel/settings/update POST routes; return True if handled."""
        r = get_runtime()
        if path == "/accounts/note":
            if not self._panel_ok():
                self._error(401, "panel password required", "invalid_request_error")
                return True
            body = self._payload_or_error()
            if body is None:
                return True
            uid = str((body or {}).get("uid") or "").strip()
            note = str((body or {}).get("note") or "").strip()[:120]
            if not uid:
                self._error(400, "uid is required", "invalid_request_error")
                return True
            if not r.POOL:
                self._error(503, "account pool not ready", "invalid_request_error")
                return True
            hit = None
            for acc in r.POOL.accounts:
                if acc.uid == uid:
                    hit = acc
                    break
            if hit is None:
                self._error(404, "account not found: %s" % uid, "invalid_request_error")
                return True
            hit.note = note
            try:
                hit.save(r.ACCOUNTS_DIR)
            except Exception as exc:
                self._error(500, "save failed: %s" % exc)
                return True
            self._json(200, {"ok": True, "uid": uid, "note": note})
            return True
        if path == "/accounts/proxy":
            if not self._panel_ok():
                self._error(401, "panel password required", "invalid_request_error")
                return True
            body = self._payload_or_error()
            if body is None:
                return True
            uid = str((body or {}).get("uid") or "").strip()
            proxy_raw = (body or {}).get("proxyUrl")
            if proxy_raw is None:
                proxy_raw = (body or {}).get("proxy_url")
            if not uid:
                self._error(400, "uid is required", "invalid_request_error")
                return True
            if not r.POOL:
                self._error(503, "account pool not ready", "invalid_request_error")
                return True
            hit = r.POOL.get(uid)
            if hit is None:
                self._error(404, "account not found: %s" % uid, "invalid_request_error")
                return True
            old_proxy = str(getattr(hit, "proxy_url", "") or "").strip()
            try:
                hit.set_proxy(proxy_raw)
            except ValueError as exc:
                self._error(400, str(exc), "invalid_request_error")
                return True
            try:
                hit.save(r.ACCOUNTS_DIR)
            except Exception as exc:
                self._error(500, "save failed: %s" % exc)
                return True
            if old_proxy and old_proxy != str(getattr(hit, "proxy_url", "") or "").strip():
                try:
                    qoder_http_pool.evict_proxy(old_proxy)
                except Exception:
                    pass
            self._json(
                200,
                {
                    "ok": True,
                    "uid": uid,
                    "proxyUrl": qoder_accounts.sanitize_proxy_url(hit.proxy_url),
                    "proxyError": hit.proxy_error,
                },
            )
            return True
        if path == "/update/apply":
            if not self._panel_ok():
                self._error(401, "panel password required", "invalid_request_error")
                return True
            if r.UPDATE_DISABLED:
                self._error(403, "update is disabled (QD_UPDATE_DISABLE=1)", "invalid_request_error")
                return True
            if qoder_updater._in_container():
                self._error(
                    409,
                    "运行在容器里：镜像重建会覆盖本地改动，请在宿主机"
                    "执行 docker compose pull && docker compose up -d",
                    "invalid_request_error",
                )
                return True
            if not r._update_allow_remote() and self._has_proxy_forward_headers():
                self._error(
                    403,
                    "update rejects forwarded requests (set QD_UPDATE_ALLOW_REMOTE=1 to allow)",
                    "invalid_request_error",
                )
                return True
            if not r._update_allow_remote() and not self._client_is_loopback():
                self._error(
                    403,
                    "update is loopback-only (set QD_UPDATE_ALLOW_REMOTE=1 to allow)",
                    "invalid_request_error",
                )
                return True
            if getattr(qoder_wb_compat, "_UPDATE_JOB", {}).get("running") or qoder_updater.state().get("running"):
                self._error(409, "another update is already running", "invalid_request_error")
                return True
            try:
                res = r.apply_update_now()
            except Exception as exc:
                self._error(500, "update failed: %s" % exc)
                return True
            if not res.get("ok"):
                self._json(200, res)
                return True
            if res.get("noop"):
                self._json(200, dict(res, restarting=False))
                return True
            restarted = qoder_updater.schedule_restart(r._LAUNCH_ARGV, delay=1.5, on_exit=r._before_forced_exit)
            r.log(
                "update: %s -> %s (%d files, backup=%s), restarting=%s"
                % (
                    res.get("from"),
                    res.get("to"),
                    len(res.get("files") or []),
                    res.get("backup") or "-",
                    restarted,
                ),
                tag="update",
            )
            self._json(200, dict(res, restarting=restarted))
            return True
        if path == "/settings/tool-echo-mode":
            if not self._panel_ok():
                self._error(401, "panel password required", "invalid_request_error")
                return True
            body = self._payload_or_error()
            if body is None:
                return True
            mode = str((body or {}).get("mode") or "").strip().lower()
            if mode not in ("strict", "lenient", ""):
                self._error(400, "mode must be strict or lenient", "invalid_request_error")
                return True
            try:
                saved = qoder_settings.set_tool_echo_mode(r.ACCOUNTS_DIR, mode)
            except Exception as exc:
                self._error(500, "save failed: %s" % exc)
                return True
            r.log("tool echo mode set to %s (panel)" % (saved or "(default)"), tag="panel")
            self._json(200, {"ok": True, "tool_echo_mode": saved, "effective": r.tool_echo_mode()})
            return True
        if path == "/settings/anthropic-thinking":
            if not self._panel_ok():
                self._error(401, "panel password required", "invalid_request_error")
                return True
            body = self._payload_or_error()
            if body is None:
                return True
            mode = str((body or {}).get("mode") or "").strip().lower()
            if mode not in ("empty", "off", ""):
                self._error(400, "mode must be empty, off, or empty string", "invalid_request_error")
                return True
            try:
                saved = qoder_settings.set_anthropic_thinking(r.ACCOUNTS_DIR, mode)
            except Exception as exc:
                self._error(500, "save failed: %s" % exc)
                return True
            r.log("anthropic thinking mode set to %s (panel)" % (saved or "(default)"), tag="panel")
            self._json(
                200,
                {
                    "ok": True,
                    "anthropic_thinking": saved,
                    "effective": r.anthropic_thinking_mode(),
                },
            )
            return True
        if path == "/settings/model-context":
            if not self._panel_ok():
                self._error(401, "panel password required", "invalid_request_error")
                return True
            body = self._payload_or_error()
            if body is None:
                return True
            model = str((body or {}).get("model") or "").strip()
            label = (body or {}).get("label")
            if not model:
                self._error(400, "model required", "invalid_request_error")
                return True
            label = str(label).strip() if label not in (None, "") else ""
            if label.isdigit():
                label = int(label)
            try:
                table = qoder_settings.set_model_context(r.ACCOUNTS_DIR, model, label)
            except Exception as exc:
                self._error(500, "save failed: %s" % exc)
                return True
            r.log("model context set: %s -> %s" % (model, label or "(default)"), tag="panel")
            self._json(200, {"ok": True, "model_context": table})
            return True
        if path == "/settings/web-tools":
            if not self._panel_ok():
                self._error(401, "panel password required", "invalid_request_error")
                return True
            body = self._payload_or_error()
            if body is None:
                return True
            try:
                qoder_settings.set_web_tools_config(r.ACCOUNTS_DIR, body)
            except (ValueError, TypeError) as exc:
                self._error(400, str(exc), "invalid_request_error")
                return True
            except Exception as exc:
                self._error(500, "save failed: %s" % exc)
                return True
            r.log("web tools configuration saved (panel)", tag="webtools")
            self._json(
                200, {"ok": True, "web_tools": r.web_tools_enabled(), **r.web_tools_settings_view()}
            )
            return True
        if path == "/credits/probe":
            if not self._panel_ok():
                self._error(401, "panel password required", "invalid_request_error")
                return True
            if not r._same_origin_request_ok(self.headers):
                self._error(403, "cross-origin panel mutation blocked", "permission_error")
                return True
            payload = self._payload_or_error()
            if payload is None:
                return True
            self._handle_credits_probe(payload)
            return True
        if path == "/settings/save":
            if not self._panel_ok():
                self._error(401, "panel password required", "invalid_request_error")
                return True
            self._handle_settings_save()
            return True
        if path in ("/panel/login", "/panel/logout", "/panel/password"):
            self._handle_panel(path)
            return True
        return False
