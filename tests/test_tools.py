import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))

import tools  # noqa: E402

OPENAPI = os.path.join(os.path.dirname(__file__), "..", "docs", "openapi.yaml")


class RegistryTest(unittest.TestCase):
    def test_名字唯一(self):
        names = tools.names()
        self.assertEqual(len(names), len(set(names)))

    def test_统一前缀(self):
        for name in tools.names():
            self.assertTrue(name.startswith("android_"), name)

    def test_名字只含安全字符(self):
        allowed = set("abcdefghijklmnopqrstuvwxyz0123456789_-")
        for name in tools.names():
            self.assertTrue(set(name) <= allowed, name)

    def test_每个工具都有描述(self):
        for tool in tools.TOOLS:
            self.assertTrue(tool.description.strip(), tool.name)

    def test_入参schema必须是object(self):
        for tool in tools.TOOLS:
            self.assertEqual("object", tool.input_schema["type"], tool.name)
            self.assertIsInstance(tool.input_schema.get("properties"), dict, tool.name)

    def test_必须有风险标注(self):
        # 缺省等于「非只读 + 可能破坏」，不写等于让客户端按最坏情况处理
        for tool in tools.TOOLS:
            self.assertTrue(
                "readOnlyHint" in tool.annotations or "destructiveHint" in tool.annotations,
                tool.name,
            )

    def test_必填字段都在properties里(self):
        for tool in tools.TOOLS:
            props = tool.input_schema["properties"]
            for name in tool.input_schema.get("required", []):
                self.assertIn(name, props, tool.name)


class DocSyncTest(unittest.TestCase):
    """工具映射的路径必须存在于 openapi.yaml——把文档同步变成可执行检查。"""

    def test_路径都出现在openapi里(self):
        paths = tools.openapi_paths(OPENAPI)
        self.assertTrue(paths, "没有从 openapi.yaml 解析出任何路径，检查格式")
        for tool in tools.TOOLS:
            self.assertIn(tool.path, paths, f"{tool.name} 映射到未文档化的路径 {tool.path}")

    def test_方法都是合法的(self):
        for tool in tools.TOOLS:
            self.assertIn(tool.method, ("GET", "POST"), tool.name)


class FlagNameTest(unittest.TestCase):
    def test_kebab与camel互转(self):
        self.assertEqual("max-depth", tools.kebab("maxDepth"))
        self.assertEqual("maxDepth", tools.camel("max-depth"))
        self.assertEqual("text-contains", tools.kebab("textContains"))
        self.assertEqual("timeout-ms", tools.kebab("timeoutMs"))

    def test_单词参数不变(self):
        self.assertEqual("text", tools.kebab("text"))
        self.assertEqual("selector", tools.kebab("selector"))


if __name__ == "__main__":
    unittest.main()
