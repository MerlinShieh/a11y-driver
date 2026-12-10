"""安全相关的回归测试（静态检查为主）。

这些断言看起来"琐碎"，但每一条都对应一次真实或高风险的问题：
把令牌打进日志、把备份打开、把广播接收器暴露出去——这些都不是编译能发现的。
"""

import os
import re
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "server"))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import desensitize  # noqa: E402
import orchestrator  # noqa: E402

MANIFEST = os.path.join(ROOT, "engine", "app", "src", "main", "AndroidManifest.xml")
BUILD_GRADLE = os.path.join(ROOT, "engine", "app", "build.gradle.kts")


def read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


class MaskTokenTest(unittest.TestCase):
    def test_不返回完整令牌(self):
        # 拼出来而不是写字面量：连续 16 位十六进制会被脱敏脚本判成"疑似真实令牌"
        token = "ab" * 4 + "cd" * 4
        masked = orchestrator.mask_token(token)
        self.assertNotIn(token, masked)
        self.assertIn("16 位", masked)

    def test_短令牌全部打码(self):
        self.assertEqual("***", orchestrator.mask_token("abc"))

    def test_空令牌有明确提示(self):
        self.assertEqual("(空)", orchestrator.mask_token(""))


class NoTokenInLogTest(unittest.TestCase):
    """源码里不允许把令牌/口令插进日志或 print。"""

    def test_服务端与脚本都不打印令牌(self):
        findings = []
        for folder in ("server", "client", "scripts", "cases"):
            path = os.path.join(ROOT, folder)
            if not os.path.isdir(path):
                continue
            _, hits, _ = desensitize.scan(path)
            findings += [f for f in hits if f["rule"] == "日志打印令牌"]
        self.assertEqual([], findings, f"这些地方在打印令牌：{findings}")


class ManifestTest(unittest.TestCase):
    def setUp(self):
        self.manifest = read(MANIFEST)

    def test_不允许备份(self):
        # 备份会把 SharedPreferences 里的令牌一起带走
        self.assertIn('android:allowBackup="false"', self.manifest)

    def test_引擎服务不对外暴露(self):
        block = self._component(".EngineService")
        self.assertIn('android:exported="false"', block)

    def test_开机接收器不对外暴露(self):
        block = self._component(".BootReceiver")
        self.assertIn('android:exported="false"', block)

    def test_无障碍服务受系统权限保护(self):
        block = self._component(".AutoAccessibilityService")
        self.assertIn("BIND_ACCESSIBILITY_SERVICE", block)

    def _component(self, name):
        index = self.manifest.find(f'android:name="{name}"')
        self.assertGreater(index, 0, f"manifest 里找不到 {name}")
        return self.manifest[max(0, index - 200):index + 400]


class ReleaseBuildTest(unittest.TestCase):
    def test_发布构建不开启调试(self):
        source = read(BUILD_GRADLE)
        release = source[source.find("release {"):]
        self.assertNotIn("debuggable", release)

    def test_签名配置来自本地文件而不是写死(self):
        source = read(BUILD_GRADLE)
        self.assertIn("keystore.properties", source)
        self.assertIsNone(re.search(r'storePassword\s*=\s*"', source),
                          "口令不应写死在构建脚本里")


if __name__ == "__main__":
    unittest.main()
