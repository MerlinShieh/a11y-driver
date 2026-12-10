import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))

import hub  # noqa: E402

NL = b"\n"  # 反连通道按行分帧


def make_link(install_id, model, port=6000):
    """不建真实连接：注册表逻辑只用到 addr / device。"""
    link = hub.Link(None, ("127.0.0.1", port))
    link.device = {"install_id": install_id, "model": model, "sdk": 35}
    return link


class RegistryTest(unittest.TestCase):
    def setUp(self):
        with hub.REGISTRY_LOCK:
            hub.DEVICES.clear()

    def test_登记后能在快照里看到(self):
        link = make_link("a" * 32, "MODEL-A")
        hub.register(link)
        self.assertEqual(1, len(hub.snapshot()))
        self.assertEqual("a" * 32, hub.snapshot()[0]["key"])

    def test_同键重复接入顶掉旧连接(self):
        first = make_link("a" * 32, "MODEL-A", 6000)
        second = make_link("a" * 32, "MODEL-A", 6001)
        hub.register(first)
        previous = hub.register(second)
        self.assertIs(first, previous)
        self.assertEqual(1, len(hub.snapshot()))
        self.assertEqual("127.0.0.1:6001", hub.snapshot()[0]["addr"])

    def test_注销后从快照消失(self):
        link = make_link("b" * 32, "MODEL-B")
        hub.register(link)
        hub.unregister(link)
        self.assertEqual([], hub.snapshot())

    def test_老引擎用地址兜底当键(self):
        link = hub.Link(None, ("127.0.0.1", 6100))
        link.device = {"model": "OLD"}
        hub.register(link)
        self.assertEqual("addr:127.0.0.1:6100", hub.snapshot()[0]["key"])

    def test_公开展示带上地址与键(self):
        link = make_link("c" * 32, "MODEL-C", 6200)
        hub.register(link)
        view = hub.snapshot()[0]
        self.assertEqual("127.0.0.1:6200", view["addr"])
        self.assertEqual("MODEL-C", view["model"])


class ResolveTest(unittest.TestCase):
    def setUp(self):
        with hub.REGISTRY_LOCK:
            hub.DEVICES.clear()

    def test_没有设备时报离线(self):
        link, error = hub.resolve(None)
        self.assertIsNone(link)
        self.assertEqual("DEVICE_OFFLINE", error["error"])

    def test_只有一台时默认用它(self):
        link = make_link("d" * 32, "MODEL-D")
        hub.register(link)
        found, error = hub.resolve(None)
        self.assertIs(link, found)
        self.assertIsNone(error)

    def test_多台且未指定时报歧义并列出候选(self):
        hub.register(make_link("e" * 32, "MODEL-E", 6300))
        hub.register(make_link("f" * 32, "MODEL-F", 6301))
        found, error = hub.resolve(None)
        self.assertIsNone(found)
        self.assertEqual("DEVICE_AMBIGUOUS", error["error"])
        self.assertEqual(2, len(error["online"]))

    def test_用install_id精确指定(self):
        first = make_link("1" * 32, "MODEL-1", 6400)
        second = make_link("2" * 32, "MODEL-2", 6401)
        hub.register(first)
        hub.register(second)
        found, error = hub.resolve("2" * 32)
        self.assertIs(second, found)
        self.assertIsNone(error)

    def test_用地址精确指定(self):
        first = make_link("3" * 32, "MODEL-3", 6500)
        second = make_link("4" * 32, "MODEL-4", 6501)
        hub.register(first)
        hub.register(second)
        found, _ = hub.resolve("127.0.0.1:6501")
        self.assertIs(second, found)

    def test_用型号指定(self):
        first = make_link("5" * 32, "PHONE-X", 6600)
        second = make_link("6" * 32, "PHONE-Y", 6601)
        hub.register(first)
        hub.register(second)
        found, _ = hub.resolve("PHONE-Y")
        self.assertIs(second, found)

    def test_指定不存在时不猜(self):
        hub.register(make_link("7" * 32, "MODEL-7", 6700))
        found, error = hub.resolve("不存在的设备")
        self.assertIsNone(found)
        self.assertEqual("DEVICE_NOT_FOUND", error["error"])
        self.assertEqual(1, len(error["online"]))

    def test_同型号两台设备报歧义而不是取第一台(self):
        # 复查报告 F6：型号不是唯一标识，设备农场里同型号很常见
        hub.register(make_link("a1" * 16, "MODEL-SAME", 6750))
        hub.register(make_link("b2" * 16, "MODEL-SAME", 6751))
        found, error = hub.resolve("MODEL-SAME")
        self.assertIsNone(found)
        self.assertEqual("DEVICE_AMBIGUOUS", error["error"])
        self.assertEqual(2, len(error["matched"]))
        self.assertIn("install_id", error["hint"])

    def test_同型号时用地址仍能精确命中(self):
        first = make_link("c3" * 16, "MODEL-SAME", 6760)
        second = make_link("d4" * 16, "MODEL-SAME", 6761)
        hub.register(first)
        hub.register(second)
        found, error = hub.resolve("127.0.0.1:6761")
        self.assertIs(second, found)
        self.assertIsNone(error)


class LineGuardTest(unittest.TestCase):
    """反连通道的防护上限（复查报告 S4）。"""

    def setUp(self):
        import socket as _socket
        self.left, self.right = _socket.socketpair()

    def tearDown(self):
        hub.MAX_LINE_BYTES = 64 * 1024  # 还原，别影响同进程里的其它用例
        for sock in (self.left, self.right):
            try:
                sock.close()
            except OSError:
                pass

    def test_超长单行被拒绝(self):
        hub.MAX_LINE_BYTES = 1024  # 别真发 64 KB
        link = hub.Link(self.left, ("127.0.0.1", 7000))
        self.right.sendall(b"x" * 2048)
        with self.assertRaises(ConnectionError):
            link._readline(2.0)

    def test_正常行照常返回(self):
        link = hub.Link(self.left, ("127.0.0.1", 7001))
        self.right.sendall('{"token": "t"}\n'.encode())
        self.assertEqual('{"token": "t"}', link._readline(2.0))

    def test_握手名额有上限(self):
        self.assertGreaterEqual(hub.MAX_HANDSHAKES, 1)
        self.assertLessEqual(hub.MAX_HANDSHAKES, 64)

    def test_认证后的大响应必须能读出来(self):
        """二次复核 R1：64 KB 上限曾被误用到所有响应，反连模式下截图直接不可用。

        发送必须放到后台线程：Linux 的 socketpair 缓冲区只有 ~200 KB，
        同步 `sendall` 300 KB 会在写满时阻塞，而读端还没开始读 —— 两边互等，
        在 CI 上表现为整条流水线挂死（本地 Windows 缓冲区更大，一直没暴露）。
        """
        import json as _json
        import threading

        link = hub.Link(self.left, ("127.0.0.1", 7002))
        payload = _json.dumps({"id": "1", "ok": True, "base64": "A" * (300 * 1024)})
        sender = threading.Thread(
            target=self.right.sendall, args=(payload.encode() + NL,), daemon=True)
        sender.start()
        line = link._readline(5.0, hub.MAX_RESPONSE_BYTES)
        sender.join(5.0)
        self.assertGreater(len(line), 64 * 1024)
        self.assertEqual(300 * 1024, len(_json.loads(line)["base64"]))

    def test_响应上限必须远大于握手上限(self):
        self.assertGreater(hub.MAX_RESPONSE_BYTES, hub.MAX_LINE_BYTES)
        self.assertGreaterEqual(hub.MAX_RESPONSE_BYTES, 1024 * 1024)

    def test_握手仍按64KB卡住(self):
        """放开响应上限不能顺手把握手的防护也放开。"""
        import threading

        link = hub.Link(self.left, ("127.0.0.1", 7003))
        # 同样异步发送：换个平台缓冲区可能比 80 KB 小
        sender = threading.Thread(
            target=self.right.sendall, args=(b"x" * (80 * 1024),), daemon=True)
        sender.start()
        with self.assertRaises(ConnectionError):
            link._readline(2.0)
        sender.join(2.0)


class LargeResponseTest(unittest.TestCase):
    """二次复核 R1 的端到端回归：反连通道必须能收下 MB 级的正常响应。

    这里跑的是真实的 `Link` + 读线程 + 响应分发，不只是 `_readline` 本身：
    R1 当时的表现就是读线程抛 `ConnectionError` 把连接关掉，调用方只能拿到
    一句"单行消息超过 65536 字节"。
    """

    def setUp(self):
        import socket as _socket
        self.left, self.right = _socket.socketpair()
        self.link = hub.Link(self.left, ("127.0.0.1", 7100))
        self.link.device = {"install_id": "e" * 32, "model": "MODEL-E", "sdk": 35}
        self.link.start_reader()

    def tearDown(self):
        self.link.closed = True
        for sock in (self.left, self.right):
            try:
                sock.close()
            except OSError:
                pass

    def test_反连通道能收下一点五MB的截图响应(self):
        import json as _json
        import threading

        blob = "A" * (1500 * 1024)

        def peer():
            reader = self.right.makefile("rb")
            request = _json.loads(reader.readline().decode())
            self.right.sendall(_json.dumps(
                {"id": request["id"], "ok": True, "base64": blob}).encode() + NL)

        threading.Thread(target=peer, daemon=True).start()
        result = self.link.call("screenshot", {"format": "png"}, timeout=10.0)
        self.assertTrue(result.get("ok"))
        self.assertEqual(len(blob), len(result["base64"]))
        self.assertFalse(self.link.closed, "大响应不该把连接掐掉")

    def test_大响应之后连接还能继续用(self):
        import json as _json
        import threading

        def peer():
            reader = self.right.makefile("rb")
            for _ in range(2):
                request = _json.loads(reader.readline().decode())
                body = {"id": request["id"], "ok": True, "data": request["cmd"]}
                if request["cmd"] == "hierarchy":
                    body["tree"] = "节点" * (200 * 1024)  # 约 1.2 MB 的大节点树
                self.right.sendall(_json.dumps(body).encode() + NL)

        threading.Thread(target=peer, daemon=True).start()
        big = self.link.call("hierarchy", timeout=10.0)
        self.assertTrue(big.get("ok"))
        small = self.link.call("ping", timeout=10.0)
        self.assertEqual("ping", small["data"])


class CallTimeoutTest(unittest.TestCase):
    """二次复核 R6：hub 等 60s、引擎能跑 300s，调用方会先超时而引擎还在跑。"""

    def test_带timeoutMs时按它加余量(self):
        self.assertEqual(25.0, hub.call_timeout("wait", {"timeoutMs": 20000}))

    def test_超长timeoutMs被夹到引擎上限之上(self):
        self.assertEqual(hub.ENGINE_MAX_TIMEOUT_S + 10.0,
                         hub.call_timeout("wait", {"timeoutMs": 600000}))

    def test_不传timeoutMs时慢命令与快命令分开(self):
        self.assertEqual(60.0, hub.call_timeout("shell", {}))
        self.assertEqual(25.0, hub.call_timeout("ping", {}))

    def test_坏值不会把超时算崩(self):
        # 坏值按"没传"处理：慢命令回落到 60s，快命令 25s
        self.assertEqual(60.0, hub.call_timeout("wait", {"timeoutMs": "abc"}))
        self.assertEqual(60.0, hub.call_timeout("wait", None))
        self.assertEqual(25.0, hub.call_timeout("ping", {"timeoutMs": None}))

    def test_hub超时上限不低于引擎上限(self):
        self.assertGreaterEqual(hub.ENGINE_MAX_TIMEOUT_S, 300.0)


class EventTest(unittest.TestCase):
    def setUp(self):
        with hub.REGISTRY_LOCK:
            hub.DEVICES.clear()

    def test_上下线会发事件(self):
        link = make_link("8" * 32, "MODEL-8", 6800)
        hub.register(link)
        hub.unregister(link)
        types = [item["event"].get("type") for item in hub.EVENTS.recent(20)]
        self.assertIn("device.online", types)
        self.assertIn("device.offline", types)

    def test_未登记连接断开不会刷offline事件(self):
        """二次复核 R2：未认证的伪造握手不该污染事件流。"""
        ghost = make_link("7" * 32, "MODEL-7", 6700)
        before = len(hub.EVENTS.recent(200))
        hub.unregister(ghost)  # 从未 register
        after = hub.EVENTS.recent(200)
        self.assertEqual(before, len(after))
        self.assertFalse(any(item["event"].get("device", {}).get("install_id") == "7" * 32
                             for item in after))

    def test_事件带install_id(self):
        link = make_link("9" * 32, "MODEL-9", 6900)
        hub.register(link)
        recent = hub.EVENTS.recent(5)
        self.assertEqual("9" * 32, recent[-1]["device"]["install_id"])


class WriteCommandTest(unittest.TestCase):
    def test_界面类命令都在串行集合里(self):
        for cmd in ("click", "longclick", "input", "swipe", "gesture", "drag",
                    "pinch", "scroll", "global", "app.start"):
            self.assertIn(cmd, hub.WRITE_COMMANDS, cmd)

    def test_只读命令不在串行集合里(self):
        for cmd in ("ping", "hierarchy", "find", "findall", "screenshot", "device"):
            self.assertNotIn(cmd, hub.WRITE_COMMANDS, cmd)


if __name__ == "__main__":
    unittest.main()
