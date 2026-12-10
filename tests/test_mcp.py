import io
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))

import mcp_dispatch  # noqa: E402
import mcp_protocol as proto  # noqa: E402
import mcp_stdio  # noqa: E402
import tools  # noqa: E402

CTX = mcp_dispatch.Context("http://127.0.0.1:1", "token")


def meta(version=proto.MODERN):
    return {"_meta": {proto.META_VERSION: version,
                      proto.META_CLIENT_CAPS: {},
                      proto.META_CLIENT_INFO: {"name": "test", "version": "0"}}}


def call(method, params=None, request_id=1):
    return mcp_dispatch.handle(
        {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}, CTX)


class DiscoverTest(unittest.TestCase):
    def test_列出支持的版本(self):
        result = call("server/discover", meta())["result"]
        self.assertEqual([proto.MODERN, proto.LEGACY], result["supportedVersions"])

    def test_声明tools能力(self):
        result = call("server/discover", meta())["result"]
        self.assertIn("tools", result["capabilities"])

    def test_带结果信封字段(self):
        result = call("server/discover", meta())["result"]
        self.assertEqual("complete", result["resultType"])
        self.assertEqual(0, result["ttlMs"])
        self.assertEqual("private", result["cacheScope"])
        self.assertIn(proto.META_SERVER_INFO, result["_meta"])


class ProtocolCheckTest(unittest.TestCase):
    def test_缺版本返回参数错误(self):
        response = call("tools/list", {"_meta": {}})
        self.assertEqual(proto.INVALID_PARAMS, response["error"]["code"])

    def test_不支持的版本返回32022并列出支持项(self):
        response = call("tools/list", meta("1999-01-01"))
        self.assertEqual(proto.UNSUPPORTED_PROTOCOL_VERSION, response["error"]["code"])
        self.assertEqual([proto.MODERN, proto.LEGACY], response["error"]["data"]["supported"])

    def test_未知方法返回32601(self):
        response = call("nope/nope", meta())
        self.assertEqual(proto.METHOD_NOT_FOUND, response["error"]["code"])

    def test_通知不回包(self):
        self.assertIsNone(mcp_dispatch.handle(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}, CTX))

    def test_非法jsonrpc版本(self):
        response = mcp_dispatch.handle({"jsonrpc": "1.0", "id": 1, "method": "tools/list"}, CTX)
        self.assertEqual(proto.INVALID_REQUEST, response["error"]["code"])


class ToolsListTest(unittest.TestCase):
    def test_清单与注册表完全一致(self):
        listed = [tool["name"] for tool in call("tools/list", meta())["result"]["tools"]]
        expected = [name for name in tools.names() if name not in tools.GATED]
        self.assertEqual(expected, listed)

    def test_顺序稳定(self):
        first = [t["name"] for t in call("tools/list", meta())["result"]["tools"]]
        second = [t["name"] for t in call("tools/list", meta())["result"]["tools"]]
        self.assertEqual(first, second)

    def test_每个工具都带schema与风险标注(self):
        for tool in call("tools/list", meta())["result"]["tools"]:
            self.assertEqual("object", tool["inputSchema"]["type"], tool["name"])
            self.assertTrue(tool["annotations"], tool["name"])

    def test_默认不暴露shell(self):
        names = [t["name"] for t in call("tools/list", meta())["result"]["tools"]]
        self.assertNotIn("android_shell", names)

    def test_开启后暴露shell(self):
        ctx = mcp_dispatch.Context("http://127.0.0.1:1", "t", allow_shell=True)
        response = mcp_dispatch.handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": meta()}, ctx)
        names = [t["name"] for t in response["result"]["tools"]]
        self.assertIn("android_shell", names)


class ToolsCallTest(unittest.TestCase):
    def test_未知工具返回32601(self):
        response = call("tools/call", {**meta(), "name": "android_nope", "arguments": {}})
        self.assertEqual(proto.METHOD_NOT_FOUND, response["error"]["code"])

    def test_被门禁的工具当作不存在(self):
        response = call("tools/call", {**meta(), "name": "android_shell",
                                       "arguments": {"command": "id"}})
        self.assertEqual(proto.METHOD_NOT_FOUND, response["error"]["code"])

    def test_缺必填返回32602(self):
        response = call("tools/call", {**meta(), "name": "android_click", "arguments": {}})
        self.assertEqual(proto.INVALID_PARAMS, response["error"]["code"])
        self.assertIn("selector", response["error"]["message"])

    def test_引擎成功时结果带structuredContent(self):
        fake = (200, "application/json", json.dumps({"ok": True, "count": 1}).encode())
        with mock.patch.object(mcp_dispatch.rest_call, "call_tool", return_value=fake):
            response = call("tools/call", {**meta(), "name": "android_capabilities",
                                           "arguments": {}})
        result = response["result"]
        self.assertEqual("complete", result["resultType"])
        self.assertFalse(result.get("isError", False))
        self.assertEqual(1, result["structuredContent"]["count"])

    def test_引擎失败时走isError而不是协议错误(self):
        fake = (200, "application/json",
                json.dumps({"ok": False, "error": "NOT_FOUND"}).encode())
        with mock.patch.object(mcp_dispatch.rest_call, "call_tool", return_value=fake):
            response = call("tools/call", {**meta(), "name": "android_click",
                                           "arguments": {"selector": {"text": "x"}}})
        self.assertNotIn("error", response)
        self.assertTrue(response["result"]["isError"])
        self.assertEqual("NOT_FOUND", response["result"]["structuredContent"]["code"])

    def test_引擎不可达也走isError(self):
        with mock.patch.object(mcp_dispatch.rest_call, "call_tool",
                               side_effect=OSError("connection refused")):
            response = call("tools/call", {**meta(), "name": "android_ping",
                                           "arguments": {}})
        self.assertTrue(response["result"]["isError"])
        self.assertEqual("ENGINE_UNREACHABLE",
                         response["result"]["structuredContent"]["code"])

    def test_设备离线时保留hub的结构化错误码(self):
        # 复查报告 F4：503 + JSON 不是「连不上引擎」，不能吞掉 DEVICE_OFFLINE
        import urllib.error
        body = json.dumps({"ok": False, "error": "DEVICE_OFFLINE"}).encode()
        error = urllib.error.HTTPError("http://127.0.0.1:1/v1/ui/ping", 503,
                                       "Service Unavailable",
                                       {"Content-Type": "application/json"},
                                       io.BytesIO(body))
        with mock.patch.object(mcp_dispatch.rest_call, "call_tool", side_effect=error):
            response = call("tools/call", {**meta(), "name": "android_ping",
                                           "arguments": {}})
        result = response["result"]
        self.assertTrue(result["isError"])
        self.assertEqual("DEVICE_OFFLINE", result["structuredContent"]["code"])

    def test_非json的http错误报出状态码(self):
        import urllib.error
        error = urllib.error.HTTPError("http://127.0.0.1:1/v1/ui/ping", 502,
                                       "Bad Gateway",
                                       {"Content-Type": "text/plain"},
                                       io.BytesIO(b"bad gateway"))
        with mock.patch.object(mcp_dispatch.rest_call, "call_tool", side_effect=error):
            response = call("tools/call", {**meta(), "name": "android_ping",
                                           "arguments": {}})
        self.assertEqual("HTTP_502", response["result"]["structuredContent"]["code"])

    def test_截图默认落盘并给resource_link(self):
        fake = (200, "image/png", b"\x89PNG" + b"0" * 100)
        with mock.patch.object(mcp_dispatch.rest_call, "call_tool", return_value=fake):
            response = call("tools/call", {**meta(), "name": "android_screenshot",
                                           "arguments": {}})
        content = response["result"]["content"]
        self.assertEqual("resource_link", content[1]["type"])
        self.assertFalse(response["result"]["structuredContent"]["inline"])

    def test_同一进程连拍两张截图不会互相覆盖(self):
        # 复查报告 F5：文件名原为 mcp-{pid}-{len}.png，同尺寸截图字节数相同会覆盖证据图
        fake = (200, "image/png", b"\x89PNG" + b"0" * 100)
        with mock.patch.object(mcp_dispatch.rest_call, "call_tool", return_value=fake):
            first = call("tools/call", {**meta(), "name": "android_screenshot",
                                        "arguments": {}})["result"]["content"][1]["uri"]
            second = call("tools/call", {**meta(), "name": "android_screenshot",
                                         "arguments": {}})["result"]["content"][1]["uri"]
        self.assertNotEqual(first, second, "两次截图落到了同一个文件")
        for uri in (first, second):
            path = uri.removeprefix("file://")
            self.assertTrue(os.path.exists(path), f"截图文件不存在: {path}")
            os.remove(path)

    def test_截图要求内联时返回image(self):
        fake = (200, "image/png", b"\x89PNG" + b"0" * 100)
        with mock.patch.object(mcp_dispatch.rest_call, "call_tool", return_value=fake):
            response = call("tools/call", {**meta(), "name": "android_screenshot",
                                           "arguments": {"inline": True}})
        types = [item["type"] for item in response["result"]["content"]]
        self.assertIn("image", types)

    def test_inline不透传给引擎(self):
        fake = (200, "image/png", b"\x89PNG" + b"0" * 10)
        with mock.patch.object(mcp_dispatch.rest_call, "call_tool", return_value=fake) as spy:
            call("tools/call", {**meta(), "name": "android_screenshot",
                                "arguments": {"inline": True}})
        payload = spy.call_args[0][1]
        self.assertNotIn("inline", payload)


class LegacyTest(unittest.TestCase):
    def test_initialize返回legacy版本(self):
        result = call("initialize", {"protocolVersion": proto.LEGACY})["result"]
        self.assertEqual(proto.LEGACY, result["protocolVersion"])
        self.assertIn("tools", result["capabilities"])

    def test_客户端要现代版也接受(self):
        result = call("initialize", {"protocolVersion": proto.MODERN})["result"]
        self.assertEqual(proto.MODERN, result["protocolVersion"])

    def test_不认识的版本回落到legacy(self):
        result = call("initialize", {"protocolVersion": "1999-01-01"})["result"]
        self.assertEqual(proto.LEGACY, result["protocolVersion"])


class StdioTest(unittest.TestCase):
    def test_单行不含换行(self):
        payload = proto.dumps({"a": "多行\n文本"})
        self.assertNotIn("\n", payload)

    def test_非法json回解析错误(self):
        reply = mcp_stdio.handle_line("{不是 json", CTX)
        self.assertEqual(proto.PARSE_ERROR, json.loads(reply)["error"]["code"])

    def test_空行忽略(self):
        self.assertIsNone(mcp_stdio.handle_line("   ", CTX))

    def test_serve逐行回包(self):
        request = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/list",
                              "params": meta()})
        out = io.StringIO()
        mcp_stdio.serve(io.StringIO(request + "\n"), CTX, out)
        lines = out.getvalue().strip().split("\n")
        self.assertEqual(1, len(lines))
        self.assertEqual(7, json.loads(lines[0])["id"])


if __name__ == "__main__":
    unittest.main()
