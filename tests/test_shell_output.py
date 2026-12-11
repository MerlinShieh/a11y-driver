"""shell 输出的限流（0.4.8）。

背景：`/v1/shell` 原本把设备输出整段回传。一条 `seq 1 400000` 就是 3 MB / 40 万行；
手机端更是直接 OutOfMemoryError 崩过一次。这里测的是"上限真的生效"，
而不是某个具体数字。

另外测一个容易被忽略的点：截断必须保留**尾部**。`cat` 大文件时用户要看的是
最后几行报错，只留头部等于把最有用的部分丢掉。
"""

import os
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "server"))

import orchestrator  # noqa: E402


class TrimOutputTest(unittest.TestCase):
    def test_小于上限时原样返回(self):
        text = "hello\nworld"
        out, truncated, total = orchestrator.trim_output(text, 1024)
        self.assertEqual(text, out)
        self.assertFalse(truncated)
        self.assertEqual(len(text.encode()), total)

    def test_超过上限时保留首尾并标注省略量(self):
        head = "H" * 100
        middle = "M" * 10_000
        tail = "T" * 100
        text = head + middle + tail

        out, truncated, total = orchestrator.trim_output(text, 1_000)

        self.assertTrue(truncated)
        self.assertGreater(total, 10_000)
        self.assertTrue(out.startswith("H"), "头部要保留")
        self.assertTrue(out.endswith("T"), "尾部要保留，否则大文件的报错会丢")
        self.assertIn("已省略", out)
        self.assertLess(len(out.encode()), 1_100, "输出必须被限住")

    def test_不会把多字节字符切成乱码(self):
        text = "中" * 5_000  # 每个字符 3 字节
        out, truncated, _ = orchestrator.trim_output(text, 1_000)
        self.assertTrue(truncated)
        # 严格解码：出现半个字符就会抛 UnicodeDecodeError
        out.encode("utf-8").decode("utf-8")
        self.assertNotIn("\ufffd", out)

    def test_上限夹取(self):
        self.assertEqual(orchestrator.DEFAULT_MAX_OUTPUT_BYTES, orchestrator.clamp_output_limit(None))
        self.assertEqual(orchestrator.DEFAULT_MAX_OUTPUT_BYTES, orchestrator.clamp_output_limit("abc"))
        self.assertEqual(orchestrator.DEFAULT_MAX_OUTPUT_BYTES, orchestrator.clamp_output_limit(0))
        self.assertEqual(orchestrator.DEFAULT_MAX_OUTPUT_BYTES, orchestrator.clamp_output_limit(-1))
        self.assertEqual(1024, orchestrator.clamp_output_limit(10))
        self.assertEqual(
            orchestrator.MAX_OUTPUT_BYTES_LIMIT, orchestrator.clamp_output_limit(10 ** 9)
        )
        self.assertEqual(8192, orchestrator.clamp_output_limit(8192))


class ShellRouteWiringTest(unittest.TestCase):
    """扫源码：这几处少写一行就会静默退化成"全量返回"。"""

    def setUp(self):
        with open(os.path.join(ROOT, "server", "orchestrator.py"), encoding="utf-8") as handle:
            self.src = handle.read()

    def test_shell_route_uses_trim(self):
        self.assertIn("trim_output(out, limit)", self.src)
        # R17：工具层只发 maxChars，ADB 通道按字节截——两个上限都要认，否则 maxChars 被静默丢掉
        self.assertIn('clamp_output_limit(payload.get("maxBytes", payload.get("maxChars")))',
                      self.src)

    def test_shell_route_reports_sizes(self):
        for field in ("truncated", "stdoutBytes", "stderrBytes", "maxBytes",
                      "cancelled", "droppedChars"):
            self.assertIn(f'"{field}"', self.src, f"缺少 {field} 会让调用方分不清是否被截断")


if __name__ == "__main__":
    unittest.main()
