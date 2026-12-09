import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "client"))

import runner  # noqa: E402


class FakeClient:
    """只实现 Case 用到的两个方法，避免依赖真实网络。"""

    def __init__(self, delay=0.0, label="fake"):
        self.delay = delay
        self.label = label
        self.calls = 0

    def screenshot(self, path):
        return path

    def ping(self):
        self.calls += 1
        time.sleep(self.delay)
        return {"ok": True, "device": self.label}


def case_ok(marker):
    def fn(case):
        with case.step("第一步"):
            time.sleep(marker.get("delay", 0))
        with case.step("第二步"):
            pass
    return fn


def case_fail(case):
    with case.step("会失败的步骤"):
        raise AssertionError("故意失败")


class RunMatrixTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="matrix-")

    def test_两台设备各跑两条用例(self):
        targets = {"dev-a": FakeClient(label="a"), "dev-b": FakeClient(label="b")}
        cases = [("登录", case_ok({})), ("退出", case_ok({}))]
        matrix = runner.run_matrix(cases, targets, shots_root=self.tmp, progress=lambda *_: None)

        self.assertEqual(["dev-a", "dev-b"], matrix.devices)
        self.assertEqual(["登录", "退出"], matrix.cases)
        self.assertEqual(4, len(matrix.cells["登录"]) + len(matrix.cells["退出"]))
        self.assertEqual(4, matrix.passed())
        self.assertEqual(0, matrix.failed())

    def test_结果带设备归属(self):
        targets = {"dev-a": FakeClient(), "dev-b": FakeClient()}
        matrix = runner.run_matrix([("用例", case_ok({}))], targets,
                                   shots_root=self.tmp, progress=lambda *_: None)
        self.assertEqual("dev-a", matrix.cells["用例"]["dev-a"].meta["device"])
        self.assertEqual("dev-b", matrix.cells["用例"]["dev-b"].meta["device"])

    def test_一台失败不影响另一台(self):
        targets = {"好设备": FakeClient(), "坏设备": FakeClient()}
        matrix = runner.run_matrix([("用例", case_fail)], targets,
                                   shots_root=self.tmp, progress=lambda *_: None)
        self.assertEqual("fail", matrix.status_of("用例", "好设备"))
        self.assertEqual("fail", matrix.status_of("用例", "坏设备"))
        self.assertEqual(2, matrix.failed())

    def test_只有一台失败时另一台仍通过(self):
        def only_b_bad(case):
            if case.c.marker == "bad":
                raise AssertionError("这台坏了")
            with case.step("正常步骤"):
                pass

        good, bad = FakeClient(), FakeClient()
        good.marker, bad.marker = "good", "bad"
        matrix = runner.run_matrix([("用例", only_b_bad)], {"好": good, "坏": bad},
                                   shots_root=self.tmp, progress=lambda *_: None)
        self.assertEqual("pass", matrix.status_of("用例", "好"))
        self.assertEqual("fail", matrix.status_of("用例", "坏"))

    def test_跨设备并行而不是串行(self):
        # 两台设备各跑 3 条用例，每条 0.2s：串行要 1.2s，并行应接近 0.6s
        targets = {"a": FakeClient(), "b": FakeClient()}
        cases = [(f"用例{i}", case_ok({"delay": 0.2})) for i in range(3)]
        started = time.time()
        matrix = runner.run_matrix(cases, targets, shots_root=self.tmp, progress=lambda *_: None)
        elapsed = time.time() - started
        self.assertEqual(6, matrix.passed())
        self.assertLess(elapsed, 1.0, f"疑似串行执行，耗时 {elapsed:.2f}s")

    def test_矩阵落盘为json与html(self):
        targets = {"dev-a": FakeClient()}
        matrix = runner.run_matrix([("用例", case_ok({}))], targets,
                                   shots_root=self.tmp, progress=lambda *_: None)
        out = tempfile.mkdtemp(prefix="out-")
        html_path, json_path = runner.save_matrix(matrix, out_dir=out)

        self.assertTrue(os.path.isfile(html_path))
        with open(json_path, encoding="utf-8") as handle:
            data = json.load(handle)
        self.assertEqual(["dev-a"], data["devices"])
        self.assertEqual(1, data["summary"]["passed"])
        self.assertEqual("pass", data["cells"]["用例"]["dev-a"]["status"])

        with open(html_path, encoding="utf-8") as handle:
            html = handle.read()
        self.assertIn("dev-a", html)
        self.assertIn("用例", html)

    def test_html对失败给出错误摘要(self):
        matrix = runner.run_matrix([("用例", case_fail)], {"dev-x": FakeClient()},
                                   shots_root=self.tmp, progress=lambda *_: None)
        html = runner.render_matrix(matrix)
        self.assertIn("故意失败", html)
        self.assertIn("bad", html)


class StatusTest(unittest.TestCase):
    def test_缺失单元格返回missing(self):
        matrix = runner.MatrixResult(devices=["a", "b"], cases=["x"])
        self.assertEqual("missing", matrix.status_of("x", "a"))

    def test_汇总计数(self):
        matrix = runner.MatrixResult(devices=["a"], cases=["x"])
        matrix.cells["x"] = {"a": runner.CaseResult(name="x", status="pass")}
        self.assertEqual(1, matrix.passed())
        self.assertEqual(0, matrix.failed())


if __name__ == "__main__":
    unittest.main()
