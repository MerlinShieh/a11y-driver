import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))

import a11y_cli  # noqa: E402
import tools  # noqa: E402


def click_schema():
    return tools.get("android_click").input_schema


class ParseFlagsTest(unittest.TestCase):
    def test_简单参数(self):
        payload = a11y_cli.parse_flags(["--text", "登录"], tools.get("android_set_text").input_schema)
        self.assertEqual({"text": "登录"}, payload)

    def test_等号形式等价(self):
        payload = a11y_cli.parse_flags(["--text=登录"], tools.get("android_set_text").input_schema)
        self.assertEqual({"text": "登录"}, payload)

    def test_嵌套选择器(self):
        payload = a11y_cli.parse_flags(["--selector-text", "登录"], click_schema())
        self.assertEqual({"selector": {"text": "登录"}}, payload)

    def test_嵌套不同字段不会被覆盖(self):
        payload = a11y_cli.parse_flags(
            ["--selector-text", "登录", "--selector-index", "2"], click_schema()
        )
        self.assertEqual({"selector": {"text": "登录", "index": 2}}, payload)

    def test_整数被转换(self):
        payload = a11y_cli.parse_flags(["--timeout-ms", "5000"], click_schema())
        self.assertEqual({"timeoutMs": 5000}, payload)

    def test_布尔可省略取值(self):
        schema = tools.get("android_screenshot").input_schema
        payload = a11y_cli.parse_flags(["--inline"], schema)
        self.assertEqual({"inline": True}, payload)

    def test_布尔可显式false(self):
        schema = tools.get("android_screenshot").input_schema
        payload = a11y_cli.parse_flags(["--inline=false"], schema)
        self.assertEqual({"inline": False}, payload)

    def test_嵌套对象可直传json(self):
        payload = a11y_cli.parse_flags(['--selector', '{"text":"登录"}'], click_schema())
        self.assertEqual({"selector": {"text": "登录"}}, payload)

    def test_未知参数报错(self):
        with self.assertRaises(a11y_cli.ArgError):
            a11y_cli.parse_flags(["--nope", "1"], click_schema())

    def test_缺值报错(self):
        with self.assertRaises(a11y_cli.ArgError):
            a11y_cli.parse_flags(["--text"], click_schema())

    def test_整数给错类型报错(self):
        with self.assertRaises(a11y_cli.ArgError):
            a11y_cli.parse_flags(["--timeout-ms", "快一点"], click_schema())

    def test_位置参数报错(self):
        with self.assertRaises(a11y_cli.ArgError):
            a11y_cli.parse_flags(["登录"], click_schema())


class RequiredTest(unittest.TestCase):
    def test_缺必填能发现(self):
        with self.assertRaises(a11y_cli.ArgError):
            a11y_cli.check_required(click_schema(), {})

    def test_必填齐了不报错(self):
        a11y_cli.check_required(click_schema(), {"selector": {"text": "x"}})


class ExitCodeTest(unittest.TestCase):
    """只覆盖不发起网络请求的分支。"""

    def test_list返回0(self):
        self.assertEqual(0, a11y_cli.main(["list"]))

    def test_help未知工具返回2(self):
        self.assertEqual(2, a11y_cli.main(["help", "不存在的工具"]))

    def test_help已知工具返回0(self):
        self.assertEqual(0, a11y_cli.main(["help", "android_click"]))

    def test_call缺工具名返回2(self):
        self.assertEqual(2, a11y_cli.main(["call"]))

    def test_call未知工具返回2(self):
        self.assertEqual(2, a11y_cli.main(["call", "不存在的工具"]))

    def test_call参数错误返回2(self):
        self.assertEqual(2, a11y_cli.main(["call", "android_click", "--nope", "1"]))

    def test_call连不上返回3(self):
        # 指向一个必然没人监听的端口
        self.assertEqual(
            3, a11y_cli.main(["--url", "http://127.0.0.1:1", "call", "android_ping"])
        )

    def test_json可以写在子命令后面(self):
        # `call` 用 REMAINDER 收参数，--json 会被当成工具参数，必须能摘出来
        self.assertEqual(
            3, a11y_cli.main(["--url", "http://127.0.0.1:1", "call", "android_ping", "--json"])
        )


if __name__ == "__main__":
    unittest.main()
