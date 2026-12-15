"""Fork 综合优化测试套件：
1. Windows .bat 代理变量保留 + Claude Code 启动脚本契约
2. 本机 Qoder CLI 版本自动探测与对齐（QD_COSY_VERSION=auto）
3. 本机安装盐（machine_salt）与 QD_NO_MACHINE_SALT 兼容开关
4. 并发租约心跳续租、有上限软放行、全局滑动窗口自适应节流、签到稳定错峰
5. 上游 Keep-Alive 连接池复用、断连自愈与代理键隔离
6. 按账号独立代理与非法代理 fail-closed 拒选 + 密码脱敏
7. Windows DPAPI 本地凭证落盘加密与明文向后兼容
"""
import http.server
import io
import json
import os
import shutil
import socketserver
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *          # noqa: F401,F403

P, A = bootstrap()
declare_suite(__file__, [
    "start-qoder-proxy.bat",
    "qoder_sign.py",
    "qoder_fingerprint.py",
    "qoder_settings.py",
    "qoder_traffic_guard.py",
    "qoder_http_pool.py",
    "qoder_accounts.py",
    "qoder_anthropic.py",
    "qoder_proxy.py",
])
import qoder_anthropic as AN         # noqa: E402
import qoder_fingerprint as FP     # noqa: E402
import qoder_http_pool as HP       # noqa: E402
import qoder_settings as ST        # noqa: E402
import qoder_sign as S             # noqa: E402
import qoder_traffic_guard as TG   # noqa: E402

TMP = tempfile.mkdtemp(prefix="qd-fork-hardening-")

try:
    # ------------------------------------------------------------------
    # 1. 启动脚本检查
    # ------------------------------------------------------------------
    print("[1] 启动脚本与代理保留")
    _bat = io.open(os.path.join(ROOT, "start-qoder-proxy.bat"), encoding="ascii").read()
    check("start-qoder-proxy.bat 保存并恢复大写代理变量",
          "$saved = @{}" in _bat and "SetEnvironmentVariable($k, $saved[$k], 'Process')" in _bat)
    check("start-qoder-proxy.bat 开启四大推荐保护",
          "QD_IDENTITY_GUARD=1" in _bat
          and "QD_TRAFFIC_GUARD=on" in _bat
          and "QD_STRUCTURED_TOOL_HISTORY_REALMS=cn,intl" in _bat
          and "QD_COSY_VERSION=auto" in _bat)
    check("根目录合并为单一启动脚本（不再有重复 start-claude-code-gateway.bat）",
          not os.path.exists(os.path.join(ROOT, "start-claude-code-gateway.bat")))

    # ------------------------------------------------------------------
    # 2. 本机 CLI 版本自动探测与对齐
    # ------------------------------------------------------------------
    print("[2] 本机 Qoder CLI 版本探测")
    _cli_a = os.path.join(TMP, "cli_a")
    _cli_b = os.path.join(TMP, "cli_b")
    _cli_old = os.path.join(TMP, "cli_old")
    os.makedirs(_cli_a)
    os.makedirs(_cli_b)
    os.makedirs(_cli_old)
    io.open(os.path.join(_cli_a, "version.txt"), "w", encoding="utf-8").write("1.1.113\n")
    io.open(os.path.join(_cli_b, "package.json"), "w", encoding="utf-8").write(
        json.dumps({"name": "@qoder-ai/qodercli", "version": "1.1.112"}))
    io.open(os.path.join(_cli_old, "version.txt"), "w", encoding="utf-8").write("1.0.10\n")

    check("取多个本地安装中的最高合法版本",
          S.detect_local_cli_version([_cli_old, _cli_b, _cli_a]) == "1.1.113")
    check("低于内置默认版本被忽略",
          S.detect_local_cli_version([_cli_old]) is None)
    check("QD_COSY_VERSION 显式值优先于 auto",
          S.resolve_cosy_version("1.2.3", auto_env="1", search_roots=[_cli_a]) == ("1.2.3", "env"))
    check("QD_COSY_VERSION=auto 对齐本机 CLI",
          S.resolve_cosy_version("auto", search_roots=[_cli_a]) == ("1.1.113", "local_cli"))
    check("默认自动对齐本机 CLI（未设置环境变量）",
          S.resolve_cosy_version("", auto_env="", search_roots=[_cli_a]) == ("1.1.113", "local_cli"))
    check("显式 QD_COSY_VERSION_AUTO=0 回退内置默认基线",
          S.resolve_cosy_version("", auto_env="0", search_roots=[_cli_a]) == (S.DEFAULT_COSY_VERSION, "default"))

    # ------------------------------------------------------------------
    # 3. 本机指纹安装盐 machine_salt
    # ------------------------------------------------------------------
    print("[3] 指纹本机安装盐 machine_salt")
    _salt_dir = os.path.join(TMP, "salt_acc")
    os.makedirs(_salt_dir)
    _orig_salt = FP.get_install_salt()
    _orig_no_salt = os.environ.get("QD_NO_MACHINE_SALT")
    os.environ.pop("QD_NO_MACHINE_SALT", None)
    try:
        FP.set_install_salt("")
        base_mid = FP.derive_id("uid-salt-1", "machine")
        base_tok = FP.derive_machine_token("uid-salt-1")
        base_host = S._machine_hostname("uid-salt-1")

        s1 = ST.ensure_machine_salt(_salt_dir)
        s2 = ST.ensure_machine_salt(_salt_dir)
        check("ensure_machine_salt 幂等且为 32 位 hex", len(s1) == 32 and s1 == s2, s1)

        FP.set_install_salt(s1)
        salted_mid = FP.derive_id("uid-salt-1", "machine")
        salted_tok = FP.derive_machine_token("uid-salt-1")
        salted_host = S._machine_hostname("uid-salt-1")
        check("启用本机盐后 machineId / machineToken / hostname 均与无盐基准隔离",
              salted_mid != base_mid and salted_tok != base_tok and salted_host != base_host)
        check("同一本机盐下派生保持稳定幂等",
              FP.derive_id("uid-salt-1", "machine") == salted_mid)

        os.environ["QD_NO_MACHINE_SALT"] = "1"
        check("QD_NO_MACHINE_SALT=1 立刻回退无盐基准逐字节一致",
              FP.derive_id("uid-salt-1", "machine") == base_mid
              and FP.derive_machine_token("uid-salt-1") == base_tok
              and S._machine_hostname("uid-salt-1") == base_host)
    finally:
        if _orig_no_salt is None:
            os.environ.pop("QD_NO_MACHINE_SALT", None)
        else:
            os.environ["QD_NO_MACHINE_SALT"] = _orig_no_salt
        FP.set_install_salt(_orig_salt)

    # ------------------------------------------------------------------
    # 4. 并发租约心跳 + 有上限软放行 + 自适应节流 + 签到稳定错峰
    # ------------------------------------------------------------------
    print("[4] 并发租约、自适应节流与签到错峰")

    class _FakeAcc(object):
        def __init__(self):
            self.uid = "uid-guard-test"
            self._team_lock = threading.RLock()
            self.team_leases = {}
            self.team_soft_leases = {}
            self.team_last_start = 0.0

    _fa = _FakeAcc()
    lid1, soft1 = TG.acquire_lease(_fa, base_limit=1, base_gap=0.0, wait_secs=0.0, soft_mult=2)
    check("首个请求拿到主租约", bool(lid1) and not soft1)

    # 模拟时间推移，touch_lease 刷新心跳保活
    _fa.team_leases[lid1] = time.time() - 590.0
    check("touch_lease 成功刷新活跃租约时间戳", TG.touch_lease(_fa, lid1))
    check("刷新后的时间戳接近当前时间", time.time() - _fa.team_leases[lid1] < 5.0)

    # 第二个并发在 wait=0 下进入有上限软放行（1/2 -> 2/2）
    lid2, soft2 = TG.acquire_lease(_fa, base_limit=1, base_gap=0.0, wait_secs=0.0, soft_mult=2)
    check("超时后允许进入软放行配额", bool(lid2) and soft2)

    # 第三个并发触及硬上限 2/2 -> 必须拒绝抛 TrafficGuardRejected
    _rejected = False
    try:
        TG.acquire_lease(_fa, base_limit=1, base_gap=0.0, wait_secs=0.0, soft_mult=2)
    except TG.TrafficGuardRejected as exc:
        _rejected = exc.retry_after >= 1
    check("软放行上限满后硬拒流（TrafficGuardRejected）", _rejected)

    TG.release_lease(_fa, lid1)
    TG.release_lease(_fa, lid2)
    check("释放后主/软租约均归零", len(_fa.team_leases) == 0 and len(_fa.team_soft_leases) == 0)

    # 自适应节流（可控虚拟时钟）
    _clk = [1000.0]
    _thr = TG.AdaptiveThrottle(window_sec=60, hold_ms=1500, clock=lambda: _clk[0])
    check("初始档位为 normal", _thr.level() == TG.THROTTLE_NORMAL)
    check("normal 不收紧基础并发/间隔", _thr.effective_limits(4, 0.4) == (4, 0.4))
    for _ in range(3):
        _thr.note_request()
        _thr.note_queue()
    check("连续 3 次排队触发 tight 降档", _thr.level() == TG.THROTTLE_TIGHT)
    check("tight 只紧不松（并发减半、间隔拉到 hold_sec）",
          _thr.effective_limits(4, 0.4) == (2, 1.5))
    for _ in range(3):
        _thr.note_request()
        _thr.note_rate()
    check("连续 429 触发 strict 最严档位", _thr.level() == TG.THROTTLE_STRICT)
    check("strict 并发收紧到 1、间隔 3.0s", _thr.effective_limits(4, 0.4) == (1, 3.0))
    # 推进时间 2 个干净窗口 -> 逐级恢复（strict -> tight，不一步跳回 normal）
    _clk[0] += 130.0
    _thr.note_request()
    _thr.note_success()
    check("2 个干净窗口后逐级恢复一级（strict -> tight）", _thr.level() == TG.THROTTLE_TIGHT)
    _clk[0] += 130.0
    _thr.note_request()
    _thr.note_success()
    check("再过 2 个干净窗口恢复到 normal", _thr.level() == TG.THROTTLE_NORMAL)

    # 签到稳定错峰
    o1 = TG.checkin_stagger_offset("acct-alpha", 60)
    o1b = TG.checkin_stagger_offset("acct-alpha", 60)
    o2 = TG.checkin_stagger_offset("acct-beta", 60)
    check("签到错峰对同一账号跨天幂等且落在 [0, 60]", o1 == o1b and 0.0 <= o1 <= 60.0)
    check("不同账号分配不同错峰偏移", o1 != o2, (o1, o2))

    # ------------------------------------------------------------------
    # 5. 上游 Keep-Alive HTTP 连接池
    # ------------------------------------------------------------------
    print("[5] 上游 Keep-Alive 连接池")
    _conn_count = [0]
    _drop_next = [False]

    class _KeepAliveServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    class _KAH(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            _conn_count[0] += 1
            super().setup()

        def do_POST(self):
            cl = int(self.headers.get("Content-Length") or 0)
            if cl:
                self.rfile.read(cl)
            if _drop_next[0]:
                _drop_next[0] = False
                self.close_connection = True
                self.connection.close()
                return
            if self.path == "/err429":
                body = b'{"error":"throttled"}'
                self.send_response(429)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = b'data:{"statusCodeValue":200,"body":"ok"}\n'
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    _srv = _KeepAliveServer(("127.0.0.1", 0), _KAH)
    threading.Thread(target=_srv.serve_forever, daemon=True).start()
    _port = _srv.server_address[1]
    _pool = HP.UpstreamHTTPPool(max_idle_per_key=4, idle_ttl=30.0)
    try:
        req1 = urllib.request.Request("http://127.0.0.1:%d/chat" % _port, data=b"a", method="POST")
        with _pool.open_request(req1, timeout=5, proxy_map={}) as r1:
            lines1 = list(r1)
        req2 = urllib.request.Request("http://127.0.0.1:%d/chat" % _port, data=b"b", method="POST")
        with _pool.open_request(req2, timeout=5, proxy_map={}) as r2:
            lines2 = list(r2)
        st = _pool.status()
        check("连续两次流式请求复用同一底层 TCP 连接",
              len(lines1) == 1 and len(lines2) == 1 and _conn_count[0] == 1 and st["hits"] == 1,
              (_conn_count[0], st))

        # HTTP 429 正确转成 urllib.error.HTTPError 且归还连接
        req_err = urllib.request.Request("http://127.0.0.1:%d/err429" % _port, data=b"e", method="POST")
        _got_429 = None
        try:
            _pool.open_request(req_err, timeout=5, proxy_map={})
        except urllib.error.HTTPError as exc:
            _got_429 = (exc.code, exc.read())
        check("HTTP >= 400 抛出标准 HTTPError 并保留响应体",
              _got_429 == (429, b'{"error":"throttled"}'), _got_429)

        # 陈旧连接断开 -> 自动丢弃并透明重试一次成功
        _drop_next[0] = True
        req3 = urllib.request.Request("http://127.0.0.1:%d/chat" % _port, data=b"c", method="POST")
        with _pool.open_request(req3, timeout=5, proxy_map={}) as r3:
            lines3 = list(r3)
        st2 = _pool.status()
        check("复用连接被对端断开时透明重建一次并成功",
              len(lines3) == 1 and st2["stale_retries"] >= 1, st2)
    finally:
        _pool.clear()
        _srv.shutdown()

    # ------------------------------------------------------------------
    # 6. 按账号独立代理 + fail-closed 校验 + 密码脱敏
    # ------------------------------------------------------------------
    print("[6] 按账号独立代理与 fail-closed")
    check("合法 http 代理通过", A.validate_proxy_url("http://127.0.0.1:7890")[1] == "")
    check("direct 模式通过", A.validate_proxy_url("direct") == ("direct", ""))
    check("不支持的 socks5 拒绝", bool(A.validate_proxy_url("socks5://127.0.0.1:1080")[1]))
    check("缺主机代理拒绝", bool(A.validate_proxy_url("http://:7890")[1]))
    check("脱敏隐藏代理认证信息与路径",
          A.sanitize_proxy_url("http://alice:supersecret@127.0.0.1:7890/p?x=1")
          == "http://***@127.0.0.1:7890")

    _bad_acc = A.Account({
        "uid": "uid-bad-proxy", "realm": "intl",
        "accessToken": "dt-valid", "proxyUrl": "socks5://127.0.0.1:1080",
    })
    check("非法代理账号标记 proxy_error 且 fail-closed 不可用",
          bool(_bad_acc.proxy_error)
          and not _bad_acc.ready()
          and not _bad_acc.inference_eligible()
          and not _bad_acc.checkin_eligible())
    _fc_raised = False
    try:
        _bad_acc.effective_proxy_map()
    except ValueError:
        _fc_raised = True
    check("非法代理账号 effective_proxy_map 抛错（绝不静默直连）", _fc_raised)

    _orig_https_proxy = os.environ.get("HTTPS_PROXY")
    os.environ["HTTPS_PROXY"] = "http://127.0.0.1:9999"
    try:
        _direct_acc = A.Account({
            "uid": "uid-direct", "realm": "intl",
            "accessToken": "dt-valid", "proxyUrl": "direct",
        })
        _custom_acc = A.Account({
            "uid": "uid-custom", "realm": "intl",
            "accessToken": "dt-valid", "proxyUrl": "http://127.0.0.1:7890",
        })
        check("proxyUrl=direct 绕过全局环境变量代理", _direct_acc.effective_proxy_map() == {})
        check("账号级代理优先于全局环境变量",
              _custom_acc.effective_proxy_map() == {
                  "http": "http://127.0.0.1:7890",
                  "https": "http://127.0.0.1:7890",
              })
    finally:
        if _orig_https_proxy is None:
            os.environ.pop("HTTPS_PROXY", None)
        else:
            os.environ["HTTPS_PROXY"] = _orig_https_proxy

    # ------------------------------------------------------------------
    # 7. Windows DPAPI 本地凭证落盘加密
    # ------------------------------------------------------------------
    print("[7] Windows DPAPI 凭证落盘加密")
    check("unprotect_secret_str 对普通明文原样兼容",
          S.unprotect_secret_str("dt-plain-token") == "dt-plain-token")
    if os.name == "nt":
        _enc_tok = S.protect_secret_str("dt-secret-token-123")
        check("DPAPI 加密输出带 dpapi:v1: 前缀且不含明文",
              _enc_tok.startswith(S.DPAPI_SECRET_PREFIX) and "dt-secret-token-123" not in _enc_tok)
        check("DPAPI 加密幂等（重复加密不套娃）", S.protect_secret_str(_enc_tok) == _enc_tok)
        check("DPAPI 解密还原原文", S.unprotect_secret_str(_enc_tok) == "dt-secret-token-123")

        _enc_dir = os.path.join(TMP, "dpapi_acc")
        os.makedirs(_enc_dir)
        _ea = A.Account({
            "uid": "uid-dpapi-1", "realm": "intl",
            "accessToken": "dt-top-secret",
            "refreshToken": "drt-top-secret",
            "personalToken": "pt-top-secret",
        })
        _saved = _ea.save(_enc_dir, encrypt=True)
        _raw_file = io.open(_saved, encoding="utf-8").read()
        check("加密落盘文件不含任何明文 Token",
              "dt-top-secret" not in _raw_file
              and "drt-top-secret" not in _raw_file
              and "pt-top-secret" not in _raw_file
              and S.DPAPI_SECRET_PREFIX in _raw_file)
        _reloaded_pool = A.AccountPool(_enc_dir)
        _reloaded_pool.load()
        _ra = _reloaded_pool.get("uid-dpapi-1")
        check("AccountPool.load 透明解密还原全部 Token",
              _ra is not None
              and _ra.access_token == "dt-top-secret"
              and _ra.refresh_token == "drt-top-secret"
              and _ra.personal_token == "pt-top-secret")

        _dec_cnt = A.decrypt_accounts_in_dir(_enc_dir)
        _plain_file = io.open(_saved, encoding="utf-8").read()
        check("decrypt_accounts_in_dir 还原为明文便于迁移",
              _dec_cnt == 1 and "dt-top-secret" in _plain_file)
        _enc_cnt = A.encrypt_accounts_in_dir(_enc_dir)
        _enc_file2 = io.open(_saved, encoding="utf-8").read()
        check("encrypt_accounts_in_dir 原地加密成功",
              _enc_cnt == 1 and "dt-top-secret" not in _enc_file2 and S.DPAPI_SECRET_PREFIX in _enc_file2)
    else:
        print("  [SKIP] 非 Windows 平台跳过实时 DPAPI 往返测试")

    # ------------------------------------------------------------------
    # 8. SSE [DONE] 尾部排空与 HTTP/1.1 Keep-Alive 复用（修复 0% 命中率）
    # ------------------------------------------------------------------
    print("[8] SSE [DONE] 尾部排空与 Keep-Alive 复用")
    _sse_conn_ids = set()

    class _ChunkedSSEHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            ln = int(self.headers.get("Content-Length") or 0)
            if ln:
                self.rfile.read(ln)
            _sse_conn_ids.add(id(self.connection))
            if self.path == "/sse-normal":
                chunks = [
                    b'data:{"statusCodeValue":200,"body":"{\\"choices\\":[{\\"delta\\":{\\"content\\":\\"hi\\"}}]}"}\n\n',
                    b'data:{"statusCodeValue":200,"body":"[DONE]"}\n\n',
                    b'event:finish\ndata:{"firstTokenDuration":15,"totalDuration":22}\n\n',
                ]
            else:
                # 模拟客户端中途断开后残留 >8KB 尾部数据（不应阻塞也不应污染连接）
                chunks = [
                    b'data:{"statusCodeValue":200,"body":"[DONE]"}\n\n',
                    b'event:finish\ndata:' + (b"x" * 12000) + b'\n\n',
                ]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            for ch in chunks:
                self.wfile.write(("%x\r\n" % len(ch)).encode("ascii") + ch + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

    class _ReusableTCPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    _sse_srv = _ReusableTCPServer(("127.0.0.1", 0), _ChunkedSSEHandler)
    _sse_port = _sse_srv.server_address[1]
    _sse_thr = threading.Thread(target=_sse_srv.serve_forever, daemon=True)
    _sse_thr.start()
    _sse_pool = HP.UpstreamHTTPPool(max_idle_per_key=2, idle_ttl=30.0)
    try:
        for _idx in range(2):
            _req = urllib.request.Request(
                "http://127.0.0.1:%d/sse-normal" % _sse_port,
                data=b"{}", method="POST")
            with _sse_pool.open_request(_req, timeout=5) as _resp:
                _frames = list(P.iter_inner_sse(_resp))
                check("SSE 第 %d 轮正常解包" % (_idx + 1), len(_frames) == 1)
        _st_sse = _sse_pool.status()
        check("SSE [DONE] 后自动排空 event:finish 并归还复用（hits>=1, returned==2, discarded==0）",
              _st_sse["hits"] == 1 and _st_sse["misses"] == 1
              and _st_sse["returned"] == 2 and _st_sse["discarded"] == 0
              and _st_sse["drained"] >= 2 and len(_sse_conn_ids) == 1,
              (_st_sse, len(_sse_conn_ids)))

        _req_big = urllib.request.Request(
            "http://127.0.0.1:%d/sse-oversized-tail" % _sse_port,
            data=b"{}", method="POST")
        with _sse_pool.open_request(_req_big, timeout=5) as _resp_big:
            list(P.iter_inner_sse(_resp_big))
        _st_big = _sse_pool.status()
        check("尾部残留超出排空上限时安全丢弃连接，不投毒连接池",
              _st_big["discarded"] >= 1 and _st_big["idle_connections"] == 0,
              _st_big)
    finally:
        _sse_pool.clear()
        _sse_srv.shutdown()
        _sse_srv.server_close()

    # ------------------------------------------------------------------
    # 9. qodercli 1.1.104 协议对齐：payload 键序 / X-Qoder-Region / modern 档位
    # ------------------------------------------------------------------
    print("[9] qodercli 1.1.104 协议对齐与 X-Qoder-Region")
    import base64 as _b64
    import hashlib as _hl
    import unittest.mock as _mock
    import types as _types

    _s_order = S.CosySession("uid-order-1", realm="intl")
    _pb64, _dt, _br = _s_order.bearer("BODY", "https://api1.qoder.sh/algo/api/v2/test")
    _raw_payload = _b64.b64decode(_pb64).decode("utf-8")
    check("COSY payload 严格按官方 WASM 字面键序（version -> requestId -> info -> cosyVersion -> ideVersion）",
          _raw_payload.startswith('{"version":"v1","requestId":"')
          and _pb64.startswith("eyJ2ZXJzaW9uIjoidjEi")
          and '","cosyVersion":"' in _raw_payload
          and _raw_payload.endswith('","ideVersion":""}'),
          _raw_payload[:120])
    _expect_sig = _hl.md5(("\n".join([_pb64, _s_order.cosy_key, _dt, "BODY", "/api/v2/test"])).encode("utf-8")).hexdigest()
    check("COSY MD5 签名与官方算法一致", _br == "Bearer COSY." + _pb64 + "." + _expect_sig)

    _h_api1 = _s_order.headers("{}", "https://api1.qoder.sh/algo/x", sse=True)
    _h_api2 = _s_order.headers("{}", "https://api2.qoder.sh/algo/x", sse=True)
    _h_center = _s_order.headers("{}", "https://center.qoder.sh/algo/x", sse=False)
    _h_cn = S.CosySession("uid-cn-1", realm="cn").headers("{}", "https://gateway.qoder.com.cn/algo/x", sse=True)
    check("国际版按主机自动带 X-Qoder-Region（api1=1, api2/center=2），CN 不发",
          _h_api1.get("x-qoder-region") == "1"
          and _h_api2.get("x-qoder-region") == "2"
          and _h_center.get("x-qoder-region") == "2"
          and "x-qoder-region" not in _h_cn,
          (_h_api1.get("x-qoder-region"), _h_api2.get("x-qoder-region"), _h_cn.get("x-qoder-region")))

    with _mock.patch.dict(os.environ, {"QD_COSY_REGION_HEADER": "0"}):
        check("QD_COSY_REGION_HEADER=0 可关闭 X-Qoder-Region",
              "x-qoder-region" not in _s_order.headers("{}", "https://api1.qoder.sh/algo/x"))
    with _mock.patch.dict(os.environ, {"QD_QODER_REGION": "3"}):
        check("QD_QODER_REGION 可显式覆盖区域码",
              _s_order.headers("{}", "https://api1.qoder.sh/algo/x").get("x-qoder-region") == "3")

    with _mock.patch.dict(os.environ, {"QD_COSY_CLI_PROFILE": "modern"}, clear=False):
        os.environ.pop("QD_COSY_UA", None)
        _hm_sse = _s_order.headers("{}", "https://api1.qoder.sh/algo/x", sse=True)
        _hm_get = _s_order.headers("", "https://api1.qoder.sh/algo/api/v2/model/list", sse=False, accept="application/json")
        check("modern 档位推理头去 cosy-clientip/accept-encoding，补 connection: keep-alive，UA 为 Bun/1.3.9",
              "cosy-clientip" not in _hm_sse
              and "accept-encoding" not in _hm_sse
              and _hm_sse.get("connection") == "keep-alive"
              and _hm_sse.get("user-agent") == "Bun/1.3.9",
              _hm_sse)
        check("modern 档位非推理头 cosy-clientip=machineId，保留 accept-encoding: identity",
              _hm_get.get("cosy-clientip") == _hm_get.get("cosy-machineid")
              and _hm_get.get("cosy-clientip") != "169.254.198.161"
              and _hm_get.get("accept-encoding") == "identity"
              and _hm_get.get("user-agent") == "Bun/1.3.9",
              _hm_get)

        # 验证 modern 档位下 read_dynamic_models 发送空 body GET
        _captured_reqs = []
        _fake_json = json.dumps({"chat": [{"key": "m1", "display_name": "M1"}]}).encode("utf-8")

        def _fake_urlopen(req, timeout=15):
            _captured_reqs.append(req)
            return io.BytesIO(_fake_json)

        _fake_acct = A.Account({"uid": "uid-mod-1", "realm": "intl", "accessToken": "tok-m"})
        _fake_pool = _types.SimpleNamespace(pick=lambda **kw: _fake_acct, accounts=[_fake_acct])
        with _mock.patch.object(P, "POOL", _fake_pool), \
             _mock.patch.object(P, "gateway_candidates", return_value=["https://api1.qoder.sh"]), \
             _mock.patch.object(P, "validate_public_http_url", side_effect=lambda u: u), \
             _mock.patch.object(P.urllib.request, "urlopen", side_effect=_fake_urlopen):
            _mods = P.read_dynamic_models("intl")
        check("modern 档位 GET /model/list 发送标准空 body（data is None）",
              len(_mods) == 1 and len(_captured_reqs) == 1 and _captured_reqs[0].data is None,
              (_mods, _captured_reqs[0].data if _captured_reqs else None))

    # ------------------------------------------------------------------
    # 10. 单自用号原生 UMID 复用 + 多号池自动防护 + CLI UMID 目录发现
    # ------------------------------------------------------------------
    print("[10] 单号原生 UMID 复用与多号防关联护栏")
    _fake_home = os.path.join(TMP, "fake_home")
    _fake_qoder = os.path.join(_fake_home, ".qoder")
    _fake_umid_bin = os.path.join(_fake_qoder, ".bin", "umid-win32-x64-deadbeef")
    os.makedirs(_fake_umid_bin)
    io.open(os.path.join(_fake_umid_bin, "runtime-info.exe"), "wb").write(b"MZ")
    io.open(os.path.join(_fake_umid_bin, "sgsdk.dll"), "wb").write(b"MZ")
    _fake_inst_id = "11111111-2222-4333-a444-555555555555"
    io.open(os.path.join(_fake_qoder, "installation_id"), "w", encoding="utf-8").write(_fake_inst_id + "\n")
    io.open(os.path.join(_fake_qoder, "umid-cache.json"), "w", encoding="utf-8").write(json.dumps({
        "version": 1, "environment": 4, "platform": "win32", "arch": "x64",
        "info": {
            "machineToken": "P1gA" + "X" * 84,
            "machineType": "5887deadbeef001122",
            "machineCode": "5aa4cafebabe001122",
        },
    }))

    _cands = A._cli_umid_candidates("intl", home_dir=_fake_home)
    check("_cli_umid_candidates 发现 ~/.qoder/.bin/umid-* 目录",
          _cands == [_fake_umid_bin], _cands)
    _cli_umid = A.read_cli_umid_cache("intl", home_dir=_fake_home)
    check("read_cli_umid_cache 读出真实 88 位 token/type/code 与 installation_id",
          len(_cli_umid.get("machineToken", "")) == 88
          and _cli_umid.get("machineCode") == "5aa4cafebabe001122"
          and _cli_umid.get("machineId") == _fake_inst_id,
          _cli_umid)

    S._clear_native_umid_cache()
    with _mock.patch.object(A, "read_cli_umid_cache", return_value=_cli_umid):
        with _mock.patch.dict(os.environ, {"QD_COSY_NATIVE_UMID": "auto"}):
            _s_single = S.CosySession("uid-single", realm="intl", pool_account_count=1)
            _h_single = _s_single.headers("{}", "https://api1.qoder.sh/algo/x", sse=True)
            check("单号 auto 模式复写原生 UMID（含 cosy-machinecode 与真实 88 位 token）",
                  _h_single.get("cosy-machinetoken") == _cli_umid["machineToken"]
                  and _h_single.get("cosy-machinetype") == _cli_umid["machineType"]
                  and _h_single.get("cosy-machinecode") == _cli_umid["machineCode"]
                  and _h_single.get("cosy-machineid") == _fake_inst_id,
                  _h_single)
            _s_multi = S.CosySession("uid-multi", realm="intl", pool_account_count=2)
            _h_multi = _s_multi.headers("{}", "https://api1.qoder.sh/algo/x", sse=True)
            check("多号池 auto 模式自动停用原生 UMID（无 cosy-machinecode，保持号间派生隔离）",
                  "cosy-machinecode" not in _h_multi
                  and _h_multi.get("cosy-machinetoken") != _cli_umid["machineToken"]
                  and _h_multi.get("cosy-machineid") != _fake_inst_id,
                  _h_multi)
        with _mock.patch.dict(os.environ, {"QD_COSY_NATIVE_UMID": "force"}):
            _s_force = S.CosySession("uid-force", realm="intl", pool_account_count=3)
            _h_force = _s_force.headers("{}", "https://api1.qoder.sh/algo/x", sse=True)
            check("force 模式可显式覆写原生 UMID",
                  _h_force.get("cosy-machinecode") == _cli_umid["machineCode"])
    S._clear_native_umid_cache()

    # ------------------------------------------------------------------
    # 11. build_qoder_body parameters 透传与启动脚本 / env_report 检查
    # ------------------------------------------------------------------
    print("[11] parameters 透传与启动脚本增强校验")
    _acc_p = A.Account({"uid": "uid-param-1", "realm": "intl", "accessToken": "tok"})
    _req_p = {
        "model": "claude-sonnet-4",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {"name": "Read", "parameters": {"type": "object"}}}],
        "tool_choice": {"type": "function", "function": {"name": "Read"}},
        "temperature": 0.25,
        "top_p": 0.9,
        "top_k": 40,
        "stop": ["</end>"],
    }
    _req_p_orig = json.dumps(_req_p, sort_keys=True)
    with _mock.patch.dict(os.environ, {"QD_PASSTHROUGH_PARAMS": "0"}):
        _b_off = P.build_qoder_body(_req_p, _acc_p, "sonnet", realm="intl")
        check("默认透传 tool_choice 到 parameters（不改入参 payload），采样参数默认不透传",
              _b_off["parameters"].get("tool_choice") == "Read"
              and "temperature" not in _b_off["parameters"]
              and json.dumps(_req_p, sort_keys=True) == _req_p_orig,
              _b_off["parameters"])
    with _mock.patch.dict(os.environ, {"QD_PASSTHROUGH_PARAMS": "1"}):
        _b_on = P.build_qoder_body(_req_p, _acc_p, "sonnet", realm="intl")
        check("QD_PASSTHROUGH_PARAMS=1 透传 temperature / top_p / top_k / stop / tool_choice",
              _b_on["parameters"].get("tool_choice") == "Read"
              and _b_on["parameters"].get("temperature") == 0.25
              and _b_on["parameters"].get("top_p") == 0.9
              and _b_on["parameters"].get("top_k") == 40
              and _b_on["parameters"].get("stop") == ["</end>"],
              _b_on["parameters"])

    check("start-qoder-proxy.bat 包含 A+B 与第三轮收口增强配置",
          "QD_COSY_CLI_PROFILE=modern" in _bat
          and "QD_COSY_NATIVE_UMID=auto" in _bat
          and "QD_INTL_GATEWAY=https://api.qoder.sh" in _bat
          and "QD_PASSTHROUGH_PARAMS=1" in _bat
          and "QD_SESSION_CACHE=memory" in _bat
          and "QD_PROXY_DEFAULT_REALM=intl" in _bat)
    _env_now = P.env_report()
    check("env_report 暴露新协议与 UMID 观测字段",
          {"cosy_cli_profile", "cosy_user_agent", "cosy_region_header",
           "cosy_native_umid", "cosy_native_umid_active", "passthrough_params",
           "intl_gateway"} <= set(_env_now),
          sorted(_env_now))

    # ------------------------------------------------------------------
    # 12. tool_result.is_error 透传、SSE 控制帧与自适应节流成功单计数
    # ------------------------------------------------------------------
    print("[12] tool_result.is_error / SSE 控制帧 / 自适应节流去重")
    _anth_err_req = {
        "model": "DeepSeek-Flash",
        "max_tokens": 256,
        "messages": [
            {"role": "user", "content": "run ls"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "ls /nope"}},
                {"type": "tool_use", "id": "toolu_2", "name": "Bash", "input": {"command": "pwd"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": "No such file", "is_error": True},
                {"type": "tool_result", "tool_use_id": "toolu_2", "content": "/tmp", "is_error": False},
            ]},
        ],
    }
    _chat_err = AN.messages_to_chat(_anth_err_req)
    _tool_msgs_chat = [m for m in _chat_err["messages"] if m.get("role") == "tool"]
    check("messages_to_chat 仅在 is_error=True 时保留 is_error 标记",
          len(_tool_msgs_chat) == 2
          and _tool_msgs_chat[0].get("is_error") is True
          and "is_error" not in _tool_msgs_chat[1],
          _tool_msgs_chat)
    _chat_err["_qd_structured"] = True
    _body_err = P.build_qoder_body(_chat_err, _acc_p, "dfmodel", realm="intl")
    _tool_msgs_out = [m for m in _body_err["messages"] if m.get("role") == "tool"]
    check("build_qoder_body 结构化工具历史透传 is_error=True，正常结果不加多余字段",
          len(_tool_msgs_out) == 2
          and _tool_msgs_out[0].get("is_error") is True
          and _tool_msgs_out[0].get("tool_call_id") == "toolu_1"
          and "is_error" not in _tool_msgs_out[1],
          _tool_msgs_out)

    # SSE 控制帧：[NOT_EXCEED_QUOTA] / [EXCEED_QUOTA] / [NOTIFICATIONS]# + 成功单计数
    _before_quota = P.risk_snapshot().get("quota", 0)
    _holder_ctrl = {}

    class _FakeSSEResp(list):
        _qd_queue_scope = "test-scope-single-success"

    _ctrl_resp = _FakeSSEResp([
        b'data:[NOT_EXCEED_QUOTA]\n\n',
        b'data:{"statusCodeValue":200,"body":"[NOT_EXCEED_QUOTA]"}\n\n',
        b'data:{"statusCodeValue":200,"body":"[NOTIFICATIONS]#{\\"notifications\\":[{\\"id\\":\\"n1\\"}]}"}\n\n',
        b'data:{"statusCodeValue":200,"body":"[EXCEED_QUOTA] daily cap reached"}\n\n',
        b'data:{"statusCodeValue":200,"body":"{\\"choices\\":[{\\"delta\\":{\\"content\\":\\"ok\\"},\\"finish_reason\\":\\"stop\\"}]}"}\n\n',
        b'data:{"statusCodeValue":200,"body":"{\\"choices\\":[{\\"delta\\":{},\\"finish_reason\\":\\"stop\\"}]}"}\n\n',
        b'data:{"statusCodeValue":200,"body":"[DONE]"}\n\n',
    ])
    _succ_calls = []
    _orig_nqo = P.note_queue_observation

    def _spy_nqo(scope, detail=None, success=False):
        if success:
            _succ_calls.append(scope)
        return _orig_nqo(scope, detail=detail, success=success)

    with _mock.patch.object(P, "note_queue_observation", side_effect=_spy_nqo):
        _ctrl_out = list(P.iter_inner_sse(_ctrl_resp, holder=_holder_ctrl))
    _after_quota = P.risk_snapshot().get("quota", 0)
    check("SSE 控制帧被正确消费且不污染下游正文 chunk",
          len(_ctrl_out) == 2
          and _after_quota == _before_quota + 1
          and _holder_ctrl.get("_exceed_quota") == "daily cap reached"
          and _holder_ctrl.get("_notifications_count") == 1,
          (_ctrl_out, _after_quota, _holder_ctrl))
    check("单流即使收到多个 finish_reason 也仅记一次 note_success（不双计数）",
          len(_succ_calls) == 1, _succ_calls)

    # ------------------------------------------------------------------
    # 13. qodercli 1.1.106 对齐：自定义 npm 全局前缀探测 + 禁用思考严格守卫
    # ------------------------------------------------------------------
    print("[13] qodercli 1.1.106 自定义 npm 前缀探测与禁用思考守卫")
    _npm_win = os.path.join(TMP, "node_global_win")
    _npm_win_pkg = os.path.join(_npm_win, "node_modules", "@qoder-ai", "qodercli")
    os.makedirs(_npm_win_pkg)
    io.open(os.path.join(_npm_win_pkg, "package.json"), "w", encoding="utf-8").write(
        json.dumps({"name": "@qoder-ai/qodercli", "version": "1.1.112"}))
    # 同级无关 package.json 不得污染版本探测
    io.open(os.path.join(_npm_win, "package.json"), "w", encoding="utf-8").write(
        json.dumps({"name": "unrelated-workspace", "version": "9.9.9"}))
    _shim_win = os.path.join(_npm_win, "qodercli.CMD")
    io.open(_shim_win, "w", encoding="utf-8").write("@echo off\n")

    _npm_posix = os.path.join(TMP, "node_global_posix")
    _npm_posix_pkg = os.path.join(_npm_posix, "lib", "node_modules", "@qoder-ai", "qodercli")
    os.makedirs(_npm_posix_pkg)
    io.open(os.path.join(_npm_posix_pkg, "package.json"), "w", encoding="utf-8").write(
        json.dumps({"name": "@qoder-ai/qodercli", "version": "1.1.113"}))

    check("search_roots 识别 Windows 自定义 npm 全局前缀下的 @qoder-ai/qodercli 且忽略无关 package.json",
          S.detect_local_cli_version([_npm_win]) == "1.1.112",
          S.detect_local_cli_version([_npm_win]))
    check("search_roots 识别 POSIX lib/node_modules/@qoder-ai/qodercli",
          S.detect_local_cli_version([_npm_posix]) == "1.1.113",
          S.detect_local_cli_version([_npm_posix]))
    with _mock.patch.dict(os.environ, {"APPDATA": os.path.join(TMP, "empty_appdata"),
                                       "NPM_CONFIG_PREFIX": "", "npm_config_prefix": ""}):
        with _mock.patch("os.path.expanduser", return_value=os.path.join(TMP, "empty_home")):
            with _mock.patch("shutil.which", side_effect=lambda n: _shim_win if n == "qodercli" else None):
                _det_which = S.detect_local_cli_version()
    check("shutil.which 命中自定义 npm shim 时自动向下查找 node_modules/@qoder-ai/qodercli",
          _det_which == "1.1.112", _det_which)

    # 禁用思考严格守卫（对齐 qodercli 1.1.106 oEd）
    _meta_no_dis = {"thinking_config": {"enabled": {"efforts": {
        "low": {}, "high": {"is_default": True}, "max": {}}}}}
    _meta_dis_false = {"thinking_config": {"disabled": False, "enabled": {"efforts": {"high": {}}}}}
    _meta_dis_null = {"thinking_config": {"disabled": None, "enabled": {"efforts": {"high": {}}}}}
    _meta_dis_zero = {"thinking_config": {"disabled": "0", "enabled": {"efforts": {"high": {}}}}}
    _meta_dis_obj = {"thinking_config": {"disabled": {}, "enabled": {"efforts": {"high": {}}}}}
    _meta_sup_flag = {"supports_disabled": True, "thinking_config": {"enabled": {"efforts": {"high": {}}}}}
    _meta_no_tc = {"key": "auto", "thinking_config": None}

    check("thinking_can_disable 严格匹配 qodercli 1.1.106 规则",
          P.thinking_can_disable(_meta_no_dis) is False
          and P.thinking_can_disable(_meta_dis_false) is False
          and P.thinking_can_disable(_meta_dis_null) is False
          and P.thinking_can_disable(_meta_dis_zero) is False
          and P.thinking_can_disable(_meta_dis_obj) is True
          and P.thinking_can_disable(_meta_sup_flag) is True)
    _nd_v, _nd_note = P.normalize_reasoning_effort("none", _meta_no_dis)
    check("不支持关闭思考的模型收到 none 时丢弃参数并记录说明",
          _nd_v is None and "disabling" in _nd_note, (_nd_v, _nd_note))
    check("disabled=False/None/'0' 均阻止下发 none",
          P.normalize_reasoning_effort("none", _meta_dis_false)[0] is None
          and P.normalize_reasoning_effort("none", _meta_dis_null)[0] is None
          and P.normalize_reasoning_effort("none", _meta_dis_zero)[0] is None)
    check("支持 disabled={} 或 supports_disabled=True 或无 thinking_config 仍下发 none",
          P.normalize_reasoning_effort("none", _meta_dis_obj) == ("none", "")
          and P.normalize_reasoning_effort("none", _meta_sup_flag) == ("none", "")
          and P.normalize_reasoning_effort("none", _meta_no_tc) == ("none", ""))
    _me_no_dis = P.model_entry("smodel", _meta_no_dis, realm="intl")
    _me_dis_false = P.model_entry("fake_m", _meta_dis_false, realm="intl")
    _me_dis_ok = P.model_entry("dfmodel", _meta_dis_obj, realm="intl")
    check("model_entry reasoning_can_disable 与 thinking_can_disable 一致",
          "reasoning_can_disable" not in _me_no_dis
          and "reasoning_can_disable" not in _me_dis_false
          and _me_dis_ok.get("reasoning_can_disable") is True,
          (_me_no_dis, _me_dis_false, _me_dis_ok))
    _body_smodel_off = P.build_qoder_body(
        {"model": "smodel", "messages": [{"role": "user", "content": "hi"}],
         "reasoning_effort": "none"}, _acc_p, "smodel", realm="intl")
    _body_dfmodel_off = P.build_qoder_body(
        {"model": "dfmodel", "messages": [{"role": "user", "content": "hi"}],
         "reasoning_effort": "none"}, _acc_p, "dfmodel", realm="intl")
    check("build_qoder_body 在强制思考模型 smodel 上丢弃 none，在支持关闭的 dfmodel 上保留 none",
          "reasoning_effort" not in (_body_smodel_off.get("parameters") or {})
          and (_body_dfmodel_off.get("parameters") or {}).get("reasoning_effort") == "none",
          (_body_smodel_off.get("parameters"), _body_dfmodel_off.get("parameters")))

finally:
    shutil.rmtree(TMP, ignore_errors=True)

finish()
