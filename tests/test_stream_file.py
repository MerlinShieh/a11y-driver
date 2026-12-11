"""流式 logcat 与文件传输（PC 侧编排器，只走 ADB）。

这两组接口是新加的，风险集中在三处，所以测试也围着这三处写：

1. **参数会拼进设备侧命令**。`format`/`tag`/`filter`/`path` 写错时，最坏的结果不是
   报错，而是被 logcat / shell 当成另一个选项执行。所以非法值必须 400，而不是
   「静默按默认值跑」。
2. **流必须能停下来**。客户端断开后如果 adb 子进程还活着，设备会一直空转；
   `durationMs` / `maxLines` 也必须真的生效。
3. **长度必须对得上**。下载按 `Content-Length` 收，命令必须用 `head -c` 封顶，
   否则文件在传输中变大就会把下一个响应顶掉。

HTTP 层的测试用假的 adb 子进程，不依赖真设备。
"""

import collections
import hashlib
import io
import json
import os
import socket
import sys
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "server"))

import orchestrator  # noqa: E402


# ------------------------------------------------------------------ 纯函数


class SseFrameTest(unittest.TestCase):
    def test_单行(self):
        self.assertEqual(b"event: line\ndata: hello\n\n",
                         orchestrator.sse_frame("line", "hello"))

    def test_多行必须拆成多个data行(self):
        # 一条多行日志如果只写一个 data:，客户端会把后半段当成下一个事件
        frame = orchestrator.sse_frame("line", "a\nb")
        self.assertEqual(b"event: line\ndata: a\ndata: b\n\n", frame)

    def test_空data也要有事件名(self):
        self.assertEqual(b"event: end\ndata: \n\n", orchestrator.sse_frame("end", ""))


class StreamParamsTest(unittest.TestCase):
    def test_默认值(self):
        params = orchestrator.parse_stream_params("")
        self.assertEqual("threadtime", params["format"])
        self.assertEqual("", params["buffer"])
        self.assertEqual(0, params["lines"])
        self.assertEqual(0, params["maxLines"])
        self.assertEqual(0, params["durationMs"])

    def test_正常参数(self):
        params = orchestrator.parse_stream_params(
            "format=brief&buffer=main,crash&tag=MyTag&level=w&filter=boom"
            "&lines=50&maxLines=10&durationMs=3000")
        self.assertEqual("brief", params["format"])
        self.assertEqual("main,crash", params["buffer"])
        self.assertEqual("MyTag", params["tag"])
        self.assertEqual("W", params["level"], "level 要归一成大写")
        self.assertEqual("boom", params["filter"])
        self.assertEqual(50, params["lines"])
        self.assertEqual(10, params["maxLines"])
        self.assertEqual(3000, params["durationMs"])

    def test_非法值一律报错而不是回落默认(self):
        for query in ("format=nope", "buffer=main,nope", "level=X", "tag=bad tag",
                      "tag=has:colon", "filter=-d", "lines=abc", "lines=-1",
                      "maxLines=99999999999", "durationMs=1.5"):
            with self.subTest(query=query):
                with self.assertRaises(ValueError):
                    orchestrator.parse_stream_params(query)

    def test_过滤串过长被拒(self):
        with self.assertRaises(ValueError):
            orchestrator.parse_stream_params("filter=" + "x" * 513)


class LogcatArgsTest(unittest.TestCase):
    def test_轮询必须带_d(self):
        # 实测：logcat 输出是块缓冲的，只有带 -d 打完退出才会把 stdio 刷出来
        args = orchestrator.logcat_poll_args(orchestrator.parse_stream_params("lines=50"))
        self.assertEqual("logcat", args[0])
        self.assertIn("-d", args)
        self.assertNotIn("-t", args, "-t 隐含成一次性快照，轮询要的是增量")

    def test_backlog必须带_d和_t(self):
        args = orchestrator.logcat_backlog_args(orchestrator.parse_stream_params("lines=50"))
        self.assertIn("-d", args)
        self.assertEqual(["50"], [a for a in args if a == "50"])
        self.assertLess(args.index("-d"), args.index("-t"))

    def test_tag拼成filterspec(self):
        args = orchestrator.logcat_poll_args(
            orchestrator.parse_stream_params("tag=MyTag&level=e"))
        self.assertIn("MyTag:E", args)

    def test_tag没给level时默认V(self):
        args = orchestrator.logcat_poll_args(orchestrator.parse_stream_params("tag=MyTag"))
        self.assertIn("MyTag:V", args)

    def test_给了tag就静音其它tag(self):
        # 只给一个 tag 设级别时，其它 tag 默认仍是 V，不加 *:S 就是全量刷屏
        args = orchestrator.logcat_poll_args(orchestrator.parse_stream_params("tag=MyTag"))
        self.assertIn("*:S", args)
        self.assertLess(args.index("MyTag:V"), args.index("*:S"))

    def test_没给tag时不该静音(self):
        args = orchestrator.logcat_poll_args(orchestrator.parse_stream_params("lines=5"))
        self.assertNotIn("*:S", args)

    def test_backlog同样静音其它tag(self):
        args = orchestrator.logcat_backlog_args(
            orchestrator.parse_stream_params("lines=5&tag=MyTag&level=w"))
        self.assertIn("MyTag:W", args)
        self.assertIn("*:S", args)

    def test_backlog带过滤时取满尾部再截断(self):
        # `-t N` 是「先取尾部 N 行再过滤」，过滤一收紧就取不到东西
        # （实测 `-t 3`/`-t 500` 配 `ActivityManager:I *:S` 都是 0 行，缓冲里却有 282 行）。
        params = orchestrator.parse_stream_params("lines=5&tag=MyTag")
        self.assertEqual(orchestrator.MAX_BACKLOG_LINES,
                         orchestrator.logcat_backlog_count(params))
        self.assertIn(str(orchestrator.MAX_BACKLOG_LINES),
                      orchestrator.logcat_backlog_args(params))

    def test_backlog用filter时同样取满(self):
        params = orchestrator.parse_stream_params("lines=3&filter=boom")
        self.assertEqual(orchestrator.MAX_BACKLOG_LINES,
                         orchestrator.logcat_backlog_count(params))

    def test_backlog没过滤时按原样取(self):
        params = orchestrator.parse_stream_params("lines=50")
        self.assertEqual(50, orchestrator.logcat_backlog_count(params))
        self.assertEqual(["50"], [a for a in orchestrator.logcat_backlog_args(params) if a == "50"])

    def test_轮询带游标时用_T挡住历史(self):
        args = orchestrator.logcat_poll_args(
            orchestrator.parse_stream_params("tag=MyTag"), "12-11 11:09:39.000")
        self.assertEqual(["logcat", "-d", "-T", "12-11 11:09:39.000"], args[:4])
        self.assertNotIn("-t", args)

    def test_没给游标时不带_T(self):
        args = orchestrator.logcat_poll_args(orchestrator.parse_stream_params(""))
        self.assertNotIn("-T", args)


def _row(stamp: str, text: str) -> str:
    """一行 threadtime 日志（游标去重只看开头的时间戳）。"""
    return f"{stamp} 100 100 I MyTag: {text}"


class LogcatNewLinesTest(unittest.TestCase):
    """轮询去重：`-T` 在游标那一刻含不含不可靠，靠「记住已发过的行」兜住。"""

    def test_游标推进到最后一行的时间戳(self):
        rows = [_row("12-11 11:09:40.100", "a"), _row("12-11 11:09:40.200", "b")]
        fresh, cursor, seen = orchestrator.logcat_new_lines(
            rows, "12-11 11:09:39.000", collections.Counter())
        self.assertEqual(rows, fresh)
        self.assertEqual("12-11 11:09:40.200", cursor)
        self.assertEqual({rows[1]: 1}, dict(seen), "只记住新游标那一刻发过的行")

    def test_游标那一刻重复的行不再发(self):
        row_a = _row("12-11 11:09:40.100", "a")
        row_b = _row("12-11 11:09:40.100", "b")
        fresh, cursor, seen = orchestrator.logcat_new_lines(
            [row_a], "12-11 11:09:39.000", collections.Counter())
        self.assertEqual([row_a], fresh)
        fresh, cursor, seen = orchestrator.logcat_new_lines([row_a, row_b], cursor, seen)
        self.assertEqual([row_b], fresh, "同一毫秒里新写的行要照发，重复的扣掉")
        self.assertEqual("12-11 11:09:40.100", cursor)
        self.assertEqual({row_a: 1, row_b: 1}, dict(seen))
        # `-T` 含边界：第三次轮询还会把这两行再吐一遍，必须一条都不重发
        fresh, cursor, seen = orchestrator.logcat_new_lines([row_a, row_b], cursor, seen)
        self.assertEqual([], fresh)
        self.assertEqual({row_a: 1, row_b: 1}, dict(seen))

    def test_同一毫秒里内容相同的行按次数扣(self):
        row = _row("12-11 11:09:40.100", "same")
        seen = collections.Counter({row: 2})
        fresh, cursor, seen = orchestrator.logcat_new_lines([row, row, row],
                                                           "12-11 11:09:40.100", seen)
        self.assertEqual([row], fresh, "发过两次就只扣两次，第三条是新行")
        self.assertEqual({row: 3}, dict(seen), "已发过的次数要累计，不能被抵消掉")

    def test_时间戳更早的行照发但游标不后退(self):
        old = _row("12-11 11:09:40.100", "old")
        new = _row("12-11 11:09:40.300", "new")
        fresh, cursor, _ = orchestrator.logcat_new_lines(
            [old, new], "12-11 11:09:40.200", collections.Counter())
        self.assertEqual([old, new], fresh, "宁可重复也不丢行")
        self.assertEqual("12-11 11:09:40.300", cursor)

    def test_没有时间戳的行照发且不动游标(self):
        fresh, cursor, seen = orchestrator.logcat_new_lines(
            ["garbage line"], "12-11 11:09:40.100", collections.Counter())
        self.assertEqual(["garbage line"], fresh)
        self.assertEqual("12-11 11:09:40.100", cursor)
        self.assertEqual({}, dict(seen))

    def test_游标为空时全部当新行(self):
        rows = [_row("12-11 11:09:40.100", "a"), _row("12-11 11:09:40.200", "b")]
        fresh, cursor, _ = orchestrator.logcat_new_lines(rows, "", collections.Counter())
        self.assertEqual(rows, fresh)
        self.assertEqual("12-11 11:09:40.200", cursor)


class LogcatCursorFromDumpTest(unittest.TestCase):
    def setUp(self):
        self._saved = orchestrator.adb

    def tearDown(self):
        orchestrator.adb = self._saved

    def test_取最后一行的时间戳且不带_T(self):
        seen = []

        def fake(*args, **kwargs):
            seen.append(args)
            return 0, ("12-11 11:09:40.100 1 1 I T: a\n"
                       "12-11 11:09:40.200 1 1 I T: b\n"), ""

        orchestrator.adb = fake
        params = orchestrator.parse_stream_params("tag=MyTag")
        self.assertEqual("12-11 11:09:40.200", orchestrator.logcat_cursor_from_dump(params))
        self.assertNotIn("-T", seen[0], "定游标要整缓冲，不能带 -T")
        self.assertIn("-d", seen[0])

    def test_失败或没有时间戳时返回空串(self):
        params = orchestrator.parse_stream_params("")
        for code, out in ((1, "12-11 11:09:40.100 1 1 I T: a"), (0, ""), (0, "garbage")):
            with self.subTest(code=code, out=out):
                orchestrator.adb = lambda *a, **k: (code, out, "")
                self.assertEqual("", orchestrator.logcat_cursor_from_dump(params))


class DeviceNowTest(unittest.TestCase):
    def setUp(self):
        self._saved = orchestrator.adb

    def tearDown(self):
        orchestrator.adb = self._saved

    def test_取到设备时间(self):
        seen = []

        def fake(*args, **kwargs):
            seen.append(args)
            return 0, "12-11 11:09:39.000\n", ""

        orchestrator.adb = fake
        self.assertEqual("12-11 11:09:39.000", orchestrator.device_now())
        # 格式串带空格，必须整体加引号交给设备 shell，否则 toybox 报「Max 1 argument」
        self.assertEqual(("shell", "date '+%m-%d %H:%M:%S.000'"), seen[0])

    def test_取不到就返回空串而不是假时间(self):
        for code, out in ((1, "12-11 11:09:39.000"), (0, ""), (0, "date: bad"),
                          (0, "12-11 11:09:39.000\n12-11 11:09:40.000"), (-1, "")):
            with self.subTest(code=code, out=out):
                orchestrator.adb = lambda *a, **k: (code, out, "")
                self.assertEqual("", orchestrator.device_now())


class FileParamsTest(unittest.TestCase):
    def test_必须给path(self):
        with self.assertRaises(ValueError):
            orchestrator.parse_file_params("")

    def test_路径不能含换行或NUL(self):
        for path in ("/sdcard/a\nb", "/sdcard/a\rb", "/sdcard/a\x00b"):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    orchestrator.parse_file_params("path=" + path)

    def test_路径过长(self):
        with self.assertRaises(ValueError):
            orchestrator.parse_file_params("path=/" + "a" * orchestrator.MAX_PATH_LEN)

    def test_mode必须是八进制(self):
        self.assertEqual("644", orchestrator.parse_file_params("path=/x&mode=644")["mode"])
        self.assertEqual("0755", orchestrator.parse_file_params("path=/x&mode=0755")["mode"])
        for bad in ("9", "rwxr-xr-x", "77777", "-1"):
            with self.subTest(mode=bad):
                with self.assertRaises(ValueError):
                    orchestrator.parse_file_params(f"path=/x&mode={bad}")

    def test_开关参数(self):
        params = orchestrator.parse_file_params("path=/x&verify=1&hash=true")
        self.assertTrue(params["verify"])
        self.assertTrue(params["hash"])
        params = orchestrator.parse_file_params("path=/x")
        self.assertFalse(params["verify"])
        self.assertFalse(params["hash"])

    def test_offset与length必须是非负整数(self):
        params = orchestrator.parse_file_params("path=/x&offset=10&length=20")
        self.assertEqual(10, params["offset"])
        self.assertEqual(20, params["length"])
        for query in ("path=/x&offset=-1", "path=/x&length=abc"):
            with self.subTest(query=query):
                with self.assertRaises(ValueError):
                    orchestrator.parse_file_params(query)

    def test_offset上限不能拿上传上限来卡(self):
        # 下载的 offset 合法地可以超过单次上传上限；早先用 MAX_UPLOAD_BYTES 卡它，
        # 「offset 比文件大」就被误报成 400 而不是 416。
        big = orchestrator.MAX_UPLOAD_BYTES + 1
        self.assertEqual(big, orchestrator.parse_file_params(f"path=/x&offset={big}")["offset"])
        with self.assertRaises(ValueError):
            orchestrator.parse_file_params(
                f"path=/x&offset={orchestrator.MAX_FILE_OFFSET + 1}")

    def test_续传前缀摘要可选且归一化为小写(self):
        self.assertEqual("", orchestrator.parse_file_params("path=/x")["prefix"])
        params = orchestrator.parse_file_params(
            "path=/x&offset=5&prefixSha256=" + "A" * 64)
        self.assertEqual("a" * 64, params["prefix"])


class QuoteRemoteTest(unittest.TestCase):
    def test_普通路径不变(self):
        self.assertEqual("/sdcard/Download/a.bin", orchestrator.quote_remote("/sdcard/Download/a.bin"))

    def test_注入尝试被引号包住(self):
        quoted = orchestrator.quote_remote("/sdcard/a; rm -rf /sdcard")
        self.assertIn("'", quoted)
        self.assertTrue(quoted.startswith("'") or quoted.startswith('"'))

    def test_命令替换不会生效(self):
        quoted = orchestrator.quote_remote("/sdcard/$(id)")
        self.assertIn("'", quoted)


class AppendCommandTest(unittest.TestCase):
    """续传命令。回归点：不能把二进制喂给 adb 的 stdin（Windows 上 0x1A 会被当 EOF）。"""

    def test_先截断再追加分块(self):
        cmd = orchestrator.append_command("/sdcard/a.bin", "/data/local/tmp/p.part", 5)
        self.assertIn("truncate -s 5", cmd)
        self.assertIn("cat /data/local/tmp/p.part >> /sdcard/a.bin", cmd)
        self.assertLess(cmd.index("truncate"), cmd.index("cat "), "truncate 必须在前")

    def test_路径被引号化(self):
        cmd = orchestrator.append_command("/sdcard/a b; rm -rf /", "/tmp/x y.part", 1)
        self.assertIn("'/sdcard/a b; rm -rf /'", cmd)
        self.assertIn("'/tmp/x y.part'", cmd)

    def test_分块路径唯一且在可写目录(self):
        first = orchestrator.remote_part_path()
        second = orchestrator.remote_part_path()
        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith("/data/local/tmp/"))
        self.assertTrue(first.endswith(".part"))


class PullCommandTest(unittest.TestCase):
    def test_整文件也要用head封顶(self):
        # 裸 cat 在文件变大时会多发字节，客户端会把多出来的当成下一个响应
        cmd = orchestrator.pull_range_command("/x", 0, 100, 100)
        self.assertIn("head -c 100", cmd)
        self.assertNotIn("cat ", cmd)

    def test_片段走tail加head(self):
        cmd = orchestrator.pull_range_command("/x", 10, 5, 100)
        self.assertIn("tail -c +11", cmd)
        self.assertIn("head -c 5", cmd)

    def test_路径被引号化(self):
        cmd = orchestrator.pull_range_command("/sdcard/a; id", 0, 1, 1)
        self.assertIn("'", cmd)


class StatRemoteTest(unittest.TestCase):
    def setUp(self):
        self._adb = orchestrator.adb

    def tearDown(self):
        orchestrator.adb = self._adb

    def test_正常解析(self):
        orchestrator.adb = lambda *a, **k: (0, "4096|777|directory|1796955356\n", "")
        info = orchestrator.stat_remote("/sdcard/Download")
        self.assertTrue(info["exists"])
        self.assertEqual(4096, info["size"])
        self.assertEqual("777", info["mode"])
        self.assertEqual("directory", info["type"])
        self.assertEqual(1796955356, info["mtime"])

    def test_不存在时exists为false并带上原因(self):
        orchestrator.adb = lambda *a, **k: (1, "", "stat: '/x': No such file or directory\n")
        info = orchestrator.stat_remote("/x")
        self.assertFalse(info["exists"])
        self.assertEqual(0, info["size"])
        self.assertIn("No such file", info["error"])

    def test_输出无法解析时不抛异常(self):
        orchestrator.adb = lambda *a, **k: (0, "garbage", "")
        info = orchestrator.stat_remote("/x")
        self.assertFalse(info["exists"])
        self.assertTrue(info["error"], "解析不了也要给出原因，不能是空串")

    def test_分隔符够但数字坏了也归为不存在(self):
        orchestrator.adb = lambda *a, **k: (0, "abc|644|file|1", "")
        info = orchestrator.stat_remote("/x")
        self.assertFalse(info["exists"])
        self.assertIn("无法解析", info["error"])


class TerminateTest(unittest.TestCase):
    def test_真的把子进程杀掉(self):
        import subprocess
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                stdout=subprocess.PIPE)
        orchestrator.terminate(proc)
        self.assertIsNotNone(proc.poll(), "子进程必须已经退出")
        self.assertTrue(proc.stdout.closed)

    def test_传None不炸(self):
        orchestrator.terminate(None)


# ------------------------------------------------------------------ HTTP 层


class _FakeProc:
    """假的 adb 子进程：stdout 是一段固定内容，stdin 记录写进来的字节。"""

    def __init__(self, stdout_bytes: bytes = b"", blocking: bool = False):
        self.stdin = _CaptureStdin()
        self._closed = threading.Event()
        if blocking:
            self.stdout = _BlockingStdout(self._closed)
        else:
            self.stdout = io.BytesIO(stdout_bytes)
        self.returncode = None

    def kill(self):
        self.returncode = -9
        self._closed.set()

    def wait(self, timeout=None):
        return self.returncode or 0


class _CaptureStdin(io.BytesIO):
    def close(self):
        self.value = self.getvalue()
        super().close()


class _BlockingStdout:
    """一直阻塞的 stdout：模拟「设备安静，没有新日志」。"""

    def __init__(self, closed: threading.Event):
        self._closed = closed

    def __iter__(self):
        return self

    def __next__(self):
        if self._closed.wait(timeout=30):
            raise StopIteration
        raise StopIteration

    def close(self):
        self._closed.set()


class _ServerCase(unittest.TestCase):
    token = "unit-test-token"

    def setUp(self):
        self._saved = {
            name: getattr(orchestrator, name)
            for name in ("adb", "adb_popen", "adb_push", "stat_remote", "remote_sha256",
                         "MAX_UPLOAD_BYTES", "SSE_HEARTBEAT_S", "LOGCAT_POLL_INTERVAL_S")
        }
        self._config = (orchestrator.Config.token, orchestrator.Config.adb_enabled,
                        orchestrator.Config.serial)
        orchestrator.Config.token = self.token
        orchestrator.Config.adb_enabled = True
        orchestrator.Config.serial = ""

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), orchestrator.make_handler())
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        for name, value in self._saved.items():
            setattr(orchestrator, name, value)
        (orchestrator.Config.token, orchestrator.Config.adb_enabled,
         orchestrator.Config.serial) = self._config

    def request(self, method: str, path: str, body=None, headers=None, token=True):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=15)
        head = {"X-Auth-Token": self.token} if token else {}
        head.update(headers or {})
        conn.request(method, path, body=body, headers=head)
        resp = conn.getresponse()
        data = resp.read()
        lowered = {k.lower(): v for k, v in resp.getheaders()}
        status = resp.status
        conn.close()
        return status, lowered, data

    def json_request(self, method: str, path: str, body=None, **kw):
        status, headers, data = self.request(method, path, body=body, **kw)
        return status, json.loads(data.decode("utf-8"))


class AuthTest(_ServerCase):
    def test_没令牌一律401(self):
        status, payload = self.json_request("GET", "/v1/logcat/stream", token=False)
        self.assertEqual(401, status)
        self.assertEqual("UNAUTHORIZED", payload["error"])

    def test_方法不对回405(self):
        status, payload = self.json_request("POST", "/v1/logcat/stream")
        self.assertEqual(405, status)
        self.assertEqual("GET", payload["allow"])
        status, payload = self.json_request("GET", "/v1/file/push?path=/x")
        self.assertEqual(405, status)
        self.assertEqual("POST", payload["allow"])


class LogcatStreamTest(_ServerCase):
    def _events(self, raw: bytes) -> list[tuple[str, str]]:
        events = []
        for block in raw.decode("utf-8").split("\n\n"):
            if not block.strip() or block.startswith(":"):
                continue
            name = ""
            data_lines = []
            for line in block.split("\n"):
                if line.startswith("event: "):
                    name = line[len("event: "):]
                elif line.startswith("data: "):
                    data_lines.append(line[len("data: "):])
            events.append((name, "\n".join(data_lines)))
        return events

    def _fake_adb(self, backlog: str = "", batches=(), device_time="12-11 11:09:39.000",
                  poll_fail_at=None):
        """假的 adb：backlog 一次性给，轮询按 batches 依次给，吐完就是「设备安静」。

        `device_time=None` 表示 `date` 失败（用来测取不到设备时间的兜底）。
        返回记录下来的所有调用，断言里按它检查命令行长什么样。
        """
        calls: list[tuple] = []
        state = {"i": 0}

        def fake(*args, **kwargs):
            calls.append(args)
            if args and args[0] == "shell":
                if device_time is None:
                    return 1, "", "date: bad\n"
                return 0, device_time + "\n", ""
            if "-t" in args:
                return 0, backlog, ""
            index = state["i"]
            state["i"] += 1
            if poll_fail_at is not None and index == poll_fail_at:
                return 1, "", "adb: device offline\n"
            return 0, batches[index] if index < len(batches) else "", ""

        orchestrator.adb = fake
        return calls

    def test_实时行与结束帧(self):
        self._fake_adb(batches=[
            "12-11 11:09:40.100 1 1 I T: one\n12-11 11:09:40.200 1 1 I T: two\n",
            "12-11 11:09:41.000 1 1 I T: three\n",
        ])
        status, headers, raw = self.request("GET", "/v1/logcat/stream?maxLines=3")
        self.assertEqual(200, status)
        self.assertIn("text/event-stream", headers["content-type"])
        self.assertEqual("no", headers["x-accel-buffering"])
        events = self._events(raw)
        self.assertEqual([("line", "12-11 11:09:40.100 1 1 I T: one"),
                          ("line", "12-11 11:09:40.200 1 1 I T: two"),
                          ("line", "12-11 11:09:41.000 1 1 I T: three")], events[:-1])
        name, payload = events[-1]
        self.assertEqual("end", name)
        end = json.loads(payload)
        self.assertEqual("max_lines", end["reason"])
        self.assertEqual(3, end["lines"])

    def test_maxLines到数就停(self):
        self._fake_adb(batches=[
            "12-11 11:09:40.100 1 1 I T: a\n"
            "12-11 11:09:40.200 1 1 I T: b\n"
            "12-11 11:09:40.300 1 1 I T: c\n",
        ])
        _, _, raw = self.request("GET", "/v1/logcat/stream?maxLines=2")
        events = self._events(raw)
        self.assertEqual(2, len(events) - 1)
        end = json.loads(events[-1][1])
        self.assertEqual("max_lines", end["reason"])
        self.assertEqual(2, end["lines"])

    def test_backlog先补历史且不计入maxLines(self):
        self._fake_adb(backlog="old-1\nold-2\n",
                       batches=["12-11 11:09:40.100 1 1 I T: new-1\n"])
        _, _, raw = self.request("GET", "/v1/logcat/stream?lines=2&maxLines=1")
        events = self._events(raw)
        self.assertEqual(("backlog", "old-1"), events[0])
        self.assertEqual(("backlog", "old-2"), events[1])
        self.assertEqual(("line", "12-11 11:09:40.100 1 1 I T: new-1"), events[2])
        end = json.loads(events[3][1])
        self.assertEqual(2, end["backlog"])
        self.assertEqual(1, end["lines"])

    def test_durationMs到点就停并带心跳(self):
        orchestrator.SSE_HEARTBEAT_S = 0.2
        orchestrator.LOGCAT_POLL_INTERVAL_S = 0.05
        self._fake_adb()
        _, _, raw = self.request("GET", "/v1/logcat/stream?durationMs=600")
        self.assertIn(b": ping", raw, "设备安静时也要有心跳，否则中间代理会判定连接死了")
        end = json.loads(self._events(raw)[-1][1])
        self.assertEqual("duration", end["reason"])

    def test_参数写错回400而不是开流(self):
        status, payload = self.json_request("GET", "/v1/logcat/stream?format=nope")
        self.assertEqual(400, status)
        self.assertEqual("BAD_ARGS", payload["error"])

    def test_backlog失败时给出error事件且不再轮询(self):
        calls = []

        def fake(*args, **kwargs):
            calls.append(args)
            return 1, "", "logcat: bad buffer\n"

        orchestrator.adb = fake
        _, _, raw = self.request("GET", "/v1/logcat/stream?lines=10")
        events = self._events(raw)
        self.assertEqual("error", events[0][0])
        self.assertEqual("LOGCAT_FAILED", json.loads(events[0][1])["error"])
        self.assertFalse(json.loads(events[-1][1])["ok"])
        self.assertEqual(1, len(calls), "backlog 失败后不该再轮询")

    def test_backlog多取的历史只留最后lines行(self):
        # 带过滤时 logcat 被要求多取（-t 放大），多出来的必须在这里截掉
        self._fake_adb(backlog="old-1\nold-2\nold-3\nold-4\n")
        _, _, raw = self.request("GET", "/v1/logcat/stream?lines=2&tag=MyTag&durationMs=200")
        events = self._events(raw)
        self.assertEqual([("backlog", "old-3"), ("backlog", "old-4")], events[:-1])
        self.assertEqual(2, json.loads(events[-1][1])["backlog"])

    def test_实时流从设备当前时间开始(self):
        # 历史由 backlog 发过，实时流不能再把整个缓冲区重放一遍
        calls = self._fake_adb(batches=["12-11 11:09:40.100 1 1 I T: one\n"])
        _, _, raw = self.request("GET", "/v1/logcat/stream?lines=2&maxLines=1")
        polls = [list(c) for c in calls if c and c[0] == "logcat" and "-t" not in c]
        self.assertEqual(["logcat", "-d", "-T", "12-11 11:09:39.000"], polls[0][:4])
        self.assertEqual(("line", "12-11 11:09:40.100 1 1 I T: one"), self._events(raw)[0])

    def test_分隔头不当作日志行(self):
        self._fake_adb(backlog="--------- beginning of main\nold-1\n",
                       batches=["--------- beginning of main\n"
                                "12-11 11:09:40.100 1 1 I T: new-1\n"])
        _, _, raw = self.request("GET", "/v1/logcat/stream?lines=5&maxLines=1")
        events = self._events(raw)
        self.assertEqual([("backlog", "old-1"),
                          ("line", "12-11 11:09:40.100 1 1 I T: new-1")], events[:-1])
        end = json.loads(events[-1][1])
        self.assertEqual(1, end["backlog"])
        self.assertEqual(1, end["lines"])

    def test_轮询失败时给出error事件并结束(self):
        self._fake_adb(poll_fail_at=0)
        _, _, raw = self.request("GET", "/v1/logcat/stream?durationMs=2000")
        events = self._events(raw)
        self.assertEqual("error", events[0][0])
        self.assertIn("device offline", json.loads(events[0][1])["stderr"])
        self.assertEqual("error", json.loads(events[-1][1])["reason"])

    def test_同一毫秒的重复行不会重发(self):
        row_a = "12-11 11:09:40.100 1 1 I T: a"
        row_b = "12-11 11:09:40.100 1 1 I T: b"
        self._fake_adb(batches=[row_a + "\n", row_a + "\n" + row_b + "\n"])
        _, _, raw = self.request("GET", "/v1/logcat/stream?maxLines=2")
        events = self._events(raw)
        self.assertEqual([("line", row_a), ("line", row_b)], events[:-1])

    def test_取不到设备时间时用整缓冲定游标且不重放历史(self):
        calls = self._fake_adb(device_time=None, batches=[
            "12-11 11:09:39.500 1 1 I T: hist-1\n12-11 11:09:39.600 1 1 I T: hist-2\n",
            "12-11 11:09:40.100 1 1 I T: live-1\n",
        ])
        _, _, raw = self.request("GET", "/v1/logcat/stream?maxLines=1")
        events = self._events(raw)
        self.assertEqual([("line", "12-11 11:09:40.100 1 1 I T: live-1")], events[:-1])
        polls = [list(c) for c in calls if c and c[0] == "logcat"]
        self.assertNotIn("-T", polls[0], "定游标那次要整缓冲")
        self.assertEqual("12-11 11:09:39.600", polls[1][polls[1].index("-T") + 1])

    def test_实时流不再起长驻子进程(self):
        # logcat 是块缓冲的：长驻进程 + 读管道 20 秒都收不到一行（实测），只能轮询 -d
        def boom(*a, **k):
            raise AssertionError("实时流不该再起长驻的 adb 子进程")

        orchestrator.adb_popen = boom
        self._fake_adb(batches=["12-11 11:09:40.100 1 1 I T: one\n"])
        status, _, raw = self.request("GET", "/v1/logcat/stream?maxLines=1")
        self.assertEqual(200, status)
        self.assertEqual("line", self._events(raw)[0][0])


class FilePushTest(_ServerCase):
    def _stat(self, path, size):
        return {"path": path, "exists": True, "size": size, "mode": "644",
                "type": "regular file", "mtime": 1, "error": ""}

    def test_整文件上传并校验哈希(self):
        payload = b"hello a11y\n" * 100
        seen = {}

        def fake_push(local, remote):
            with open(local, "rb") as handle:
                seen["data"] = handle.read()
            seen["remote"] = remote
            return 0, "1 file pushed", ""

        orchestrator.adb_push = fake_push
        orchestrator.stat_remote = lambda p: self._stat(p, len(payload))
        orchestrator.remote_sha256 = lambda p: hashlib.sha256(payload).hexdigest()

        status, payload_json = self.json_request(
            "POST", "/v1/file/push?path=/sdcard/Download/a.bin&verify=1", body=payload)

        self.assertEqual(200, status)
        self.assertEqual(payload, seen["data"], "临时文件内容必须与请求体一致")
        self.assertEqual("/sdcard/Download/a.bin", seen["remote"])
        self.assertTrue(payload_json["ok"])
        self.assertEqual(len(payload), payload_json["bytes"])
        self.assertEqual(hashlib.sha256(payload).hexdigest(), payload_json["sha256"])
        self.assertTrue(payload_json["verified"])
        self.assertEqual("adb-push", payload_json["kind"])

    def test_校验不一致时报VERIFY_FAILED(self):
        orchestrator.adb_push = lambda local, remote: (0, "", "")
        orchestrator.stat_remote = lambda p: self._stat(p, 3)
        orchestrator.remote_sha256 = lambda p: "0" * 64
        status, payload = self.json_request("POST", "/v1/file/push?path=/x&verify=1", body=b"abc")
        self.assertEqual(502, status)
        self.assertEqual("VERIFY_FAILED", payload["error"])
        self.assertFalse(payload["verified"])

    def test_续传走分块文件而不是stdin(self):
        """回归：Windows 的 adb.exe 以文本模式读 stdin，0x1A 会被当 EOF。

        实测 500 字节随机数据只落盘 114 字节且退出码 0——所以续传必须先 `adb push`
        成设备侧分块，再在设备上 `cat >>`。这里直接把 adb_popen 设成炸弹：
        一旦有人改回 stdin 管道，测试立刻炸。
        """
        seen = {"pushed": [], "shell": []}

        def fake_push(local, remote):
            with open(local, "rb") as handle:
                seen["data"] = handle.read()
            seen["pushed"].append(remote)
            return 0, "", ""

        def fake_adb(*args, **kwargs):
            seen["shell"].append(args[-1] if args else "")
            return 0, "", ""

        def boom(*a, **k):
            raise AssertionError("续传不能把 body 喂给 adb 的 stdin")

        sizes = [5, 8]  # 续传前、续传后
        orchestrator.adb_popen = boom
        orchestrator.adb_push = fake_push
        orchestrator.adb = fake_adb
        orchestrator.stat_remote = lambda p: self._stat(p, sizes.pop(0) if sizes else 8)

        body = b"XYZ"
        status, payload = self.json_request(
            "POST", "/v1/file/push?path=/sdcard/a.bin&offset=5", body=body)

        self.assertEqual(200, status)
        self.assertEqual("append", payload["kind"])
        self.assertEqual(body, seen["data"], "分块内容必须与请求体一致")
        self.assertEqual(1, len(seen["pushed"]))
        part = seen["pushed"][0]
        self.assertTrue(part.startswith("/data/local/tmp/"), "分块必须落在可写目录")
        append = [c for c in seen["shell"] if "truncate -s 5" in c]
        self.assertEqual(1, len(append), "必须执行一次 truncate+cat")
        self.assertIn(f"cat {part} >> /sdcard/a.bin", append[0])
        self.assertIn(f"rm -f {part}", " ".join(seen["shell"]), "分块用完要清掉")

    def test_续传后大小对不上回SIZE_MISMATCH(self):
        # adb 说成功但设备上的大小不是 offset+bytes：内容被截断或被别人改过
        orchestrator.adb_push = lambda local, remote: (0, "", "")
        orchestrator.adb = lambda *a, **k: (0, "", "")
        orchestrator.stat_remote = lambda p: self._stat(p, 5)  # 一直是 5，期望 8
        status, payload = self.json_request(
            "POST", "/v1/file/push?path=/sdcard/a.bin&offset=5", body=b"XYZ")
        self.assertEqual(502, status)
        self.assertEqual("SIZE_MISMATCH", payload["error"])
        self.assertEqual(8, payload["expected"])
        self.assertEqual(5, payload["size"])

    def test_分块写入失败回502(self):
        orchestrator.adb_push = lambda local, remote: (1, "", "adb: error: failed to copy")
        orchestrator.stat_remote = lambda p: self._stat(p, 5)
        status, payload = self.json_request(
            "POST", "/v1/file/push?path=/sdcard/a.bin&offset=5", body=b"XYZ")
        self.assertEqual(502, status)
        self.assertEqual("PUSH_FAILED", payload["error"])
        self.assertIn("failed to copy", payload["stderr"])

    def test_offset比设备文件大时回409(self):
        orchestrator.stat_remote = lambda p: self._stat(p, 3)
        status, payload = self.json_request(
            "POST", "/v1/file/push?path=/x&offset=99", body=b"abc")
        self.assertEqual(409, status)
        self.assertEqual("OFFSET_MISMATCH", payload["error"])

    def test_设备上没有文件时续传回409(self):
        orchestrator.stat_remote = lambda p: {"path": p, "exists": False, "size": 0, "mode": "",
                                              "type": "", "mtime": 0, "error": "no such file"}
        status, payload = self.json_request(
            "POST", "/v1/file/push?path=/x&offset=5", body=b"abc")
        self.assertEqual(409, status)
        self.assertIn("offset 必须从 0 开始", payload["hint"])

    def test_续传前缀一致时正常拼接(self):
        # R18 小项：远端前缀摘要与本地一致，才允许 append
        head, body = b"HELLO", b"WORLD"
        seen = {"shell": []}

        def fake_adb(*args, **kwargs):
            seen["shell"].append(args[-1] if args else "")
            return 0, hashlib.sha256(head).hexdigest() + "  /sdcard/a.bin\n", ""

        sizes = [len(head), len(head) + len(body)]
        orchestrator.adb = fake_adb
        orchestrator.adb_push = lambda local, remote: (0, "", "")
        orchestrator.stat_remote = lambda p: self._stat(p, sizes.pop(0) if sizes else 8)

        status, payload = self.json_request(
            "POST",
            f"/v1/file/push?path=/sdcard/a.bin&offset=5&prefixSha256="
            f"{hashlib.sha256(head).hexdigest()}",
            body=body)
        self.assertEqual(200, status)
        self.assertEqual("append", payload["kind"])
        self.assertTrue(any("head -c 5" in c and "sha256sum" in c for c in seen["shell"]),
                        "必须先算远端前缀摘要再拼接")

    def test_续传前缀不一致回PREFIX_MISMATCH(self):
        orchestrator.adb = lambda *a, **k: (0, "0" * 64 + "  /sdcard/a.bin\n", "")
        orchestrator.adb_push = lambda local, remote: (0, "", "")
        orchestrator.stat_remote = lambda p: self._stat(p, 5)
        status, payload = self.json_request(
            "POST",
            f"/v1/file/push?path=/sdcard/a.bin&offset=5&prefixSha256={'1' * 64}",
            body=b"XYZ")
        self.assertEqual(409, status)
        self.assertEqual("PREFIX_MISMATCH", payload["error"])
        self.assertEqual("1" * 64, payload["expected"])
        self.assertEqual("0" * 64, payload["remotePrefix"])

    def test_续传前缀算不出来回PREFIX_UNVERIFIABLE(self):
        # 设备上算不出摘要就不能当作匹配放过——否则等于没校验
        orchestrator.adb = lambda *a, **k: (1, "", "sh: sha256sum: not found")
        orchestrator.adb_push = lambda local, remote: (0, "", "")
        orchestrator.stat_remote = lambda p: self._stat(p, 5)
        status, payload = self.json_request(
            "POST",
            f"/v1/file/push?path=/sdcard/a.bin&offset=5&prefixSha256={'1' * 64}",
            body=b"XYZ")
        self.assertEqual(409, status)
        self.assertEqual("PREFIX_UNVERIFIABLE", payload["error"])

    def test_verify只支持整文件(self):
        status, payload = self.json_request(
            "POST", "/v1/file/push?path=/x&offset=1&verify=1", body=b"abc")
        self.assertEqual(400, status)
        self.assertEqual("BAD_ARGS", payload["error"])

    def test_超过上限回413且响应可读(self):
        orchestrator.MAX_UPLOAD_BYTES = 8
        status, payload = self.json_request("POST", "/v1/file/push?path=/x", body=b"x" * 64)
        self.assertEqual(413, status)
        self.assertEqual("TOO_LARGE", payload["error"])

    def test_不接受chunked请求体(self):
        status, payload = self.json_request(
            "POST", "/v1/file/push?path=/x", body=b"abc",
            headers={"Transfer-Encoding": "chunked"})
        self.assertEqual(400, status)
        self.assertIn("Content-Length", payload["message"])

    def test_路径缺失回400(self):
        status, payload = self.json_request("POST", "/v1/file/push", body=b"abc")
        self.assertEqual(400, status)
        self.assertEqual("BAD_ARGS", payload["error"])

    def test_push失败回502(self):
        orchestrator.adb_push = lambda local, remote: (1, "", "adb: error: failed to copy")
        orchestrator.stat_remote = lambda p: self._stat(p, 3)
        status, payload = self.json_request("POST", "/v1/file/push?path=/x", body=b"abc")
        self.assertEqual(502, status)
        self.assertEqual("PUSH_FAILED", payload["error"])
        self.assertIn("failed to copy", payload["stderr"])


class FilePullTest(_ServerCase):
    def _stat(self, path, size, kind="regular file"):
        return {"path": path, "exists": True, "size": size, "mode": "644",
                "type": kind, "mtime": 1, "error": ""}

    def test_整文件下载(self):
        data = bytes(range(256)) * 4
        orchestrator.stat_remote = lambda p: self._stat(p, len(data))
        orchestrator.adb_popen = lambda *a, **k: _FakeProc(data)
        status, headers, body = self.request("GET", "/v1/file/pull?path=/sdcard/a.bin")
        self.assertEqual(200, status)
        self.assertEqual("application/octet-stream", headers["content-type"])
        self.assertEqual(str(len(data)), headers["content-length"])
        self.assertEqual(str(len(data)), headers["x-file-size"])
        self.assertEqual(data, body)

    def test_按片段下载(self):
        data = b"0123456789"
        seen = {}

        def fake_popen(args, **kwargs):
            seen["args"] = args
            return _FakeProc(data[2:5])

        orchestrator.stat_remote = lambda p: self._stat(p, len(data))
        orchestrator.adb_popen = fake_popen
        status, headers, body = self.request("GET", "/v1/file/pull?path=/x&offset=2&length=3")
        self.assertEqual(200, status)
        self.assertEqual(b"234", body)
        self.assertEqual("3", headers["x-file-length"])
        self.assertEqual("2", headers["x-file-offset"])
        self.assertIn("tail -c +3", seen["args"][-1])
        self.assertIn("head -c 3", seen["args"][-1])

    def test_length超过剩余量时夹到文件尾(self):
        orchestrator.stat_remote = lambda p: self._stat(p, 4)
        orchestrator.adb_popen = lambda *a, **k: _FakeProc(b"abcd")
        _, headers, body = self.request("GET", "/v1/file/pull?path=/x&length=999")
        self.assertEqual("4", headers["content-length"])
        self.assertEqual(b"abcd", body)

    def test_文件不存在回404(self):
        orchestrator.stat_remote = lambda p: {"path": p, "exists": False, "size": 0, "mode": "",
                                              "type": "", "mtime": 0, "error": "No such file"}
        status, payload = self.json_request("GET", "/v1/file/pull?path=/x")
        self.assertEqual(404, status)
        self.assertEqual("FILE_NOT_FOUND", payload["error"])

    def test_目录回400(self):
        orchestrator.stat_remote = lambda p: self._stat(p, 4096, kind="directory")
        status, payload = self.json_request("GET", "/v1/file/pull?path=/sdcard/Download")
        self.assertEqual(400, status)
        self.assertEqual("IS_A_DIRECTORY", payload["error"])

    def test_offset越界回416(self):
        orchestrator.stat_remote = lambda p: self._stat(p, 4)
        status, payload = self.json_request("GET", "/v1/file/pull?path=/x&offset=99")
        self.assertEqual(416, status)
        self.assertEqual("RANGE_NOT_SATISFIABLE", payload["error"])

    def test_空文件不起adb进程(self):
        orchestrator.stat_remote = lambda p: self._stat(p, 0)

        def boom(*a, **k):
            raise AssertionError("空文件不该起 adb 子进程")

        orchestrator.adb_popen = boom
        status, headers, body = self.request("GET", "/v1/file/pull?path=/x")
        self.assertEqual(200, status)
        self.assertEqual("0", headers["content-length"])
        self.assertEqual(b"", body)

    def test_短读时客户端能察觉(self):
        # 设备侧文件在传输中变小：服务端如实发已读到的部分并关连接，
        # 客户端按 Content-Length 收就会抛 IncompleteRead——这比「悄悄少给」好。
        from http.client import IncompleteRead

        orchestrator.stat_remote = lambda p: self._stat(p, 100)
        orchestrator.adb_popen = lambda *a, **k: _FakeProc(b"short")
        conn = HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request("GET", "/v1/file/pull?path=/x", headers={"X-Auth-Token": self.token})
            resp = conn.getresponse()
            self.assertEqual(100, int(resp.getheader("Content-Length")))
            with self.assertRaises(IncompleteRead) as ctx:
                resp.read()
            self.assertEqual(b"short", ctx.exception.partial)
        finally:
            conn.close()


class FileStatTest(_ServerCase):
    def test_存在时带哈希(self):
        orchestrator.stat_remote = lambda p: {"path": p, "exists": True, "size": 12,
                                              "mode": "644", "type": "regular file",
                                              "mtime": 7, "error": ""}
        orchestrator.remote_sha256 = lambda p: "a" * 64
        status, payload = self.json_request("GET", "/v1/file/stat?path=/x&hash=1")
        self.assertEqual(200, status)
        self.assertTrue(payload["ok"])
        self.assertEqual("a" * 64, payload["sha256"])

    def test_不存在不是错误(self):
        orchestrator.stat_remote = lambda p: {"path": p, "exists": False, "size": 0, "mode": "",
                                              "type": "", "mtime": 0, "error": "No such file"}
        status, payload = self.json_request("GET", "/v1/file/stat?path=/x")
        self.assertEqual(200, status)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["exists"])

    def test_默认不算哈希(self):
        orchestrator.stat_remote = lambda p: {"path": p, "exists": True, "size": 1, "mode": "644",
                                              "type": "regular file", "mtime": 1, "error": ""}

        def boom(p):
            raise AssertionError("没要 hash 就不该在设备上算 sha256")

        orchestrator.remote_sha256 = boom
        status, payload = self.json_request("GET", "/v1/file/stat?path=/x")
        self.assertEqual(200, status)
        self.assertNotIn("sha256", payload)


class NoAdbTest(_ServerCase):
    def test_没有adb时三个接口都503(self):
        orchestrator.Config.adb_enabled = False
        status, payload = self.json_request("GET", "/v1/logcat/stream")
        self.assertEqual(503, status)
        self.assertEqual("LOGCAT_UNAVAILABLE", payload["error"])
        status, payload = self.json_request("POST", "/v1/file/push?path=/x", body=b"a")
        self.assertEqual(503, status)
        self.assertEqual("ADB_UNAVAILABLE", payload["error"])
        status, payload = self.json_request("GET", "/v1/file/pull?path=/x")
        self.assertEqual(503, status)
        self.assertEqual("ADB_UNAVAILABLE", payload["error"])
        status, payload = self.json_request("GET", "/v1/file/stat?path=/x")
        self.assertEqual(503, status)


class BodyTimeoutTest(_ServerCase):
    """请求体卡住时不能永久占住一个工作线程。

    实测：客户端声明 `Content-Length: 100` 却只发 10 字节然后挂着，服务端会一直等在
    `rfile.read()` 上，直到客户端自己超时——一个连接就能吃掉一个线程。
    """

    def _raw_push(self, declared: int, sent: bytes, half_close: bool,
                  read_timeout: float = 15.0) -> str:
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=read_timeout)
        try:
            head = (
                f"POST /v1/file/push?path=/x HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"X-Auth-Token: {self.token}\r\n"
                f"Content-Length: {declared}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            sock.sendall(head + sent)
            if half_close:
                # 半关闭：服务端读到 EOF，但还能把响应写回来
                sock.shutdown(socket.SHUT_WR)
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
            return b"".join(chunks).decode("utf-8", "replace")
        finally:
            sock.close()

    def _boom(self, *args, **kwargs):
        raise AssertionError("body 不完整时不该走到 adb")

    def test_短body客户端断开回400(self):
        orchestrator.adb_push = self._boom
        raw = self._raw_push(100, b"only-10byte", half_close=True)
        self.assertIn("400", raw.splitlines()[0])
        self.assertIn("SHORT_BODY", raw)

    def test_body卡住时回408而不是挂死(self):
        orchestrator.adb_push = self._boom
        saved = orchestrator.SOCKET_IDLE_TIMEOUT_S
        orchestrator.SOCKET_IDLE_TIMEOUT_S = 0.3
        try:
            raw = self._raw_push(100, b"only-11-byte", half_close=False)
        finally:
            orchestrator.SOCKET_IDLE_TIMEOUT_S = saved
        self.assertIn("408", raw.splitlines()[0])
        self.assertIn("BODY_TIMEOUT", raw)
        # 已经到手的字节要如实报出来（用 read 而不是 read1 的话这里会是 0）
        self.assertIn('"received": 12', raw)


class WiringTest(unittest.TestCase):
    """扫源码：这些行少写一条，接口就会在真机上静默退化。"""

    def setUp(self):
        with open(os.path.join(ROOT, "server", "orchestrator.py"), encoding="utf-8") as handle:
            self.src = handle.read()

    def test_四个路由都在(self):
        for path in ("/v1/logcat/stream", "/v1/file/push", "/v1/file/pull", "/v1/file/stat"):
            self.assertIn(f'"{path}"', self.src)

    def test_五个处理方法都在(self):
        for name in ("_sse_write", "_logcat_stream", "_file_push", "_file_pull", "_file_stat"):
            self.assertIn(f"def {name}(", self.src)

    def test_流式响应必须关连接(self):
        self.assertIn("self.close_connection = True", self.src)

    def test_断开后必须杀子进程(self):
        self.assertIn("terminate(proc)", self.src)

    def test_下载响应头不放路径(self):
        # 路径可能含中文，塞进头里 send_header 会抛异常
        pull = self.src.split("def _file_pull(")[1].split("def _file_stat(")[0]
        self.assertNotIn('send_header("X-File-Path"', pull)

    def test_续传不把body喂给adb的stdin(self):
        # Windows 的 adb.exe 以文本模式读 stdin，0x1A 会被当 EOF，二进制被悄悄截断
        push = self.src.split("def _file_push(")[1].split("def _file_pull(")[0]
        self.assertNotIn("stdin=subprocess.PIPE", push)
        self.assertIn("append_command(", push)

    def test_启动前必须探测端口占用(self):
        # SO_REUSEADDR 让第二个进程能绑上已占用的端口且不报错，连接仍被旧进程接走
        self.assertIn("def _assert_port_free(", self.src)
        self.assertIn("_assert_port_free(args.port)", self.src)

    def test_body读写都带空闲超时(self):
        # 没有它，声明了长度却不发完的客户端能永久占住一个线程
        push = self.src.split("def _file_push(")[1].split("def _file_pull(")[0]
        pull = self.src.split("def _file_pull(")[1].split("def _file_stat(")[0]
        self.assertIn("with self._idle_timeout():", push)
        self.assertIn("BODY_TIMEOUT", push)
        self.assertIn("with self._idle_timeout():", pull)

    def test_sse不走body超时(self):
        # 日志流在两次写之间静默十几秒是正常的，被 body 超时误伤就等于把流掐了
        stream = self.src.split("def _logcat_stream(")[1].split("def _file_push(")[0]
        self.assertNotIn("_idle_timeout", stream)


if __name__ == "__main__":
    unittest.main()
