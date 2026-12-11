"""a11y_cli 的 PC 侧子命令（logcat-stream / push / pull / stat）。

这四个不走引擎，走 PC 侧编排器（需要 adb）。这里用一个假的编排器把 HTTP 契约钉住：
请求参数、请求体、响应头、SSE 事件序列——CLI 改坏了这些测试就会红。
"""

import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))

import a11y_cli  # noqa: E402

#: 假编排器收到的最后一个请求，测试里拿它断言「CLI 到底发了什么」。
RECORDED: dict = {}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        RECORDED.clear()
        RECORDED.update({"path": parsed.path, "query": query,
                         "token": self.headers.get("X-Auth-Token")})

        if parsed.path == "/v1/file/stat":
            result = {"ok": True, "path": query["path"][0], "exists": True, "size": 12,
                      "mode": "644", "type": "regular file", "mtime": 1, "error": ""}
            if query.get("hash"):
                result["sha256"] = "ab" * 32
            self._json(200, result)
            return

        if parsed.path == "/v1/file/pull":
            if query["path"][0] == "/missing":
                self._json(404, {"ok": False, "error": "FILE_NOT_FOUND",
                                 "path": "/missing", "detail": "No such file or directory"})
                return
            body = b"hello-bytes!"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-File-Size", str(len(body)))
            self.send_header("X-File-Offset", query.get("offset", ["0"])[0])
            self.send_header("X-File-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/v1/logcat/stream":
            frames = (b"event: backlog\ndata: old-1\n\n"
                      b": ping\n\n"
                      b"event: line\ndata: new-1\ndata: new-2\n\n"
                      b"event: end\ndata: "
                      b"{\"ok\": true, \"reason\": \"duration\", \"lines\": 1}\n\n")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(frames)
            return

        self._json(404, {"ok": False, "error": "NO_ROUTE"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        RECORDED.clear()
        RECORDED.update({"path": parsed.path, "query": query, "body": body,
                         "token": self.headers.get("X-Auth-Token")})

        if parsed.path == "/v1/file/push":
            self._json(200, {"ok": True, "path": query["path"][0], "bytes": len(body),
                             "kind": "adb-push",
                             "sha256": hashlib.sha256(body).hexdigest()})
            return
        self._json(404, {"ok": False, "error": "NO_ROUTE"})


class SseParseTest(unittest.TestCase):
    """`iter_sse` 是纯函数，直接喂文本行。"""

    def test_心跳被忽略(self):
        events = list(a11y_cli.iter_sse([": ping", "", "event: line", "data: x", ""]))
        self.assertEqual([("line", "x")], events)

    def test_多行data用换行拼回去(self):
        events = list(a11y_cli.iter_sse(["event: line", "data: a", "data: b", ""]))
        self.assertEqual([("line", "a\nb")], events)

    def test_事件名与data配对(self):
        events = list(a11y_cli.iter_sse([
            "event: backlog", "data: old", "",
            "event: line", "data: new", "",
            "event: end", 'data: {"ok": true}', "",
        ]))
        self.assertEqual([("backlog", "old"), ("line", "new"), ("end", '{"ok": true}')],
                         events)

    def test_没有结尾空行也吐出最后一条(self):
        events = list(a11y_cli.iter_sse(["event: line", "data: last"]))
        self.assertEqual([("line", "last")], events)

    def test_data只去掉一个前导空格(self):
        events = list(a11y_cli.iter_sse(["event: line", "data:  两个空格", ""]))
        self.assertEqual([("line", " 两个空格")], events)

    def test_字节行也能解析(self):
        events = list(a11y_cli.iter_sse([b"event: line\r\n", b"data: x\r\n", b"\r\n"]))
        self.assertEqual([("line", "x")], events)


class PcCommandTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        RECORDED.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = a11y_cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def write_local(self, name: str, data: bytes) -> str:
        path = os.path.join(self.tmp.name, name)
        with open(path, "wb") as handle:
            handle.write(data)
        return path

    # ---------------------------------------------------------- push

    def test_整文件上传请求体就是文件内容(self):
        # 特意带 0x1A：Windows 上 adb 读 stdin 会被它截断，CLI 必须原样发出去
        data = b"abc\x00\x1a\xff\r\ntail"
        local = self.write_local("a.bin", data)
        code, _, err = self.run_cli(["--pc-url", self.base, "--token", "tk",
                                     "push", local, "/sdcard/Download/a.bin"])
        self.assertEqual(0, code, err)
        self.assertEqual("/v1/file/push", RECORDED["path"])
        self.assertEqual(data, RECORDED["body"])
        self.assertEqual("tk", RECORDED["token"])
        self.assertNotIn("offset", RECORDED["query"])

    def test_续传只发offset之后的部分(self):
        local = self.write_local("b.bin", b"0123456789")
        code, _, err = self.run_cli(["--pc-url", self.base, "--token", "tk",
                                     "push", local, "/sdcard/b.bin", "--offset", "4"])
        self.assertEqual(0, code, err)
        self.assertEqual(b"456789", RECORDED["body"])
        self.assertEqual(["4"], RECORDED["query"]["offset"])

    def test_mode与verify会进查询串(self):
        local = self.write_local("c.bin", b"x")
        code, _, err = self.run_cli(["--pc-url", self.base, "--token", "tk", "push",
                                     local, "/sdcard/c.bin", "--mode", "644", "--verify"])
        self.assertEqual(0, code, err)
        self.assertEqual(["644"], RECORDED["query"]["mode"])
        self.assertEqual(["1"], RECORDED["query"]["verify"])

    def test_本地文件不存在返回2且不发请求(self):
        code, _, err = self.run_cli(["--pc-url", self.base, "--token", "tk",
                                     "push", os.path.join(self.tmp.name, "没有.bin"),
                                     "/sdcard/x.bin"])
        self.assertEqual(2, code)
        self.assertIn("不存在", err)
        self.assertEqual({}, RECORDED)

    def test_offset超过本地文件大小返回2(self):
        local = self.write_local("d.bin", b"12345")
        code, _, err = self.run_cli(["--pc-url", self.base, "--token", "tk",
                                     "push", local, "/sdcard/d.bin", "--offset", "9"])
        self.assertEqual(2, code)
        self.assertEqual({}, RECORDED)

    # ---------------------------------------------------------- pull

    def test_下载写盘字节一致(self):
        local = os.path.join(self.tmp.name, "out.bin")
        code, out, err = self.run_cli(["--pc-url", self.base, "--token", "tk",
                                       "pull", "/sdcard/Download/x.bin", local])
        self.assertEqual(0, code, err)
        with open(local, "rb") as handle:
            self.assertEqual(b"hello-bytes!", handle.read())
        self.assertIn("12 字节", out)

    def test_下载片段带上offset与length(self):
        local = os.path.join(self.tmp.name, "part.bin")
        code, _, err = self.run_cli(["--pc-url", self.base, "--token", "tk", "pull",
                                     "/sdcard/x.bin", local, "--offset", "4",
                                     "--length", "8"])
        self.assertEqual(0, code, err)
        self.assertEqual(["4"], RECORDED["query"]["offset"])
        self.assertEqual(["8"], RECORDED["query"]["length"])

    def test_设备文件不存在时打印结构化错误并返回1(self):
        local = os.path.join(self.tmp.name, "nope.bin")
        code, _, err = self.run_cli(["--pc-url", self.base, "--token", "tk",
                                     "pull", "/missing", local])
        self.assertEqual(1, code)
        self.assertIn("FILE_NOT_FOUND", err)
        self.assertFalse(os.path.exists(local))

    # ---------------------------------------------------------- stat

    def test_查看文件返回0(self):
        code, out, err = self.run_cli(["--pc-url", self.base, "--token", "tk",
                                       "stat", "/sdcard/x.bin"])
        self.assertEqual(0, code, err)
        self.assertIn('"exists": true', out)
        self.assertNotIn("hash", RECORDED["query"])

    def test_带hash会请求设备侧算sha256(self):
        code, out, err = self.run_cli(["--pc-url", self.base, "--token", "tk",
                                       "stat", "/sdcard/x.bin", "--hash"])
        self.assertEqual(0, code, err)
        self.assertEqual(["1"], RECORDED["query"]["hash"])
        self.assertIn("sha256", out)

    # ---------------------------------------------------------- logcat-stream

    def test_日志流打印每一行并以end收尾(self):
        code, out, err = self.run_cli(["--pc-url", self.base, "--token", "tk",
                                       "logcat-stream", "--lines", "5",
                                       "--duration-ms", "1000"])
        self.assertEqual(0, code, err)
        self.assertIn("old-1\n", out)
        self.assertIn("new-1\nnew-2\n", out)   # 多行日志要拼回一条
        self.assertIn("流结束", err)
        self.assertEqual(["5"], RECORDED["query"]["lines"])
        self.assertEqual(["1000"], RECORDED["query"]["durationMs"])

    def test_日志流json模式每条事件一个对象(self):
        code, out, err = self.run_cli(["--pc-url", self.base, "--token", "tk",
                                       "logcat-stream", "--json"])
        self.assertEqual(0, code, err)
        events = [json.loads(line) for line in out.strip().splitlines()]
        self.assertEqual(["backlog", "line", "end"], [e["event"] for e in events])
        self.assertEqual("new-1\nnew-2", events[1]["data"])
        self.assertEqual("duration", events[2]["reason"])

    def test_日志流参数进查询串(self):
        code, _, err = self.run_cli(["--pc-url", self.base, "--token", "tk", "logcat-stream",
                                     "--tag", "MyTag", "--level", "w", "--buffer", "main",
                                     "--max-lines", "3", "--format", "time"])
        self.assertEqual(0, code, err)
        query = RECORDED["query"]
        self.assertEqual(["MyTag"], query["tag"])
        self.assertEqual(["w"], query["level"])
        self.assertEqual(["main"], query["buffer"])
        self.assertEqual(["3"], query["maxLines"])
        self.assertEqual(["time"], query["format"])

    # ---------------------------------------------------------- 令牌与离线

    def test_没有令牌直接返回2(self):
        code, _, err = self.run_cli(["--pc-url", self.base, "--token", "",
                                     "stat", "/sdcard/x.bin"])
        self.assertEqual(2, code)
        self.assertIn("令牌", err)
        self.assertEqual({}, RECORDED)

    def test_编排器连不上返回3(self):
        code, _, err = self.run_cli(["--pc-url", "http://127.0.0.1:1", "--token", "tk",
                                     "stat", "/sdcard/x.bin"])
        self.assertEqual(3, code)
        self.assertIn("连不上", err)


if __name__ == "__main__":
    unittest.main()
