#!/usr/bin/env python3
"""MCP Streamable HTTP 传输（REQ-016 / M5.5 第一步）。

规范要点（`2026-07-28`，见 `docs/设计-MCP.md` §3.2）：
  * **单一端点**，只接受 POST；
  * 响应可以是 `application/json`，也可以是**该请求作用域的** SSE 流；
  * 每个请求必须带 `MCP-Protocol-Version`，且必须与 body 里的 `_meta` 一致；
  * `Mcp-Method` 必须等于 body 的 `method`；`tools/call` 等还要带 `Mcp-Name`；
  * 通知（无 id）回 `202 Accepted` 且无 body；
  * 必须校验 `Origin`（防 DNS rebinding）。

刻意不做的事：SSE 断点续传（规范已删除 `Last-Event-ID`）、会话（`Mcp-Session-Id` 已删除）。

用法：
    python server/mcp_http.py --token <设备令牌> --port 8931
    # 客户端 POST http://127.0.0.1:8931/mcp
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mcp_dispatch  # noqa: E402
import mcp_protocol as proto  # noqa: E402

log = logging.getLogger("mae.mcp.http")

DEFAULT_PORT = 8931
DEFAULT_PATH = "/mcp"
DEFAULT_ENGINE = "http://127.0.0.1:7912"

#: 名字类方法需要 `Mcp-Name` header（规范强制）
NAME_METHODS = {"tools/call", "resources/read", "prompts/get"}

#: 默认允许的 Origin（浏览器直连本机）；其余一律拒绝
LOCAL_ORIGINS = {
    "http://localhost", "http://127.0.0.1",
    "https://localhost", "https://127.0.0.1",
}

#: 单个请求体上限。MCP 请求都是 JSON-RPC（截图是**响应**不是请求），正常只有几 KB。
MAX_REQUEST_BYTES = 8 * 1024 * 1024

#: 超限请求体最多读掉多少再回 413（见 Handler._read_body）。超过它就只有关连接。
DRAIN_HARD_CAP_BYTES = 2 * MAX_REQUEST_BYTES

#: 读请求体的空闲上限（秒）。超时就带 `Connection: close` 结束，避免半截请求挂住线程。
BODY_READ_TIMEOUT_S = 30.0

#: 读请求体的**总时长**上限（秒）。只有空闲上限的话，对端每隔 29 秒滴一个字节
#: 就能把线程占住近乎无限久（R13）。
BODY_TOTAL_TIMEOUT_S = 60.0

#: 鉴权之前最多排空多少请求体（字节）。未认证的对端不该让服务端为它分配 8 MB（R13）。
PRE_AUTH_DRAIN_BYTES = 1 * 1024 * 1024

#: 同时处理的 HTTP 请求上限。超出的直接 503，不排队（R13）。
MAX_CONCURRENT_REQUESTS = 32


#: JSON-RPC 错误码 → HTTP 状态（规范要求错误之外还要带对应 HTTP 码）
ERROR_STATUS = {
    proto.PARSE_ERROR: 400,
    proto.INVALID_REQUEST: 400,
    proto.INVALID_PARAMS: 400,
    proto.HEADER_MISMATCH: 400,
    proto.MISSING_CLIENT_CAPABILITY: 400,
    proto.UNSUPPORTED_PROTOCOL_VERSION: 400,
    proto.METHOD_NOT_FOUND: 404,
    proto.INTERNAL_ERROR: 500,
}


def status_for(reply: dict) -> int:
    error = reply.get("error") if isinstance(reply, dict) else None
    if not error:
        return 200
    return ERROR_STATUS.get(error.get("code"), 200)


class Config:
    def __init__(self, path: str, token: str = "", allow_origins=(), ctx=None):
        self.path = path
        self.token = token
        self.allow_origins = set(allow_origins) or set()
        self.ctx = ctx
        #: 并发请求名额（R13）：每个请求线程都要先拿到它才读 body。
        self.slots = threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS)


def origin_allowed(origin: str, extra: set[str]) -> bool:
    """`Origin` 可能是 `http://host:port`，比较时忽略端口。"""
    if not origin:
        return True
    if origin in extra:
        return True
    parsed = urllib.parse.urlparse(origin)
    return f"{parsed.scheme}://{parsed.hostname}" in LOCAL_ORIGINS


def verify_headers(get_header, body: dict) -> None:
    """header ↔ body 一致性；不一致按规范返回 HeaderMismatch(-32020)。"""
    params = body.get("params") or {}
    meta = params.get("_meta") or {}
    method = body.get("method")
    expected_version = meta.get(proto.META_VERSION)

    header_version = get_header("MCP-Protocol-Version")
    if not header_version:
        raise proto.RpcError(proto.HEADER_MISMATCH, "缺少 header MCP-Protocol-Version")
    if expected_version and header_version != expected_version:
        raise proto.RpcError(
            proto.HEADER_MISMATCH, "header MCP-Protocol-Version 与 _meta 不一致",
            {"header": header_version, "body": expected_version})

    header_method = get_header("Mcp-Method")
    if not header_method:
        raise proto.RpcError(proto.HEADER_MISMATCH, "缺少 header Mcp-Method")
    if header_method != method:
        raise proto.RpcError(
            proto.HEADER_MISMATCH, "header Mcp-Method 与 body 不一致",
            {"header": header_method, "body": method})

    if method in NAME_METHODS:
        header_name = get_header("Mcp-Name")
        if not header_name:
            raise proto.RpcError(proto.HEADER_MISMATCH, "缺少 header Mcp-Name")
        expected_name = params.get("name") or params.get("uri")
        if expected_name and header_name != expected_name:
            raise proto.RpcError(
                proto.HEADER_MISMATCH, "header Mcp-Name 与 body 不一致",
                {"header": header_name, "body": expected_name})


def make_handler(config: Config):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):     # 默认实现会往 stderr 刷屏
            log.debug("HTTP %s", fmt % args)

        # ---------- 工具 ----------

        def _declared_length(self) -> int | None:
            """`Content-Length`：缺失视为 0，非法或负数返回 None。"""
            raw = self.headers.get("Content-Length")
            if raw is None:
                return 0
            try:
                length = int(raw)
            except ValueError:
                return None
            return length if length >= 0 else None

        def _read_stream(self, limit: int, keep: bool, budget: float) -> tuple[bytes, str]:
            """从连接读 `limit` 字节；`keep=False` 时只丢弃不缓存。

            两个超时同时生效：单次读的空闲上限 `BODY_READ_TIMEOUT_S`，以及整个 body 的
            总时长上限 `budget`（R13：只有空闲上限的话，慢速滴流能无限期占住线程）。

            返回的问题码：`BAD_BODY`（长度非法 / 对端断开）、`TIMEOUT`（超时）。
            """
            previous = None
            chunks: list[bytes] = []
            remaining = limit
            deadline = time.monotonic() + budget
            try:
                previous = self.connection.gettimeout()
                while remaining > 0:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return b"", "TIMEOUT"
                    self.connection.settimeout(min(BODY_READ_TIMEOUT_S, left))
                    try:
                        # read1：有多少返回多少；read 会等凑满才返回，超时那刻已到手的字节会被吞掉
                        chunk = self.rfile.read1(min(65536, remaining))
                    except TimeoutError:
                        # socket.timeout 在 3.10+ 就是 TimeoutError；到这里必然是超时（空闲或总时长）
                        return b"", "TIMEOUT"
                    if not chunk:
                        return b"", "BAD_BODY"
                    if keep:
                        chunks.append(chunk)
                    remaining -= len(chunk)
            except (OSError, ValueError):
                return b"", "BAD_BODY"
            finally:
                if previous is not None:
                    try:
                        self.connection.settimeout(previous)
                    except OSError:
                        pass
            if keep:
                return b"".join(chunks), ""
            return b"", ""

        def _read_body(self) -> tuple[bytes, str]:
            """**已通过鉴权**后完整缓存请求体，返回 `(内容, 问题码)`；问题码为空表示正常。

            返回的问题码：`BAD_BODY`（长度非法 / 对端断开）、`TIMEOUT`（超时）、
            `TOO_LARGE`（超过 `MAX_REQUEST_BYTES`）。这三种情况都无法继续复用连接，
            调用方必须带 `Connection: close`。

            超限时仍会把请求体读到硬上限 `DRAIN_HARD_CAP_BYTES` 再回 413：直接关连接的话，
            客户端还在写、读不到 413 而会拿到 RST。超过硬上限就只有关连接（规范允许），
            这种请求体下客户端可能读不到响应——所以硬上限取 2 倍，给「略超限」留足余量。
            """
            length = self._declared_length()
            if length is None:
                return b"", "BAD_BODY"
            if length == 0:
                return b"", ""
            if length <= MAX_REQUEST_BYTES:
                return self._read_stream(length, True, BODY_TOTAL_TIMEOUT_S)
            _, problem = self._read_stream(min(length, DRAIN_HARD_CAP_BYTES), False,
                                           BODY_TOTAL_TIMEOUT_S)
            return b"", problem or "TOO_LARGE"

        def _drain_body(self) -> bool:
            """鉴权失败时的排空：读掉请求体但**不缓存**，返回 False 表示读不完。

            R13：拒绝一个未认证的请求之前，没必要为它分配 8 MB 内存。超过
            `PRE_AUTH_DRAIN_BYTES` 或 chunked 编码就无法保证对齐，只能关连接。
            """
            if self.headers.get("Transfer-Encoding"):
                return False
            length = self._declared_length()
            if length is None:
                return False
            if length == 0:
                return True
            _, problem = self._read_stream(min(length, PRE_AUTH_DRAIN_BYTES), False,
                                           BODY_TOTAL_TIMEOUT_S)
            return problem == "" and length <= PRE_AUTH_DRAIN_BYTES

        def _reject(self, status: int, payload: dict) -> None:
            """还没读 body 就要拒绝：先做不缓存的排空，读不完就明确关连接。

            直接回 401/403/404 而不读请求体，会让 Windows 发 RST，并让 keep-alive 连接错位；
            但为了拒绝一个未认证请求就缓存 8 MB 也不合理（R13），所以这里用有上限的排空。
            """
            drained = self._drain_body()
            if not drained:
                self.close_connection = True
            self._json(status, payload,
                       extra_headers=None if drained else {"Connection": "close"})

        def _body_problem(self, problem: str) -> None:
            """请求体读不完：回错误并明确关连接（残留字节会让后续请求错位）。"""
            self.close_connection = True
            status = {"TOO_LARGE": 413, "TIMEOUT": 408}.get(problem, 400)
            self._json(status, {"ok": False, "error": problem,
                                "hint": "请求体读不完或超过上限，连接已关闭",
                                "maxRequestBytes": MAX_REQUEST_BYTES},
                       extra_headers={"Connection": "close"})

        def _send(self, status: int, body: bytes, content_type: str,
                  extra_headers: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _json(self, status: int, payload: dict,
                  extra_headers: dict | None = None) -> None:
            self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8", extra_headers)

        def _rpc_error(self, status: int, request_id, error: proto.RpcError) -> None:
            self._json(status, proto.error_response(request_id, error))

        def _sse(self, payload: dict) -> None:
            """单请求作用域的 SSE 流：先推一条 message，随后结束。"""
            data = proto.dumps(payload)
            body = f"event: message\ndata: {data}\n\n".encode("utf-8")
            self._send(200, body, "text/event-stream", {
                "Cache-Control": "no-cache",
                "Connection": "close",
                "X-Accel-Buffering": "no",
            })

        # ---------- 路由 ----------

        def do_GET(self):
            # GET/DELETE 不带请求体；但 keep-alive 下若有残留字节必须处理掉再回，
            # 否则会被当成下一个请求的起始行（见 _reject）。
            # 规范已删除 GET 流端点；打到 MCP 端点上应回 405
            if urllib.parse.urlparse(self.path).path == config.path:
                self._reject(405, {"ok": False, "error": "METHOD_NOT_ALLOWED",
                                   "hint": "MCP 端点是单端点 POST"})
                return
            self._reject(404, {"ok": False, "error": "NO_ROUTE"})

        do_DELETE = do_GET

        def do_POST(self):
            # R13：先占并发名额再读 body。满了直接 503，不排队——过载时保容量比保请求重要。
            if not config.slots.acquire(blocking=False):
                self.close_connection = True
                self._json(503, {"ok": False, "error": "TOO_MANY_REQUESTS",
                                 "hint": f"同时最多 {MAX_CONCURRENT_REQUESTS} 个请求，请稍后重试"},
                           extra_headers={"Connection": "close"})
                return
            try:
                self._post()
            finally:
                config.slots.release()

        def _post(self):
            # R13：鉴权放在读 body **之前**，且拒绝分支只做有上限的不缓存排空（_reject）。
            if urllib.parse.urlparse(self.path).path != config.path:
                self._reject(404, {"ok": False, "error": "NO_ROUTE"})
                return

            if config.token:
                auth = self.headers.get("Authorization", "")
                if auth != f"Bearer {config.token}":
                    self._reject(401, {"ok": False, "error": "UNAUTHORIZED"})
                    return

            origin = self.headers.get("Origin", "")
            if not origin_allowed(origin, config.allow_origins):
                log.warning("拒绝来源不明的 Origin：%s", origin)
                self._reject(403, {"ok": False, "error": "ORIGIN_NOT_ALLOWED"})
                return

            raw, problem = self._read_body()
            if problem:
                self._body_problem(problem)
                return

            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._rpc_error(400, None,
                                proto.RpcError(proto.PARSE_ERROR, "请求体不是合法 JSON"))
                return

            request_id = body.get("id") if isinstance(body, dict) else None
            try:
                verify_headers(self.headers.get, body)
            except proto.RpcError as error:
                self._rpc_error(400, request_id, error)
                return

            reply = mcp_dispatch.handle(body, config.ctx)
            if reply is None:
                # 通知：接受但不回内容
                self._send(202, b"", "text/plain")
                return

            status = status_for(reply)
            accept = self.headers.get("Accept", "")
            if status == 200 and "text/event-stream" in accept:
                self._sse(reply)
            else:
                self._json(status, reply)

    return Handler


def serve(port: int, config: Config, bind: str = "127.0.0.1") -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((bind, port), make_handler(config))
    log.info("MCP HTTP 就绪：http://%s:%s%s", bind, port, config.path)
    return httpd


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="A11y Driver MCP 服务（Streamable HTTP）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--bind", default="127.0.0.1",
                        help="监听地址；默认只绑本机，公网暴露请自行加鉴权")
    parser.add_argument("--path", default=DEFAULT_PATH, help="MCP 端点路径")
    parser.add_argument("--token", default=os.environ.get("MCP_TOKEN", ""),
                        help="HTTP 访问令牌（Authorization: Bearer），建议设置")
    parser.add_argument("--url", default=os.environ.get("A11Y_URL", DEFAULT_ENGINE),
                        help="设备引擎或 hub 地址")
    parser.add_argument("--device-token", default=os.environ.get("A11Y_TOKEN", ""),
                        help="设备令牌（与 MCP 访问令牌是两件事）")
    parser.add_argument("--allow-shell", action="store_true")
    parser.add_argument("--allow-origin", action="append", default=[],
                        help="额外放行的 Origin，可重复")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        stream=sys.stderr,
        format="%(asctime)s %(levelname)-5s %(name)s %(message)s",
    )

    ctx = mcp_dispatch.Context(args.url, args.device_token, allow_shell=args.allow_shell)
    config = Config(args.path, args.token, args.allow_origin, ctx)

    if not args.token:
        log.warning("未设置 --token：本机回环之外的任何程序都能调用本服务")
    if args.bind not in ("127.0.0.1", "localhost", "::1"):
        log.warning("监听在 %s：请确认已设置令牌并限制 Origin", args.bind)

    httpd = serve(args.port, config, args.bind)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
