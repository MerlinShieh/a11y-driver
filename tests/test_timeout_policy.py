"""超时策略与版本一致性（三次复核 R7 / R8 / R9）。

R7 的本质不是"某个数字写错了"，而是**同一条规则被抄了四份**：hub 推算、
orchestrator 写死 30s、CLI/MCP 走 rest_call 默认 60s。所以这里不测具体数字，
而是测"四个入口都从 `timeout_policy` 取"——只要有人再写死一个数字，这条就红。
"""

import os
import re
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "server"))

import hub  # noqa: E402
import rest_call  # noqa: E402
import timeout_policy  # noqa: E402


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as handle:
        return handle.read()


class PolicyTest(unittest.TestCase):
    def test_没给timeoutMs时快慢命令分开(self):
        self.assertEqual(timeout_policy.FAST_TIMEOUT_S, timeout_policy.timeout_for("ping"))
        self.assertEqual(timeout_policy.SLOW_TIMEOUT_S, timeout_policy.timeout_for("wait"))
        self.assertEqual(timeout_policy.SLOW_TIMEOUT_S, timeout_policy.timeout_for("shell"))

    def test_给了timeoutMs就按它加余量(self):
        self.assertEqual(125.0, timeout_policy.timeout_for("wait", {"timeoutMs": 120000}))
        self.assertEqual(30.0, timeout_policy.timeout_for("ping", {"timeoutMs": 25000}))

    def test_超长timeoutMs被夹到引擎上限之上(self):
        upper = timeout_policy.ENGINE_MAX_TIMEOUT_S + timeout_policy.ENGINE_GRACE_S
        self.assertEqual(upper, timeout_policy.timeout_for("wait", {"timeoutMs": 900000}))

    def test_坏值按没传处理(self):
        self.assertEqual(timeout_policy.SLOW_TIMEOUT_S,
                         timeout_policy.timeout_for("wait", {"timeoutMs": "abc"}))
        self.assertEqual(timeout_policy.FAST_TIMEOUT_S, timeout_policy.timeout_for("ping", None))

    def test_下限不低于快命令默认值(self):
        # timeoutMs=100 这种极小值不该让调用一上来就超时
        self.assertGreaterEqual(timeout_policy.timeout_for("ping", {"timeoutMs": 100}),
                                timeout_policy.FAST_TIMEOUT_S)


class SingleSourceTest(unittest.TestCase):
    """四个入口必须共用同一份规则，不允许再出现写死的超时数字。"""

    def test_hub走共享策略(self):
        self.assertEqual(125.0, hub.call_timeout("wait", {"timeoutMs": 120000}))
        source = read("server", "hub.py")
        self.assertIn("from timeout_policy import", source)
        # 旧实现里这两个常量是 hub 自己算的，现在只能来自 timeout_policy
        self.assertNotIn("base = wanted + 5.0", source)

    def test_rest_call默认超时来自策略(self):
        self.assertIn("from timeout_policy import timeout_for", read("server", "rest_call.py"))
        source = read("server", "rest_call.py")
        self.assertIn("timeout = timeout_for(tool.name, payload)", source)

    def test_编排器不再写死30秒(self):
        source = read("server", "orchestrator.py")
        self.assertNotIn("urlopen(req, timeout=30)", source, "编排器仍写死 30s")
        self.assertIn("timeout_for(path, _payload_of(body, query))", source)

    def test_编排器能从body和查询串取timeoutMs(self):
        import orchestrator

        self.assertEqual({"timeoutMs": 120000},
                         orchestrator._payload_of(b'{"timeoutMs": 120000}', ""))
        self.assertEqual({"timeoutMs": 45000, "cmd": "wait"},
                         orchestrator._payload_of(None, "timeoutMs=45000&cmd=wait"))
        self.assertEqual({}, orchestrator._payload_of(None, ""))
        # 坏 JSON 不能让整条请求挂掉
        self.assertEqual({}, orchestrator._payload_of(b"not json", ""))

    def test_没有第二份超时常量副本(self):
        for name in ("hub.py", "orchestrator.py", "rest_call.py", "mcp_dispatch.py"):
            source = read("server", name)
            self.assertNotIn("SLOW_TIMEOUT_S =", source, f"{name} 自己定义了超时常量")


class ResponseLimitTest(unittest.TestCase):
    """R8：4K 的 raw 截图 base64 后约 44 MB，32 MB 会挡住它。"""

    def test_响应上限能装下4K_raw截图(self):
        width, height = 3840, 2160
        rgba = width * height * 4
        base64_size = rgba * 4 / 3
        self.assertGreaterEqual(hub.MAX_RESPONSE_BYTES, base64_size,
                                "4K raw 截图会被响应上限截断")

    def test_响应上限仍远大于握手上限(self):
        self.assertGreaterEqual(hub.MAX_RESPONSE_BYTES, 64 * 1024 * 1024)
        self.assertGreater(hub.MAX_RESPONSE_BYTES, hub.MAX_LINE_BYTES * 100)


class ReadmeVersionTest(unittest.TestCase):
    """R9：README 的「最新」版本必须与 build.gradle 的 versionName 一致。"""

    def _gradle_version(self):
        source = read("engine", "app", "build.gradle.kts")
        match = re.search(r'versionName\s*=\s*"([^"]+)"', source)
        self.assertIsNotNone(match, "build.gradle.kts 里找不到 versionName")
        return match.group(1)

    def test_README最新版本与gradle一致(self):
        version = self._gradle_version()
        readme = read("README.md")
        latest = re.search(r"\|\s*v([\d.]+)\s*\|\s*\*\*最新\*\*", readme)
        self.assertIsNotNone(latest, "README 下载表里没有标记「最新」的行")
        self.assertEqual(version, latest.group(1),
                         "README 标的「最新」与 build.gradle 的 versionName 不一致")

    def test_README升级说明提到当前版本(self):
        version = self._gradle_version()
        readme = read("README.md")
        self.assertIn(f"0.3.x → {version}", readme, "升级说明里的目标版本没跟着改")

    def test_CHANGELOG有对应版本段(self):
        version = self._gradle_version()
        self.assertIn(f"## [{version}]", read("CHANGELOG.md"),
                     f"CHANGELOG 缺少 {version} 段")


if __name__ == "__main__":
    unittest.main()
