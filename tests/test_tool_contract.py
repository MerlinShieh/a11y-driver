"""工具参数 ↔ 引擎契约的回归测试（审计 F1 / D6，2026-12-09 复查）。

背景：这三类问题都不会报错，只会**静默不生效**：
  * `android_drag` 发 `fromX/fromY/toX/toY`，引擎读 `from`/`to` 数组；
  * `android_pinch` 发 `centerX/startGap`，引擎读 `center` 数组 + `fromRadius/toRadius`；
  * `android_shell` 发 `command`，引擎与 orchestrator 读 `cmd`；
  * `android_screenshot` 声明为 GET，而引擎对 GET 构造空 payload → `format` 等全部失效；
  * `hierarchy` 的 `maxDepth` 根本没传给 `NodeDump`。

所以不能只测「路径存在」，必须逐字段比对：工具的 `payload_for()` 产出的键，要么是
引擎真正读取的字段，要么是传输层字段（device/opId），不能有第三类。
"""

import os
import sys
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "server"))

import tools  # noqa: E402

ENGINE = os.path.join(ROOT, "engine", "app", "src", "main", "java",
                      "com", "mobileappauto", "engine")

#: 引擎侧真实读取的参数，逐条抄自 `Commands.kt` 的 when 分支（含默认值来源）
ENGINE_FIELDS = {
    "android_ping": set(),
    "android_device": set(),
    "android_capabilities": set(),
    "android_list_ops": set(),
    "android_dump_hierarchy": {"maxDepth", "maxNodes", "includeInvisible"},
    "android_screenshot": {"selector", "padding", "format", "timeoutMs"},
    "android_find": {"selector", "timeoutMs"},
    "android_find_all": {"selector", "limit", "timeoutMs"},
    "android_wait_for": {"selector", "state", "timeoutMs"},
    "android_wait_stable": {"timeoutMs", "quietMs"},
    "android_click": {"selector", "x", "y", "timeoutMs", "retries", "retryIntervalMs"},
    "android_long_click": {"selector", "timeoutMs", "retries", "retryIntervalMs"},
    "android_set_text": {"selector", "text", "timeoutMs", "retries", "retryIntervalMs"},
    "android_swipe": {"x1", "y1", "x2", "y2", "durationMs"},
    "android_scroll_to": {"selector", "down", "maxSwipes", "timeoutMs"},
    "android_gesture": {"strokes"},
    "android_drag": {"from", "to", "holdMs", "durationMs"},
    "android_pinch": {"center", "fromRadius", "toRadius", "durationMs"},
    "android_global_action": {"action"},
    "android_app_start": {"package"},
    "android_cancel": {"all", "opId"},
    "android_shell": {"cmd", "timeoutMs", "maxChars", "maxBytes"},
    # 只读端点里 app/current 不需要参数
    "android_app_current": set(),
}

#: 引擎按数组解析的字段（拼错成扁平参数会被当成缺参）
ARRAY_FIELDS = {
    "android_drag": {"from", "to"},
    "android_pinch": {"center"},
}

#: 引擎不给默认值、缺了就直接 BAD_ARGS 的字段
ENGINE_REQUIRED = {
    "android_drag": {"from", "to"},
    "android_pinch": {"center"},
    "android_shell": {"cmd"},
    "android_gesture": {"strokes"},
}

TRANSPORT = set(tools.TRANSPORT)


def _sample(prop: dict):
    """按 schema 造一个样例值，用于验证映射结果。"""
    kind = prop.get("type")
    if kind == "integer":
        return 1
    if kind == "boolean":
        return True
    if kind == "array":
        return [{"points": [[1, 1], [2, 2]]}]
    if kind == "object":
        return {key: _sample(sub) for key, sub in (prop.get("properties") or {}).items()}
    return "x"


def sample_arguments(tool) -> dict:
    props = tool.input_schema.get("properties") or {}
    return {name: _sample(prop) for name, prop in props.items()}


def read_source(*parts: str) -> str:
    with open(os.path.join(ENGINE, *parts), encoding="utf-8") as handle:
        return handle.read()


class PayloadContractTest(unittest.TestCase):
    def test_每条工具都有引擎字段表(self):
        declared = {tool.name for tool in tools.TOOLS}
        self.assertEqual(declared, set(ENGINE_FIELDS),
                         "新增/删除工具时必须同步 ENGINE_FIELDS（否则这条检查形同虚设）")

    def test_payload只含引擎认识或传输层字段(self):
        for tool in tools.TOOLS:
            with self.subTest(tool.name):
                payload = tool.payload_for(sample_arguments(tool))
                extra = set(payload) - ENGINE_FIELDS[tool.name] - TRANSPORT
                self.assertEqual(set(), extra,
                                 f"{tool.name} 发了引擎不读的字段：{sorted(extra)}")

    def test_引擎必填字段都被填充(self):
        for name, required in ENGINE_REQUIRED.items():
            with self.subTest(name):
                tool = tools.get(name)
                payload = tool.payload_for(sample_arguments(tool))
                self.assertTrue(required <= set(payload), f"{name} 缺 {required - set(payload)}")

    def test_数组字段真的是数组(self):
        for name, fields in ARRAY_FIELDS.items():
            with self.subTest(name):
                payload = tools.get(name).payload_for(sample_arguments(tools.get(name)))
                for field in fields:
                    self.assertIsInstance(payload[field], list, f"{name}.{field} 不是数组")
                    self.assertEqual(2, len(payload[field]), f"{name}.{field} 应为两个坐标")


class LegacyShapeTest(unittest.TestCase):
    """这三个具体形状是审计确认过的 bug，逐个钉死，避免再写回去。"""

    def test_drag不再发扁平坐标(self):
        payload = tools.get("android_drag").payload_for(
            {"fromX": 1, "fromY": 2, "toX": 3, "toY": 4})
        self.assertEqual({"from": [1, 2], "to": [3, 4], "holdMs": 500,
                          "durationMs": 400}, payload)

    def test_pinch拼成center与半径(self):
        payload = tools.get("android_pinch").payload_for(
            {"centerX": 5, "centerY": 6, "startGap": 200, "endGap": 600})
        self.assertEqual({"center": [5, 6], "fromRadius": 200, "toRadius": 600,
                          "durationMs": 400}, payload)

    def test_shell发的是cmd(self):
        payload = tools.get("android_shell").payload_for({"command": "id"})
        self.assertEqual({"cmd": "id", "timeoutMs": 30000}, payload)
        self.assertNotIn("command", payload)

    def test_shell不传maxChars时不发明文字段(self):
        # 不传就让服务端用自己的默认值：客户端也写一份默认上限，
        # 将来两边改不同步就是「看着传了其实没生效」
        payload = tools.get("android_shell").payload_for({"command": "id"})
        self.assertNotIn("maxChars", payload)

    def test_shell传了maxChars就透传(self):
        payload = tools.get("android_shell").payload_for(
            {"command": "id", "maxChars": 131072})
        self.assertEqual(131072, payload["maxChars"])

    def test_shell传了maxBytes也透传(self):
        # R17：走 ADB 时编排器按字节截，只发 maxChars 会被静默丢掉
        payload = tools.get("android_shell").payload_for(
            {"command": "id", "maxBytes": 4096})
        self.assertEqual(4096, payload["maxBytes"])
        self.assertNotIn("maxChars", payload)
        both = tools.get("android_shell").payload_for(
            {"command": "id", "maxChars": 2048, "maxBytes": 4096})
        self.assertEqual(2048, both["maxChars"])
        self.assertEqual(4096, both["maxBytes"])

    def test_MCP专用字段不透传(self):
        payload = tools.get("android_screenshot").payload_for(
            {"selector": {"text": "x"}, "inline": True})
        self.assertNotIn("inline", payload)

    def test_传输层字段被保留(self):
        payload = tools.get("android_shell").payload_for(
            {"command": "id", "device": "127.0.0.1:5557", "opId": "a1"})
        self.assertEqual("127.0.0.1:5557", payload["device"])
        self.assertEqual("a1", payload["opId"])


class EngineSideTest(unittest.TestCase):
    """引擎侧的两个根因：GET 不读查询串、hierarchy 不透传深度。"""

    def test_GET也把查询串并进payload(self):
        source = read_source("ApiServer.kt")
        self.assertIn("private fun payloadOf(", source)
        # 只有 payloadOf 内部允许读 body 后补空对象；route 里不得再各自拼 payload
        self.assertEqual(1, source.count('body(session) else JSONObject()'),
                         "router 仍在丢弃 GET 的查询串参数")

    def test_hierarchy透传maxDepth(self):
        source = read_source("Commands.kt")
        self.assertIn('p.optInt("maxDepth", 64)', source)

    def test_maxDepth为零表示不限制(self):
        source = read_source("NodeDump.kt")
        self.assertIn("if (maxDepth <= 0) Int.MAX_VALUE else maxDepth", source)

    def test_每个选择器入口都校验正则(self):
        source = read_source("Commands.kt")
        # find / findall / wait / scroll / click / longclick / input / screenshot
        self.assertGreaterEqual(source.count("selectorError(selector)"), 7,
                                "新增选择器入口时别忘了校验非法正则")
        self.assertIn("selectorError(selector)?.let { return it }", source,
                      "screenshot 分支的 return 形式不同，单独存在")

    def test_非法正则不会被当作通配(self):
        source = read_source("Selector.kt")
        self.assertIn("if (invalidRegex != null) return false", source)
        self.assertIn("fun isValid(): Boolean = invalidRegex == null", source)

    def test_截断状态会回报(self):
        source = read_source("NodeDump.kt")
        self.assertIn('.put("truncated", state.truncated)', source)
        self.assertIn("state.truncated = true", source)

    def test_shell失败也有错误码(self):
        source = read_source("Commands.kt")
        self.assertIn('result.kind == "none" -> "SHELL_UNAVAILABLE"', source,
                      "shell 失败只回 ok=false 会让上层显示 UNKNOWN")
        self.assertIn('else -> "SHELL_FAILED"', source)

    def test_shell取消有独立的错误码(self):
        # 取消不是失败：上层要能区分"用户主动停了"和"命令自己崩了"
        source = read_source("Commands.kt")
        self.assertIn('result.cancelled -> "CANCELLED"', source)


class CancelReachabilityTest(unittest.TestCase):
    """复查报告 F3：控制命令不能被长任务堵在线程池队列里。"""

    def test_控制命令内联执行(self):
        source = read_source("ReverseClient.kt")
        self.assertIn('private val INLINE_CMDS = setOf("cancel", "ops", "ping")', source,
                      "cancel/ops 必须绕开线程池，否则线程池满时打断不了长任务")
        self.assertIn("if (cmd in INLINE_CMDS)", source)

    def test_超时参数有上限(self):
        source = read_source("Commands.kt")
        self.assertIn("const val MAX_OP_TIMEOUT_MS = 300_000L", source)
        self.assertIn("raw.coerceAtMost(MAX_OP_TIMEOUT_MS)", source)
        self.assertEqual(1, source.count('optLong("timeoutMs"'),
                         "timeoutMs 只应在 timeoutOf() 里读一次，其它地方都走夹取")


class OpenApiTest(unittest.TestCase):
    def _block(self, path: str) -> str:
        with open(os.path.join(ROOT, "docs", "openapi.yaml"), encoding="utf-8") as handle:
            lines = handle.readlines()
        out, inside = [], False
        for line in lines:
            if line.startswith("  /"):
                inside = line.strip() == f"{path}:"
                continue
            if inside:
                out.append(line)
        return "".join(out)

    def test_截图契约声明为POST(self):
        self.assertIn("post:", self._block("/v1/screenshot"))
        self.assertNotIn("get:", self._block("/v1/screenshot"))

    def test_截图契约写了区域截图参数(self):
        block = self._block("/v1/screenshot")
        for field in ("selector", "padding", "format"):
            self.assertIn(field, block, f"openapi 缺 {field}")

    def test_层级契约写了深度限制(self):
        block = self._block("/v1/hierarchy")
        for field in ("maxDepth", "maxNodes"):
            self.assertIn(field, block, f"openapi 缺 {field}")

    def test_shell契约写了两个上限与截断字段(self):
        # R18：字段只在实现里加、文档不登记，调用方就无从知道它们存在
        block = self._block("/v1/shell")
        for field in ("maxChars", "maxBytes"):
            self.assertIn(field, block, f"openapi 缺请求参数 {field}")
        for field in ("truncated", "stdoutBytes", "stderrBytes", "maxBytes",
                      "cancelled", "droppedChars"):
            self.assertIn(field, block, f"openapi 缺响应字段 {field}")

    def test_shell契约说明了两种通道的限流口径(self):
        block = self._block("/v1/shell")
        self.assertIn("字符", block)
        self.assertIn("字节", block)


if __name__ == "__main__":
    unittest.main()
