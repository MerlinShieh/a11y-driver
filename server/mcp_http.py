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

        def _read_body(self) -> tuple[bytes, str]:
            """把请求体**先**读完，返回 `(内容, 问题码)`；问题码为空表示正常。

            为什么必须先读再决定拒绝：提前拒绝（404 / 401 / 403）时如果把请求体留在接收缓冲里，
            有两个后果——

            1. 连接关闭时缓冲里还有未读数据，Windows 会发 **RST** 而不是 FIN，
               客户端读响应时拿到 `ConnectionAbortedError`（实测单测偶发失败，客户端侧同样会偶发报错）。
            2. HTTP/1.1 keep-alive 下，残留字节会被当成**下一个请求**的起始行，连接直接错位。

            返回的问题码：`BAD_BODY`（长度非法 / 读超时 / 对端断开）、`TOO_LARGE`（超过上限）。
            这两种情况都无法继续复用连接，调用方必须带 `Connection: close`。

            超限时仍会把请求体读到硬上限 `DRAIN_HARD_CAP_BYTES` 再回 413：直接关连接的话，
            客户端还在写、读不到 413 而会拿到 RST。超过硬上限就只有关连接（规范允许），
            这种请求体下客户端可能读不到响应——所以硬上限取 2 倍，给「略超限」留足余量。
            """
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return b"", "BAD_BODY"
            if length < 0:
                return b"", "BAD_BODY"
            if length == 0:
                return b"", ""

            keep = length <= MAX_REQUEST_BYTES
            limit = length if keep else min(length, DRAIN_HARD_CAP_BYTES)
            previous = None
            try:
                previous = self.connection.gettimeout()
                self.connection.settimeout(BODY_READ_TIMEOUT_S)
                chunks = []
                remaining = limit
                while remaining > 0:
                    # read1：有多少返回多少；read 会等凑满才返回，超时那刻已到手的字节会被吞掉
                    chunk = self.rfile.read1(min(65536, remaining))
                    if not chunk:
                        return b"", "BAD_BODY"
                    if keep:
                        chunks.append(chunk)
                    remaining -= len(chunk)
                if not keep:
                    return b"", "TOO_LARGE"
                return b"".join(chunks), ""
            except (OSError, ValueError):
                return b"", "BAD_BODY"
            finally:
                if previous is not None:
                    try:
                        self.connection.settimeout(previous)
                    except OSError:
                        pass

        def _body_problem(self, problem: str) -> None:
            """请求体读不完：回错误并明确关连接（残留字节会让后续请求错位）。"""
            self.close_connection = True
            status = 413 if problem == "TOO_LARGE" else 400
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
            # GET/DELETE 不带请求体，但仍然要读掉——否则 keep-alive 下残留字节会被当成下一个请求
            _, problem = self._read_body()
            if problem:
                self._body_problem(problem)
                return
            # 规范已删除 GET 流端点；打到 MCP 端点上应回 405
            if urllib.parse.urlparse(self.path).path == config.path:
                self._json(405, {"ok": False, "error": "METHOD_NOT_ALLOWED",
                                 "hint": "MCP 端点是单端点 POST"})
                return
            self._json(404, {"ok": False, "error": "NO_ROUTE"})

        do_DELETE = do_GET

        def do_POST(self):
            # 先把请求体读完再决定是否拒绝：提前拒绝时残留的请求体会让 Windows 发 RST，
            # 也会让 keep-alive 连接错位（见 _read_body 的说明）。
            raw, problem = self._read_body()
            if problem:
                self._body_problem(problem)
                return

            if urllib.parse.urlparse(self.path).path != config.path:
                self._json(404, {"ok": False, "error": "NO_ROUTE"})
                return

            if config.token:
                auth = self.headers.get("Authorization", "")
                if auth != f"Bearer {config.token}":
                    self._json(401, {"ok": False, "error": "UNAUTHORIZED"})
                    return

            origin = self.headers.get("Origin", "")
            if not origin_allowed(origin, config.allow_origins):
                log.warning("拒绝来源不明的 Origin：%s", origin)
                self._json(403, {"ok": False, "error": "ORIGIN_NOT_ALLOWED"})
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
