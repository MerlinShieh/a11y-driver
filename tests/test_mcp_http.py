import http.client
import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))

import mcp_http  # noqa: E402
import mcp_protocol as proto  # noqa: E402
import mcp_dispatch  # noqa: E402

TOKEN = "test-token"


def meta(version=proto.MODERN):
    return {"_meta": {proto.META_VERSION: version,
                      "io.modelcontextprotocol/clientCapabilities": {}}}


def list_body(request_id=1, version=proto.MODERN):
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/list",
            "params": meta(version)}


class ServerCase(unittest.TestCase):
    """起一个真实 HTTP 服务在随机端口，用 urllib 打过去。"""

    config_token = TOKEN
    extra_origins = ()

    @classmethod
    def setUpClass(cls):
        ctx = mcp_dispatch.Context("http://127.0.0.1:1", "device-token")
        cls.config = mcp_http.Config("/mcp", cls.config_token,
                                     cls.extra_origins, ctx)
        cls.httpd = mcp_http.serve(0, cls.config, "127.0.0.1")
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def post(self, body, headers=None, expect_status=None):
        data = json.dumps(body).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/mcp", data=data,
                                     method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {self.config_token}")
        req.add_header("MCP-Protocol-Version", body.get("params", {}).get(
            "_meta", {}).get(proto.META_VERSION, proto.MODERN))
        req.add_header("Mcp-Method", body.get("method", ""))
        if body.get("method") in mcp_http.NAME_METHODS:
            name = body.get("params", {}).get("name")
            if name:
                req.add_header("Mcp-Name", name)
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                status, payload, ctype = resp.status, resp.read(), resp.headers.get(
                    "Content-Type", "")
        except urllib.error.HTTPError as exc:
            status, payload, ctype = exc.code, exc.read(), exc.headers.get(
                "Content-Type", "")
        if expect_status is not None:
            self.assertEqual(expect_status, status, payload[:200])
        return status, payload, ctype


class ToolsListTest(ServerCase):
    def test_正常请求返回工具清单(self):
        status, payload, ctype = self.post(list_body(), expect_status=200)
        self.assertIn("application/json", ctype)
        result = json.loads(payload)["result"]
        self.assertTrue(result["tools"])
        self.assertEqual("complete", result["resultType"])


class HeaderTest(ServerCase):
    def test_缺少协议版本header返回32020(self):
        body = list_body()
        data = json.dumps(body).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/mcp", data=data,
                                     method="POST")
        req.add_header("Authorization", f"Bearer {TOKEN}")
        req.add_header("Mcp-Method", "tools/list")
        # 故意不发 MCP-Protocol-Version
        try:
            urllib.request.urlopen(req, timeout=5)
            self.fail("应当返回 400")
        except urllib.error.HTTPError as exc:
            self.assertEqual(400, exc.code)
            error = json.loads(exc.read())["error"]
            self.assertEqual(proto.HEADER_MISMATCH, error["code"])

    def test_methodheader与body不一致返回32020(self):
        status, payload, _ = self.post(list_body(), {"Mcp-Method": "tools/call"},
                                       expect_status=400)
        self.assertEqual(proto.HEADER_MISMATCH, json.loads(payload)["error"]["code"])

    def test_协议版本header与meta不一致返回32020(self):
        status, payload, _ = self.post(list_body(), {"MCP-Protocol-Version": proto.LEGACY},
                                       expect_status=400)
        self.assertEqual(proto.HEADER_MISMATCH, json.loads(payload)["error"]["code"])

    def test_toolscall缺nameheader返回32020(self):
        body = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {**meta(), "name": "android_ping", "arguments": {}}}
        data = json.dumps(body).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/mcp", data=data,
                                     method="POST")
        req.add_header("Authorization", f"Bearer {TOKEN}")
        req.add_header("MCP-Protocol-Version", proto.MODERN)
        req.add_header("Mcp-Method", "tools/call")
        try:
            urllib.request.urlopen(req, timeout=5)
            self.fail("应当返回 400")
        except urllib.error.HTTPError as exc:
            self.assertEqual(400, exc.code)
            self.assertEqual(proto.HEADER_MISMATCH, json.loads(exc.read())["error"]["code"])


class ProtocolTest(ServerCase):
    def test_不支持的协议版本返回400与32022(self):
        # header 与 meta 一致，但版本本身不受支持
        body = list_body(version="1999-01-01")
        status, payload, _ = self.post(body, expect_status=400)
        self.assertEqual(proto.UNSUPPORTED_PROTOCOL_VERSION,
                         json.loads(payload)["error"]["code"])

    def test_未知方法返回32601(self):
        body = {"jsonrpc": "2.0", "id": 4, "method": "nope/nope", "params": meta()}
        status, payload, _ = self.post(body, expect_status=404)
        self.assertEqual(proto.METHOD_NOT_FOUND, json.loads(payload)["error"]["code"])

    def test_通知返回202无body(self):
        body = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        status, payload, _ = self.post(body, expect_status=202)
        self.assertEqual(b"", payload)


class TransportTest(ServerCase):
    def test_get返回405(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/mcp")
        try:
            urllib.request.urlopen(req, timeout=5)
            self.fail("应当返回 405")
        except urllib.error.HTTPError as exc:
            self.assertEqual(405, exc.code)

    def test_错误路径返回404(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/other", data=b"{}",
                                     method="POST")
        try:
            urllib.request.urlopen(req, timeout=5)
            self.fail("应当返回 404")
        except urllib.error.HTTPError as exc:
            self.assertEqual(404, exc.code)

    def test_缺少令牌返回401(self):
        data = json.dumps(list_body()).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/mcp", data=data,
                                     method="POST")
        req.add_header("MCP-Protocol-Version", proto.MODERN)
        req.add_header("Mcp-Method", "tools/list")
        try:
            urllib.request.urlopen(req, timeout=5)
            self.fail("应当返回 401")
        except urllib.error.HTTPError as exc:
            self.assertEqual(401, exc.code)

    def test_恶意origin返回403(self):
        status, _, _ = self.post(list_body(), {"Origin": "https://evil.example.com"},
                                 expect_status=403)
        self.assertEqual(403, status)

    def test_本机origin放行(self):
        self.post(list_body(), {"Origin": "http://127.0.0.1:5173"}, expect_status=200)

    def test_接受sse时返回事件流(self):
        status, payload, ctype = self.post(
            list_body(), {"Accept": "application/json, text/event-stream"},
            expect_status=200)
        self.assertIn("text/event-stream", ctype)
        text = payload.decode()
        self.assertIn("event: message", text)
        self.assertIn('"result"', text)

    def test_sse每条只有一行data(self):
        _, payload, _ = self.post(list_body(),
                                  {"Accept": "text/event-stream"}, expect_status=200)
        data_lines = [line for line in payload.decode().splitlines()
                      if line.startswith("data: ")]
        self.assertEqual(1, len(data_lines))


class EarlyRejectBodyTest(ServerCase):
    """提前拒绝（404/401/403）之前必须先把请求体读完。

    不读就回应有两个后果：连接关闭时接收缓冲里还有数据 → Windows 发 RST，
    客户端读响应时抛 `ConnectionAbortedError`（实测偶发，`test_恶意origin返回403` 曾经随机失败）；
    HTTP/1.1 keep-alive 下残留字节会被当成下一个请求的起始行 → 连接错位。
    """

    #: 足够大、能把「服务端已经回应而客户端还在写」的时序压出来的请求体
    PADDING = 512 * 1024

    def _padded(self):
        body = list_body()
        body["params"]["padding"] = "x" * self.PADDING
        return body

    def test_大请求体被origin拒绝也要能读到403(self):
        status, payload, _ = self.post(self._padded(),
                                       {"Origin": "https://evil.example.com"},
                                       expect_status=403)
        self.assertEqual("ORIGIN_NOT_ALLOWED", json.loads(payload)["error"])

    def test_大请求体缺令牌也要能读到401(self):
        data = json.dumps(self._padded()).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/mcp", data=data,
                                     method="POST")
        try:
            urllib.request.urlopen(req, timeout=10)
            self.fail("应当返回 401")
        except urllib.error.HTTPError as exc:
            self.assertEqual(401, exc.code)
            exc.read()

    def test_大请求体打错路径也要能读到404(self):
        data = json.dumps(self._padded()).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/other", data=data,
                                     method="POST")
        try:
            urllib.request.urlopen(req, timeout=10)
            self.fail("应当返回 404")
        except urllib.error.HTTPError as exc:
            self.assertEqual(404, exc.code)
            exc.read()

    def test_keepalive连接不会被残留请求体带偏(self):
        """同一条连接上先发一个会被 401 的带体请求，再发正常请求——必须仍然拿到 200。"""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            junk = b"x" * (64 * 1024)
            conn.request("POST", "/mcp", body=junk, headers={
                "Content-Length": str(len(junk)),
                "MCP-Protocol-Version": proto.MODERN,
            })
            first = conn.getresponse()
            self.assertEqual(401, first.status)
            first.read()

            data = json.dumps(list_body()).encode()
            conn.request("POST", "/mcp", body=data, headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.config_token}",
                "MCP-Protocol-Version": proto.MODERN,
                "Mcp-Method": "tools/list",
                "Content-Length": str(len(data)),
            })
            second = conn.getresponse()
            self.assertEqual(200, second.status)
            self.assertTrue(json.loads(second.read())["result"]["tools"])
        finally:
            conn.close()

    def test_超过上限的请求体回413并关连接(self):
        body = list_body()
        body["params"]["padding"] = "x" * (mcp_http.MAX_REQUEST_BYTES + 1024)
        data = json.dumps(body).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/mcp", data=data,
                                     method="POST")
        req.add_header("Authorization", f"Bearer {self.config_token}")
        try:
            urllib.request.urlopen(req, timeout=30)
            self.fail("应当返回 413")
        except urllib.error.HTTPError as exc:
            self.assertEqual(413, exc.code)
            self.assertEqual("close", exc.headers.get("Connection", "").lower())
            self.assertEqual("TOO_LARGE", json.loads(exc.read())["error"])


class BodyGuardTest(ServerCase):
    """R13：鉴权在读 body 之前、排空有上限、请求体有总时长、并发有上限。"""

    def test_未认证的大请求体只排空不缓存(self):
        """超过排空上限的未认证请求：仍回 401，并明确关连接（残留字节无法对齐）。"""
        data = b"x" * (mcp_http.PRE_AUTH_DRAIN_BYTES + 64 * 1024)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("POST", "/mcp", body=data, headers={
                "Content-Length": str(len(data)),
                "MCP-Protocol-Version": proto.MODERN,
            })
            resp = conn.getresponse()
            self.assertEqual(401, resp.status)
            self.assertEqual("close", resp.headers.get("Connection", "").lower())
            self.assertEqual("UNAUTHORIZED", json.loads(resp.read())["error"])
        finally:
            conn.close()

    def test_请求体总时长超限回408(self):
        """慢速滴流：30 秒空闲超时抓不到，总时长上限必须兜住（R13）。"""
        old = mcp_http.BODY_TOTAL_TIMEOUT_S
        mcp_http.BODY_TOTAL_TIMEOUT_S = 0.6
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                conn.putrequest("POST", "/mcp")
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Authorization", f"Bearer {self.config_token}")
                conn.putheader("MCP-Protocol-Version", proto.MODERN)
                conn.putheader("Content-Length", "100")
                conn.endheaders()
                conn.send(b"xx")          # 只发 2 字节，然后停住
                time.sleep(0.9)           # 超过 0.6s 的总时长预算
                resp = conn.getresponse()
                self.assertEqual(408, resp.status)
                self.assertEqual("TIMEOUT", json.loads(resp.read())["error"])
            finally:
                conn.close()
        finally:
            mcp_http.BODY_TOTAL_TIMEOUT_S = old

    def test_并发名额满时回503(self):
        """名额被占满：新请求不排队，直接 503 + 关连接（否则线程会被挂住）。"""
        slots = self.config.slots
        for _ in range(mcp_http.MAX_CONCURRENT_REQUESTS):
            slots.acquire(blocking=False)
        try:
            data = json.dumps(list_body()).encode()
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                conn.request("POST", "/mcp", body=data, headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.config_token}",
                    "MCP-Protocol-Version": proto.MODERN,
                    "Mcp-Method": "tools/list",
                    "Content-Length": str(len(data)),
                })
                resp = conn.getresponse()
                self.assertEqual(503, resp.status)
                self.assertEqual("TOO_MANY_REQUESTS", json.loads(resp.read())["error"])
            finally:
                conn.close()
        finally:
            for _ in range(mcp_http.MAX_CONCURRENT_REQUESTS):
                slots.release()


class OriginHelperTest(unittest.TestCase):
    def test_本机地址放行(self):
        self.assertTrue(mcp_http.origin_allowed("http://127.0.0.1:3000", set()))
        self.assertTrue(mcp_http.origin_allowed("http://localhost:5173", set()))

    def test_没有origin放行(self):
        self.assertTrue(mcp_http.origin_allowed("", set()))

    def test_外部域名拒绝(self):
        self.assertFalse(mcp_http.origin_allowed("https://evil.example.com", set()))

    def test_白名单放行(self):
        self.assertTrue(mcp_http.origin_allowed(
            "https://ide.example.com", {"https://ide.example.com"}))


if __name__ == "__main__":
    unittest.main()

