"""qoder_http_pool.py —— 纯 Python 标准库上游 HTTP/1.1 Keep-Alive 连接池。

设计目标：
1. 降低首字延迟（TTFT）：复用对上游推理网关（api3.qoder.sh / gateway.qoder.com.cn）
   的 TCP + TLS 连接，避免每次请求重新握手（走海外代理时尤为明显）。
2. 不固化代理（严守 #27 策略）：池键包含 `(scheme, host, port, proxy_url)`；
   环境变量或账号级代理一变，池键即变，立即建立新出口连接。
3. 零泄漏、不投毒：
   - 只有响应完整读到 EOF、未发生异常、且上游未发 `Connection: close` 时才归还连接；
   - 归还前受单键空闲上限与 TTL 限制；
   - 复用到上游已静默断开的旧连接时（发出请求/读头阶段 `RemoteDisconnected` 等），
     自动丢弃旧连接并透明重建一次。
4. 完整兼容 urllib 契约：HTTP >= 400 抛出标准 `urllib.error.HTTPError`，流式响应
   支持 `for line in resp:` / `.read()` / `.readline()` / `with resp:` / `.close()`。
"""
import base64
import http.client
import io
import os
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

_ENV_OFF = frozenset(("0", "off", "false", "no", "disable", "disabled"))
_STALE_CLOSE_EXC = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    http.client.ResponseNotReady,
    ssl.SSLEOFError,
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)
_TIMEOUT_EXC = (TimeoutError, socket.timeout)
_STALE_EXC = _STALE_CLOSE_EXC + _TIMEOUT_EXC
_INSTANT_IDLE_EOF_EXC = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    ssl.SSLEOFError,
)
_IDEMPOTENT_METHODS = frozenset(("GET", "HEAD", "OPTIONS"))


def _default_idle_ttl():
    """读取连接池空闲连接 TTL（QD_HTTP_POOL_IDLE_TTL，默认 60 秒）。"""
    try:
        raw = os.environ.get("QD_HTTP_POOL_IDLE_TTL")
        if raw is not None and str(raw).strip():
            return max(5.0, min(300.0, float(raw)))
    except (TypeError, ValueError):
        pass
    return 60.0


def _tune_socket(sock):
    """对新建上游连接开启 TCP_NODELAY 与 OS 级 TCP Keep-Alive，降低首包延迟并尽早感知半开断流。"""
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except Exception:
        return
    if hasattr(socket, "SIO_KEEPALIVE_VALS") and hasattr(sock, "ioctl"):
        try:
            # Windows: enable=1, keepalivetime=30s, keepaliveinterval=10s
            sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 30000, 10000))
            return
        except Exception:
            pass
    for opt_name, val in (("TCP_KEEPIDLE", 30), ("TCP_KEEPALIVE", 30),
                          ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3)):
        opt = getattr(socket, opt_name, None)
        if opt is None:
            continue
        try:
            sock.setsockopt(socket.IPPROTO_TCP, opt, val)
        except Exception:
            pass


def pool_enabled():
    """QD_HTTP_POOL=off 可关闭连接池（默认开启）。"""
    raw = str(os.environ.get("QD_HTTP_POOL") or "on").strip().lower()
    return raw not in _ENV_OFF


def _proxy_auth_header(parsed_proxy):
    if parsed_proxy.username is None and parsed_proxy.password is None:
        return {}
    user = urllib.parse.unquote(parsed_proxy.username or "")
    pwd = urllib.parse.unquote(parsed_proxy.password or "")
    token = base64.b64encode(("%s:%s" % (user, pwd)).encode("utf-8")).decode("ascii")
    return {"Proxy-Authorization": "Basic " + token}


class PooledHTTPResponse(object):
    """包装 http.client.HTTPResponse，流读完关闭时自动归还底层 Keep-Alive 连接。"""

    def __init__(self, pool, key, conn, resp, url, pool_gen=None):
        self._pool = pool
        self._key = key
        self._conn = conn
        self._resp = resp
        self._pool_gen = pool_gen
        self.url = url
        self.status = resp.status
        self.code = resp.status
        self.reason = resp.reason
        self.headers = resp.headers
        self._eof = False
        self._broken = False
        self._closed = False
        self._done_hint = False
        self._drained = False
        self._drain_failed = False

    def mark_done(self):
        """标记应用层已读到逻辑终止帧（如 SSE `[DONE]`），关闭时允许短暂排空尾部帧以复用连接。"""
        self._done_hint = True

    def abort(self):
        """Force-abort an active/stalled response without calling drain_eof() across threads."""
        self._broken = True
        conn = self._conn
        sock = getattr(conn, "sock", None) if conn is not None else None
        if sock is not None:
            try:
                sock.shutdown(2)  # SHUT_RDWR
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
        try:
            if not self._resp.isclosed():
                self._resp.close()
        except Exception:
            pass

    def drain_eof(self, max_bytes=8192, timeout=0.35):
        """有上限排空响应残留尾部（如 SSE `[DONE]` 后的 `event:finish` 与 chunked 0 块）。

        只有上游未声明 `Connection: close` 且流未损坏时才尝试；超时或超出
        `max_bytes` 立即放弃，不阻塞，由 `close()` 安全丢弃连接。
        """
        if self._closed or self._broken or self._drain_failed:
            return False
        if self._eof:
            return True
        if getattr(self._resp, "isclosed", lambda: True)():
            self._eof = True
            return True
        if getattr(self._resp, "will_close", True):
            return False
        self._done_hint = True
        sock = getattr(self._conn, "sock", None)
        old_timeout = None
        timeout_changed = False
        if sock is not None and hasattr(sock, "gettimeout") and hasattr(sock, "settimeout"):
            try:
                old_timeout = sock.gettimeout()
                sock.settimeout(float(timeout))
                timeout_changed = True
            except Exception:
                timeout_changed = False
        remaining = max(0, int(max_bytes))
        try:
            while remaining > 0:
                if getattr(self._resp, "isclosed", lambda: False)():
                    self._eof = True
                    self._drained = True
                    return True
                chunk = self._resp.read(min(1024, remaining))
                if not chunk:
                    self._eof = True
                    self._drained = True
                    return True
                remaining -= len(chunk)
            if getattr(self._resp, "isclosed", lambda: False)():
                self._eof = True
                self._drained = True
                return True
            self._drain_failed = True
            return False
        except Exception:
            self._drain_failed = True
            return False
        finally:
            if timeout_changed and sock is not None:
                try:
                    sock.settimeout(old_timeout)
                except Exception:
                    pass

    def info(self):
        return self.headers

    def geturl(self):
        return self.url

    def getcode(self):
        return self.status

    def getheader(self, name, default=None):
        return self._resp.getheader(name, default)

    def read(self, amt=None):
        if self._closed:
            return b""
        try:
            data = self._resp.read(amt)
            if amt is None or data == b"":
                self._eof = True
            return data
        except Exception:
            self._broken = True
            raise

    def readline(self, limit=-1):
        if self._closed:
            return b""
        try:
            line = self._resp.readline(limit) if limit is not None and limit >= 0 else self._resp.readline()
            if line == b"":
                self._eof = True
            # Python <= 3.9 的 http.client.HTTPResponse.readline() 在读完
            # Content-Length 全部字节把 length 减到 0 后不会调用 _close_conn()，
            # 导致 isclosed() 仍为 False、连接被误判不可复用。通过零字节 read(0)
            # 触发 readinto() 的 length==0 收尾（不发生网络 I/O）。
            if (
                not self._resp.isclosed()
                and not getattr(self._resp, "chunked", False)
                and getattr(self._resp, "length", None) == 0
            ):
                self._resp.read(0)
            return line
        except Exception:
            self._broken = True
            raise

    def __iter__(self):
        return self

    def __next__(self):
        line = self.readline()
        if not line:
            raise StopIteration
        return line

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self._broken = True
        self.close()
        return False

    def close(self):
        if self._closed:
            return
        if (
            not self._eof
            and not self._broken
            and not self._drain_failed
            and not getattr(self._resp, "will_close", True)
            and not getattr(self._resp, "isclosed", lambda: True)()
        ):
            if self._done_hint:
                self.drain_eof(max_bytes=8192, timeout=0.35)
            else:
                self.drain_eof(max_bytes=2048, timeout=0.05)
        self._closed = True
        reusable = (
            self._eof
            and not self._broken
            and not getattr(self._resp, "will_close", True)
            and self._resp.isclosed()
        )
        try:
            if not self._resp.isclosed():
                self._resp.close()
        except Exception:
            reusable = False
        if reusable:
            if self._drained:
                with self._pool._lock:
                    self._pool._stats["drained"] += 1
            self._pool._release(self._key, self._conn, pool_gen=self._pool_gen)
        else:
            self._pool._discard(self._conn)
        self._conn = None


class UpstreamHTTPPool(object):
    """线程安全的按 (scheme, host, port, proxy_url) 分桶 Keep-Alive 连接池。"""

    def __init__(self, max_idle_per_key=8, idle_ttl=60.0, max_total_idle=64):
        self.max_idle_per_key = max(1, int(max_idle_per_key))
        self.idle_ttl = max(5.0, float(idle_ttl))
        self.max_total_idle = max(self.max_idle_per_key, int(max_total_idle))
        self._lock = threading.Lock()
        self._idle = {}  # key -> list[(conn, idle_since)]
        self._gen = 0
        self._proxy_gens = {}  # proxy_url -> int
        self._last_sweep = time.monotonic()
        self._ssl_ctx = ssl.create_default_context()
        self._stats = {
            "hits": 0,
            "misses": 0,
            "stale_retries": 0,
            "returned": 0,
            "discarded": 0,
            "drained": 0,
        }

    @staticmethod
    def _close_conns(conns):
        for c in conns:
            if c is None:
                continue
            try:
                c.close()
            except Exception:
                pass

    def _key_gen_locked(self, key):
        proxy_url = key[3] if isinstance(key, tuple) and len(key) >= 4 else ""
        return (self._gen, self._proxy_gens.get(proxy_url, 0))

    def _sweep_idle_locked(self, now):
        """跨桶扫描过期与已断开连接，清空死桶并返回待在锁外关闭的连接列表。"""
        to_close = []
        dead_keys = []
        for k, bucket in self._idle.items():
            alive = []
            for c, ts in bucket:
                if now - ts <= self.idle_ttl and getattr(c, "sock", None) is not None:
                    alive.append((c, ts))
                else:
                    to_close.append(c)
                    self._stats["discarded"] += 1
            if alive:
                self._idle[k] = alive
            else:
                dead_keys.append(k)
        for k in dead_keys:
            self._idle.pop(k, None)
        self._last_sweep = now
        return to_close

    def _checkout_with_gen(self, key):
        now = time.monotonic()
        to_close = []
        picked = None
        reused = False
        with self._lock:
            if now - self._last_sweep >= min(self.idle_ttl, 15.0):
                to_close.extend(self._sweep_idle_locked(now))
            gen = self._key_gen_locked(key)
            bucket = self._idle.get(key)
            while bucket:
                conn, ts = bucket.pop()
                if not bucket:
                    self._idle.pop(key, None)
                if now - ts <= self.idle_ttl and getattr(conn, "sock", None) is not None:
                    self._stats["hits"] += 1
                    picked = conn
                    reused = True
                    break
                to_close.append(conn)
                self._stats["discarded"] += 1
            if not reused:
                if bucket is not None and not bucket:
                    self._idle.pop(key, None)
                self._stats["misses"] += 1
        if to_close:
            self._close_conns(to_close)
        return picked, reused, gen

    def _checkout(self, key):
        conn, reused, _gen = self._checkout_with_gen(key)
        return conn, reused

    def _release(self, key, conn, *, pool_gen=None):
        if conn is None or getattr(conn, "sock", None) is None:
            self._discard(conn)
            return
        now = time.monotonic()
        to_close = []
        with self._lock:
            if pool_gen is not None and pool_gen != self._key_gen_locked(key):
                # 借出后连接池已 clear() 或对应代理已被驱逐：直接关闭，防止旧连接回流。
                self._stats["discarded"] += 1
                to_close.append(conn)
            else:
                if now - self._last_sweep >= min(self.idle_ttl, 15.0):
                    to_close.extend(self._sweep_idle_locked(now))
                bucket = self._idle.setdefault(key, [])
                alive = []
                for c, ts in bucket:
                    if now - ts <= self.idle_ttl and getattr(c, "sock", None) is not None:
                        alive.append((c, ts))
                    else:
                        to_close.append(c)
                        self._stats["discarded"] += 1
                if len(alive) >= self.max_idle_per_key:
                    to_close.append(alive.pop(0)[0])
                    self._stats["discarded"] += 1
                alive.append((conn, now))
                self._idle[key] = alive
                self._stats["returned"] += 1

                # 强制全局空闲总连接数上限：先跨桶清过期，仍超上限则按最旧时间戳跨桶淘汰。
                total_idle = sum(len(b) for b in self._idle.values())
                if total_idle > self.max_total_idle:
                    to_close.extend(self._sweep_idle_locked(now))
                    total_idle = sum(len(b) for b in self._idle.values())
                while total_idle > self.max_total_idle and self._idle:
                    oldest_key = None
                    oldest_ts = None
                    for k, b in self._idle.items():
                        if b and (oldest_ts is None or b[0][1] < oldest_ts):
                            oldest_ts = b[0][1]
                            oldest_key = k
                    if oldest_key is None:
                        break
                    ev_bucket = self._idle[oldest_key]
                    ev_conn, _ = ev_bucket.pop(0)
                    if not ev_bucket:
                        self._idle.pop(oldest_key, None)
                    to_close.append(ev_conn)
                    self._stats["discarded"] += 1
                    total_idle -= 1
        if to_close:
            self._close_conns(to_close)

    def _discard(self, conn):
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        with self._lock:
            self._stats["discarded"] += 1

    def evict_proxy(self, proxy_url):
        """驱逐指定代理出口的全部空闲桶并递增该代理代际，阻止在飞旧连接回流。"""
        target = str(proxy_url or "").strip()
        to_close = []
        with self._lock:
            if len(self._proxy_gens) >= 256 and target not in self._proxy_gens:
                self._gen += 1
                self._proxy_gens.clear()
            else:
                self._proxy_gens[target] = self._proxy_gens.get(target, 0) + 1
            for k in [k for k in self._idle if isinstance(k, tuple) and len(k) >= 4 and k[3] == target]:
                bucket = self._idle.pop(k, None) or []
                for c, _ in bucket:
                    to_close.append(c)
                    self._stats["discarded"] += 1
        if to_close:
            self._close_conns(to_close)

    def clear(self):
        with self._lock:
            self._gen += 1
            self._proxy_gens.clear()
            all_conns = [c for bucket in self._idle.values() for c, _ in bucket]
            self._idle.clear()
        self._close_conns(all_conns)

    def _make_conn(self, scheme, host, port, proxy_url, timeout):
        if proxy_url:
            p = urllib.parse.urlsplit(proxy_url)
            pscheme = (p.scheme or "http").lower()
            if pscheme != "http":
                raise urllib.error.URLError(
                    "unsupported proxy scheme %r (only http:// proxy is supported; "
                    "https:// proxy is rejected to prevent cleartext CONNECT/auth leakage)"
                    % pscheme
                )
            phost = p.hostname
            pport = p.port or 80
            if not phost:
                raise urllib.error.URLError("invalid proxy url (missing host)")
            auth_hdrs = _proxy_auth_header(p)
            if scheme == "https":
                # stdlib HTTPSConnection.set_tunnel issues HTTP CONNECT before TLS wrap
                conn = http.client.HTTPSConnection(
                    phost, pport, timeout=timeout, context=self._ssl_ctx)
                conn.set_tunnel(host, port, headers=auth_hdrs or None)
                return conn, False, auth_hdrs
            # HTTP target via HTTP proxy: use absolute-form request target
            conn = http.client.HTTPConnection(phost, pport, timeout=timeout)
            return conn, True, auth_hdrs

        if scheme == "https":
            return http.client.HTTPSConnection(
                host, port, timeout=timeout, context=self._ssl_ctx), False, {}
        return http.client.HTTPConnection(host, port, timeout=timeout), False, {}

    def open_request(self, req, *, timeout=60, connect_timeout=None,
                     header_timeout=None, proxy_map=None):
        """发送 urllib.request.Request，返回 PooledHTTPResponse（4xx/5xx 抛 HTTPError）。

        支持三段式超时，避免上游主机或代理隧道黑洞假死时把请求拖到 300–600 秒：
        - connect_timeout: TCP 建连 + HTTP Proxy CONNECT + TLS 握手超时（新建连接阶段）；
        - header_timeout : 发送请求体与等待首响 HTTP 响应头超时；
        - timeout        : 响应头到达后的完整流式读取超时（收到 200 立即恢复）。
        """
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        method = req.get_method() if isinstance(req, urllib.request.Request) else "GET"
        body = req.data if isinstance(req, urllib.request.Request) else None
        raw_headers = dict(req.header_items()) if isinstance(req, urllib.request.Request) else {}

        stream_timeout = float(timeout) if timeout is not None else 60.0
        eff_connect_timeout = (
            min(float(connect_timeout), stream_timeout)
            if connect_timeout is not None and float(connect_timeout) > 0
            else stream_timeout
        )
        eff_header_timeout = (
            min(float(header_timeout), stream_timeout)
            if header_timeout is not None and float(header_timeout) > 0
            else stream_timeout
        )

        parsed = urllib.parse.urlsplit(url)
        scheme = (parsed.scheme or "https").lower()
        host = parsed.hostname
        if not host:
            raise urllib.error.URLError("missing hostname in url")
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = path + "?" + parsed.query

        pmap = proxy_map if proxy_map is not None else {}
        proxy_url = (pmap.get(scheme) or "").strip()
        # 仅代理 http/https；直连时 proxy_url=""
        key = (scheme, host, port, proxy_url)

        # 组装请求头，确保 Keep-Alive 且不重复 Host / Content-Length
        hdrs = {}
        has_conn_hdr = False
        has_cl_hdr = False
        for hk, hv in raw_headers.items():
            low = hk.lower()
            if low == "connection":
                has_conn_hdr = True
            elif low == "content-length":
                has_cl_hdr = True
            hdrs[hk] = hv
        if not has_conn_hdr:
            hdrs["Connection"] = "keep-alive"
        if body is not None and not has_cl_hdr:
            hdrs["Content-Length"] = str(len(body))

        for attempt in range(2):
            if attempt == 0:
                conn, reused, gen = self._checkout_with_gen(key)
            else:
                # Retry after a stale socket MUST open a brand-new connection
                # instead of popping another potentially stale socket from the pool.
                conn = None
                reused = False
                with self._lock:
                    gen = self._key_gen_locked(key)
                    self._stats["misses"] += 1
            if conn is None:
                conn, abs_target, proxy_auth = self._make_conn(
                    scheme, host, port, proxy_url, eff_connect_timeout)
                conn.timeout = eff_connect_timeout
            else:
                conn.timeout = eff_header_timeout
                if getattr(conn, "sock", None) is not None:
                    try:
                        conn.sock.settimeout(eff_header_timeout)
                    except Exception:
                        pass
                abs_target = bool(proxy_url and scheme == "http")
                proxy_auth = _proxy_auth_header(urllib.parse.urlsplit(proxy_url)) if abs_target else {}

            req_target = url if abs_target else path
            send_hdrs = dict(hdrs)
            if abs_target and proxy_auth:
                send_hdrs.update(proxy_auth)
            req_sent = False
            t_req = time.monotonic()
            try:
                if not reused and callable(getattr(conn, "connect", None)):
                    conn.connect()
                    _tune_socket(getattr(conn, "sock", None))
                conn.timeout = eff_header_timeout
                sock = getattr(conn, "sock", None)
                if sock is not None and hasattr(sock, "settimeout"):
                    try:
                        sock.settimeout(eff_header_timeout)
                    except Exception:
                        pass
                conn.request(method, req_target, body=body, headers=send_hdrs)
                req_sent = True
                resp = conn.getresponse()
            except _STALE_CLOSE_EXC as exc:
                self._discard(conn)
                # On a reused idle keep-alive socket:
                # - Before request finishes sending (not req_sent): safe to retry on fresh conn.
                # - Idempotent methods: safe to retry.
                # - Non-idempotent POST after request was sent: only retry instant empty EOF
                #   (RemoteDisconnected / BadStatusLine / SSLEOFError within 1.5s, i.e., peer
                #   or proxy closed idle socket before reading); never replay resets or
                #   delayed failures.
                _instant_idle_eof = (
                    isinstance(exc, _INSTANT_IDLE_EOF_EXC)
                    and (time.monotonic() - t_req) < 1.5
                )
                if reused and attempt == 0 and (
                    not req_sent or method in _IDEMPOTENT_METHODS or _instant_idle_eof
                ):
                    with self._lock:
                        self._stats["stale_retries"] += 1
                    continue
                raise urllib.error.URLError(exc) from exc
            except _TIMEOUT_EXC as exc:
                self._discard(conn)
                # Never transparently replay non-idempotent requests (e.g. POST inference)
                # after a response timeout: the upstream may have already accepted and billed it.
                if reused and attempt == 0 and method in _IDEMPOTENT_METHODS:
                    with self._lock:
                        self._stats["stale_retries"] += 1
                    continue
                raise urllib.error.URLError(exc) from exc
            except Exception as exc:
                self._discard(conn)
                raise urllib.error.URLError(exc) from exc

            # Restore full stream timeout now that HTTP response headers arrived.
            conn.timeout = stream_timeout
            sock = getattr(conn, "sock", None)
            if sock is not None and hasattr(sock, "settimeout"):
                try:
                    sock.settimeout(stream_timeout)
                except Exception:
                    pass

            if resp.status >= 400:
                try:
                    err_body = resp.read(512 * 1024)
                    reusable = (not getattr(resp, "will_close", True)) and resp.isclosed()
                except Exception:
                    err_body = b""
                    reusable = False
                if reusable:
                    self._release(key, conn, pool_gen=gen)
                else:
                    self._discard(conn)
                raise urllib.error.HTTPError(
                    url, resp.status, resp.reason, resp.headers, io.BytesIO(err_body))

            return PooledHTTPResponse(self, key, conn, resp, url, pool_gen=gen)

    def status(self):
        now = time.monotonic()
        with self._lock:
            to_close = self._sweep_idle_locked(now)
            idle_count = sum(len(bucket) for bucket in self._idle.values())
            snapshot = {
                "enabled": pool_enabled(),
                "idle_connections": idle_count,
                "idle_keys": len(self._idle),
                "hits": self._stats["hits"],
                "misses": self._stats["misses"],
                "stale_retries": self._stats["stale_retries"],
                "returned": self._stats["returned"],
                "discarded": self._stats["discarded"],
                "drained": self._stats["drained"],
            }
        if to_close:
            self._close_conns(to_close)
        return snapshot


_DEFAULT_POOL = UpstreamHTTPPool(idle_ttl=_default_idle_ttl())


def open_request(req, *, timeout=60, connect_timeout=None, header_timeout=None,
                 proxy_map=None):
    return _DEFAULT_POOL.open_request(
        req,
        timeout=timeout,
        connect_timeout=connect_timeout,
        header_timeout=header_timeout,
        proxy_map=proxy_map,
    )


def status():
    return _DEFAULT_POOL.status()


def clear():
    _DEFAULT_POOL.clear()


def evict_proxy(proxy_url):
    _DEFAULT_POOL.evict_proxy(proxy_url)
