import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import desensitize  # noqa: E402


def hits(line):
    """返回该行所有命中（规则名, 命中片段）。"""
    found = []
    for rule in desensitize.RULES:
        for hit in rule.find(line):
            found.append((rule.name, hit))
    return found


class AllowListTest(unittest.TestCase):
    def test_模拟器固定NAT地址不告警(self):
        self.assertEqual([], hits("    inet 10.0.2.15/24 brd 10.0.2.255"))

    def test_回环地址不告警(self):
        self.assertEqual([], hits("127.0.0.1:5555  device"))

    def test_设备型号占位符不告警(self):
        self.assertEqual([], hits("model:<设备型号> product:<代号>"))

    def test_令牌占位符不告警(self):
        self.assertEqual([], hits('{"token":"<token>"}'))


class DetectTest(unittest.TestCase):
    # 本文件本身也会被扫描，所以敏感样例一律拼接构造，
    # 源码里不出现可被规则直接命中的完整字面量
    PRIVATE_IP = "192.168." + "1.77"
    BEGIN_KEY = "-----BEGIN " + "RSA PRIVATE KEY-----"

    def test_其他私网地址仍告警(self):
        names = [name for name, _ in hits(f"连到 {self.PRIVATE_IP} 的 7913 端口")]
        self.assertIn("私网 IP", names)

    def test_十六位十六进制疑似令牌告警(self):
        sample = "ab" * 8
        names = [name for name, _ in hits(f"token={sample}")]
        self.assertIn("疑似真实令牌（16 位十六进制）", names)

    def test_密钥库内容告警(self):
        names = [name for name, _ in hits(self.BEGIN_KEY)]
        self.assertIn("私钥", names)


class TokenLoggingTest(unittest.TestCase):
    """把令牌直接插进日志是本项目真实踩过的坑（orchestrator 启动横幅）。"""

    def test_f字符串打印令牌被拦(self):
        # 用 format 占位构造，源码里不出现完整模式（否则本文件自己就被 BLOCK）
        sample = 'log.info(f"[*] 令牌 → {{args.{v}}}")'.format(v="token")
        names = [name for name, _ in hits(sample)]
        self.assertIn("日志打印令牌", names)

    def test_print打印口令被拦(self):
        sample = 'print(f"password = {{cfg.{v}}}")'.format(v="password")
        names = [name for name, _ in hits(sample)]
        self.assertIn("日志打印令牌", names)

    def test_打码后放行(self):
        self.assertEqual([], hits('log.info("令牌 → %s", mask_token(args.token))'))

    def test_只打印文案不打印变量放行(self):
        self.assertEqual([], hits('log.warning("未设置 --token：本机之外都能调用")'))


class ScanTest(unittest.TestCase):
    def test_扫描结果携带级别与行号(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.md"), "w", encoding="utf-8") as handle:
                handle.write("第一行\n连到 " + DetectTest.PRIVATE_IP + "\n")
            counted, findings = desensitize.scan(tmp)
        self.assertEqual(1, counted)
        self.assertEqual(1, len(findings))
        self.assertEqual("WARN", findings[0]["level"])
        self.assertEqual(2, findings[0]["line"])


if __name__ == "__main__":
    unittest.main()
