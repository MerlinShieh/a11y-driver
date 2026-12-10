import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))

import hub  # noqa: E402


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
